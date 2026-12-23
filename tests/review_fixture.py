"""Generate isolated schedules through the production YAML parser."""

from pathlib import Path

import yaml

from scheduler.schedule_loader import load_schedule


REPOSITORY = "sample-org/web"
AZURE_REPOS = ("gateway", "web", "shared-service", "shared-data")
MODEL = "fixture-provider/glm-5.4"


def review_schedule(root: Path, name="frontend", *, github=False):
    root = root.resolve()
    task = {
        "type": "inline", "backend": "opencode", "model": MODEL, "max_turns": 6,
        "project_dir": str(root),
        "prompt": "review_execution_phase: review_only\nreview {{message_id}}",
        "action_prompt": "act {{message_id}}", "action_lock_file": str(root / "action.flock"),
    }
    trigger = {
        "type": "teams_file", "queue_root": str(root), "queue_name": name,
        "allowed_chat_ids": ["chat-1"], "self_sender_ids": ["me"],
        "queue_state_dir": str(root / "queue-state"),
    }
    if github:
        trigger.update(pr_provider="github", allowed_repositories=[REPOSITORY])
        task.update(github_result_receipts=True, github_account="fixture-reviewer")
    else:
        task["pr_context"] = {
            "organization": "https://org.visualstudio.com/", "project": "project",
            "repositories": {repo: str(root / repo) for repo in AZURE_REPOS},
            "output_dir": str(root / "packets"),
        }
    source = root / (name + ".yaml")
    source.write_text(yaml.safe_dump(dict(
        name=name, task=task, trigger=trigger, timeout_minutes=30, retry={"max_retries": 0},
    )))
    return load_schedule(source)
