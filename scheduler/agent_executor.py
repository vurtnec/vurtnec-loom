"""Isolated workers and delivery of an explicitly reviewed PA decision."""
import asyncio
from dataclasses import asdict
from datetime import datetime
import json
import os
from pathlib import Path
import signal
import sys
import time
from uuid import uuid5, NAMESPACE_URL


async def run_process(task, base_dir, seconds):
    agent = task.agent
    command = [sys.executable, "-m", "personal_agent"] if agent else task.argv
    process = await asyncio.create_subprocess_exec(
        *command, cwd=base_dir if agent else task.project_dir,
        stdin=asyncio.subprocess.PIPE if agent else None,
        stdout=asyncio.subprocess.PIPE if agent else None,
        start_new_session=True,
        env={**os.environ, "LOOM_WORKER_DEADLINE": str(time.time() + seconds - 30)} if agent else None,
    )
    try:
        payload = json.dumps(asdict(agent)).encode() if agent else None
        output, _ = await asyncio.wait_for(process.communicate(payload), seconds)
    finally:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
    if not agent:
        if process.returncode:
            raise RuntimeError(f"Local command failed ({process.returncode})")
        return None
    from personal_agent.result import TurnResult
    decision = TurnResult(**json.loads(output))
    if process.returncode or decision.status not in {"quiet", "skipped", "published"}:
        raise RuntimeError(f"Personal agent failed: {decision.error or process.returncode}")
    if type(decision.should_notify) is not bool:
        raise ValueError("Invalid notification decision")
    if decision.should_notify and (decision.status != "published" or not decision.summary.strip()):
        raise ValueError("Invalid PA reminder")
    return decision


async def deliver_outputs(schedule, decision, notifications):
    """Delivery failures are recorded independently. Never rerun the analysis to retry a send."""
    cfg = schedule.task.agent
    details = {"agent_status": decision.status, "notification": "silent"}
    if schedule.publish_glance and decision.latest:
        try:
            from integrations.glance import publish
            if Path(decision.latest).resolve() != cfg.latest.resolve():
                raise ValueError("Unexpected result path")
            publish(cfg)
            details["publication"] = "published"
        except Exception as exc:
            details["publication"] = "failed"
            print(f"  Glance publication failed: {type(exc).__name__}")
    if decision.should_notify and schedule.reminder:
        from .notifiers.personal import deliver
        try:
            day = datetime.now(cfg.zone).date().isoformat()
            key = uuid5(NAMESPACE_URL, json.dumps([str(cfg.state), day, asdict(schedule.reminder),
                                                   decision.notice_key or decision.summary])).hex
            folder = cfg.state / "deliveries"
            folder.mkdir(mode=0o700, exist_ok=True)
            receipt = folder / key
            try:
                receipt.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                details["notification"] = "duplicate" if receipt.read_text() == "sent" else "unconfirmed"
            else:
                sent = await deliver(notifications, schedule.reminder, cfg.name, decision.summary, key)
                details["notification"] = "sent" if sent else "failed"
                receipt.write_text(details["notification"])
        except Exception as exc:
            details["notification"] = "failed"
            print(f"  Personal notification failed: {type(exc).__name__}")
    return details
