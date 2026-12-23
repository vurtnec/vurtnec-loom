"""
Schedule Loader
===============

Loads schedule definitions from YAML files in the schedules/ directory.
Supports environment variable resolution and template variables.
"""

import copy
import os
import re
from pathlib import Path
from typing import Any, List, Tuple

import yaml
from dotenv import load_dotenv

# Auto-load .env from project root (no-op if file doesn't exist)
_project_root = Path(__file__).parent.parent
load_dotenv(_project_root / ".env")

from . import agent_settings
from .models import (
    ConcurrencyConfig,
    NotificationConfig,
    OverlapPolicy,
    PRContextConfig,
    RetryConfig,
    ScheduleDefinition,
    TaskRef,
    TriggerConfig,
    TriggerType,
)


def resolve_env_vars(value: Any) -> Any:
    """
    Resolve {{env.VAR_NAME}} template variables in strings.
    Recursively processes dicts and lists.
    """
    if isinstance(value, str):

        def replacer(match):
            var_name = match.group(1)
            return os.environ.get(var_name, match.group(0))

        return re.sub(r"\{\{env\.(\w+)\}\}", replacer, value)
    elif isinstance(value, dict):
        return {k: resolve_env_vars(v) for k, v in value.items()}
    elif isinstance(value, list):
        return [resolve_env_vars(item) for item in value]
    return value


def _as_string_list(value: Any) -> List[str]:
    """Normalize YAML scalars/lists into a stripped list of strings."""
    if value is None:
        return []
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, list):
        values = value
    else:
        values = [value]
    return [str(item).strip() for item in values if str(item).strip()]


def parse_trigger_config(data: dict) -> TriggerConfig:
    """Parse a trigger configuration dict into a TriggerConfig."""
    trigger_type = TriggerType(data["type"])
    if trigger_type == TriggerType.PERSONAL_AGENT:
        raise ValueError("personal_agent trigger is reserved for task.type: personal_agent")

    sub_triggers = []
    if trigger_type == TriggerType.COMPOSITE:
        sub_triggers = [parse_trigger_config(t) for t in data.get("triggers", [])]

    return TriggerConfig(
        type=trigger_type,
        cron=data.get("cron"),
        timezone=data.get("timezone"),
        paths=data.get("paths", []),
        debounce_seconds=data.get("debounce_seconds", 0),
        url=data.get("url"),
        headers=data.get("headers", {}),
        condition=data.get("condition"),
        operator=data.get("operator"),
        triggers=sub_triggers,
        chat_topic_contains=data.get("chat_topic_contains"),
        chat_id=data.get("chat_id"),
        sender_displayname=data.get("sender_displayname"),
        allowed_chat_ids=_as_string_list(data.get("allowed_chat_ids")),
        allowed_chat_topic_contains=_as_string_list(
            data.get("allowed_chat_topic_contains")
        ),
        allowed_sender_displaynames=_as_string_list(
            data.get("allowed_sender_displaynames")
        ),
        allowed_sender_ids=_as_string_list(data.get("allowed_sender_ids")),
        content_pattern=data.get("content_pattern"),
        match_html=data.get("match_html", True),
        exclude_self=data.get("exclude_self", True),
        scan_chat_limit=data.get("scan_chat_limit") or 15,
        poll_interval_seconds=data.get("poll_interval_seconds", 0),
        message_fetch_limit=data.get("message_fetch_limit", 10),
        active_weekdays=data.get("active_weekdays", []),
        active_windows=_as_string_list(data.get("active_windows")),
        min_message_length=data.get("min_message_length", 0),
        queue_root=data.get("queue_root"),
        queue_name=data.get("queue_name"),
        queue_state_dir=data.get("queue_state_dir"),
        self_sender_ids=_as_string_list(data.get("self_sender_ids")),
        pr_provider=data.get("pr_provider", "azure"),
        allowed_repositories=_as_string_list(data.get("allowed_repositories")),
    )


def parse_notifications(
    data: dict,
) -> Tuple[List[NotificationConfig], List[NotificationConfig]]:
    """Parse notification configurations from schedule data."""
    on_success = []
    on_failure = []

    notif_data = data.get("notifications", {})

    for item in notif_data.get("on_success", []):
        item_copy = copy.deepcopy(item)
        notif_type = item_copy.pop("type")
        on_success.append(NotificationConfig(type=notif_type, settings=item_copy))

    for item in notif_data.get("on_failure", []):
        item_copy = copy.deepcopy(item)
        notif_type = item_copy.pop("type")
        on_failure.append(NotificationConfig(type=notif_type, settings=item_copy))

    return on_success, on_failure


