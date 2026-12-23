"""One turn's decision. No transcript or historical alert is a delivery request."""

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class TurnResult:
    status: Literal["skipped", "quiet", "published", "failed"] = "skipped"
    should_notify: bool = False
    summary: str = ""
    latest: str = ""
    error: str = ""
    notice_key: str = ""
