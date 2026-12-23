"""ZCode CLI with an isolated native-account or OpenCode-derived provider.

Only the explicitly selected provider/model is made available to the child.
OpenCode credentials are read at runtime, never stored in project configuration.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import tempfile
from typing import AsyncIterator
from urllib.parse import urlsplit

from agent_protocol import AgentEvent, EventType, Feature

logger = logging.getLogger(__name__)
MAC_BUNDLE = Path("/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs")
MAX_LINE = 8 * 1024 * 1024


def read_jsonc(path: Path) -> dict:
    """Parse JSON with comments/trailing commas without touching quoted strings."""
    raw = path.read_text(encoding="utf-8-sig")
    strings_or_comments = r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/'
    cleaned = re.sub(strings_or_comments, lambda m: m[0] if m[0].startswith('"') else " ", raw)
    cleaned = re.sub(r'"(?:\\.|[^"\\])*"|,\s*(?=[}\]])',
                     lambda m: m[0] if m[0].startswith('"') else "", cleaned)
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("OpenCode configuration must be an object")
    return data


def resolve_credential(value: str, config_path: Path) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Selected OpenCode provider has no API key")
    reference = re.fullmatch(r"\{(env|file):([^{}]+)\}", value)
    if reference:
        kind, source = reference.groups()
        if kind == "env":
            value = os.environ.get(source, "")
        else:
            path = Path(source).expanduser()
            if not path.is_absolute():
                path = config_path.parent / path
            value = path.read_text().strip()
    if not value.strip() or value.startswith("{"):
        raise ValueError("Selected OpenCode API key reference could not be resolved")
    return value.strip()


def opencode_provider(model: str, effort: str | None, builtin: dict, config_path: Path):
    """Translate one explicitly named OpenCode provider, never a default fallback."""
    if not model.startswith("opencode:"):
        raise ValueError("OpenCode configuration bridge requires the opencode: prefix")
    provider_id, separator, model_id = model.removeprefix("opencode:").partition("/")
    if not separator or not provider_id or not model_id or provider_id.startswith("account:"):
        raise ValueError("Use opencode:PROVIDER/MODEL for the OpenCode configuration bridge")
    source = read_jsonc(config_path)
    provider = source.get("provider", {}).get(provider_id)
    if not isinstance(provider, dict) or model_id not in provider.get("models", {}):
        raise ValueError("Requested provider/model is not explicitly configured in OpenCode")
    protocols = {
        "@ai-sdk/anthropic": "anthropic-messages",
        "@ai-sdk/openai-compatible": "openai-chat-completions",
    }
    api_type = protocols.get(provider.get("npm"))
    if not api_type:
        raise ValueError("Unsupported OpenCode provider protocol; no automatic protocol guessing")
    options = provider.get("options") or {}
    if not isinstance(options, dict):
        raise ValueError("OpenCode provider options must be an object")
    unsupported = set(options) - {"apiKey", "baseURL"}
    if unsupported:
        raise ValueError("OpenCode provider options need explicit mapping: " + ", ".join(sorted(unsupported)))
    model_options = provider["models"][model_id]
    if not isinstance(model_options, dict):
        raise ValueError("OpenCode model configuration must be an object")
    if model_options.get("id") not in (None, model_id) or model_options.get("variants"):
        raise ValueError("OpenCode model ID/variant overrides require explicit mapping")
    runtime_options = model_options.get("options") or {}
    if not isinstance(runtime_options, dict):
        raise ValueError("OpenCode model runtime options must be an object")
    if set(runtime_options) - {"thinking"}:
        raise ValueError("Unsupported OpenCode model runtime options")
    model_config = {}
    thinking = runtime_options.get("thinking")
    if thinking:
        if not isinstance(thinking, dict) or api_type != "anthropic-messages" or thinking.get("type") not in {"enabled", "disabled"}:
            raise ValueError("Unsupported thinking configuration")
        if set(thinking) - {"type", "budget_tokens"}:
            raise ValueError("Unsupported thinking fields")
        budget = thinking.get("budget_tokens")
        if budget is not None and (type(budget) is not int or budget < 1024):
            raise ValueError("Invalid thinking budget")
        mapping = '{"thinking":' + json.dumps(thinking) + ',"output_config":{"effort":reasoningLevel}}'
        model_config["optionSpecs"] = {"reasoningLevel": {"map": mapping}}
    context = model_options.get("limit", {}).get("context")
    if context is not None:
        if type(context) is not int or context <= 0:
            raise ValueError("Invalid OpenCode model context limit")
        model_config["properties"] = {"contextWindow": context}
    base_url = options.get("baseURL", "")
    url = urlsplit(base_url)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("OpenCode provider requires an HTTPS baseURL without embedded credentials")
    key = resolve_credential(options.get("apiKey"), config_path)
    selection = {"providerId": provider_id, "modelId": model_id}
    if effort:
        # Reuse catalog validation; the bridge never invents model capabilities.
        catalog = {"config": {**builtin["config"], "providerConfigRules": {"providerRules": [{
            "providerId": "account:bridge-validation", "config": {"builtinModelIds": [model_id]},
        }]}}}
        validated = account_selection(f"account:bridge-validation/{model_id}", effort, catalog)
        selection["options"] = validated["options"]
    rule = {
        "providerId": provider_id, "providerName": provider_id,
        "config": {
            "group": "standard-personal",  # ZCode's schema name for custom API providers.
            "access": {"type": "api-key", "apiKey": key},
            "api": {"type": api_type, "baseUrl": base_url},
            "personalModelIds": [model_id],
        },
    }
    model_rules = [{"providerId": provider_id, "modelId": model_id, "config": model_config}] if model_config else []
    return selection, rule, key, model_rules


def resolve_zcode_command() -> list[str]:
    """Accept a standalone executable or a Node bundle, never a shell string."""
    explicit = os.environ.get("ZCODE_BIN")
    executable = explicit or shutil.which("zcode")
    if not executable and MAC_BUNDLE.is_file():
        executable = str(MAC_BUNDLE)
    if not executable:
        raise FileNotFoundError("ZCode CLI not found; set ZCODE_BIN to its executable or zcode.cjs")
    path = Path(executable).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"ZCode CLI does not exist: {path}")
    if path.suffix in {".cjs", ".js", ".mjs"}:
        node = os.environ.get("ZCODE_NODE_BIN") or shutil.which("node")
        if not node or not Path(node).is_file():
            raise FileNotFoundError("Node.js required for ZCode bundle; set ZCODE_NODE_BIN")
        return [node, str(path.resolve())]
    if not os.access(path, os.X_OK):
        raise ValueError("ZCODE_BIN is not executable")
    return [str(path.resolve())]


def resolve_builtin_config(command: list[str]) -> Path:
    explicit = os.environ.get("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE")
    entry = Path(command[-1])
    candidates = [Path(explicit).expanduser()] if explicit else [
        entry.parent / "provider" / "zcode-builtin.json",
        entry.parent.parent / "config" / "provider" / "zcode-builtin.json",
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError("ZCode bundled provider config not found; set ZCODE_BUILTIN_PROVIDER_CONFIG_FILE")


def account_selection(model: str | None, effort: str | None, builtin: dict) -> dict:
    provider, separator, model_id = (model or "").partition("/")
    if not separator or not provider.startswith("account:") or not model_id:
        raise ValueError("ZCode requires an explicit native account model, e.g. account:bigmodel-team-coding-plan/GLM-5.3")
    rules = builtin.get("config", {}).get("providerConfigRules", {}).get("providerRules", [])
    rule = next((r for r in rules if r.get("providerId") == provider), None)
    if not rule or model_id not in rule.get("config", {}).get("builtinModelIds", []):
        raise ValueError(f"ZCode account/model is not in the installed catalog: {model}")
    selection = {"providerId": provider, "modelId": model_id}
    if effort:
        level = "max" if effort == "xhigh" else effort
        # Validate against the installed catalog rather than inventing CLI flags.
        levels = None
        for item in builtin["config"].get("modelConfigRules", {}).get("modelRules", []):
            if re.fullmatch(item["modelMatch"], model_id, re.IGNORECASE):
                values = item.get("config", {}).get("optionSpecs", {}).get("reasoningLevel", {}).get("values")
                if values is not None:
                    levels = values
        if levels is None or level not in levels:
            raise ValueError(f"Unsupported ZCode reasoning level {level!r} for {model_id}")
        selection["options"] = {"reasoningLevel": level}
    return selection


class ZCodeAgentClient:
    def __init__(self, project_dir=None, model=None, permission_mode=None,
                 resume_session_id=None, effort=None, max_turns=1000,
                 restricted=False, system_prompt=None, **extra):
        if restricted:
            raise ValueError("ZCode adapter does not implement Long Runner security hooks")
        if extra:
            raise ValueError(f"Unsupported ZCode options: {', '.join(sorted(extra))}")
        self._project_dir = Path(project_dir or Path.cwd()).resolve()
        self._model = model
        self._effort = effort
        self._mode = permission_mode or "guarded"
        if self._mode not in {"plan", "build", "edit", "guarded", "yolo"}:
            raise ValueError(f"Unsupported ZCode permission mode: {self._mode}")
        self._session_id = resume_session_id
        self._system_prompt = system_prompt
        self._max_turns = max_turns
        self._process = None
        self._stderr_task = None
        self._temp = None
        self._command = None
        self._env = None
        self._interrupted = False
        self._secrets = []

    @property
    def backend_name(self):
        return "zcode"

    @property
    def session_id(self):
        return self._session_id

    def supports(self, feature):
        return feature in {Feature.SESSION_RESUME, Feature.STREAMING, Feature.INTERRUPT, Feature.MCP_SERVERS}

    async def set_permission_mode(self, mode):
        raise NotImplementedError("Create a new ZCode client to change permission mode")

    async def connect(self):
        if self._temp:
            return
        if os.name != "posix":
            raise RuntimeError("ZCode adapter currently requires macOS/Linux process-group cleanup")
        if not self._project_dir.is_dir():
            raise FileNotFoundError(f"ZCode working directory not found: {self._project_dir}")
        self._command = resolve_zcode_command()
        builtin = json.loads(resolve_builtin_config(self._command).read_text())
        custom_rules = []
        custom_model_rules = []
        if (self._model or "").startswith("opencode:"):
            source = Path(os.environ.get("ZCODE_OPENCODE_CONFIG") or
                          Path.home() / ".config/opencode/opencode.jsonc").expanduser()
            selection, rule, key, custom_model_rules = opencode_provider(self._model, self._effort, builtin, source)
            custom_rules = [rule]
            self._secrets = [key]
        else:
            selection = account_selection(self._model, self._effort, builtin)
        # Native CLI falls back to another registry model when its configured
        # default is unavailable. Restrict this child registry to exactly the
        # requested account/model so company work cannot fall back to personal.
        rules = builtin["config"]["providerConfigRules"]["providerRules"]
        if custom_rules:
            builtin["config"]["providerConfigRules"]["providerRules"] = []
        else:
            selected_rule = next(r for r in rules if r["providerId"] == selection["providerId"])
            selected_rule["config"]["builtinModelIds"] = [selection["modelId"]]
            builtin["config"]["providerConfigRules"]["providerRules"] = [selected_rule]
        if selection["providerId"] == "account:bigmodel-team-coding-plan":
            base = Path(os.environ.get("ZCODE_DATA_BASE_DIR") or Path.home())
            settings_path = base / ".zcode/v2/setting.json"
            settings = json.loads(settings_path.read_text())
            connection = settings.get("providerFamilyConnectionSelections", {}).get("bigmodel", {})
            if connection.get("kind") != "team-coding-plan" or not all(
                connection.get(key) for key in ("productId", "organizationId", "projectId")
            ):
                raise ValueError("Select the company Team Coding Plan connection in ZCode first")
        self._temp = tempfile.TemporaryDirectory(prefix="loom-zcode-")
        try:
            root = Path(self._temp.name)
            personal = {
                "schemaVersion": 1,
                "config": {
                    "providerConfigRules": {"providerRules": custom_rules},
                    "modelConfigRules": {"providerModelRules": custom_model_rules, "manualProviderModelRules": []},
                    "defaultModelSelection": selection,
                },
            }
            for name, data in (("builtin.json", builtin), ("personal.json", personal)):
                path = root / name
                with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
                    json.dump(data, handle)
            self._env = {
                **os.environ,
                "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE": str(root / "builtin.json"),
                "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE": str(root / "personal.json"),
            }
            # Do not refresh the restricted child catalog from the full CDN catalog.
            self._env.pop("ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE", None)
        except BaseException:
            self._temp.cleanup()
            self._temp = None
            self._secrets = []
            raise
        logger.info("ZCode model=%s mode=%s; max_turns is not a CLI limit, scheduler timeout applies",
                    self._model, self._mode)

    def _build_command(self, prompt):
        if not self._temp:
            raise RuntimeError("Not connected -- call connect() first")
        if not prompt.strip():
            raise ValueError("ZCode prompt must not be empty")
        if self._system_prompt:
            prompt = f"Task instructions:\n{self._system_prompt}\n\nTask input:\n{prompt}"
        command = [*self._command, "--cwd", str(self._project_dir), "--mode", self._mode,
                   "--output-format", "stream-json", "--no-color", "--workflow-mode", "disabled",
                   "--disallowed-tools", "AskUserQuestion EnterPlanMode ExitPlanMode"]
        if self._session_id:
            command += ["--resume", self._session_id]
        return [*command, "--prompt", prompt]

    async def send_message(self, prompt):
        if self._process is not None:
            raise RuntimeError("Finish/disconnect the previous ZCode invocation first")
        self._interrupted = False
        self._process = await asyncio.create_subprocess_exec(
            *self._build_command(prompt), cwd=str(self._project_dir), env=self._env,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=MAX_LINE,
        )
        self._stderr_task = asyncio.create_task(self._read_stderr(self._process.stderr))

    async def _read_stderr(self, stream):
        tail = b""
        while chunk := await stream.read(8192):
            tail = (tail + chunk)[-32768:]
        return tail.decode(errors="replace")

    def _redact(self, value):
        if isinstance(value, str):
            for secret in self._secrets:
                value = value.replace(secret, "[REDACTED]")
        elif isinstance(value, dict):
            value = {key: self._redact(item) for key, item in value.items()}
        elif isinstance(value, list):
            value = [self._redact(item) for item in value]
        return value

    async def receive_events(self) -> AsyncIterator[AgentEvent]:
        if self._process is None:
            raise RuntimeError("Call send_message first")
        final = None
        errors = []
        def record_error(message):
            if len(errors) < 5:
                errors.append(self._redact(str(message))[:2000])

        async for line in self._process.stdout:
            if not line.strip():
                continue
            try:
                data = self._redact(json.loads(line))
                if not isinstance(data, dict):
                    raise ValueError()
            except (ValueError, UnicodeError):
                record_error("Malformed ZCode stream event")
                continue
            if isinstance(data.get("sessionId"), str):
                self._session_id = data["sessionId"]
            kind = data.get("type")
            payload = data.get("payload") or {}
            if not isinstance(payload, dict):
                payload = {}
            if kind == "result":
                if final is not None:
                    record_error("Duplicate ZCode final result")
                final = data
            elif kind == "turn.failed" or (kind == "permission.resolved" and payload.get("decision") == "deny"):
                error = payload.get("error")
                detail = error.get("message") if isinstance(error, dict) else error
                record_error(detail or payload.get("message") or payload.get("reason") or "ZCode task failed or permission denied")
            elif kind == "permission.requested":
                record_error("ZCode requested approval in a non-interactive task")
            elif kind == "tool.updated":
                tool = payload.get("toolName") or payload.get("name") or "tool"
                if payload.get("kind") == "started":
                    yield AgentEvent(EventType.TOOL_USE, tool_name=tool, tool_input=payload.get("input"))
                elif payload.get("kind") in {"result", "error"}:
                    yield AgentEvent(EventType.TOOL_RESULT, tool_name=tool,
                                     result_content=str(payload.get("result") or payload.get("error") or ""),
                                     is_error=payload.get("kind") == "error")
            # model.streaming is intentionally not forwarded: only result.response
            # is the authoritative final answer used for notifications.
        code = await self._process.wait()
        stderr = await self._stderr_task
        if code != 0:
            record_error(f"ZCode exited with code {code}: {self._redact(stderr)[-2000:]}")
        if self._interrupted:
            record_error("ZCode execution interrupted")
        if final is None:
            record_error("ZCode exited without a final result")
        else:
            projection = final.get("projection")
            if not isinstance(projection, dict) or projection.get("status") not in {"idle", "completed"}:
                record_error("ZCode result is not a completed turn")
            response = final.get("response")
            if not isinstance(response, str) or not response.strip():
                record_error("ZCode returned an empty final response")
            elif not errors:
                yield AgentEvent(EventType.TEXT, text=response)
        if errors:
            yield AgentEvent(EventType.ERROR, metadata={"error": "; ".join(errors[:5])})
        yield AgentEvent(EventType.RESULT, metadata={
            "session_id": self._session_id, "is_error": bool(errors),
            "error": "; ".join(errors[:5]) if errors else None,
        })

    def _signal_group(self, sig):
        if self._process:
            try:
                os.killpg(self._process.pid, sig)
            except ProcessLookupError:
                pass
            except PermissionError:
                # macOS can report EPERM for a group whose leader has just
                # exited. Signal our direct child if it is still alive.
                if self._process.returncode is None:
                    try:
                        self._process.send_signal(sig)
                    except ProcessLookupError:
                        pass

    def interrupt(self):
        self._interrupted = True
        self._signal_group(signal.SIGTERM)

    async def disconnect(self):
        try:
            if self._process:
                self._signal_group(signal.SIGTERM)
                try:
                    await asyncio.wait_for(self._process.wait(), 5)
                    if self._stderr_task:
                        await asyncio.wait_for(asyncio.shield(self._stderr_task), 5)
                except asyncio.TimeoutError:
                    self._signal_group(signal.SIGKILL)
                    await self._process.wait()
                finally:
                    # The CLI may exit before its Bash/MCP children do.
                    self._signal_group(signal.SIGKILL)
                    if self._stderr_task:
                        await asyncio.gather(self._stderr_task, return_exceptions=True)
        finally:
            self._process = None
            self._stderr_task = None
            self._env = None
            if self._temp:
                self._temp.cleanup()
                self._temp = None
            self._secrets = []
