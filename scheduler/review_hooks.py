"""Bridge file-queue observations and deferred action recovery into task runs."""
import asyncio
from contextlib import contextmanager

from . import review_observation as monitor
from .action_queue import ActionCheckpoint, queue_identity
from .triggers.teams_file_trigger import TeamsFileTrigger, message_key


@contextmanager
def observe_run(trigger, data):
    observer = None
    if isinstance(trigger, TeamsFileTrigger):
        observer = monitor.ReviewObservation(trigger.state, message_key(data))
    token = monitor.current.set(observer)
    try:
        monitor.observe("scanning")
        yield
    except asyncio.CancelledError:
        monitor.observe("interrupted")
        raise
    except Exception as exc:
        monitor.observe("failed", monitor.failure_kind(exc))
        raise
    finally:
        monitor.current.reset(token)


def timeout_outcome(schedule, template_vars, error):
    identity, _ = queue_identity(schedule, template_vars)
    if not identity:
        return {}, False, error
    checkpoint = ActionCheckpoint(schedule.task.action_lock_file, identity)
    data = checkpoint.read()
    if not data:
        return {}, False, error
    details = dict(action_state=data.get("state"), session_id=data.get("session_id"),
                   action_checkpoint=str(checkpoint.path))
    if data.get("state") == "waiting":
        return details, True, "Agent Error: ACTION_PENDING — retained for same-session recovery"
    if data.get("state") in {"running", "needs_attention"}:
        error += "; action dispatch may have occurred; check receipts, no automatic replay"
    return details, False, error
