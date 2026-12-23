"""Admission policy for requests without an originating event."""


def _requires_event(trigger):
    return (trigger.type.value in {"teams_file", "teams_message"}
            or any(_requires_event(child) for child in trigger.triggers))


def allowed(schedule, source):
    task = schedule.task
    if not schedule.enabled or _requires_event(schedule.trigger):
        return False
    if task.action_prompt or task.pr_context or task.github_result_receipts:
        return False
    if source == "feishu":
        return task.task_type in {"standard", "inline"} and not (
            task.github_account or task.codex_api_key_file
        )
    return source == "cli"
