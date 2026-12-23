import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from agent_protocol import create_agent_client, EventType
from codex_exec_agent import CodexExecAgentClient
from scheduler.inline_executor import run_inline_task
from scheduler.schedule_loader import parse_task_ref
from tests.test_action_lock import FakeClient, response


def stream(*events):
    reader = asyncio.StreamReader()
    for event in events:
        reader.feed_data((json.dumps(event) + "\n").encode())
    reader.feed_eof()
    return reader


class CodexExecTests(unittest.IsolatedAsyncioTestCase):
    def client(self, **kwargs):
        client = CodexExecAgentClient(project_dir="/tmp", **kwargs)
        client._bin = "codex"
        client._connected = True
        return client

    async def events(self, payload, code=0, session=None):
        client = self.client(resume_thread_id=session)
        client._process = SimpleNamespace(stdout=stream(*payload), wait=AsyncMock(return_value=code))
        events = [event async for event in client.receive_events()]
        return client, events

    def completed(self, text="review complete"):
        return [
            {"type": "thread.started", "thread_id": "thread-1"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
            {"type": "turn.completed"},
        ]

    async def test_completed_answer_and_session(self):
        client, events = await self.events(self.completed())
        self.assertEqual(client.session_id, "thread-1")
        self.assertEqual([e.text for e in events if e.type == EventType.TEXT], ["review complete"])
        self.assertFalse(events[-1].metadata["is_error"])
        self.assertEqual(events[-2].metadata, {"event": "step_finish", "reason": "stop"})

    async def test_failure_incomplete_exit_mismatch_and_trailing_tool_block_actions(self):
        cases = [
            (self.completed()[:-1], 0, None),
            (self.completed(), 1, None),
            (self.completed(), 0, "other-thread"),
            ([*self.completed(), {"type": "turn.failed", "error": {"message": "failed"}}], 0, None),
            ([*self.completed()[:-1], {"type": "item.completed", "item": {"type": "command_execution"}}, {"type": "turn.completed"}], 0, None),
            ([{"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}, {"type": "turn.completed"}], 0, None),
        ]
        for payload, code, session in cases:
            with self.subTest(payload=payload, code=code, session=session):
                _, events = await self.events(payload, code, session)
                self.assertTrue(events[-1].metadata["is_error"])
                self.assertFalse(any(e.type == EventType.TEXT for e in events))

    async def test_tool_progress_does_not_become_final_answer(self):
        payload = self.completed("first progress")[:-1]
        payload += [
            {"type": "item.started", "item": {"type": "command_execution"}},
            {"type": "item.completed", "item": {"type": "command_execution", "exit_code": 1}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "honest conclusion"}},
            {"type": "turn.completed"},
        ]
        _, events = await self.events(payload)
        self.assertEqual([e.text for e in events if e.type == EventType.TEXT], ["honest conclusion"])
        self.assertTrue(next(e for e in events if e.type == EventType.TOOL_RESULT).is_error)

    async def test_child_env_stdin_lock_and_exact_resume(self):
        client = self.client(github_account="company", resume_thread_id="thread-1")
        client.set_action_lock_fd(44)
        process = SimpleNamespace(
            stdin=SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock()),
            stderr=SimpleNamespace(read=AsyncMock(return_value=b"")),
        )
        env = {"PATH": "/test", "OPENAI_API_KEY": "test-gateway-key"}
        with patch("codex_exec_agent.github_environment", new=AsyncMock(return_value=env)) as identity, patch(
            "codex_exec_agent.asyncio.create_subprocess_exec", new=AsyncMock(return_value=process),
        ) as spawn:
            await client.send_message("private review prompt")
            await client._stderr_task
            identity.assert_awaited_once_with("company", Path("/tmp").resolve())
            command = spawn.call_args.args
            self.assertEqual(command[:3], ("codex", "exec", "resume"))
            self.assertEqual(command[-2:], ("thread-1", "-"))
            self.assertNotIn("private review prompt", command)
            self.assertNotIn("--last", command)
            self.assertNotIn("--ignore-user-config", command)
            self.assertEqual(spawn.call_args.kwargs["pass_fds"], (44,))
            self.assertEqual(spawn.call_args.kwargs["env"]["OPENAI_API_KEY"], "test-gateway-key")
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            process.stdin.write.assert_called_once_with(b"private review prompt")
            self.assertIn('shell_environment_policy.set.GH_TOKEN=""', command)
            self.assertIn('shell_environment_policy.set.GITHUB_TOKEN=""', command)
            self.assertIn('sandbox_mode="workspace-write"', command)
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", command)

    async def test_github_mismatch_never_launches_codex(self):
        client = self.client(github_account="company")
        with patch("codex_exec_agent.github_environment", new=AsyncMock(side_effect=RuntimeError("mismatch"))), patch(
            "codex_exec_agent.asyncio.create_subprocess_exec", new=AsyncMock(),
        ) as spawn:
            with self.assertRaises(RuntimeError):
                await client.send_message("never sent")
            spawn.assert_not_awaited()

    async def test_disconnect_stops_descendants_before_returning(self):
        client = self.client()
        client._process = SimpleNamespace(pid=999999, wait=AsyncMock(return_value=0))
        with patch("codex_exec_agent.os.killpg") as stop:
            await client.disconnect()
        self.assertEqual(stop.call_count, 2)
        self.assertIsNone(client._process)
        self.assertFalse(client._connected)

    async def test_missing_provider_variable_error_without_stderr_leak(self):
        client = self.client()
        client._process = SimpleNamespace(stderr=SimpleNamespace(read=AsyncMock(side_effect=[
            b'Error: Missing environment variable: OPENAI_API_KEY. private diagnostics', b'',
        ])))
        await client._drain_stderr()
        self.assertIn("OPENAI_API_KEY", client._startup_error)
        self.assertNotIn("private diagnostics", client._startup_error)

    async def test_managed_codex_executor_uses_same_session_and_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            lock = Path(folder).resolve() / "action.flock"
            fake = FakeClient(lock, [response("review done"), response("actions done")])
            with patch("scheduler.inline_executor.create_agent_client", return_value=fake) as factory, contextlib.redirect_stdout(io.StringIO()):
                result = await run_inline_task(
                    "review", Path(folder), backend="codex", model="gpt-6.1-sol",
                    github_account="company", action_prompt="actions", action_lock_file=lock,
                )
            self.assertTrue(result["success"], result)
            self.assertTrue(factory.call_args.kwargs["exec_transport"])
            self.assertEqual(factory.call_args.kwargs["github_account"], "company")
            self.assertTrue(fake.disconnected_under_lock)

    def test_opt_in_factory_and_config(self):
        client = create_agent_client("codex", exec_transport=True, model="gpt-6.1-sol")
        self.assertIsInstance(client, CodexExecAgentClient)
        self.assertFalse(any("GITHUB_TOKEN" in arg for arg in client._build_command()[1:]))
        task = parse_task_ref({"task": {
            "type": "inline", "backend": "codex", "prompt": "review", "github_account": "company",
            "action_prompt": "actions", "action_lock_file": "/tmp/action.flock",
        }})
        self.assertEqual(task.backend, "codex")


if __name__ == "__main__":
    unittest.main()
