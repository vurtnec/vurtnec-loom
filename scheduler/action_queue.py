"""Local checkpoints for reviewed batches whose external actions have not begun.

The Teams file trigger remains the queue/ack owner. Its retained inbox message
re-enters the executor after cancellation, timeout or restart. A per-batch flock
prevents two processes resuming it. Only `waiting` is resumable; `running` means
external effects may exist and must never be automatically replayed.
"""

from contextlib import contextmanager
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

from .action_lock import ActionBusyError
from .models import TriggerType


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def queue_identity(schedule, variables):
    """Only captured Teams-file batches have a durable trigger to resume them."""
    if (not schedule.task.action_prompt or schedule.task.github_result_receipts
            or schedule.trigger.pr_provider != "azure"
            or schedule.trigger.type != TriggerType.TEAMS_FILE
            or not variables.get("message_id") or not variables.get("chat_id")):
        return None, None
    identity = _digest([schedule.name, variables["chat_id"], variables["message_id"]])
    policy = _digest([asdict(schedule.task), asdict(schedule.trigger),
                      variables.get("matches_json"), variables.get("message_text"),
                      variables.get("matched_texts")])
    if schedule.task.pr_context:
        from .review_policy import scope_version
        version = scope_version(schedule.task.pr_context)
        if version:
            policy = _digest([policy, version])
    return identity, policy


class ActionCheckpoint:
    MAX_AGE_SECONDS = 24 * 60 * 60

    def __init__(self, lock_file, identity):
        if not isinstance(identity, str) or len(identity) != 64 or any(c not in "0123456789abcdef" for c in identity):
            raise ValueError("Invalid action checkpoint identity")
        self.directory = Path(lock_file).parent / "pending-actions"
        self.path = self.directory / f"{identity}.json"
        self.lease_path = self.directory / f"{identity}.flock"
        self.data = None

    @contextmanager
    def claim(self):
        import fcntl
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.directory.resolve() != self.directory:
            raise ValueError("Action checkpoint directory must not be symlinked")
        fd = os.open(self.lease_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ActionBusyError("This batch is already owned by another executor") from exc
            self.data = self.read()
            yield self
        finally:
            os.close(fd)

    def read(self):
        if self.path.is_symlink():
            raise ValueError("Action checkpoint must not be symlinked")
        return json.loads(self.path.read_text()) if self.path.exists() else None

    def save(self, **changes):
        data = dict(self.data or {})
        data.update(changes, updated=time.time())
        fd, name = tempfile.mkstemp(dir=self.directory, prefix=".checkpoint-")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(data, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
            directory_fd = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            self.data = data
        finally:
            if os.path.exists(name):
                os.unlink(name)
