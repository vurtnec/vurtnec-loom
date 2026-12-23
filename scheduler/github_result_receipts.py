"""GitHub PR visibility backstop. Never approves or merges; no model logs posted.

Persist before starting the agent. Read GitHub, not the agent's success prose.
One updatable status comment per PR, with bounded read-before-write retries.
"""

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from uuid import uuid4

from github_identity import github_environment
from .action_lock import action_lock


from .review_policy import receipt_policy

REASONS = {
    "no_result": "任务已结束，但未确认本版本有有效审批或审查评论。",
    "timeout": "AI 审查超过任务时限，已停止本轮执行。",
    "failed": "AI 审查或操作阶段执行失败；未能确认完整结果。",
    "interrupted": "上次任务被中断，未正常完成收尾。",
    "evidence": "审查所需资料或完整模型结果缺失，本轮无法完成判断。",
    "identity": "GitHub 身份或访问权限检查失败，本轮已停止。",
    "lock": "未能取得操作锁，本轮无法提交审查结果。",
}


def failure_reason(error):
    # Do not publish raw exceptions, credentials, source, or model output.
    text = str(error).lower()
    for fragments, reason in (
        (("timed out",), "timeout"),
        (("pr_context", "incomplete_response", "missing essential evidence"), "evidence"),
        (("github identity", "github account mismatch"), "identity"),
        (("action_lock_busy",), "lock"),
    ):
        if any(fragment in text for fragment in fragments):
            return reason
    return "failed"


