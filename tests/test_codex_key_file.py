import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from codex_exec_agent import CodexExecAgentClient
from scheduler.inline_executor import run_inline_task
from scheduler.schedule_loader import parse_task_ref
from tests.test_action_lock import FakeClient, response


class CodexKeyFileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name).resolve() / "test-key"
        self.env_patch = patch.dict(os.environ, {}, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def client(self):
        return CodexExecAgentClient(project_dir=self.path.parent, codex_api_key_file=str(self.path))

    async def test_fallback_strips_trailing_newline_and_never_mutates_parent(self):
        self.path.write_bytes(b"test-secret-not-real\r\n")
        client = self.client()
        env = await client._execution_environment()
        self.assertEqual(env["OPENAI_API_KEY"], "test-secret-not-real")
        self.assertNotIn("OPENAI_API_KEY", os.environ)
        self.assertNotIn("test-secret-not-real", str(client._build_command()))

    async def test_existing_environment_takes_precedence_without_opening_file(self):
        os.environ["OPENAI_API_KEY"] = "explicit-test-key"
        env = await self.client()._execution_environment()
        self.assertEqual(env["OPENAI_API_KEY"], "explicit-test-key")
        self.assertFalse(self.path.exists())

    async def test_empty_environment_uses_file_and_rotation_is_read_next_turn(self):
        os.environ["OPENAI_API_KEY"] = " "
        self.path.write_text("test-key-one")
        client = self.client()
        self.assertEqual((await client._execution_environment())["OPENAI_API_KEY"], "test-key-one")
        self.path.write_text("test-key-two")
        self.assertEqual((await client._execution_environment())["OPENAI_API_KEY"], "test-key-two")
        self.assertEqual(os.environ["OPENAI_API_KEY"], " ")

    async def test_missing_or_invalid_file_fails_before_codex_spawn_without_secret_leak(self):
        client = self.client()
        client._connected = True
        client._bin = "codex"
        invalid_contents = [None, b"", b"\r\n", b"test-secret\x00", b"test-secret one\ntwo", b"test-secret\xff", b"x" * 16385]
        for content in invalid_contents:
            with self.subTest(content_kind=type(content).__name__):
                if content is not None:
                    self.path.write_bytes(content)
                with patch("codex_exec_agent.asyncio.create_subprocess_exec", new=AsyncMock()) as spawn:
                    with self.assertRaises(RuntimeError) as error:
                        await client.send_message("never sent")
                    self.assertNotIn("test-secret", str(error.exception))
                    spawn.assert_not_awaited()

    async def test_opt_in_only(self):
        self.path.write_text("test-secret-not-real")
        client = CodexExecAgentClient(project_dir=self.path.parent)
        self.assertNotIn("OPENAI_API_KEY", await client._execution_environment())

    async def test_inline_executor_forwards_path_not_contents(self):
        lock = self.path.parent / "test.flock"
        fake = FakeClient(lock, [response("review done"), response("actions done")])
        with patch("scheduler.inline_executor.create_agent_client", return_value=fake) as factory, contextlib.redirect_stdout(io.StringIO()):
            result = await run_inline_task(
                "review", self.path.parent, backend="codex", action_prompt="actions",
                action_lock_file=lock, codex_api_key_file=str(self.path),
            )
        self.assertTrue(result["success"], result)
        self.assertEqual(factory.call_args.kwargs["codex_api_key_file"], str(self.path))
        self.assertTrue(factory.call_args.kwargs["exec_transport"])

    def test_loader_accepts_only_codex_and_absolute_or_home_path(self):
        for path in (str(self.path), "~/.fixture/example-key"):
            task = parse_task_ref({"task": {"type": "inline", "backend": "codex", "prompt": "test", "codex_api_key_file": path}})
            self.assertEqual(task.codex_api_key_file, path)
        for backend, path in (("opencode", str(self.path)), ("codex", "relative"), ("codex", ""), ("codex", True)):
            with self.subTest(backend=backend, path=path), self.assertRaises(ValueError):
                parse_task_ref({"task": {"type": "inline", "backend": backend, "prompt": "test", "codex_api_key_file": path}})


if __name__ == "__main__":
    unittest.main()
