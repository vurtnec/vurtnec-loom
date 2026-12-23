import asyncio
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from agent_protocol import AgentEvent, EventType
from opencode_agent import OpenCodeAgentClient
from scheduler.action_lock import ActionBusyError, action_lock
from scheduler.inline_executor import run_inline_task
from scheduler.schedule_loader import parse_task_ref
from scheduler.runner import TaskRunner
from tests.review_fixture import MODEL, review_schedule
from scheduler.daemon import SchedulerDaemon
from scheduler.feishu_bot import FeishuBotServer


class ActionLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.lock_file = self.root / "action.flock"

    def test_competing_open_is_nonblocking_and_file_is_retained(self):
        with action_lock(self.lock_file):
            with self.assertRaises(ActionBusyError):
                with action_lock(self.lock_file):
                    self.fail("second executor entered")
        self.assertTrue(self.lock_file.is_file())
        with action_lock(self.lock_file):
            pass

    def test_exception_releases_lock(self):
        with self.assertRaisesRegex(RuntimeError, "test failure"):
            with action_lock(self.lock_file):
                raise RuntimeError("test failure")
        with action_lock(self.lock_file):
            pass

    def test_legacy_directory_blocks_without_deletion(self):
        legacy = self.root / "action.lock"
        legacy.mkdir()
        with self.assertRaisesRegex(ActionBusyError, "Legacy"):
            with action_lock(self.lock_file):
                self.fail("legacy lock bypassed")
        self.assertTrue(legacy.is_dir())

    def test_symlink_is_rejected_without_touching_target(self):
        target = self.root / "other"
        target.touch()
        self.lock_file.symlink_to(target)
        with self.assertRaises(OSError):
            with action_lock(self.lock_file):
                self.fail("symlink followed")
        self.assertEqual(target.stat().st_size, 0)

    def test_relative_path_is_rejected(self):
        with self.assertRaises(ValueError):
            with action_lock(Path("relative.flock")):
                pass

    def test_inherited_fd_retains_lock_after_parent_closes(self):
        with action_lock(self.lock_file) as fd:
            child = subprocess.Popen(
                [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, pass_fds=(fd,),
            )
            self.addCleanup(lambda: child.kill() if child.poll() is None else None)
            self.assertEqual(child.stdout.readline().strip(), "ready")
        try:
            with self.assertRaises(ActionBusyError):
                with action_lock(self.lock_file):
                    self.fail("parent closing unlocked a live action CLI")
        finally:
            child.communicate(input="", timeout=5)
        with action_lock(self.lock_file):
            pass

    def test_process_death_releases_lock(self):
        code = (
            "import fcntl, sys; "
            "f=open(sys.argv[1], 'a'); "
            "fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
            "print('ready', flush=True); sys.stdin.read()"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(self.lock_file)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            with self.assertRaises(ActionBusyError):
                with action_lock(self.lock_file):
                    pass
        finally:
            child.kill()
            child.communicate(timeout=5)
        with action_lock(self.lock_file):
            pass


def response(text, *, finished=True, error=None):
    events = [
        AgentEvent(EventType.SYSTEM, metadata={"event": "step_start"}),
        AgentEvent(EventType.TEXT, text=text),
    ]
    if finished:
        events.append(AgentEvent(EventType.SYSTEM, metadata={"event": "step_finish", "reason": "stop"}))
    if error:
        events.append(AgentEvent(EventType.ERROR, metadata={"error": error}))
    events.append(AgentEvent(EventType.RESULT, metadata={"is_error": bool(error)}))
    return events


class FakeClient:
    session_id = "ses_test"

    def __init__(self, lock_file, phases):
        self.lock_file = lock_file
        self.phases = phases
        self.prompts = []
        self.fd = None
        self.disconnected_under_lock = False

    async def connect(self):
        pass

    async def send_message(self, prompt):
        self.prompts.append(prompt)
        if prompt.startswith("review_execution_phase: actions\n"):
            assert self.fd is not None
            try:
                with action_lock(self.lock_file):
                    raise AssertionError("action phase did not own the lock")
            except ActionBusyError:
                pass
        else:
            assert self.fd is None, "read-only review must not hold the action lock"

    async def receive_events(self):
        events = self.phases[len(self.prompts) - 1]
        if events is None:
            await asyncio.Event().wait()
        for event in events:
            yield event

    def set_action_lock_fd(self, fd):
        self.fd = fd

    async def disconnect(self):
        if self.fd is not None:
            try:
                with action_lock(self.lock_file):
                    raise AssertionError("released lock before stopping action CLI")
            except ActionBusyError:
                self.disconnected_under_lock = True


class ManagedActionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.lock_file = self.root / "action.flock"

    async def run_fake(self, client, **kwargs):
        with patch("scheduler.inline_executor.create_agent_client", return_value=client), contextlib.redirect_stdout(io.StringIO()):
            return await run_inline_task(
                "review batch", self.root, backend="opencode",
                action_prompt="act only on reviewed batch", action_lock_file=self.lock_file, **kwargs,
            )

    async def test_same_session_two_phases_and_action_cli_stops_before_release(self):
        client = FakeClient(self.lock_file, [response("review done; actions pending"), response("verified actions done")])
        result = await self.run_fake(client)
        self.assertTrue(result["success"])
        self.assertEqual(result["session_id"], "ses_test")
        self.assertEqual(result["response_text"], "verified actions done")
        self.assertEqual(result["turns_used"], 2)
        self.assertIn("review_execution_phase: review_only", client.prompts[0])
        self.assertNotIn("python_action_lock: held", client.prompts[0])
        self.assertIn("python_action_lock: held", client.prompts[1])
        self.assertTrue(client.disconnected_under_lock)
        with action_lock(self.lock_file):
            pass

    async def test_managed_opencode_uses_noninteractive_permissions(self):
        client = FakeClient(self.lock_file, [response("review complete"), response("actions complete")])
        with patch("scheduler.inline_executor.create_agent_client", return_value=client) as factory, contextlib.redirect_stdout(io.StringIO()):
            result = await run_inline_task(
                "review", self.root, backend="opencode", action_prompt="actions",
                action_lock_file=self.lock_file,
            )
        self.assertTrue(result["success"])
        self.assertEqual(factory.call_args.kwargs["permission_mode"], "bypassPermissions")

    async def test_ordinary_opencode_does_not_gain_bypass_permissions(self):
        client = FakeClient(self.lock_file, [response("done")])
        with patch("scheduler.inline_executor.create_agent_client", return_value=client) as factory, contextlib.redirect_stdout(io.StringIO()):
            await run_inline_task("ordinary task", self.root, backend="opencode")
        self.assertNotIn("permission_mode", factory.call_args.kwargs)

    async def test_busy_lock_wait_timeout_never_sends_actions(self):
        client = FakeClient(self.lock_file, [response("review done")])
        with action_lock(self.lock_file):
            result = await self.run_fake(client, action_wait_seconds=0)
        self.assertFalse(result["success"])
        self.assertEqual(len(client.prompts), 1)
        self.assertIn("ACTION_PENDING", result["error"])
        self.assertIn("review done", result["response_text"])

    async def test_incomplete_review_cannot_enter_actions(self):
        client = FakeClient(self.lock_file, [response("still investigating", finished=False)] * 3)
        result = await self.run_fake(client)
        self.assertFalse(result["success"])
        self.assertEqual(len(client.prompts), 3)
        self.assertEqual(result["review_resume_attempts"], 2)
        self.assertIn("INCOMPLETE_RESPONSE", result["error"])
        self.assertFalse(self.lock_file.exists())

    async def test_previous_stop_cannot_authorize_a_later_incomplete_step(self):
        events = response("previous completed answer")[:-1] + response("still investigating", finished=False)
        client = FakeClient(self.lock_file, [events] * 3)
        result = await self.run_fake(client)
        self.assertFalse(result["success"])
        self.assertEqual(len(client.prompts), 3)
        self.assertIn("INCOMPLETE_RESPONSE", result["error"])

    async def test_tool_result_in_stop_step_is_not_a_tool_free_completion(self):
        events = [
            AgentEvent(EventType.SYSTEM, metadata={"event": "step_start"}),
            AgentEvent(EventType.TOOL_RESULT, result_content="ok"),
            AgentEvent(EventType.TEXT, text="not a separate closing step"),
            AgentEvent(EventType.SYSTEM, metadata={"event": "step_finish", "reason": "stop"}),
            AgentEvent(EventType.RESULT, metadata={"is_error": False}),
        ]
        client = FakeClient(self.lock_file, [events] * 3)
        result = await self.run_fake(client)
        self.assertFalse(result["success"])
        self.assertEqual(len(client.prompts), 3)

    async def test_incomplete_review_resumes_then_automatically_enters_actions(self):
        client = FakeClient(self.lock_file, [
            response("reading code", finished=False),
            response("review complete; P1 found"), response("comment published"),
        ])
        result = await self.run_fake(client)
        self.assertTrue(result["success"])
        self.assertEqual(result["review_resume_attempts"], 1)
        self.assertIn("review_execution_phase: review_only", client.prompts[1])
        self.assertNotIn("python_action_lock: held", client.prompts[1])
        self.assertIn("python_action_lock: held", client.prompts[2])
        self.assertEqual(result["session_id"], "ses_test")

    async def test_incomplete_actions_are_not_replayed(self):
        client = FakeClient(self.lock_file, [response("review done"), response("posting", finished=False)])
        result = await self.run_fake(client)
        self.assertFalse(result["success"])
        self.assertEqual(len(client.prompts), 2)
        self.assertEqual(result["review_resume_attempts"], 0)

    async def test_permission_rejection_is_not_retried(self):
        events = response("reading", finished=False)
        events.insert(1, AgentEvent(EventType.TOOL_RESULT, is_error=True,
                                   result_content="The user rejected permission to use this specific tool call."))
        client = FakeClient(self.lock_file, [events])
        result = await self.run_fake(client)
        self.assertFalse(result["success"])
        self.assertEqual(len(client.prompts), 1)

    async def test_review_resume_stays_within_turn_budget(self):
        client = FakeClient(self.lock_file, [response("reading", finished=False)])
        result = await self.run_fake(client, max_turns=1)
        self.assertFalse(result["success"])
        self.assertEqual(len(client.prompts), 1)

    async def test_review_without_session_is_not_restarted_from_scratch(self):
        client = FakeClient(self.lock_file, [response("reading", finished=False)])
        client.session_id = None
        result = await self.run_fake(client)
        self.assertFalse(result["success"])
        self.assertEqual(len(client.prompts), 1)

    async def test_reconnect_must_preserve_review_session(self):
        client = FakeClient(self.lock_file, [response("reading", finished=False)])
        count = 0
        async def connect():
            nonlocal count
            count += 1
            if count > 1:
                client.session_id = None
        client.connect = connect
        result = await self.run_fake(client)
        self.assertFalse(result["success"])
        self.assertIn("lost the original session", result["error"])
        self.assertEqual(len(client.prompts), 1)

    async def test_cancellation_during_resume_never_enters_actions(self):
        client = FakeClient(self.lock_file, [response("reading", finished=False), None])
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(self.run_fake(client), timeout=0.05)
        self.assertEqual(len(client.prompts), 2)
        self.assertFalse(self.lock_file.exists())

    async def test_review_error_cannot_enter_actions(self):
        client = FakeClient(self.lock_file, [response("Agent Error: missing essential evidence")])
        result = await self.run_fake(client)
        self.assertFalse(result["success"])
        self.assertEqual(len(client.prompts), 1)

    async def test_action_error_preserves_real_cause_and_releases_lock(self):
        client = FakeClient(self.lock_file, [response("review done"), response("progress", error="provider overloaded")])
        result = await self.run_fake(client)
        self.assertFalse(result["success"])
        self.assertEqual(result["error"], "provider overloaded")
        with action_lock(self.lock_file):
            pass

    async def test_cancelled_action_disconnects_while_locked_and_releases(self):
        client = FakeClient(self.lock_file, [response("review done"), None])
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(self.run_fake(client), timeout=0.05)
        self.assertTrue(client.disconnected_under_lock)
        with action_lock(self.lock_file):
            pass

    async def test_final_agent_error_is_not_polluted_by_progress(self):
        mapper = OpenCodeAgentClient()
        raw = [
            {"type": "step_start"},
            {"type": "text", "part": {"text": "checking PR"}},
            {"type": "tool_use", "part": {"tool": "bash", "state": {"status": "completed", "output": "ok"}}},
            {"type": "step_finish", "part": {"reason": "tool-calls"}},
            {"type": "step_start"},
            {"type": "text", "part": {"text": "Agent Error: source commit changed"}},
            {"type": "step_finish", "part": {"reason": "stop"}},
        ]
        events = [mapper._map_json_event(v) for v in raw]
        events.append(AgentEvent(EventType.RESULT, metadata={"is_error": False}))
        client = FakeClient(self.lock_file, [events])
        result = await self.run_fake(client)
        self.assertFalse(result["success"])
        self.assertEqual(result["response_text"], "Agent Error: source commit changed")
        self.assertEqual(len(client.prompts), 1)


class ManagedActionSubprocessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.lock_file = self.root / "action.flock"
        self.client = OpenCodeAgentClient(project_dir=str(self.root))
        self.fixture = Path(__file__).parent / "fixtures" / "fake_opencode_cli.py"

    async def run_cli(self, *, wait=False):
        original_build = self.client._build_command

        def fixture_command(prompt):
            real_command = original_build(prompt)
            return [sys.executable, str(self.fixture), *real_command[1:]]

        with (
            patch("scheduler.inline_executor.create_agent_client", return_value=self.client),
            patch("opencode_agent._resolve_opencode_bin", return_value=sys.executable),
            patch.object(self.client, "_build_command", side_effect=fixture_command),
            patch.dict(os.environ, {"LOOM_TEST_ACTION_LOCK": str(self.lock_file),
                                    "LOOM_TEST_ACTION_WAIT": "1" if wait else "0"}),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            return await run_inline_task(
                "offline review", self.root, backend="opencode",
                action_prompt="offline actions", action_lock_file=self.lock_file,
            )

    async def test_cli_resumes_same_session_with_inherited_lock_and_large_tool_output(self):
        result = await asyncio.wait_for(self.run_cli(), timeout=5)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["session_id"], "ses_fixture")
        self.assertEqual(result["turns_used"], 4)
        self.assertEqual(result["response_text"], "same session; locked actions verified")
        self.assertIsNone(self.client._process)
        with action_lock(self.lock_file):
            pass

    async def test_cancelled_cli_is_stopped_before_lock_is_available(self):
        ready = asyncio.Event()
        original_map = self.client._map_json_event

        def observe(data):
            event = original_map(data)
            if event and event.text == "waiting under action lock":
                ready.set()
            return event

        with patch.object(self.client, "_map_json_event", side_effect=observe):
            task = asyncio.create_task(self.run_cli(wait=True))
            try:
                await asyncio.wait_for(ready.wait(), timeout=5)
                proc = self.client._process
                with self.assertRaises(ActionBusyError):
                    with action_lock(self.lock_file):
                        pass
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertIsNotNone(proc.returncode)
                self.assertIsNone(self.client._process)
                with action_lock(self.lock_file):
                    pass
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)


class ManagedActionDispatchTests(unittest.IsolatedAsyncioTestCase):
    def schedule(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        schedule = review_schedule(root)
        schedule.task.prompt = "review {{message_id}}"
        schedule.task.action_prompt = "act {{message_id}}"
        return schedule

    async def test_daemon_renders_both_prompts_and_forwards_lock(self):
        schedule = self.schedule()
        runner = TaskRunner(Path(schedule.task.project_dir), {}, Mock())
        schedule.task.github_account = "company"
        schedule.task.codex_api_key_file = "/tmp/test-key-path"
        execute = AsyncMock(return_value={"success": True})
        with patch("scheduler.inline_executor.run_inline_task", execute):
            await runner._execute_inline(schedule, schedule.task.model, {
                "message_id": "offline-123", "chat_id": "offline-chat", "matches_json": '[{"pr_id":"1"}]',
            })
        self.assertEqual(execute.call_args.kwargs["prompt"], "review offline-123")
        self.assertEqual(execute.call_args.kwargs["action_prompt"], "act offline-123")
        self.assertEqual(execute.call_args.kwargs["action_lock_file"], schedule.task.action_lock_file)
        self.assertEqual(execute.call_args.kwargs["pr_context"], schedule.task.pr_context)
        self.assertEqual(execute.call_args.kwargs["github_account"], "company")
        self.assertEqual(execute.call_args.kwargs["codex_api_key_file"], "/tmp/test-key-path")
        self.assertEqual(execute.call_args.kwargs["pr_matches_json"], '[{"pr_id":"1"}]')
        self.assertEqual(execute.call_args.kwargs["batch_metadata"], {"message_id": "offline-123", "chat_id": "offline-chat"})

    async def test_bot_cannot_dispatch_managed_actions_without_a_queue_event(self):
        schedule = self.schedule()
        daemon = SchedulerDaemon(config={}, base_dir=Path(schedule.task.project_dir))
        daemon.schedules = [schedule]
        daemon._schedules_signature = daemon._schedule_files_signature()
        daemon.runner._execute_schedule = AsyncMock()
        bot = FeishuBotServer.__new__(FeishuBotServer)
        bot.scheduler = daemon
        bot._loop = asyncio.get_running_loop()
        bot._send_message = Mock()
        bot._reply_text = Mock()
        queued = []

        def submit(coro, loop):
            queued.append(loop.create_task(coro))

        with patch("scheduler.feishu_bot.asyncio.run_coroutine_threadsafe", side_effect=submit):
            bot._trigger_schedule(schedule.name, "fake-chat", "fake-message")
            await asyncio.gather(*queued)
        self.assertEqual(len(queued), 1)
        bot._reply_text.assert_called_once()
        bot._send_message.assert_not_called()
        daemon.runner._execute_schedule.assert_not_awaited()
        with self.assertRaises(ValueError):
            await daemon.run_schedule_now(schedule.name, source="cli")
        daemon.runner._execute_schedule.assert_not_awaited()


class ManagedActionConfigTests(unittest.TestCase):
    def task(self, **kwargs):
        return {"task": {"type": "inline", "backend": "opencode", "prompt": "review",
                         "action_prompt": "actions", "action_lock_file": "/tmp/action.flock", **kwargs}}

    def test_rejects_missing_half_and_other_backends(self):
        for kwargs in ({"action_prompt": None}, {"action_lock_file": None},
                       {"action_lock_file": "relative"}, {"backend": "claude"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                parse_task_ref(self.task(**kwargs))

    def test_rejects_write_retries(self):
        data = self.task()
        data["retry"] = {"max_retries": 1}
        with self.assertRaisesRegex(ValueError, "retry"):
            parse_task_ref(data)

    def test_managed_queues_share_lock_and_preserve_limits(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        schedules = [review_schedule(root, name) for name in ("frontend", "backend")]
        self.assertEqual(schedules[0].task.action_lock_file, schedules[1].task.action_lock_file)
        for schedule in schedules:
            self.assertEqual(schedule.task.model, MODEL)
            self.assertEqual(schedule.timeout_minutes, 30)
            self.assertEqual(schedule.retry.max_retries, 0)
            self.assertIn("review_execution_phase: review_only", schedule.task.prompt)
            self.assertTrue(schedule.task.action_prompt)


if __name__ == "__main__":
    unittest.main()