def parse_task_ref(data: dict) -> TaskRef:
    """Parse task reference from schedule data."""
    task_data = data.get("task", {})
    task_type = task_data.get("type", "standard")
    if task_type == "personal_agent":
        from personal_agent.config import AgentConfig
        agent = AgentConfig.parse(data.get("name"), task_data)
        if data.get("trigger", {"type": "personal_agent"}) != {"type": "personal_agent"}:
            raise ValueError("personal_agent manages its own trigger")
        if data.get("concurrency", {}).get("overlap_policy", "skip") != "skip":
            raise ValueError("personal_agent requires overlap_policy: skip")
        return TaskRef(task_type=task_type, agent=agent, backend="codex", model=agent.model,
                       effort=agent.effort, prompt=agent.prompt,
                       project_dir=str(agent.project_root) if agent.project else agent.project_dir)
    argv = task_data.get("argv", [])
    if task_type == "local_command" and (
        not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv)
        or not Path(argv[0]).is_absolute()
    ):
        raise ValueError("local_command requires argv with an absolute executable.")
    if task_type not in {"standard", "inline", "local_command"}:
        raise ValueError(
            f"Unsupported task.type '{task_type}'. Expected 'standard', 'inline', 'personal_agent' or 'local_command'."
        )
    if task_type == "standard" and not task_data.get("name"):
        raise ValueError("Standard tasks require task.name.")
    if task_type == "inline" and task_data.get("prompt") is None:
        raise ValueError("Inline tasks require task.prompt.")

    action_prompt = task_data.get("action_prompt")
    action_lock_file = task_data.get("action_lock_file")
    github_account = task_data.get("github_account")
    github_result_receipts = task_data.get("github_result_receipts", False)
    if not isinstance(github_result_receipts, bool):
        raise ValueError("task.github_result_receipts must be boolean.")
    if github_result_receipts and (not github_account or not action_prompt or not action_lock_file):
        raise ValueError("GitHub result receipts require a company account and managed actions.")
    codex_api_key_file = task_data.get("codex_api_key_file")
    if codex_api_key_file is not None:
        if (not isinstance(codex_api_key_file, str)
                or not Path(codex_api_key_file).expanduser().is_absolute()
                or task_type != "inline" or task_data.get("backend") != "codex"):
            raise ValueError("task.codex_api_key_file requires an absolute path and an inline Codex task.")
    if github_account is not None:
        if (not isinstance(github_account, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]+", github_account)
                or task_type != "inline" or task_data.get("backend") not in {"opencode", "codex"}):
            raise ValueError("task.github_account requires a GitHub login and an inline OpenCode/Codex task.")
    if action_prompt is not None or action_lock_file is not None:
        if not isinstance(action_prompt, str) or not action_prompt.strip():
            raise ValueError("Managed actions require a nonempty task.action_prompt.")
        if not isinstance(action_lock_file, str) or not Path(action_lock_file).is_absolute():
            raise ValueError("Managed actions require an absolute task.action_lock_file.")
        if task_type != "inline" or task_data.get("backend") not in {"opencode", "codex"}:
            raise ValueError("Managed actions require an inline OpenCode/Codex task.")
        if data.get("retry", {}).get("max_retries", 0):
            raise ValueError("Managed actions must not retry external writes automatically.")

    pr_context = None
    if task_data.get("pr_context") is not None:
        from .pr_context import validate_config
        if task_type != "inline" or not isinstance(task_data["pr_context"], dict):
            raise ValueError("task.pr_context requires an inline task and an object.")
        try:
            pr_context = PRContextConfig(**task_data["pr_context"])
            validate_config(pr_context)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Invalid task.pr_context: {exc}") from exc

    return TaskRef(
        name=task_data.get("name"),
        task_type=task_type,
        argv=argv,
        params=task_data.get("params", {}),
        project_dir=task_data.get("project_dir", "."),
        model=task_data.get("model"),
        effort=task_data.get("effort"),
        max_iterations=task_data.get("max_iterations"),
        backend=task_data.get("backend"),
        prompt=task_data.get("prompt"),
        max_turns=task_data.get("max_turns"),
        action_prompt=action_prompt,
        action_lock_file=action_lock_file,
        pr_context=pr_context,
        github_account=github_account,
        github_result_receipts=github_result_receipts,
        codex_api_key_file=codex_api_key_file,
    )


def load_schedule(filepath: Path) -> ScheduleDefinition:
    """Load a single schedule definition from a YAML file."""
    with open(filepath) as f:
        raw = yaml.safe_load(f)

    data = agent_settings.normalize(resolve_env_vars(raw))

    on_success, on_failure = parse_notifications(data)

    retry_data = data.get("retry", {})
    concurrency_data = data.get("concurrency", {})

    task = parse_task_ref(data)
    publish, reminder = agent_settings.outputs(data, task)
    if task.agent:
        trigger = TriggerConfig(type=TriggerType.PERSONAL_AGENT)
    else:
        trigger = parse_trigger_config(data["trigger"])
    return ScheduleDefinition(
        name=data["name"],
        description=data.get("description", ""),
        enabled=data.get("enabled", True),
        trigger=trigger,
        task=task,
        publish_glance=publish,
        reminder=reminder,
        timeout_minutes=data.get("timeout_minutes"),
        notifications_on_success=on_success,
        notifications_on_failure=on_failure,
        retry=RetryConfig(
            max_retries=retry_data.get("max_retries", 0),
            retry_delay_minutes=retry_data.get("retry_delay_minutes", 5),
        ),
        concurrency=ConcurrencyConfig(
            max_concurrent=concurrency_data.get("max_concurrent", 1),
            overlap_policy=OverlapPolicy(
                concurrency_data.get("overlap_policy", "skip")
            ),
        ),
    )


def load_all_schedules(schedules_dir: Path) -> List[ScheduleDefinition]:
    """Load all schedule definitions from a directory (excluding _examples/)."""
    schedules = []

    for filepath in sorted(schedules_dir.glob("*.yaml")):
        try:
            schedule = load_schedule(filepath)
            if schedule.enabled:
                if any(s.name == schedule.name or (s.task.agent and schedule.task.agent
                       and str(s.task.agent.state).casefold() == str(schedule.task.agent.state).casefold()) for s in schedules):
                    raise ValueError("Duplicate schedule name or personal agent state directory")
                schedules.append(schedule)
                print(f"  Loaded schedule: {schedule.name} ({filepath.name})")
            else:
                print(f"  Skipped disabled schedule: {schedule.name}")
        except Exception as e:
            print(f"  Error loading {filepath.name}: {e}")

    return schedules
