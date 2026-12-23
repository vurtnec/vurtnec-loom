"""Offline queue/restart tests. No model, PR, SQL or real inbox is used."""

import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from scheduler.action_lock import ActionBusyError, action_lock, wait_for_action_lock
from scheduler.action_queue import ActionCheckpoint, queue_identity
from scheduler.runner import TaskRunner
from scheduler.execution_log import ExecutionLog
from scheduler.inline_executor import run_inline_task
from tests.review_fixture import review_schedule
from tests.test_action_lock import FakeClient, response
from opencode_agent import OpenCodeAgentClient
from scheduler.schedule_loader import parse_trigger_config
from scheduler.trigger_engine import create_trigger
from tests.test_teams_file_trigger import message


class ActionQueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.lock = self.root / "action.flock"
        self.job = "a" * 64
        self.checkpoint = ActionCheckpoint(self.lock, self.job)

    async def run_fake(self, client, **kwargs):
        with patch("scheduler.inline_executor.create_agent_client", return_value=client) as factory, contextlib.redirect_stdout(io.StringIO()):
            result = await run_inline_task(
                "review batch", self.root, backend="opencode", action_prompt="actions",
                action_lock_file=self.lock, action_job_id=self.job,
                action_policy=kwargs.pop("action_policy", "policy"), **kwargs)
        return result, factory

    async def enqueue(self):
        client = FakeClient(self.lock, [response("review done with P0; comment pending")])
        with action_lock(self.lock):
            result, _ = await self.run_fake(client, action_wait_seconds=0)
        self.assertTrue(result["deferred"])
        self.assertEqual(len(client.prompts), 1)
        self.assertEqual(self.checkpoint.read()["state"], "waiting")
        return result

    async def test_waiting_acquires_after_owner_releases_without_rerunning_review(self):
        owner = action_lock(self.lock)
        owner.__enter__()
        client = FakeClient(self.lock, [response("review done"), response("comment published")])
        async def release():
            await asyncio.sleep(0.02)
            owner.__exit__(None, None, None)
        with patch("scheduler.inline_executor.wait_for_action_lock",
                   side_effect=lambda path, timeout: wait_for_action_lock(path, timeout=timeout, interval=0.005)):
            result, _ = await asyncio.gather(self.run_fake(client), release())
        self.assertTrue(result[0]["success"])
        self.assertEqual(len(client.prompts), 2)
        self.assertEqual(self.checkpoint.read()["state"], "done")

    async def test_wait_timeout_and_restart_resumes_only_action_in_original_session(self):
        await self.enqueue()
        client = FakeClient(self.lock, [response("comment verified")])
        with patch("scheduler.inline_executor.prepare_pr_context") as prepare:
            result, factory = await self.run_fake(client, pr_context=object())
        self.assertTrue(result["success"], result)
        self.assertEqual(factory.call_args.kwargs["resume"], "ses_test")
        self.assertEqual(len(client.prompts), 1)
        self.assertTrue(client.prompts[0].startswith("review_execution_phase: actions\n"))
        self.assertIn("refs/commits", client.prompts[0])
        prepare.assert_not_called()
        self.assertTrue(client.disconnected_under_lock)

    async def test_success_before_inbox_ack_is_not_replayed(self):
        client = FakeClient(self.lock, [response("review done"), response("comment verified")])
        first, _ = await self.run_fake(client)
        second, factory = await self.run_fake(FakeClient(self.lock, []))
        self.assertEqual(first, second)
        factory.assert_not_called()

    async def test_cancel_while_waiting_retains_checkpoint_and_releases_batch_lease(self):
        client = FakeClient(self.lock, [response("review done")])
        with action_lock(self.lock), self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(self.run_fake(client), 0.03)
        self.assertEqual(self.checkpoint.read()["state"], "waiting")
        result, _ = await self.run_fake(FakeClient(self.lock, [response("comment verified")]))
        self.assertTrue(result["success"])

    async def test_cancel_after_action_dispatch_never_replays(self):
        client = FakeClient(self.lock, [response("review done"), None])
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(self.run_fake(client), 0.03)
        self.assertEqual(self.checkpoint.read()["state"], "needs_attention")
        result, factory = await self.run_fake(FakeClient(self.lock, []))
        self.assertFalse(result["success"])
        self.assertIn("ACTION_RECOVERY_BLOCKED", result["error"])
        factory.assert_not_called()

    async def test_crash_after_running_checkpoint_never_replays(self):
        await self.enqueue()
        with self.checkpoint.claim():
            self.checkpoint.save(state="running")
        result, factory = await self.run_fake(FakeClient(self.lock, []))
        self.assertFalse(result["success"])
        factory.assert_not_called()

    async def test_expired_or_changed_configuration_blocks_recovery(self):
        await self.enqueue()
        with self.checkpoint.claim():
            self.checkpoint.save(queued_at=time.time() - 86401)
        result, factory = await self.run_fake(FakeClient(self.lock, []))
        self.assertFalse(result["success"])
        factory.assert_not_called()

    async def test_changed_policy_blocks_without_sending_model_prompt(self):
        await self.enqueue()
        result, factory = await self.run_fake(FakeClient(self.lock, []), action_policy="changed")
        self.assertFalse(result["success"])
        factory.assert_not_called()

    async def test_session_mismatch_blocks_actions(self):
        await self.enqueue()
        client = FakeClient(self.lock, [])
        client.session_id = "other"
        result, _ = await self.run_fake(client)
        self.assertFalse(result["success"])
        self.assertEqual(client.prompts, [])

    async def test_another_batch_owner_is_deferred_not_replayed(self):
        await self.enqueue()
        with self.checkpoint.claim():
            result, factory = await self.run_fake(FakeClient(self.lock, []))
        self.assertTrue(result["deferred"])
        factory.assert_not_called()

    async def test_action_error_is_not_retried_or_left_waiting(self):
        client = FakeClient(self.lock, [response("review done"), response("posting", error="provider failed")])
        result, _ = await self.run_fake(client)
        self.assertFalse(result["success"])
        self.assertEqual(self.checkpoint.read()["state"], "needs_attention")
        retry, factory = await self.run_fake(FakeClient(self.lock, []))
        self.assertEqual(retry, result)
        factory.assert_not_called()

    async def test_legacy_lock_is_not_waited_on_or_removed(self):
        (self.root / "action.lock").mkdir()
        client = FakeClient(self.lock, [response("review done")])
        result, _ = await asyncio.wait_for(self.run_fake(client), 0.5)
        self.assertFalse(result["success"])
        self.assertNotIn("deferred", result)
        self.assertTrue((self.root / "action.lock").exists())
        self.assertEqual(self.checkpoint.read()["state"], "needs_attention")

    async def test_body_busy_exception_is_not_reexecuted(self):
        count = 0
        with self.assertRaises(ActionBusyError):
            async with wait_for_action_lock(self.lock):
                count += 1
                raise ActionBusyError("body failed after a write")
        self.assertEqual(count, 1)
        with action_lock(self.lock):
            pass

    async def test_restart_uses_cli_resume_flag_and_inherited_lock(self):
        await self.enqueue()
        with self.checkpoint.claim():
            self.checkpoint.save(session_id="ses_fixture")
        build = OpenCodeAgentClient._build_command
        fixture = Path(__file__).parent / "fixtures/fake_opencode_cli.py"
        def command(client, prompt):
            return [sys.executable, str(fixture), *build(client, prompt)[1:]]
        with (
            patch("opencode_agent._resolve_opencode_bin", return_value=sys.executable),
            patch.object(OpenCodeAgentClient, "_build_command", command),
            patch.dict(os.environ, {"LOOM_TEST_ACTION_LOCK": str(self.lock), "LOOM_TEST_ACTION_WAIT": "0"}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = await asyncio.wait_for(run_inline_task(
                "review batch", self.root, backend="opencode", action_prompt="actions",
                action_lock_file=self.lock, action_job_id=self.job, action_policy="policy"), 5)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["session_id"], "ses_fixture")
        self.assertEqual(result["response_text"], "same session; locked actions verified")


class DaemonPendingActionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.schedule = review_schedule(self.root)
        self.variables = {"message_id": "offline", "chat_id": "chat", "matches_json": "[]"}
        self.runner = TaskRunner(self.root, {}, ExecutionLog(str(self.root / "history.json")))
        self.runner._send_notifications = AsyncMock()

    async def test_deferred_result_retains_trigger_input_without_failure_notification(self):
        self.schedule.notifications_on_failure = [Mock()]
        self.runner._execute_inline = AsyncMock(return_value={
            "success": False, "deferred": True, "error": "Agent Error: ACTION_PENDING"})
        trigger = Mock()
        with contextlib.redirect_stdout(io.StringIO()):
            await self.runner._execute_triggered_schedule(self.schedule, self.variables, trigger)
        trigger.finish.assert_called_once_with(None)
        self.runner._send_notifications.assert_not_awaited()
        self.assertIn("ACTION_PENDING", self.runner.execution_log.get_all_records()[0]["error"])

    async def test_timeout_while_waiting_retains_input(self):
        identity, policy = queue_identity(self.schedule, self.variables)
        checkpoint = ActionCheckpoint(self.schedule.task.action_lock_file, identity)
        with checkpoint.claim():
            checkpoint.save(state="waiting", policy=policy)
        self.runner._execute_inline = AsyncMock(side_effect=asyncio.TimeoutError)
        with contextlib.redirect_stdout(io.StringIO()):
            result = await self.runner._execute_schedule_body(self.schedule, self.variables)
        self.assertIsNone(result)

    async def test_timeout_after_dispatch_is_failure_not_queue_retry(self):
        identity, _ = queue_identity(self.schedule, self.variables)
        checkpoint = ActionCheckpoint(self.schedule.task.action_lock_file, identity)
        with checkpoint.claim():
            checkpoint.save(state="running")
        self.runner._execute_inline = AsyncMock(side_effect=asyncio.TimeoutError)
        with contextlib.redirect_stdout(io.StringIO()):
            result = await self.runner._execute_schedule_body(self.schedule, self.variables)
        self.assertFalse(result)
        self.assertIsNotNone(result)

    def test_identity_ignores_clock_but_detects_scope_changes(self):
        identity, policy = queue_identity(self.schedule, self.variables)
        self.assertEqual((identity, policy), queue_identity(self.schedule, {**self.variables, "today": "later"}))
        changed_id, changed_policy = queue_identity(self.schedule, {**self.variables, "matches_json": "other"})
        self.assertEqual(identity, changed_id)
        self.assertNotEqual(policy, changed_policy)
        self.assertEqual(queue_identity(self.schedule, {}), (None, None))
        self.schedule.task.github_result_receipts = True
        self.assertEqual(queue_identity(self.schedule, self.variables), (None, None))

    async def test_real_file_queue_restarts_pending_batch_then_archives_once(self):
        inbox = self.root / "inbox/frontend"
        inbox.mkdir(parents=True)
        event = inbox / "event.json"
        event.write_text(json.dumps(message()))
        self.schedule.trigger = parse_trigger_config({"type": "teams_file", "queue_root": str(self.root),
            "queue_name": "frontend", "queue_state_dir": str(self.root / "queue-state"),
            "allowed_chat_ids": ["chat-1"], "self_sender_ids": ["me"]})
        self.schedule.task.project_dir = str(self.root)
        self.schedule.task.pr_context = None
        first_trigger = create_trigger(self.schedule.trigger)
        self.addCleanup(first_trigger.finish, None)
        first_trigger.evaluate()
        captured = first_trigger.evaluate()
        self.assertTrue(captured.fired)
        first = FakeClient(Path(self.schedule.task.action_lock_file), [response("P0 found")])
        async def short_wait(*args, **kwargs):
            kwargs["action_wait_seconds"] = 0
            return await run_inline_task(*args, **kwargs)
        with (
            action_lock(Path(self.schedule.task.action_lock_file)),
            patch("scheduler.inline_executor.run_inline_task", side_effect=short_wait),
            patch("scheduler.inline_executor.create_agent_client", return_value=first),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            await self.runner._execute_triggered_schedule(self.schedule, captured.trigger_data, first_trigger)
        self.assertTrue(event.exists())
        self.assertFalse(list((self.root / "failed").rglob("*.json")))
        restarted_trigger = create_trigger(self.schedule.trigger)
        self.addCleanup(restarted_trigger.finish, None)
        restarted_trigger.evaluate()
        again = restarted_trigger.evaluate()
        self.assertTrue(again.fired)
        second = FakeClient(Path(self.schedule.task.action_lock_file), [response("P0 comment verified")])
        with patch("scheduler.inline_executor.create_agent_client", return_value=second), contextlib.redirect_stdout(io.StringIO()):
            await self.runner._execute_triggered_schedule(self.schedule, again.trigger_data, restarted_trigger)
        self.assertEqual(len(second.prompts), 1)
        self.assertTrue(second.prompts[0].startswith("review_execution_phase: actions\n"))
        self.assertFalse(event.exists())
        self.assertEqual(len(list((self.root / "processed/frontend").glob("*.json"))), 1)


if __name__ == "__main__":
    unittest.main()
