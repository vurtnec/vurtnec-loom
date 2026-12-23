"""A cheap local readiness check. Gathering work data stays in the child process."""

import time
from datetime import datetime

from personal_agent import readiness

from .base import BaseTrigger, TriggerResult


class PersonalAgentTrigger(BaseTrigger):
    def __init__(self, agent):
        super().__init__({})
        self.agent = agent
        self.resume_at = 0

    def evaluate(self):
        if time.time() < self.resume_at:
            return TriggerResult(False)
        try:
            result = readiness(self.agent, datetime.now(self.agent.zone))
            self.resume_at = result.get("resume_at", 0)
            return TriggerResult(result["due"], {"trigger_type": "personal_agent"})
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"Personal agent {self.agent.name} readiness failed: {type(exc).__name__}")
            return TriggerResult(False)
