"""Validated, serializable settings for an independently named agent."""

import re
from dataclasses import dataclass, fields
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import extension
from .project import Project, state_path


def minute_of_day(value, *, end=False):
    if end and value == "24:00":
        return 1440
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("Expected HH:MM in local time")
    return int(value[:2]) * 60 + int(value[3:])


@dataclass(frozen=True)
class AgentConfig:
    name: str
    prompt: str
    profile: str = "generic"
    project_dir: str = "."
    timezone: str = "Asia/Shanghai"
    model: str = "gpt-6.3-astra"
    effort: str = "high"
    daily_at: str | None = None
    cron: str | None = None
    adaptive: bool = True
    active_weekdays: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7)
    active_hours: tuple[str, str] = ("00:00", "24:00")
    context_file: str = ""
    exploration: bool = False
    compaction: bool = False
    project: str | None = None

    @classmethod
    def parse(cls, name, task):
        if not isinstance(name, str) or not re.fullmatch(r"[\w-][\w.-]{0,99}", name):
            raise ValueError("Invalid personal_agent schedule name")
        profile = task.get("profile", "generic")
        if profile != "generic":
            if not isinstance(profile, str):
                raise ValueError("Invalid personal_agent profile")
            return extension(profile).AgentConfig.parse(name, task)
        options = {field.name for field in fields(cls)} - {"name"}
        if set(task) - options - {"type", "backend"} or task.get("backend", "codex") != "codex":
            raise ValueError("personal_agent accepts only Codex and documented personal agent fields")
        values = {key: task[key] for key in options if key in task}
        for key in ("active_hours", "active_weekdays"):
            if key in values:
                if not isinstance(values[key], (list, tuple)):
                    raise ValueError(f"{key} must be a list")
                values[key] = tuple(values[key])
        if not isinstance(values.get("prompt"), str) or not values["prompt"].strip():
            raise ValueError("personal_agent requires a prompt")
        cfg = cls(name=name, **values)
        for key in ("model", "project_dir", "timezone", "context_file"):
            value = getattr(cfg, key)
            if not isinstance(value, str) or (not value.strip() and key != "context_file"):
                raise ValueError(f"Invalid personal_agent {key}")
        for key in ("compaction", "exploration", "adaptive"):
            if not isinstance(getattr(cfg, key), bool):
                raise ValueError(f"personal_agent {key} must be boolean")
        if cfg.effort not in ("low", "medium", "high", "xhigh"):
            raise ValueError("Invalid reasoning effort")
        try:
            cfg.zone
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Invalid personal_agent timezone") from exc
        if cfg.project is not None:
            if cfg.project_dir != ".":
                raise ValueError("Use project without legacy project_dir")
            if not isinstance(cfg.project, str) or not Path(cfg.project).expanduser().is_absolute():
                raise ValueError("project must be an absolute directory")
            state_path(cfg.project_root, name)
        if cfg.context_file:
            cfg.context_path
        cfg.validate_schedule()
        return cfg

    def validate_schedule(self):
        if not self.active_weekdays or any(type(n) is not int or n not in range(1, 8)
                                           for n in self.active_weekdays):
            raise ValueError("active_weekdays must use ISO weekday numbers 1 through 7")
        if len(self.active_hours) != 2:
            raise ValueError("active_hours must contain start and end times")
        start, end = self.window
        if start >= end:
            raise ValueError("active_hours must be an increasing pair within one day")
        if self.cron is None:
            if not start <= self.daily_minute < end:
                raise ValueError("daily_at must be inside active_hours")
        else:
            from croniter import croniter

            if self.daily_at is not None:
                raise ValueError("Use either cron or daily_at")
            if not isinstance(self.cron, str) or len(self.cron.split()) != 5 or not croniter.is_valid(self.cron):
                raise ValueError("Expected a valid five-field cron expression")

    @property
    def daily_minute(self):
        if self.daily_at is not None:
            return minute_of_day(self.daily_at)
        start, end = self.window
        return 480 if start <= 480 < end else start

    @property
    def window(self):
        return minute_of_day(self.active_hours[0]), minute_of_day(self.active_hours[1], end=True)

    @property
    def zone(self):
        return ZoneInfo(self.timezone)

    @property
    def project_root(self):
        return Path(self.project or self.project_dir).expanduser().resolve()

    @property
    def context_path(self):
        if self.project:
            return Project(self.project_root).path(self.context_file)
        path = (self.project_root / self.context_file).resolve()
        if not path.is_relative_to(self.project_root) or any(
            part.casefold() == ".loom" for part in path.parts
        ):
            raise ValueError("context_file must be inside project_dir")
        return path

    @property
    def state(self):
        if self.profile != "generic":
            return extension(self.profile).from_config(self).state
        if self.project:
            return state_path(self.project_root, self.name)
        return Path.home() / ".loom/personal-agents" / self.name

    @property
    def latest(self):
        if self.profile != "generic":
            return extension(self.profile).from_config(self).latest
        return self.state / "latest.json"

    @property
    def markdown(self):
        if self.profile != "generic":
            return extension(self.profile).from_config(self).markdown
        return self.state / "latest.md"
