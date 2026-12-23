"""
Schedule Data Models
====================

Dataclass-based models for schedule definitions, triggers,
notifications, and execution records.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from personal_agent.config import AgentConfig
from typing import Any, Dict, List, Optional


class TriggerType(Enum):
    PERSONAL_AGENT = "personal_agent"
    CRON = "cron"
    FILE_CHANGED = "file_changed"
    HTTP_CONDITION = "http_condition"
    COMPOSITE = "composite"
    TEAMS_MESSAGE = "teams_message"
    TEAMS_FILE = "teams_file"


class OverlapPolicy(Enum):
    SKIP = "skip"
    QUEUE = "queue"
    CANCEL_PREVIOUS = "cancel_previous"


@dataclass
class TriggerConfig:
    """Unified trigger configuration supporting all trigger types."""

    type: TriggerType
    # Cron fields
    cron: Optional[str] = None
    timezone: Optional[str] = None
    # File change fields
    paths: List[str] = field(default_factory=list)
    debounce_seconds: int = 0
    # HTTP condition fields
    url: Optional[str] = None
    headers: Dict[str, str] = field(default_factory=dict)
    condition: Optional[Dict[str, Any]] = None
    # Composite fields
    operator: Optional[str] = None  # "and" | "or"
    triggers: List["TriggerConfig"] = field(default_factory=list)
    # Teams message fields
    chat_topic_contains: Optional[str] = None
    chat_id: Optional[str] = None
    sender_displayname: Optional[str] = None
    allowed_chat_ids: List[str] = field(default_factory=list)
    allowed_chat_topic_contains: List[str] = field(default_factory=list)
    allowed_sender_displaynames: List[str] = field(default_factory=list)
    allowed_sender_ids: List[str] = field(default_factory=list)
    content_pattern: Optional[str] = None
    match_html: bool = True
    exclude_self: bool = True
    scan_chat_limit: int = 15
    # Minimum gap between Microsoft Graph polls for this trigger. The daemon
    # may evaluate other trigger types more frequently without increasing
    # Teams traffic.
    poll_interval_seconds: int = 0
    # Maximum number of recent messages returned per watched chat and poll.
    message_fetch_limit: int = 10
    # Optional local-time schedule for Teams polling. Weekdays follow Python's
    # convention (Monday=0, Sunday=6); windows are half-open HH:MM-HH:MM.
    active_weekdays: List[int] = field(default_factory=list)
    active_windows: List[str] = field(default_factory=list)
    # Minimum length of the plain-text (HTML-stripped) message body. 0 = no
    # filter. Use this to skip "OK"/"收到"-style short acknowledgements that
    # don't deserve an AI analysis.
    min_message_length: int = 0
    # Local Workflow/OneDrive queue; never requires a Teams client or token.
    queue_root: Optional[str] = None
    queue_name: Optional[str] = None
    queue_state_dir: Optional[str] = None
    self_sender_ids: List[str] = field(default_factory=list)
    # GitHub parsing is opt-in; existing queues stay Azure-only.
    pr_provider: str = "azure"
    allowed_repositories: List[str] = field(default_factory=list)


@dataclass
class PRContextConfig:
    """Trusted, optional Azure/Git read-only preparation for an inline task."""

    organization: str
    project: str
    repositories: Dict[str, str]
    output_dir: str
    max_concurrency: int = 3
    command_timeout_seconds: int = 45


@dataclass
class TaskRef:
    """Reference to a task to execute. Supports both directory-based and inline tasks."""

    name: Optional[str] = None  # tasks/{name}/ directory (for standard tasks)
    task_type: str = "standard"  # standard, inline, local_command, personal_agent
    params: Dict[str, Any] = field(default_factory=dict)
    project_dir: str = "."
    model: Optional[str] = None
    effort: Optional[str] = None
    max_iterations: Optional[int] = None
    # "claude" | "codex" | "opencode" | "zcode" — task execution backend.
    # None means "use the caller's default" (bot session backend, or "codex"
    # in the daemon).
    backend: Optional[str] = None
    # Inline task fields
    prompt: Optional[str] = None
    max_turns: Optional[int] = None
    # Optional second OpenCode/Codex turn in the same session under a Python lock.
    action_prompt: Optional[str] = None
    action_lock_file: Optional[str] = None
    pr_context: Optional[PRContextConfig] = None
    # Opt-in subprocess isolation + gh identity check; no global switch.
    github_account: Optional[str] = None
    # Local command arguments
    argv: List[str] = field(default_factory=list)
    github_result_receipts: bool = False
    # Optional fallback file; its contents are passed only to the Codex child.
    codex_api_key_file: Optional[str] = None
    agent: Optional["AgentConfig"] = None


@dataclass
class NotificationConfig:
    """Notification channel configuration."""

    type: str  # "wechat" | "webhook" | "email"
    settings: Dict[str, Any] = field(default_factory=dict)


@dataclass
class RetryConfig:
    """Retry policy for failed tasks."""

    max_retries: int = 0
    retry_delay_minutes: int = 5


@dataclass
class ConcurrencyConfig:
    """Concurrency control for scheduled tasks."""

    max_concurrent: int = 1
    overlap_policy: OverlapPolicy = OverlapPolicy.SKIP


@dataclass
class ScheduleDefinition:
    """Complete schedule definition loaded from YAML."""

    name: str
    description: str
    enabled: bool
    trigger: TriggerConfig
    task: TaskRef
    timeout_minutes: Optional[int] = None
    notifications_on_success: List[NotificationConfig] = field(default_factory=list)
    notifications_on_failure: List[NotificationConfig] = field(default_factory=list)
    retry: RetryConfig = field(default_factory=RetryConfig)
    concurrency: ConcurrencyConfig = field(default_factory=ConcurrencyConfig)
    publish_glance: bool = False
    reminder: Optional[NotificationConfig] = None


@dataclass
class ExecutionRecord:
    """Record of a single schedule execution."""

    schedule_name: str
    trigger_time: str  # ISO format
    start_time: str  # ISO format
    end_time: Optional[str] = None
    success: Optional[bool] = None
    iterations: int = 0
    error: Optional[str] = None
