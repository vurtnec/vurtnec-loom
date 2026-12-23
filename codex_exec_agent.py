"""Codex CLI transport for scheduler-managed review/action turns.

Uses the existing Codex provider/login, an exact persisted thread ID, and inherited
OS action lock. Ordinary Codex SDK tasks are intentionally unchanged.
"""

import asyncio
import json
import os
from pathlib import Path
import re
import signal
import stat

from agent_protocol import AgentEvent, EventType, Feature
from codex_agent import _resolve_codex_bin
from github_identity import github_environment


class CodexExecAgentClient:
    def __init__(self, project_dir=None, model="gpt-6.1-sol", effort="high",
                 resume_thread_id=None, github_account=None, max_turns=80,
                 codex_api_key_file=None, **extra):
        if github_account is not None and (
            not isinstance(github_account, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", github_account)
        ):
            raise ValueError("github_account requires a GitHub login")
        self._project_dir = Path(project_dir or Path.cwd()).resolve()
        self._model = model
        self._effort = effort or "high"
        self._github_account = github_account
        if codex_api_key_file is not None and (
            not isinstance(codex_api_key_file, str) or not Path(codex_api_key_file).expanduser().is_absolute()
        ):
            raise ValueError("codex_api_key_file requires an absolute path")
        self._api_key_file = Path(codex_api_key_file).expanduser() if codex_api_key_file is not None else None
        self._session_id = resume_thread_id
        self._bin = None
        self._connected = False
        self._process = None
        self._stderr_task = None
        self._action_lock_fd = None
        self._env = {}
        self._startup_error = ""

    @property
    def backend_name(self):
        return "codex"

    @property
    def session_id(self):
        return self._session_id

    def set_action_lock_fd(self, fd):
        self._action_lock_fd = fd

    async def connect(self):
        self._bin = _resolve_codex_bin()
        if not self._bin:
            raise ImportError("Managed Codex tasks require a standalone Codex CLI")
        self._connected = True

    def _build_command(self):
        cmd = [self._bin, "exec"]
        if self._session_id:
            cmd.append("resume")
        # Reuse Codex's provider/auth configuration; do not force public OpenAI
        # or discard the user's enterprise gateway credentials.
        cmd += ["--json", "--skip-git-repo-check",
                "--model", self._model]
        overrides = {
            "model_reasoning_effort": self._effort,
            "approval_policy": "never",
            "sandbox_mode": "workspace-write",
            "sandbox_workspace_write.network_access": True,
        }
        if self._github_account is not None:
            overrides.update({
                "shell_environment_policy.set.GITHUB_TOKEN": "",
                "shell_environment_policy.set.GH_TOKEN": "",
            })
        for key, value in overrides.items():
            cmd += ["-c", f"{key}={json.dumps(value)}"]
        if self._session_id:
            cmd.append(self._session_id)
        # Stdin avoids leaking PR prompt text through process arguments.
        return cmd + ["-"]

    async def _execution_environment(self):
        env = await github_environment(self._github_account, self._project_dir)
        env = os.environ.copy() if env is None else env
        # No os.environ mutation or credential copies on disk. Existing explicit
        # environment credentials take precedence, including on resumed turns.
        if self._api_key_file is not None and not env.get("OPENAI_API_KEY", "").strip():
            try:
                fd = os.open(self._api_key_file, os.O_RDONLY | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as handle:
                    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                        raise ValueError("not a regular file")
                    raw = handle.read(16385)
                if len(raw) > 16384:
                    raise ValueError("key file too large")
                key = raw.decode("utf-8").strip()
                if not key or any(char.isspace() or char == "\0" for char in key):
                    raise ValueError("empty or invalid key")
            except (OSError, ValueError):
                # Do not include exception text: decode errors can contain bytes
                # from the secret. Missing/invalid credentials fail before spawn.
                raise RuntimeError("Cannot load Codex API key file; check task.codex_api_key_file (readable, nonempty, single-line)") from None
            env["OPENAI_API_KEY"] = key
        return env

    async def send_message(self, prompt):
        if not self._connected:
            raise RuntimeError("Codex is not connected")
        if self._process and self._process.returncode is None:
            raise RuntimeError("Codex is already processing a turn")
        env = await self._execution_environment()
        self._env = env
        self._startup_error = ""
        self._process = await asyncio.create_subprocess_exec(
            *self._build_command(), cwd=str(self._project_dir), env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=64 * 1024 * 1024,
            pass_fds=(() if self._action_lock_fd is None else (self._action_lock_fd,)),
            start_new_session=True,
        )
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        self._process.stdin.write(prompt.encode())
        await self._process.stdin.drain()
        self._process.stdin.close()

    async def _drain_stderr(self):
        # Do not publish arbitrary stderr (may include auth/config details).
        # Preserve only an actionable, credential-free missing-variable message.
        tail = ""
        while chunk := await self._process.stderr.read(65536):
            tail = (tail + chunk.decode(errors="replace"))[-4096:]
            match = re.search(r"(?:Missing environment variable|Missing env var)[: ]+[`'\"]?([A-Z][A-Z0-9_]*)", tail, re.I)
            if match:
                self._startup_error = f"Codex provider requires environment variable {match.group(1)} in the scheduler process"

    def _safe_error(self, value):
        text = str(value)
        for key, secret in self._env.items():
            if secret and len(secret) >= 8 and any(part in key.upper() for part in ("TOKEN", "KEY", "SECRET", "PASSWORD")):
                text = text.replace(secret, "[REDACTED]")
        return text[:1000]

    async def receive_events(self):
        if not self._process:
            return
        completed = False
        error = ""
        final_text = ""
        async for line in self._process.stdout:
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                error = "Invalid Codex JSON event; no action phase"
                continue
            if not isinstance(event, dict):
                error = "Invalid Codex event shape; no action phase"
                continue
            kind = event.get("type")
            item = event.get("item") or {}
            if kind == "thread.started":
                thread_id = event.get("thread_id")
                if not isinstance(thread_id, str) or not thread_id:
                    error = "Codex did not return a thread ID"
                elif self._session_id and self._session_id != thread_id:
                    error = "Codex resumed a different thread; no action phase"
                else:
                    self._session_id = thread_id
            elif kind in {"item.started", "item.completed"}:
                item_type = item.get("type")
                if item_type == "agent_message" and kind == "item.completed":
                    final_text = item.get("text") or ""
                elif item_type not in {"agent_message", "reasoning", "todo_list"}:
                    final_text = ""
                    if kind == "item.started":
                        yield AgentEvent(EventType.TOOL_USE, tool_name=item_type)
                    else:
                        failed = item.get("status") == "failed" or item.get("exit_code") not in (None, 0)
                        yield AgentEvent(EventType.TOOL_RESULT, is_error=failed)
            elif kind == "turn.completed":
                completed = True
            elif kind in {"turn.failed", "error"}:
                detail = event.get("error") or event.get("message") or "Codex turn failed"
                if isinstance(detail, dict):
                    detail = detail.get("message") or "Codex turn failed"
                error = self._safe_error(detail)
        code = await self._process.wait()
        if self._stderr_task:
            await self._stderr_task
        if code or not completed or not final_text.strip() or not self._session_id:
            error = error or self._startup_error or f"Codex incomplete turn (exit={code}); no action phase"
        if error:
            yield AgentEvent(EventType.ERROR, metadata={"error": error})
        else:
            # Only a completed, tool-free final answer counts as review complete.
            yield AgentEvent(EventType.SYSTEM, metadata={"event": "step_start"})
            yield AgentEvent(EventType.TEXT, text=final_text)
            yield AgentEvent(EventType.SYSTEM, metadata={"event": "step_finish", "reason": "stop"})
        yield AgentEvent(EventType.RESULT, metadata={"is_error": bool(error), "error": error})

    def interrupt(self):
        if self._process:
            try:
                os.killpg(self._process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    async def disconnect(self):
        if self._process:
            self.interrupt()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
            # Also stop descendant commands before Python releases the action lock.
            try:
                os.killpg(self._process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await self._process.wait()
            if self._stderr_task:
                await self._stderr_task
        self._process = None
        self._connected = False

    def supports(self, feature):
        return feature in {Feature.SESSION_RESUME, Feature.STREAMING, Feature.INTERRUPT}

    async def set_permission_mode(self, mode):
        raise NotImplementedError("Managed Codex tasks use fixed sandbox and approval settings")
