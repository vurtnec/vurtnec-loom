"""
Trigger Engine
==============

Factory for creating trigger instances and engine for evaluating them.
"""

from typing import Dict, List

from .models import ScheduleDefinition, TriggerConfig, TriggerType
from .triggers.base import BaseTrigger, TriggerResult
from .triggers.composite_trigger import CompositeTrigger
from .triggers.cron_trigger import CronTrigger
from .triggers.file_trigger import FileChangeTrigger
from .triggers.http_trigger import HttpConditionTrigger


def create_trigger(config: TriggerConfig) -> BaseTrigger:
    """Factory function to create a trigger instance from config."""
    config_dict = {k: v for k, v in vars(config).items() if k not in {"type", "triggers"}}

    if config.type == TriggerType.CRON:
        return CronTrigger(config_dict)
    elif config.type == TriggerType.FILE_CHANGED:
        return FileChangeTrigger(config_dict)
    elif config.type == TriggerType.HTTP_CONDITION:
        return HttpConditionTrigger(config_dict)
    elif config.type == TriggerType.TEAMS_FILE:
        from .triggers.teams_file_trigger import TeamsFileTrigger
        return TeamsFileTrigger(config_dict)
    elif config.type == TriggerType.TEAMS_MESSAGE:
        from .triggers.teams_trigger import TeamsMessageTrigger
        return TeamsMessageTrigger(config_dict)
    elif config.type == TriggerType.COMPOSITE:
        if any(tc.type == TriggerType.TEAMS_FILE for tc in config.triggers):
            raise ValueError("teams_file must be a top-level trigger for queue acknowledgments")
        sub_triggers = [create_trigger(tc) for tc in config.triggers]
        return CompositeTrigger(config_dict, sub_triggers)
    else:
        raise ValueError(f"Unknown trigger type: {config.type}")


class TriggerEngine:
    """
    Manages triggers for all loaded schedules.
    Provides evaluate() method called by the daemon's poll loop.
    """

    def __init__(self):
        self._triggers: Dict[str, BaseTrigger] = {}
        self._definitions = {}

    def reconcile(self, schedules):
        """Retain live cursors only for identical triggers. Isolate invalid registrations."""
        following = TriggerEngine()
        active = []
        for schedule in schedules:
            name = schedule.name
            definition = (schedule.trigger, schedule.task.agent)
            if self._definitions.get(name) == definition:
                following._triggers[name] = self._triggers[name]
                following._definitions[name] = definition
            else:
                try:
                    following.register(schedule)
                except Exception as exc:
                    print(f"  Could not register {name}: {type(exc).__name__}")
                    continue
            active.append(schedule)
        self._triggers = following._triggers
        self._definitions = following._definitions
        return active

    def owner(self, name):
        """The dispatch captures this object to acknowledge even after a reload."""
        return self._triggers[name]

    def register(self, schedule: ScheduleDefinition):
        """Register a schedule's trigger for evaluation."""
        if schedule.task.task_type == "personal_agent":
            from .triggers.personal_agent import PersonalAgentTrigger
            trigger = PersonalAgentTrigger(schedule.task.agent)
        else:
            trigger = create_trigger(schedule.trigger)
        # Tag the trigger with its owning schedule's name so stateful triggers
        # (e.g. TeamsMessageTrigger watermarks) can namespace their state.
        if hasattr(trigger, "owner_name"):
            trigger.owner_name = schedule.name
        self._triggers[schedule.name] = trigger
        self._definitions[schedule.name] = (schedule.trigger, schedule.task.agent)

    def evaluate(self, schedule_name: str) -> TriggerResult:
        """Evaluate a single schedule's trigger."""
        trigger = self._triggers.get(schedule_name)
        if not trigger:
            return TriggerResult(fired=False)

        result = trigger.evaluate()
        if result.fired:
            trigger.mark_fired()
        return result

    def registered_names(self) -> List[str]:
        """Return all registered schedule names."""
        return list(self._triggers.keys())
