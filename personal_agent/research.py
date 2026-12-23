"""Read-only Codex research and independent final review."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path

from . import dataset
from .feedback import Feedback
from .project import TOOLS as PROJECT_TOOLS
from .schema import DAY_FINDING, STR, array, obj

HERE = Path(__file__).parent
PROMPTS = HERE / "prompts"


class Research:
    def __init__(self, cfg):
        self.cfg = cfg

    def prompt(self):
        start, end = self.cfg.active_hours
        parts = [
            self.cfg.prompt,
            f"所有时间使用 {self.cfg.timezone}，带时区。可复查的日期按星期一到星期日编号 1 到 7，"
            f"仅限 {list(self.cfg.active_weekdays)}，当地时间 {start}（含）至 {end}（不含）。",
            (PROMPTS / "generic.md").read_text(),
            (PROMPTS / "work.md").read_text(),
        ]
        if not self.cfg.adaptive:
            parts.append("只按固定计划执行。next_work.at 留空，proposals 返回空数组。")
        return "\n\n".join(parts).strip()

    def ask_model(self, prompt, data, schema, archive=None, *, replay=False, deadline=None, team=False):
        if replay or not team:
            return self.run_agent(prompt, data, schema, archive, replay=replay, deadline=deadline)

        # Keep both sessions inside the runner's 18-minute timeout and the configured window.
        started = datetime.now(self.cfg.zone)
        end = started + timedelta(minutes=16)
        if deadline is not None:
            end = min(end, deadline)
        lead_end = started + (end - started) * 0.75
        references = PROMPTS
        lead = (references / "team.md").read_text()
        challenge = (references / "challenge.md").read_text()
        if archive:
            archive.manifest.update(team=True, challenge="pending")
        draft = self.run_agent(
            prompt + "\n\n" + lead,
            data,
            obj(candidate=schema, evidence=array(obj(fact=STR, source=STR, at=STR))),
            archive,
            delegate=True,
            deadline=lead_end,
        )
        # A new process receives the original inputs and the draft, never the lead's conversation.
        review = None
        now = datetime.now(self.cfg.zone)
        if archive:
            folder = archive.path / "challenge"
            folder.mkdir(mode=0o700)
            review = dataset.Run(folder, dict(started=now.isoformat(), status="unfinished"))
            archive.manifest["challenge"] = "started"
        context = dict(data, snapshot_at=data.get("now"), now=now.isoformat(), draft=draft)
        if "user_annotations" in data:
            context["user_annotations"] = Feedback(self.cfg).recent_marks(now, 7)
            if "current_marks" in data:
                context["current_marks"] = [
                    m
                    for m in context["user_annotations"]
                    if m["annotated_at"][:10] == now.date().isoformat()
                ]
        verdict = {"type": "string", "enum": ["keep", "revise", "suppress"]}
        attention = {"type": "string", "enum": ["none", "notify"]}
        try:
            result = self.run_agent(
                prompt + "\n\n" + challenge,
                context,
                obj(verdict=verdict, note=STR, attention=attention, final=schema),
                review,
                deadline=end,
            )
            final = self.adjudicate(draft["candidate"], result)
            if review:
                archive.save("response.json.gz", final)
                review.manifest["status"] = "complete"
                archive.manifest["challenge"] = result["verdict"]
                archive.manifest["attention"] = result.get("attention", "none")
            return final
        except Exception as exc:
            if review:
                review.manifest.update(status="failed", error_type=type(exc).__name__)
                archive.manifest["challenge"] = "failed"
            raise
        finally:
            if review:
                review.manifest.update(finished=datetime.now(self.cfg.zone).isoformat())
                review.save("manifest.json", review.manifest)

    def adjudicate(self, candidate, result):
        verdict = result["verdict"]
        if not result["note"].strip() or verdict not in ("keep", "revise", "suppress"):
            raise ValueError("Incomplete challenge")
        if verdict == "keep":
            return candidate
        final = result["final"]
        if verdict == "suppress":
            final.pop("proposals", None)
            if "update" in candidate:
                final["update"] = dict.fromkeys(DAY_FINDING["required"], "")
            elif "outcome" in candidate and final["outcome"] not in ("wait", "close"):
                raise ValueError("A suppressed investigation cannot notify")
            elif "headline" in candidate:
                final.update(
                    headline="本轮没有需要特别提醒的事项。", summary="", context="", sections=[]
                )
        return final

    def run_agent(
        self,
        prompt,
        data,
        schema,
        archive,
        *,
        replay=False,
        deadline=None,
        delegate=False,
        public_only=False,
    ):
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
        config_file = home / "config.toml"
        config = tomllib.loads(config_file.read_text()) if config_file.exists() else {}
        args = [
            os.environ.get("CODEX_BIN") or shutil.which("codex") or "codex",
            "exec",
            "--model",
            self.cfg.model,
            "-c",
            f'model_reasoning_effort="{self.cfg.effort}"',
            "--ephemeral",
            "--skip-git-repo-check",
            "-s",
            "read-only",
            "-c",
            'approval_policy="never"',
            "-c",
            'web_search="disabled"' if replay else 'web_search="cached"',
        ]
        for feature in ("shell_tool", "unified_exec", "plugins", "hooks", "plugin_hooks"):
            args += ["--disable", feature]
        if delegate and not replay:
            args += ["--enable", "multi_agent", "-c", "agents.max_depth=1"]
        else:
            args += ["--disable", "multi_agent"]
        project_tools = bool(self.cfg.project) and not replay and not public_only
        if project_tools and "loom_project" in config.get("mcp_servers", {}):
            raise ValueError("The loom_project MCP name is reserved for project-bound agents")
        for name in config.get("mcp_servers", {}):
            args += ["-c", f"mcp_servers.{json.dumps(name)}.enabled=false"]
        if project_tools:
            prompt += "\n" + (PROMPTS / "project.md").read_text()
            args += [
                "-c",
                "mcp_servers.loom_project.command=" + json.dumps(sys.executable),
                "-c",
                "mcp_servers.loom_project.args=" + json.dumps(
                    [str(HERE / "project.py"), str(self.cfg.project_root)], ensure_ascii=False
                ),
                "-c",
                "mcp_servers.loom_project.enabled_tools=" + json.dumps(PROJECT_TOOLS),
            ]
        if archive is not None:
            args.append("--json")
            files = sorted(HERE.glob("*.py")) + sorted(PROMPTS.glob("*.*"))
            version = dataset.code_version(self.cfg.state, files)
            binary = Path(args[0]).resolve()
            # Homebrew's resolved path includes the installed version. No extra CLI startup is needed.
            if binary.parent.parent.name == "codex" and re.fullmatch(
                r"\d+\.\d+\.\d+[\w.+-]*", binary.parent.name
            ):
                identity = "codex-cli " + binary.parent.name
            else:
                try:
                    with binary.open("rb") as executable:
                        identity = "sha256:" + hashlib.file_digest(executable, "sha256").hexdigest()
                except OSError:
                    identity = str(binary)
            settings = dict(
                model=self.cfg.model,
                effort=self.cfg.effort,
                argv=args,
                cli=identity,
                cli_path=str(binary),
                code_version=version,
            )
            prompt, data, schema = archive.request(prompt, data, schema, settings)
        env = os.environ.copy()
        with tempfile.TemporaryDirectory() as folder:
            tmp = Path(folder)
            dataset.store(tmp / "schema.json", schema)
            args += [
                "-C",
                folder,
                "--output-schema",
                str(tmp / "schema.json"),
                "-o",
                str(tmp / "result.json"),
                "-",
            ]
            prompt = prompt + "\n" + json.dumps(data, ensure_ascii=False, default=str)
            allowed = {"loom_project": PROJECT_TOOLS} if project_tools else {}
            with (
                archive.capture_tools(allowed) if archive else nullcontext(subprocess.DEVNULL)
            ) as stdout:
                timeout = (
                    900
                    if deadline is None
                    else min(900, (deadline - datetime.now(self.cfg.zone)).total_seconds())
                )
                if timeout <= 0:
                    raise TimeoutError("Active window ended before model start")
                result = subprocess.run(
                    args,
                    cwd=tmp,
                    input=prompt,
                    text=True,
                    stdout=stdout,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    timeout=timeout,
                )
            if archive is not None:
                archive.manifest["cli_exit_code"] = result.returncode
            if result.returncode:
                raise RuntimeError(f"Codex exit {result.returncode}")
            response = dataset.read(tmp / "result.json")
            if archive is None:
                return response
            return archive.response(response, name="draft" if delegate else "response")