class GitHubResultReceipts:
    def __init__(self, schedule):
        self.namespace, self.repositories = receipt_policy(schedule.name)
        self.marker = f"<!-- {self.namespace}:receipt -->"
        self.schedule = schedule
        self.task = schedule.task
        self.directory = Path(self.task.action_lock_file).parent / "result-receipts"

    def _save(self, path, data):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, name = tempfile.mkstemp(dir=self.directory, prefix=".receipt-")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(data, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def begin(self, trigger_data):
        raw = json.loads(trigger_data.get("matches_json", "[]"))
        allowed = self.repositories & set(self.schedule.trigger.allowed_repositories)
        targets = set()
        for item in raw:
            repo, number = item.get("repository", ""), str(item.get("pr_id", ""))
            if item.get("provider") != "github" or repo not in allowed or not re.fullmatch(r"[1-9][0-9]*", number):
                raise ValueError("Result receipt target is outside the configured allowlist")
            targets.add((repo, number))
        if not targets:
            raise ValueError("GitHub review requires captured PR targets for result receipts")
        run_id = uuid4().hex
        now = time.time()
        data = {
            "run_id": run_id, "schedule": self.schedule.name,
            "started": now, "finished": False,
            "next_attempt": now + (self.schedule.timeout_minutes or 30) * 60 + 120,
            "reason": "interrupted",
            "targets": [{"repo": r, "number": n, "state": "pending", "attempts": 0}
                        for r, n in sorted(targets)],
        }
        path = self.directory / f"{run_id}.json"
        self._save(path, data)
        return path

    def defer(self, path, reason):
        data = json.loads(path.read_text())
        data.update(finished=True, reason=reason, next_attempt=time.time())
        self._save(path, data)

    async def _api(self, env, endpoint, *, method="GET", body=None, paginate=False):
        gh = shutil.which("gh", path=env.get("PATH"))
        if not gh:
            raise RuntimeError("gh unavailable")
        args = [gh, "api", "--hostname", "github.com", endpoint, "--method", method]
        if paginate:
            args += ["--paginate", "--slurp"]
        payload = None
        if body is not None:
            args += ["--input", "-"]
            payload = json.dumps(body).encode()
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=self.task.project_dir, env=env,
            stdin=asyncio.subprocess.PIPE if payload else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(payload), 15)
            if proc.returncode:
                raise RuntimeError("GitHub request failed; response omitted for privacy")
            result = json.loads(stdout)
            return [item for page in result for item in page] if paginate else result
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    def _own(self, item):
        return item.get("user", {}).get("login", "").casefold() == self.task.github_account.casefold()

    async def _reconcile(self, env, data, target):
        repo, number = target["repo"], target["number"]
        if repo not in self.repositories or repo not in self.schedule.trigger.allowed_repositories:
            raise ValueError("Receipt repository is no longer allowed")
        if not re.fullmatch(r"[1-9][0-9]*", number):
            raise ValueError("Invalid receipt PR number")
        root = f"repos/{repo}"
        pr = await self._api(env, f"{root}/pulls/{number}")
        if pr["state"] != "open" or pr.get("draft"):
            target.update(state="skipped", detail="closed/merged/draft")
            return
        sha = pr["head"]["sha"]
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("Invalid PR head SHA")
        comments = await self._api(env, f"{root}/issues/{number}/comments", paginate=True)
        reviews = await self._api(env, f"{root}/pulls/{number}/reviews", paginate=True)
        own_reviews = [r for r in reviews if self._own(r) and r.get("commit_id") == sha
                       and r.get("state") != "PENDING"]
        latest = own_reviews[-1] if own_reviews else None
        visible = latest if latest and latest.get("state") in {"APPROVED", "CHANGES_REQUESTED"} else None
        if visible is None:
            tag = f"<!-- {self.namespace}:head={sha} -->"
            visible = next((c for c in reversed(comments) if self._own(c)
                            and tag in (c.get("body") or "") and self.marker not in c["body"]), None)
        receipts = [c for c in comments if self._own(c) and self.marker in (c.get("body") or "")]
        existing = receipts[-1] if receipts else None
        # An old delayed retry must not overwrite a newer run's status receipt.
        if existing:
            stamp = re.search(r"receipt-start=([0-9.]+)", existing["body"])
            if stamp and float(stamp[1]) > data["started"]:
                target.update(state="superseded")
                return
        status_tag = f"<!-- {self.namespace}:status={sha} -->"
        model_status = next((c for c in reversed(comments) if self._own(c)
                             and status_tag in (c.get("body") or "")), None)
        if not visible and model_status and not existing:
            target.update(state="incomplete", url=model_status.get("html_url"), sha=sha)
            return
        if visible:
            if not existing:
                target.update(state="visible", url=visible.get("html_url"), sha=sha)
                return
            text = "AI 审查已有 PR 可见结果，请查看对应审批或问题评论。"
            text += f"\n\n结果：{visible.get('html_url', '')}"
        else:
            text = "AI 审查未完成，未确认本版本有有效审批或审查评论。"
            text += f"\n\n原因：{REASONS[data['reason']]}"
            if model_status:
                text += f"\n详细原因：{model_status.get('html_url', '')}"
            text += "\n\n下一步：请维护者检查本轮任务记录并重新运行审查；这不代表发现了代码缺陷，也不代表审查通过。"
        started = datetime.fromtimestamp(data["started"], timezone.utc).isoformat()
        text += (f"\n\n当前 PR 版本：`{sha[:12]}`（状态查询版本，不代表已审查通过）。"
                 f"\n任务开始时间：{started}；任务编号：`{data['run_id'][:12]}`。"
                 "\n未执行 merge：此回执只报告状态。"
                 f"\n\n{self.marker}\n<!-- receipt-start={data['started']} -->")
        # Read current state again immediately before writing. This status is not an approval.
        current = await self._api(env, f"{root}/pulls/{number}")
        if current["state"] != "open" or current.get("draft"):
            target.update(state="skipped", detail="closed/merged/draft")
            return
        if current["head"]["sha"] != sha:
            raise RuntimeError("PR changed during receipt reconciliation")
        if existing and existing["body"] == text:
            saved = existing
        else:
            endpoint = (f"{root}/issues/comments/{existing['id']}" if existing
                        else f"{root}/issues/{number}/comments")
            saved = await self._api(env, endpoint, method="PATCH" if existing else "POST", body={"body": text})
        saved = await self._api(env, f"{root}/issues/comments/{saved['id']}")
        if not self._own(saved) or saved.get("body") != text:
            raise RuntimeError("Receipt readback did not match")
        target.update(state="visible" if visible else "incomplete", url=saved["html_url"], sha=sha)

    async def deliver(self, path):
        data = json.loads(path.read_text())
        for target in data["targets"]:
            if target["state"] != "pending":
                continue
            try:
                with action_lock(Path(self.task.action_lock_file)):
                    env = await github_environment(self.task.github_account, self.task.project_dir)
                    await asyncio.wait_for(self._reconcile(env, data, target), 90)
            except asyncio.CancelledError:
                raise  # Durable pending record is recovered after restart.
            except Exception as exc:
                target["attempts"] += 1
                target["last_error"] = type(exc).__name__  # Never store credentials/raw output.
                if target["attempts"] >= 3:
                    target["state"] = "delivery_failed"
                print(f"  PR receipt {target['repo']}#{target['number']}: "
                      f"{target['state']} (attempt {target['attempts']}/3, {type(exc).__name__})")
            data["next_attempt"] = time.time() + 300
            self._save(path, data)
        return all(t["state"] in {"visible", "skipped", "superseded"} for t in data["targets"])

    async def finish(self, path, success, error):
        self.defer(path, "no_result" if success else failure_reason(error))
        return await self.deliver(path)

    async def retry_pending(self):
        # One pending run per poll. Same action lock and account checks as normal writes.
        for path in sorted(self.directory.glob("*.json")):
            data = json.loads(path.read_text())
            if data["schedule"] != self.schedule.name or data["next_attempt"] > time.time():
                continue
            if any(t["state"] == "pending" for t in data["targets"]):
                await self.deliver(path)
                break
