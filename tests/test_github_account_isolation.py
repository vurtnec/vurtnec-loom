import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from opencode_agent import OpenCodeAgentClient
from scheduler.schedule_loader import parse_task_ref


class GitHubIsolationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.client = OpenCodeAgentClient(
            project_dir=self.folder.name, github_account="fixture-reviewer",
        )
        self.client._connected = True
        self.client._opencode_bin = "opencode"

    def identity(self, login="fixture-reviewer", code=0):
        return SimpleNamespace(
            returncode=code, communicate=AsyncMock(return_value=(login.encode(), b"")),
            kill=Mock(), wait=AsyncMock(),
        )

    async def test_only_child_environment_is_filtered_and_each_turn_checked(self):
        company = self.identity()
        child = SimpleNamespace(returncode=0, stderr=None)
        with patch.dict(os.environ, {
            "GITHUB_TOKEN": "test-personal", "GH_TOKEN": "test-override", "KEEP_ME": "preserved",
        }), patch("opencode_agent.shutil.which", return_value="/test/gh"), patch(
            "opencode_agent.asyncio.create_subprocess_exec",
            new=AsyncMock(side_effect=[company, child, company, child]),
        ) as spawn:
            await self.client.send_message("read-only review")
            self.client._session_id = "same-session"
            await self.client.send_message("action turn")
            self.assertEqual(os.environ["GITHUB_TOKEN"], "test-personal")
            self.assertEqual(os.environ["GH_TOKEN"], "test-override")
            self.assertEqual(spawn.await_count, 4)
            for call in spawn.call_args_list:
                env = call.kwargs["env"]
                self.assertNotIn("GITHUB_TOKEN", env)
                self.assertNotIn("GH_TOKEN", env)
                self.assertEqual(env["KEEP_ME"], "preserved")
            self.assertEqual(spawn.call_args_list[0].args[1:], (
                "api", "--hostname", "github.com", "user", "--jq", ".login",
            ))
            self.assertIs(spawn.call_args_list[0].kwargs["env"], spawn.call_args_list[1].kwargs["env"])
            self.assertIn("same-session", spawn.call_args_list[3].args)

    async def test_mismatch_or_auth_failure_never_starts_model(self):
        for proc in (self.identity("personal"), self.identity(code=1)):
            with self.subTest(proc=proc), patch("opencode_agent.shutil.which", return_value="/test/gh"), patch(
                "opencode_agent.asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc),
            ) as spawn:
                with self.assertRaises(RuntimeError):
                    await self.client.send_message("never sent")
                self.assertEqual(spawn.await_count, 1)
                self.assertIsNone(self.client._process)

    async def test_account_switch_between_turns_blocks_action(self):
        with patch("opencode_agent.shutil.which", return_value="/test/gh"), patch(
            "opencode_agent.asyncio.create_subprocess_exec", new=AsyncMock(side_effect=[
                self.identity(), SimpleNamespace(returncode=0, stderr=None), self.identity("personal"),
            ]),
        ) as spawn:
            await self.client.send_message("review")
            with self.assertRaisesRegex(RuntimeError, "mismatch"):
                await self.client.send_message("actions")
            self.assertEqual(spawn.await_count, 3)

    async def test_unmanaged_client_keeps_default_environment(self):
        client = OpenCodeAgentClient(project_dir=self.folder.name)
        client._connected = True
        client._opencode_bin = "opencode"
        with patch.dict(os.environ, {"GITHUB_TOKEN": "test-personal"}), patch(
            "opencode_agent.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=SimpleNamespace(returncode=0, stderr=None)),
        ) as spawn:
            await client.send_message("ordinary task")
            self.assertEqual(spawn.await_count, 1)
            self.assertNotIn("env", spawn.call_args.kwargs)
            self.assertEqual(os.environ["GITHUB_TOKEN"], "test-personal")

    async def test_timeout_and_cancellation_clean_up_identity_process(self):
        for error in (asyncio.TimeoutError, asyncio.CancelledError):
            proc = self.identity()
            proc.returncode = None
            async def fail_wait(coro, timeout):
                coro.close()
                raise error()
            with self.subTest(error=error), patch("opencode_agent.shutil.which", return_value="/test/gh"), patch(
                "opencode_agent.asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc),
            ), patch("opencode_agent.asyncio.wait_for", side_effect=fail_wait):
                expected = RuntimeError if error is asyncio.TimeoutError else asyncio.CancelledError
                with self.assertRaises(expected):
                    await self.client.send_message("never sent")
                proc.kill.assert_called_once()
                proc.wait.assert_awaited_once()

    async def test_missing_gh_fails_closed(self):
        with patch("opencode_agent.shutil.which", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                await self.client.send_message("never sent")


class GitHubIsolationConfigTests(unittest.TestCase):
    def test_reject_invalid_or_unsupported_configuration(self):
        for backend, account in [("claude", "company"), ("opencode", ""), ("opencode", "a b"), ("opencode", True)]:
            with self.subTest(backend=backend, account=account), self.assertRaises(ValueError):
                parse_task_ref({"task": {"type": "inline", "backend": backend,
                                         "prompt": "review", "github_account": account}})
        with self.assertRaises(ValueError):
            OpenCodeAgentClient(github_account="company", attach="http://localhost:4096")


if __name__ == "__main__":
    unittest.main()
