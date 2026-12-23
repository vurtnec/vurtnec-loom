"""Translate the short personal-agent form to the existing schedule schema."""
import re

from .models import NotificationConfig


def normalize(data):
    if "type" not in data:
        task = data.get("task", {})
        if task.get("type") == "personal_agent" and task.get("profile", "generic") == "generic":
            task = dict(task)
            if task.get("notify_self") is False:
                task.pop("notify_self")
            return {**data, "task": task}
        return data
    if data["type"] != "personal_agent" or "task" in data or "trigger" in data:
        raise ValueError("Use type: personal_agent or the legacy task/trigger form, never both")
    outer = {"name", "enabled", "description", "timeout_minutes", "publish", "notify", "notifications"}
    task = {k: v for k, v in data.items() if k not in outer and k != "schedule"}
    timing = data.get("schedule", {})
    options = {"cron", "adaptive", "timezone", "active_hours", "active_weekdays", "daily_at"}
    if not isinstance(timing, dict) or set(timing) - options or set(task) & options:
        raise ValueError("Put cron, adaptive and time settings under schedule")
    if "instructions" not in task or "prompt" in task or "effort" in task:
        raise ValueError("Use instructions and optional reasoning in the short form")
    task.update(timing)
    task["prompt"] = task.pop("instructions")
    task["effort"] = task.pop("reasoning", "high")
    if task.get("model") == "astra-6.3":
        task["model"] = "gpt-6.3-astra"
    task.setdefault("compaction", True)
    if type(data.get("enabled", True)) is not bool:
        raise ValueError("enabled must be a boolean")
    return {**{k: v for k, v in data.items() if k in outer}, "task": task}


def outputs(data, task):
    if not task.agent and ("notify" in data or "publish" in data):
        raise ValueError("notify and publish require a personal_agent")
    publish = data.get("publish", {})
    if not isinstance(publish, dict) or set(publish) - {"glance"} or type(publish.get("glance", False)) is not bool:
        raise ValueError("Expected publish.glance: true or false")
    reminder = None
    if "notify" in data:
        notify = data["notify"]
        if not isinstance(notify, dict) or set(notify) != {"channel", "target"}:
            raise ValueError("notify requires channel and target")
        channel, target = notify["channel"], notify["target"]
        if channel not in ("feishu", "email") or not isinstance(target, str) or not re.fullmatch(r"[\w.-]+", target):
            raise ValueError("Use feishu or email and an explicit target alias")
        if data.get("notifications", {}).get("on_success"):
            raise ValueError("Choose one PA success delivery configuration")
        reminder = NotificationConfig(channel, {"target": target})
    return publish.get("glance", False), reminder
