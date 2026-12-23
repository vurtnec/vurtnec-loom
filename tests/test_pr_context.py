"""Offline evidence preparation: temporary Git repos and mocked Azure GETs."""

import asyncio
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from scheduler.inline_executor import run_inline_task
from opencode_agent import OpenCodeAgentClient
from scheduler.models import PRContextConfig
from scheduler.pr_context import (
    PreparationError, PreparedPRContext, _changed_files, _metadata, _parallel,
    _remote_identity, _run, _target_branch_kind, prepare_pr_context, recover_pr_context, validate_config,
)
from scheduler.action_lock import action_lock
from scheduler.schedule_loader import parse_task_ref
from tests.review_fixture import MODEL, review_schedule
from tests.test_action_lock import FakeClient, response

REPO_ID = "11111111-1111-1111-1111-111111111111"
PROJECT_ID = "22222222-2222-2222-2222-222222222222"


def git(path, *args):
    return subprocess.check_output(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "core.hooksPath=/dev/null", "-C", str(path), *args], stderr=subprocess.DEVNULL,
    ).decode().strip()


def snapshot(source, target, pr_id=1, target_ref="refs/heads/dev"):
    return {
        "pullRequestId": pr_id, "status": "active", "title": "TEST-123 feature", "description": "TEST-456 related",
        "repository": {"id": REPO_ID, "name": "repo", "project": {"id": PROJECT_ID, "name": "project"}},
        "sourceRefName": "refs/heads/change", "targetRefName": target_ref,
        "lastMergeSourceCommit": {"commitId": source}, "lastMergeTargetCommit": {"commitId": target},
        "lastMergeCommit": None, "mergeStatus": "succeeded", "isDraft": False,
    }


class PRContextTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope = self.enterContext(patch(
            "scheduler.review_policy.approval_scope",
            return_value=({"dev", "feature"}, {"shared-service", "shared-data"}),
        ))
        retry_delay = patch("scheduler.pr_context.METADATA_RETRY_DELAY_SECONDS", 0)
        retry_delay.start()
        self.addCleanup(retry_delay.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "--initial-branch=main")
        (self.repo / "feature.txt").write_text("before\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-c", "change")
        (self.repo / "feature.txt").write_text("before\nafter\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "feature")
        self.source = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "switch", "-c", "dev", self.base)
        (self.repo / "target-only.txt").write_text("unrelated target code\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "target-only")
        self.target = git(self.repo, "rev-parse", "HEAD")
        self.offline_origin = self.root / "offline-origin.git"
        subprocess.check_call(["git", "clone", "--bare", str(self.repo), str(self.offline_origin)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(self.repo, "remote", "add", "origin", "https://org.visualstudio.com/project/_git/repo")
        (self.repo / "feature.txt").write_text("dirty working tree\n")
        self.config = PRContextConfig("https://org.visualstudio.com/", "project", {"repo": str(self.repo)}, str(self.root / "packets"))
        self.raw = {1: snapshot(self.source, self.target)}
        self.commands = []
        self.azure_active = 0
        self.azure_peak = 0

    def matches(self, ids=(1,)):
        return json.dumps([{"org": "org", "project": "project", "repo": "repo", "pr_id": str(pr_id),
                            "matched_text": "unused untrusted URL"} for pr_id in ids])

    async def commands_offline(self, argv, cwd, timeout):
        self.commands.append(argv)
        if argv[0] == "az":
            self.azure_active += 1
            self.azure_peak = max(self.azure_peak, self.azure_active)
            try:
                await asyncio.sleep(0.01)
                return json.dumps(self.raw[int(argv[argv.index("--id") + 1])]).encode()
            finally:
                self.azure_active -= 1
        if "fetch" in argv:
            redirected = list(argv)
            redirected[redirected.index("origin")] = str(self.offline_origin)
            return await _run(redirected, cwd, timeout)
        return await _run(argv, cwd, timeout)

    async def prepare(self, matches=None):
        with patch("scheduler.pr_context._run", side_effect=self.commands_offline):
            return await prepare_pr_context(self.config, matches or self.matches(), {"message_id": "message-1", "chat_id": "chat-1"})

    async def test_full_three_dot_snapshot_preserves_dirty_checkout(self):
        head, status = git(self.repo, "rev-parse", "HEAD"), git(self.repo, "status", "--porcelain")
        result = await self.prepare()
        self.assertTrue(result.complete, result.manifest)
        entry = result.manifest["prs"][0]
        patch_text = (result.root / entry["artifacts"]["diff"]).read_text()
        self.assertIn("+after", patch_text)
        self.assertNotIn("target-only", patch_text)
        self.assertNotIn("dirty working tree", patch_text)
        self.assertEqual(entry["merge_base"], self.base)
        self.assertEqual(entry["target_commits_missing_from_source"], 1)
        self.assertEqual(entry["jira_keys"], ["TEST-123", "TEST-456"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), status)
        fetches = [command for command in self.commands if "fetch" in command]
        self.assertEqual(len(fetches), 1)
        self.assertIn("+refs/heads/*:refs/remotes/origin/*", fetches[0])
        self.assertIn("--tags", fetches[0])
        self.assertNotIn("--unshallow", fetches[0])
        self.assertEqual(entry["history_fetch"]["status"], "completed")
        self.assertEqual(json.loads((result.root / "manifest.json").read_text())["review_verdict"], "not_reviewed")
        self.assertEqual(result.root.stat().st_mode & 0o777, 0o700)
        for artifact in entry["artifacts"].values():
            self.assertEqual((result.root / artifact).stat().st_mode & 0o777, 0o600)
        self.assertNotIn("unused untrusted URL", (result.root / "manifest.json").read_text())

    async def test_metadata_parallelism_deduplication_and_version_candidate_only(self):
        self.raw[2] = snapshot(self.source, self.base, 2, "refs/heads/feature/something/9.99.0")
        result = await self.prepare(self.matches((1, 2, 1)))
        self.assertTrue(result.complete, result.manifest)
        self.assertEqual(len(result.manifest["prs"]), 2)
        self.assertEqual(self.azure_peak, 2)
        candidates = json.loads((result.root / "index.json").read_text())["dev_version_candidates"]
        self.assertEqual(candidates[0]["equivalence"], "not_verified")
        self.assertEqual(candidates[0]["target_compatibility"], "not_reviewed")

    async def test_standalone_feature_is_in_target_scope_without_a_pair_or_verdict(self):
        self.raw[1] = snapshot(self.source, self.target, target_ref="refs/heads/module/feature/v1.13.0")
        result = await self.prepare()
        self.assertTrue(result.complete, result.manifest)
        index = json.loads((result.root / "index.json").read_text())
        self.assertEqual(index["dev_version_candidates"], [])
        self.assertEqual(index["prs"][0]["target_branch_kind"], "feature")
        self.assertTrue(index["prs"][0]["approval_target_in_scope"])
        self.assertEqual(index["review_verdict"], "not_reviewed")
        self.assertEqual(result.manifest["review_verdict"], "not_reviewed")
        self.assertFalse(any("set-vote" in command for command in self.commands))

    async def test_missing_approval_policy_does_not_grant_any_branch(self):
        self.scope.return_value = (set(), set())
        result = await self.prepare()
        self.assertTrue(result.complete, result.manifest)
        self.scope.assert_called_once_with("org", "project")
        self.assertFalse(result.manifest["prs"][0]["approval_target_in_scope"])

    async def test_fixture_gateway_pair_can_prepare_without_external_writes(self):
        repo_name = "gateway"
        git(self.repo, "remote", "set-url", "origin", f"https://org.visualstudio.com/project/_git/{repo_name}")
        self.raw[2] = snapshot(self.source, self.base, 2, "refs/heads/module/feature/v1.13.0")
        for raw in self.raw.values():
            raw["repository"]["name"] = repo_name
        matches = json.loads(self.matches((1, 2)))
        for entry in matches:
            entry["repo"] = repo_name
        for name in ("frontend", "backend"):
            with self.subTest(schedule=name):
                self.config = review_schedule(self.root, name).task.pr_context
                self.config.organization = "https://org.visualstudio.com/"
                self.config.project = "project"
                self.config.output_dir = str(self.root / "packets")
                # Preserve the configured names so an omitted gateway fails;
                # replace all production paths before invoking the collector.
                self.config.repositories = {
                    key: str(self.repo if key == repo_name else self.root / key)
                    for key in self.config.repositories
                }
                self.commands.clear()
                result = await self.prepare(json.dumps(matches))
                self.assertTrue(result.complete, result.manifest)
                self.assertEqual(len(result.manifest["prs"]), 2)
                self.assertTrue(all(e["approval_target_in_scope"] for e in result.manifest["prs"]))
                self.assertEqual(result.manifest["review_verdict"], "not_reviewed")
                self.assertTrue(all(command[:4] == ["az", "repos", "pr", "show"]
                                    for command in self.commands if command[0] == "az"))

    async def test_other_targets_and_core_are_not_approval_targets(self):
        for target in ("refs/heads/main", "refs/heads/release/v1.13.0", "refs/heads/prod"):
            with self.subTest(target=target):
                self.raw[1] = snapshot(self.source, self.target, target_ref=target)
                result = await self.prepare()
                self.assertTrue(result.complete)
                self.assertEqual(result.manifest["prs"][0]["target_branch_kind"], "other")
                self.assertFalse(result.manifest["prs"][0]["approval_target_in_scope"])
        for name in ("shared-service", "shared-data"):
            for target in ("refs/heads/dev", "refs/heads/module/feature/v1.13.0"):
                with self.subTest(repo=name, target=target):
                    self.config.repositories = {name: str(self.repo)}
                    git(self.repo, "remote", "set-url", "origin", f"https://org.visualstudio.com/project/_git/{name}")
                    self.raw[1] = snapshot(self.source, self.target, target_ref=target)
                    self.raw[1]["repository"]["name"] = name
                    matches = json.loads(self.matches())
                    matches[0]["repo"] = name
                    result = await self.prepare(json.dumps(matches))
                    self.assertTrue(result.complete, result.manifest)
                    self.assertFalse(result.manifest["prs"][0]["approval_target_in_scope"])

    async def test_four_pr_batch_candidates_never_cross_repository_or_mark_passed(self):
        second = self.root / "other"
        subprocess.check_call(["git", "clone", str(self.repo), str(second)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(second, "remote", "set-url", "origin", "https://org.visualstudio.com/project/_git/other")
        self.config.repositories["other"] = str(second)
        for pr_id in (2, 3, 4):
            self.raw[pr_id] = snapshot(self.source, self.target, pr_id,
                "refs/heads/dev" if pr_id == 3 else "refs/heads/module/feature/v1.13.0")
            if pr_id >= 3:
                self.raw[pr_id]["repository"].update({"name": "other", "id": "33333333-3333-3333-3333-333333333333"})
        matches = json.loads(self.matches((1, 2, 3, 4)))
        for value in matches[2:]:
            value["repo"] = "other"
        result = await self.prepare(json.dumps(matches))
        self.assertTrue(result.complete, result.manifest)
        index = json.loads((result.root / "index.json").read_text())
        self.assertEqual(len(index["prs"]), 4)
        self.assertEqual({(pair["dev_pr"], pair["version_pr"]) for pair in index["dev_version_candidates"]}, {(1, 2), (3, 4)})
        self.assertTrue(all(pair["equivalence"] == "not_verified" and pair["target_compatibility"] == "not_reviewed"
                            for pair in index["dev_version_candidates"]))
        self.assertEqual(index["review_verdict"], "not_reviewed")
        self.assertEqual(len({entry["artifacts"]["diff"] for entry in result.manifest["prs"]}), 4)

    async def test_one_full_fetch_per_repository_even_with_narrow_clone_refspec(self):
        bare = self.root / "origin.git"
        subprocess.check_call(["git", "clone", "--bare", str(self.repo), str(bare)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        clone = self.root / "clone"
        subprocess.check_call(["git", "clone", "--no-local", "--single-branch", "--branch", "dev", str(bare), str(clone)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(clone, "remote", "set-url", "origin", "https://org.visualstudio.com/project/_git/repo")
        self.config.repositories["repo"] = str(clone)
        self.raw[2] = snapshot(self.source, self.base, 2, "refs/heads/feature/test/version")
        original = self.commands_offline

        async def redirect_fetch(argv, cwd, timeout):
            if "fetch" in argv:
                self.commands.append(argv)
                redirected = list(argv)
                redirected[redirected.index("origin")] = str(bare)
                return await _run(redirected, cwd, timeout)
            return await original(argv, cwd, timeout)

        with patch("scheduler.pr_context._run", side_effect=redirect_fetch):
            result = await prepare_pr_context(self.config, self.matches((1, 2)))
        self.assertTrue(result.complete, result.manifest)
        fetches = [command for command in self.commands if "fetch" in command]
        self.assertEqual(len(fetches), 1)
        self.assertIn("--no-write-fetch-head", fetches[0])
        self.assertIn("+refs/heads/*:refs/remotes/origin/*", fetches[0])
        self.assertEqual(git(clone, "rev-parse", "refs/remotes/origin/change"), self.source)
        self.assertEqual(git(clone, "rev-parse", "HEAD"), self.target)
        self.assertEqual(git(clone, "status", "--porcelain"), "")

    async def test_invalid_inputs_retained_without_external_queries(self):
        bad = [
            {"org": "elsewhere", "project": "project", "repo": "repo", "pr_id": "1"},
            {"org": "org", "project": "project", "repo": "../escape", "pr_id": "1"},
            {"org": "org", "project": "project", "repo": "repo", "pr_id": "1;curl evil"},
            {"org": "org", "project": "project", "repo": "unknown", "pr_id": "1"},
        ]
        result = await self.prepare(json.dumps(bad))
        self.assertFalse(result.complete)
        self.assertEqual(len(result.manifest["prs"]), len(bad))
        self.assertTrue(all(entry["errors"] for entry in result.manifest["prs"]))
        self.assertEqual(self.commands, [])

    async def test_one_metadata_failure_keeps_full_batch_and_blocks_completion(self):
        self.raw[2] = snapshot(self.source, self.target, 2)
        self.raw[2]["repository"]["id"] = "bad-id"
        result = await self.prepare(self.matches((1, 2)))
        self.assertFalse(result.complete)
        self.assertEqual([entry["status"] for entry in result.manifest["prs"]], ["complete", "incomplete"])
        self.assertEqual(result.manifest["prs"][1]["errors"][0]["stage"], "metadata")
        self.assertFalse(result.recovery_eligible)

    async def test_metadata_timeout_get_is_retried_with_bounded_longer_timeout(self):
        calls = []

        async def timeout_once(argv, cwd, timeout):
            if argv[0] == "az":
                calls.append(timeout)
                if len(calls) == 1:
                    raise PreparationError("command_timeout")
            return await self.commands_offline(argv, cwd, timeout)

        with patch("scheduler.pr_context._run", side_effect=timeout_once):
            result = await prepare_pr_context(self.config, self.matches())
        self.assertTrue(result.complete, result.manifest)
        self.assertEqual(calls, [45, 90])
        entry = result.manifest["prs"][0]
        self.assertEqual(entry["metadata_attempts"], 2)
        self.assertEqual(entry["metadata_retry_errors"], ["command_timeout"])
        self.assertEqual(entry["errors"], [])

    async def test_end_to_end_timeout_recovery_uses_same_session_and_locked_actions(self):
        self.raw[2] = snapshot(self.source, self.base, 2, "refs/heads/module/feature/v1.13.0")
        calls = {1: 0, 2: 0}

        async def initially_unavailable(argv, cwd, timeout):
            if argv[0] == "az":
                pr_id = int(argv[argv.index("--id") + 1])
                calls[pr_id] += 1
                if pr_id == 2 and calls[pr_id] <= 2:
                    raise PreparationError("command_timeout")
            return await self.commands_offline(argv, cwd, timeout)

        client = FakeClient(self.root / "action.flock", [
            response("review supplemented; all passed"), response("DEV and feature recovered commits reviewed; passed"), response("verified actions"),
        ])
        with (
            patch("scheduler.pr_context._run", side_effect=initially_unavailable),
            patch("scheduler.inline_executor.create_agent_client", return_value=client),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = await run_inline_task(
                "review", self.root, backend="opencode", action_prompt="actions", action_lock_file=self.root / "action.flock",
                pr_context=self.config, pr_matches_json=self.matches((1, 2)), batch_metadata={"message_id": "one", "chat_id": "chat"},
            )
        self.assertTrue(result["success"], result)
        self.assertEqual(calls, {1: 1, 2: 3})
        self.assertEqual(len(client.prompts), 3)
        self.assertTrue(client.disconnected_under_lock)
        self.assertTrue(result["pr_context_recovery_attempted"])
        manifest = json.loads((Path(result["pr_context_dir"]) / "manifest.json").read_text())
        self.assertEqual(manifest["status"], "complete")
        self.assertEqual([entry["target_branch_kind"] for entry in manifest["prs"]], ["dev", "feature"])
        self.assertEqual(manifest["batch"], {"message_id": "one", "chat_id": "chat"})
        self.assertEqual(json.loads((Path(manifest["recovered_from"]) / "manifest.json").read_text())["status"], "incomplete")

    async def test_non_timeout_cli_failure_is_not_automatically_retried(self):
        calls = []

        async def fail(argv, cwd, timeout):
            calls.append(argv)
            raise PreparationError("command_failed_exit_1")

        with patch("scheduler.pr_context._run", side_effect=fail):
            result = await prepare_pr_context(self.config, self.matches())
        self.assertFalse(result.complete)
        self.assertFalse(result.recovery_eligible)
        self.assertEqual(len(calls), 1)

    async def test_recovery_recollects_only_missing_metadata_and_preserves_old_packet(self):
        self.raw[2] = snapshot(self.source, self.target, 2)
        calls = {1: 0, 2: 0}

        async def delayed_get(argv, cwd, timeout):
            if argv[0] == "az":
                pr_id = int(argv[argv.index("--id") + 1])
                calls[pr_id] += 1
                if pr_id == 2 and calls[pr_id] <= 2:
                    raise PreparationError("command_timeout")
            return await self.commands_offline(argv, cwd, timeout)

        with patch("scheduler.pr_context._run", side_effect=delayed_get):
            original = await prepare_pr_context(self.config, self.matches((1, 2)), {"message_id": "one", "chat_id": "chat"})
            self.assertTrue(original.recovery_eligible)
            old_manifest = (original.root / "manifest.json").read_bytes()
            # Simulate later data: successful PR metadata must not be silently
            # moved to a new commit, while the missing PR's fresh commit is
            # explicitly presented for a supplemental review.
            self.raw[1] = snapshot(self.base, self.base, 1)
            self.raw[2] = snapshot(self.base, self.base, 2)
            repaired = await recover_pr_context(self.config, original)
        self.assertTrue(repaired.complete, repaired.manifest)
        self.assertEqual(calls, {1: 1, 2: 3})
        self.assertNotEqual(repaired.root, original.root)
        self.assertEqual(repaired.manifest["recovered_from"], str(original.root))
        self.assertEqual(repaired.manifest["batch"], original.manifest["batch"])
        self.assertEqual(repaired.manifest["prs"][0]["metadata"]["lastMergeSourceCommit"]["commitId"], self.source)
        self.assertEqual(repaired.manifest["prs"][1]["metadata"]["lastMergeSourceCommit"]["commitId"], self.base)
        self.assertEqual((original.root / "manifest.json").read_bytes(), old_manifest)
        self.assertFalse(original.complete)
        self.assertFalse(repaired.recovery_eligible)
        self.assertTrue(all(entry["artifacts"] for entry in repaired.manifest["prs"]))

    async def test_recovery_is_bounded_and_does_not_heal_identity_errors(self):
        async def always_timeout(argv, cwd, timeout):
            self.commands.append(argv)
            raise PreparationError("command_timeout")

        with patch("scheduler.pr_context._run", side_effect=always_timeout):
            original = await prepare_pr_context(self.config, self.matches())
            repaired = await recover_pr_context(self.config, original)
            with self.assertRaisesRegex(PreparationError, "NOT_ELIGIBLE"):
                await recover_pr_context(self.config, repaired)
        self.assertFalse(repaired.complete)
        self.assertFalse(repaired.recovery_eligible)
        self.assertEqual(len(self.commands), 4)  # two GET attempts per collection
        self.raw[1]["repository"]["id"] = "invalid"
        invalid = await self.prepare()
        with self.assertRaisesRegex(PreparationError, "NOT_ELIGIBLE"):
            await recover_pr_context(self.config, invalid)

    async def test_recovery_cannot_switch_configured_organization(self):
        async def timeout(argv, cwd, limit):
            raise PreparationError("command_timeout")

        with patch("scheduler.pr_context._run", side_effect=timeout):
            original = await prepare_pr_context(self.config, self.matches())
        config = copy.deepcopy(self.config)
        config.organization = "https://dev.azure.com/elsewhere/"
        with self.assertRaisesRegex(PreparationError, "SCOPE_MISMATCH"):
            await recover_pr_context(config, original)

    async def test_missing_dev_metadata_recovers_without_recollecting_feature_snapshot(self):
        self.raw[2] = snapshot(self.source, self.base, 2, "refs/heads/feature/standalone")
        calls = {1: 0, 2: 0}

        async def delayed_dev(argv, cwd, timeout):
            if argv[0] == "az":
                pr_id = int(argv[argv.index("--id") + 1])
                calls[pr_id] += 1
                if pr_id == 1 and calls[pr_id] <= 2:
                    raise PreparationError("command_timeout")
            return await self.commands_offline(argv, cwd, timeout)

        with patch("scheduler.pr_context._run", side_effect=delayed_dev):
            original = await prepare_pr_context(self.config, self.matches((1, 2)))
            repaired = await recover_pr_context(self.config, original)
        self.assertTrue(repaired.complete, repaired.manifest)
        self.assertEqual(calls, {1: 3, 2: 1})
        self.assertEqual(repaired.manifest["prs"][1]["metadata_source"], "previous_python_snapshot")
        self.assertEqual([entry["target_branch_kind"] for entry in repaired.manifest["prs"]], ["dev", "feature"])
        self.assertFalse(original.complete)

    async def test_wrong_origin_is_rejected_even_if_commits_exist(self):
        git(self.repo, "remote", "set-url", "origin", "https://elsewhere.visualstudio.com/project/_git/repo")
        result = await self.prepare()
        self.assertFalse(result.complete)
        self.assertEqual(result.manifest["prs"][0]["errors"][0]["code"], "local_origin_identity_mismatch")
        self.assertFalse(any("fetch" in command for command in self.commands))

    async def test_guid_repository_and_project_links_keep_verified_named_scope(self):
        match = {"org": "org", "project": PROJECT_ID, "repo": REPO_ID, "pr_id": "1"}
        result = await self.prepare(json.dumps([match]))
        self.assertTrue(result.complete, result.manifest)
        self.assertEqual(result.manifest["prs"][0]["metadata"]["repository"]["name"], "repo")

    async def test_guid_cannot_bypass_repository_allowlist(self):
        self.raw[1]["repository"]["name"] = "not-allowed"
        match = {"org": "org", "project": "project", "repo": REPO_ID, "pr_id": "1"}
        result = await self.prepare(json.dumps([match]))
        self.assertFalse(result.complete)
        self.assertEqual(result.manifest["prs"][0]["errors"][0]["stage"], "metadata")

    async def test_missing_local_repository_does_not_clone(self):
        self.config.repositories["repo"] = str(self.root / "missing")
        result = await self.prepare()
        self.assertFalse(result.complete)
        self.assertFalse(any("clone" in command for command in self.commands))

    async def test_genuine_empty_diff_is_distinct_from_failure(self):
        self.raw[1] = snapshot(self.base, self.base)
        result = await self.prepare()
        self.assertTrue(result.complete)
        entry = result.manifest["prs"][0]
        self.assertEqual(entry["changed_file_count"], 0)
        self.assertEqual(entry["diff_bytes"], 0)

    async def test_distinct_repositories_keep_separate_verified_artifacts(self):
        second = self.root / "other"
        subprocess.check_call(["git", "clone", str(self.repo), str(second)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(second, "remote", "set-url", "origin", "https://org.visualstudio.com/project/_git/other")
        self.config.repositories["other"] = str(second)
        self.raw[2] = snapshot(self.source, self.target, 2)
        self.raw[2]["repository"].update({"name": "other", "id": "33333333-3333-3333-3333-333333333333"})
        matches = json.loads(self.matches((1, 2)))
        matches[1]["repo"] = "other"
        result = await self.prepare(json.dumps(matches))
        self.assertTrue(result.complete, result.manifest)
        self.assertEqual([entry["metadata"]["repository"]["name"] for entry in result.manifest["prs"]], ["repo", "other"])
        self.assertEqual(len({entry["artifacts"]["diff"] for entry in result.manifest["prs"]}), 2)

    async def test_full_patch_retains_rename_and_binary_evidence(self):
        clean = self.root / "clean"
        subprocess.check_call(["git", "clone", str(self.repo), str(clean)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(clean, "switch", "-c", "binary-change", self.base)
        git(clean, "mv", "feature.txt", "renamed.txt")
        (clean / "asset.bin").write_bytes(b"\x00\x01\xff" * 100)
        git(clean, "add", ".")
        git(clean, "commit", "-m", "binary and rename")
        git(clean, "remote", "set-url", "origin", "https://org.visualstudio.com/project/_git/repo")
        self.config.repositories["repo"] = str(clean)
        self.raw[1] = snapshot(git(clean, "rev-parse", "HEAD"), self.base)
        result = await self.prepare()
        self.assertTrue(result.complete, result.manifest)
        entry = result.manifest["prs"][0]
        patch_bytes = (result.root / entry["artifacts"]["diff"]).read_bytes()
        self.assertIn(b"GIT binary patch", patch_bytes)
        self.assertIn(b"rename from feature.txt", patch_bytes)
        files = json.loads((result.root / entry["artifacts"]["files"]).read_text())
        self.assertIn({"status": "R100", "path": "renamed.txt", "old_path": "feature.txt"}, files)

    async def test_shallow_repository_is_automatically_unshallowed_before_diff(self):
        shallow = self.root / "shallow"
        subprocess.check_call(["git", "clone", "--depth", "1", self.repo.as_uri(), str(shallow)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(shallow, "remote", "set-url", "origin", "https://org.visualstudio.com/project/_git/repo")
        self.config.repositories["repo"] = str(shallow)
        (shallow / "feature.txt").write_text("developer's uncommitted work\n")
        head, status = git(shallow, "rev-parse", "HEAD"), git(shallow, "status", "--porcelain")
        result = await self.prepare()
        self.assertTrue(result.complete, result.manifest)
        self.assertEqual(git(shallow, "rev-parse", "--is-shallow-repository"), "false")
        self.assertEqual(git(shallow, "rev-parse", "HEAD"), head)
        self.assertEqual(git(shallow, "status", "--porcelain"), status)
        entry = result.manifest["prs"][0]
        self.assertTrue(entry["history_fetch"]["unshallow"])
        self.assertEqual(entry["merge_base"], self.base)
        patch_text = (result.root / entry["artifacts"]["diff"]).read_text()
        self.assertIn("+after", patch_text)
        self.assertNotIn("target-only", patch_text)
        self.assertNotIn("developer's", patch_text)
        fetches = [command for command in self.commands if "fetch" in command]
        self.assertEqual(len(fetches), 1)
        self.assertIn("--unshallow", fetches[0])

    async def test_full_fetch_includes_all_origin_branches_tags_and_preserves_fetch_head(self):
        git(self.offline_origin, "tag", "fixture-tag", self.source)
        git(self.offline_origin, "branch", "extra-branch", self.base)
        git(self.repo, "remote", "add", "untrusted-extra", "https://evil.invalid/not-used")
        fetch_head = self.repo / ".git" / "FETCH_HEAD"
        fetch_head.write_text("developer fetch state\n")
        result = await self.prepare()
        self.assertTrue(result.complete, result.manifest)
        self.assertEqual(git(self.repo, "rev-parse", "refs/tags/fixture-tag"), self.source)
        self.assertEqual(git(self.repo, "rev-parse", "refs/remotes/origin/extra-branch"), self.base)
        self.assertEqual(fetch_head.read_text(), "developer fetch state\n")
        fetches = [command for command in self.commands if "fetch" in command]
        self.assertEqual(len(fetches), 1)
        self.assertNotIn("--all", fetches[0])
        self.assertNotIn("untrusted-extra", fetches[0])

    async def test_shallow_recovery_is_bounded_when_full_fetch_does_not_repair_history(self):
        shallow = self.root / "shallow"
        subprocess.check_call(["git", "clone", "--depth", "1", self.repo.as_uri(), str(shallow)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(shallow, "remote", "set-url", "origin", "https://org.visualstudio.com/project/_git/repo")
        self.config.repositories["repo"] = str(shallow)
        fetches = []

        async def no_history_change(argv, cwd, timeout):
            if "fetch" in argv:
                fetches.append(argv)
                return b""
            return await self.commands_offline(argv, cwd, timeout)

        with patch("scheduler.pr_context._run", side_effect=no_history_change):
            original = await prepare_pr_context(self.config, self.matches())
            self.assertTrue(original.recovery_eligible)
            repaired = await recover_pr_context(self.config, original)
            with self.assertRaisesRegex(PreparationError, "NOT_ELIGIBLE"):
                await recover_pr_context(self.config, repaired)
        self.assertFalse(repaired.complete)
        self.assertEqual(len(fetches), 2)
        self.assertEqual(repaired.manifest["prs"][0]["history_fetch"]["status"], "failed")
        self.assertNotIn("diff_bytes", repaired.manifest["prs"][0])

    async def test_full_fetch_tag_conflict_stops_without_overwriting_developer_tag(self):
        git(self.offline_origin, "tag", "developer-tag", self.source)
        git(self.repo, "tag", "developer-tag", self.base)
        result = await self.prepare()
        self.assertFalse(result.complete)
        self.assertFalse(result.recovery_eligible)
        self.assertEqual(git(self.repo, "rev-parse", "refs/tags/developer-tag"), self.base)
        fetches = [command for command in self.commands if "fetch" in command]
        self.assertEqual(len(fetches), 1)
        self.assertNotIn("--force", fetches[0])

    async def test_end_to_end_shallow_recovery_rebuilds_packet_and_rechecks_before_actions(self):
        shallow = self.root / "shallow"
        subprocess.check_call(["git", "clone", "--depth", "1", self.repo.as_uri(), str(shallow)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git(shallow, "remote", "set-url", "origin", "https://org.visualstudio.com/project/_git/repo")
        self.config.repositories["repo"] = str(shallow)
        self.raw[2] = snapshot(self.source, self.base, 2, "refs/heads/module/feature/v1.13.0")
        fetches = 0

        async def late_history(argv, cwd, timeout):
            nonlocal fetches
            if "fetch" in argv:
                fetches += 1
                if fetches == 1:
                    return b""
            return await self.commands_offline(argv, cwd, timeout)

        client = FakeClient(self.root / "action.flock", [
            response("review supplemented; all passed"), response("recovered full history reviewed; passed"), response("verified actions"),
        ])
        with (
            patch("scheduler.pr_context._run", side_effect=late_history),
            patch("scheduler.inline_executor.create_agent_client", return_value=client),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = await run_inline_task(
                "review", self.root, backend="opencode", action_prompt="actions", action_lock_file=self.root / "action.flock",
                pr_context=self.config, pr_matches_json=self.matches((1, 2)),
            )
        self.assertTrue(result["success"], result)
        self.assertTrue(result["pr_context_recovery_attempted"])
        self.assertEqual(len(client.prompts), 3)
        self.assertIn("pr_context_recovery: completed", client.prompts[1])
        self.assertNotIn("python_action_lock: held", client.prompts[1])
        self.assertTrue(client.disconnected_under_lock)
        packet = json.loads((Path(result["pr_context_dir"]) / "manifest.json").read_text())
        self.assertEqual(packet["status"], "complete")
        self.assertEqual(len(packet["prs"]), 2)
        self.assertEqual(json.loads((Path(packet["recovered_from"]) / "manifest.json").read_text())["status"], "incomplete")

    async def test_missing_merge_base_is_not_an_empty_diff(self):
        git(self.repo, "checkout", "--orphan", "disconnected")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "disconnected root")
        self.raw[1] = snapshot(git(self.repo, "rev-parse", "HEAD"), self.base)
        result = await self.prepare()
        self.assertFalse(result.complete)
        self.assertEqual(result.manifest["prs"][0]["errors"][0]["stage"], "diff")
        self.assertNotIn("diff_bytes", result.manifest["prs"][0])

    async def test_cancelled_preparation_drains_collectors_and_records_incomplete(self):
        self.raw[2] = snapshot(self.source, self.target, 2)
        active, cancelled = set(), set()
        ready = asyncio.Event()

        async def waiting_command(argv, cwd, timeout):
            identity = argv[argv.index("--id") + 1]
            active.add(identity)
            if len(active) == 2:
                ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.add(identity)

        with patch("scheduler.pr_context._run", side_effect=waiting_command):
            task = asyncio.create_task(prepare_pr_context(self.config, self.matches((1, 2))))
            await asyncio.wait_for(ready.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(cancelled, active)
        folders = list(Path(self.config.output_dir).glob("batch-*"))
        self.assertEqual(len(folders), 1)
        manifest = json.loads((folders[0] / "manifest.json").read_text())
        self.assertTrue(manifest["interrupted"])
        self.assertEqual(manifest["status"], "incomplete")
        self.assertEqual(len(manifest["prs"]), 2)

    async def test_missing_structured_input_cannot_run_a_manual_schedule(self):
        for value in (None, "[]", "not-json", "{}"):
            with self.subTest(value=value), self.assertRaises(PreparationError):
                await prepare_pr_context(self.config, value)


class PreparationRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def test_large_output_is_complete_and_error_diagnostics_hide_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = await _run([sys.executable, "-c", "print('x' * 70000)"], Path(tmp), 5)
            self.assertEqual(len(output), 70001)
            with self.assertRaises(PreparationError) as failure:
                await _run([sys.executable, "-c", "import sys; print('fixture-secret', file=sys.stderr); sys.exit(2)"], Path(tmp), 5)
            self.assertEqual(str(failure.exception), "command_failed_exit_2")

    async def test_output_limit_marks_failure_instead_of_truncating(self):
        with tempfile.TemporaryDirectory() as tmp, patch("scheduler.pr_context.MAX_OUTPUT_BYTES", 1024):
            with self.assertRaisesRegex(PreparationError, "not_truncated"):
                await _run([sys.executable, "-c", "print('x' * 20000)"], Path(tmp), 5)

    async def test_success_does_not_signal_an_already_finished_process_group(self):
        with tempfile.TemporaryDirectory() as tmp, patch("scheduler.pr_context.os.killpg") as signal_group:
            await _run([sys.executable, "-c", "print('ok')"], Path(tmp), 5)
        signal_group.assert_not_called()

    async def test_timeout_stops_subprocess(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            code = "import os,sys,time; from pathlib import Path; Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)"
            with self.assertRaisesRegex(PreparationError, "command_timeout"):
                await _run([sys.executable, "-c", code, str(root / "pid")], root, 0.2)
            pid = int((root / "pid").read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    async def test_failure_cancels_and_drains_sibling_collectors(self):
        cancelled = asyncio.Event()

        async def wait():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def fail():
            await asyncio.sleep(0.01)
            raise PreparationError("fixture failure")

        with self.assertRaises(PreparationError):
            await _parallel(wait(), fail())
        self.assertTrue(cancelled.is_set())


class PreparedContextIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def timeout_packet(self, root):
        return PreparedPRContext(root, {
            "status": "incomplete", "organization": "https://dev.azure.com/org/", "project": "project",
            "batch": {"message_id": "one", "chat_id": "chat"},
            "prs": [{"requested": {"org": "org", "project": "project", "repo": "repo", "pr_id": 1},
                     "status": "incomplete", "errors": [{"stage": "metadata", "code": "command_timeout"}]}],
        })

    async def run_recovery(self, root, client, repaired, **kwargs):
        original = self.timeout_packet(root / "original")
        with (
            patch("scheduler.inline_executor.prepare_pr_context", return_value=original),
            patch("scheduler.inline_executor.recover_pr_context", return_value=repaired) as recover,
            patch("scheduler.inline_executor.create_agent_client", return_value=client),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = await run_inline_task(
                "review", root, backend="opencode", action_prompt="actions", action_lock_file=root / "action.flock",
                pr_context=object(), pr_matches_json="fixture", **kwargs,
            )
        return result, recover

    async def test_successful_recovery_requires_new_read_only_review_before_locked_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repaired = PreparedPRContext(root / "repaired", {"status": "complete"})
            client = FakeClient(root / "action.flock", [
                response("Agent Error: incomplete PR input"), response("new commit reviewed; all passed"), response("actions verified"),
            ])
            result, recover = await self.run_recovery(root, client, repaired)
            self.assertTrue(result["success"], result)
            self.assertTrue(result["pr_context_recovery_attempted"])
            self.assertEqual(result["pr_context_dir"], str(repaired.root))
            self.assertEqual(result["session_id"], client.session_id)
            self.assertEqual(len(client.prompts), 3)
            self.assertIn("pr_context_recovery: completed", client.prompts[1])
            self.assertIn(str(repaired.root), client.prompts[1])
            self.assertNotIn("python_action_lock: held", client.prompts[1])
            self.assertIn("python_action_lock: held", client.prompts[2])
            self.assertEqual(result["turns_used"], 3)
            self.assertTrue(client.disconnected_under_lock)
            recover.assert_awaited_once()

    async def test_real_opencode_jsonl_parser_recovers_textual_error_in_same_session(self):
        # A completed model answer beginning with Agent Error is not a CLI/
        # provider failure. Exercise the real JSONL + RESULT parser, not just
        # synthetic AgentEvents, without starting a model or external CLI.
        class ParsedClient(FakeClient):
            async def receive_events(self):
                parser = OpenCodeAgentClient(project_dir="/tmp", resume_session_id=self.session_id)
                stream = asyncio.StreamReader()
                events = [
                    {"type": "step_start", "sessionID": self.session_id},
                    {"type": "text", "part": {"text": self.phases[len(self.prompts) - 1]}},
                    {"type": "step_finish", "part": {"reason": "stop"}},
                ]
                stream.feed_data(b"\n".join(json.dumps(event).encode() for event in events) + b"\n")
                stream.feed_eof()
                parser._process = SimpleNamespace(stdout=stream, wait=AsyncMock(return_value=0))
                async for event in parser.receive_events():
                    yield event

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            client = ParsedClient(root / "action.flock", [
                "Agent Error: PR_CONTEXT_INCOMPLETE; standalone feature metadata timed out",
                "recovered feature independently reviewed; all passed",
                "actions verified",
            ])
            repaired = PreparedPRContext(root / "repaired", {"status": "complete"})
            result, recover = await self.run_recovery(root, client, repaired)
            self.assertTrue(result["success"], result)
            recover.assert_awaited_once()
            self.assertEqual(len(client.prompts), 3)
            self.assertEqual(result["session_id"], client.session_id)
            self.assertEqual(result["response_text"], "actions verified")
            self.assertTrue(client.disconnected_under_lock)

    async def test_recovery_failure_preserves_review_and_never_starts_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            client = FakeClient(root / "action.flock", [response("all PRs passed")])
            repaired = self.timeout_packet(root / "repaired")
            repaired.manifest["recovered_from"] = str(root / "original")
            result, recover = await self.run_recovery(root, client, repaired)
            self.assertFalse(result["success"])
            self.assertIn("recovery exhausted", result["error"])
            self.assertIn("all PRs passed", result["response_text"])
            self.assertEqual(len(client.prompts), 1)
            self.assertFalse((root / "action.flock").exists())
            recover.assert_awaited_once()

    async def test_supplemental_review_error_or_incomplete_stream_blocks_actions(self):
        for incomplete, second in ((False, response("Agent Error: incompatible new commit")), (True, response("still reviewing", finished=False))):
            with self.subTest(second=second), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                client = FakeClient(root / "action.flock", [response("all passed"), second] + ([second] if incomplete else []))
                repaired = PreparedPRContext(root / "repaired", {"status": "complete"})
                result, _ = await self.run_recovery(root, client, repaired)
                self.assertFalse(result["success"])
                self.assertEqual(len(client.prompts), 3 if incomplete else 2)
                self.assertFalse((root / "action.flock").exists())

    async def test_provider_error_does_not_trigger_context_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            client = FakeClient(root / "action.flock", [response("partial review", error="provider failed")])
            repaired = PreparedPRContext(root / "repaired", {"status": "complete"})
            result, recover = await self.run_recovery(root, client, repaired)
            self.assertFalse(result["success"])
            self.assertEqual(result["error"], "provider failed")
            self.assertEqual(len(client.prompts), 1)
            recover.assert_not_awaited()

    async def test_busy_action_lock_after_recovery_still_blocks_all_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            client = FakeClient(root / "action.flock", [response("all passed"), response("verified review")])
            repaired = PreparedPRContext(root / "repaired", {"status": "complete"})
            with action_lock(root / "action.flock"):
                result, _ = await self.run_recovery(root, client, repaired, action_wait_seconds=0)
            self.assertFalse(result["success"])
            self.assertIn("ACTION_PENDING", result["error"])
            self.assertEqual(len(client.prompts), 2)

    async def test_cancellation_during_recovery_never_sends_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            client = FakeClient(root / "action.flock", [response("all passed")])
            started = asyncio.Event()
            cancelled = asyncio.Event()

            async def recover(*args):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

            with (
                patch("scheduler.inline_executor.prepare_pr_context", return_value=self.timeout_packet(root)),
                patch("scheduler.inline_executor.recover_pr_context", side_effect=recover),
                patch("scheduler.inline_executor.create_agent_client", return_value=client),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                task = asyncio.create_task(run_inline_task(
                    "review", root, backend="opencode", action_prompt="actions", action_lock_file=root / "action.flock",
                    pr_context=object(), pr_matches_json="fixture",
                ))
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertTrue(cancelled.is_set())
            self.assertEqual(len(client.prompts), 1)
            self.assertFalse((root / "action.flock").exists())

    async def exercise(self, complete):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            prepared = PreparedPRContext(root, {"status": "complete" if complete else "incomplete"})
            client = FakeClient(root / "action.flock", [response("review done"), response("actions verified")])
            order = []

            async def prepare(*args):
                order.append("prepare")
                return prepared

            def factory(*args, **kwargs):
                order.append("create_model")
                return client

            with (
                patch("scheduler.inline_executor.prepare_pr_context", side_effect=prepare) as collect,
                patch("scheduler.inline_executor.create_agent_client", side_effect=factory),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                result = await run_inline_task(
                    "review", root, backend="opencode", action_prompt="actions", action_lock_file=root / "action.flock",
                    pr_context=object(), pr_matches_json="fixture batch", batch_metadata={"message_id": "message-1"},
                )
            self.assertEqual(order, ["prepare", "create_model"])
            self.assertEqual(collect.call_args.args[1], "fixture batch")
            self.assertIn("pr_context_manifest:", client.prompts[0])
            self.assertEqual(result["pr_context_dir"], str(root))
            return result, client.prompts

    async def test_prepared_inputs_precede_model_creation_and_same_session_actions(self):
        result, prompts = await self.exercise(True)
        self.assertTrue(result["success"])
        self.assertEqual(len(prompts), 2)

    async def test_model_prose_cannot_override_failed_preparation(self):
        result, prompts = await self.exercise(False)
        self.assertFalse(result["success"])
        self.assertEqual(len(prompts), 1)
        self.assertIn("PR_CONTEXT_INCOMPLETE", result["error"])

    async def test_invalid_batch_stops_before_model_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            config = PRContextConfig("https://dev.azure.com/org/", "project", {"repo": str(root)}, str(root / "packets"))
            with patch("scheduler.inline_executor.create_agent_client") as factory, contextlib.redirect_stdout(io.StringIO()):
                result = await run_inline_task("review", root, pr_context=config)
            self.assertFalse(result["success"])
            self.assertIn("NEED_VALID_PR_BATCH_INPUT", result["error"])
            factory.assert_not_called()

    async def test_prepared_task_without_action_phase_has_review_only_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            prepared = PreparedPRContext(root, {"status": "complete"})
            client = FakeClient(root / "unused.flock", [response("review only")])
            with (
                patch("scheduler.inline_executor.prepare_pr_context", return_value=prepared),
                patch("scheduler.inline_executor.create_agent_client", return_value=client),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                result = await run_inline_task("review", root, backend="opencode", pr_context=object())
            self.assertTrue(result["success"])
            self.assertEqual(len(client.prompts), 1)
            self.assertIn("review_execution_phase: review_only", client.prompts[0])
            self.assertNotIn("python_action_lock: held", client.prompts[0])


class PRContextValidationTests(unittest.TestCase):
    def config(self):
        return PRContextConfig("https://dev.azure.com/org/", "project", {"repo": "/tmp/repo"}, "/tmp/packets")

    def test_rejects_untrusted_config_paths_and_hosts(self):
        for field, value in (("organization", "https://evil.invalid/org"), ("organization", "https://token@dev.azure.com/org/"),
                             ("output_dir", "relative"), ("max_concurrency", 0), ("max_concurrency", True),
                             ("repositories", {"../escape": "/tmp/repo"}), ("repositories", {"repo": "relative"})):
            config = self.config()
            setattr(config, field, value)
            with self.subTest(field=field, value=value), self.assertRaises((ValueError, TypeError)):
                validate_config(config)

    def test_two_names_cannot_alias_the_same_clone(self):
        config = self.config()
        config.repositories = {"repo": "/tmp/repo", "other": "/tmp/other/../repo"}
        with self.assertRaisesRegex(ValueError, "distinct local path"):
            validate_config(config)

    def test_target_classification_uses_exact_segments_not_fixed_versions_or_pairing(self):
        for ref, expected in (
            ("refs/heads/dev", "dev"),
            ("refs/heads/feature/story/version", "feature"),
            ("refs/heads/feature/story", "feature"),
            ("refs/heads/module/feature/v1.13.0", "feature"),
            ("refs/heads/another-domain/feature/anything", "feature"),
            ("refs/heads/main", "other"), ("refs/heads/uat", "other"),
            ("refs/heads/release/1.12.0", "other"),
            ("refs/heads/feature", "other"), ("refs/heads/feature/", "other"),
            ("refs/heads/features/story", "other"),
            ("refs/heads/feature//story", "other"),
            ("refs/tags/feature/story", "other"),
        ):
            with self.subTest(ref=ref):
                self.assertEqual(_target_branch_kind(ref), expected)

    def test_remote_identity_supports_azure_https_and_ssh_without_exporting_userinfo(self):
        for value in ("https://org.visualstudio.com/project/_git/repo", "https://user@dev.azure.com/org/project/_git/repo",
                      "git@ssh.dev.azure.com:v3/org/project/repo", "ssh://git@ssh.dev.azure.com/v3/org/project/repo"):
            self.assertEqual(_remote_identity(value), ("org", "project", "repo"))
        with self.assertRaises(PreparationError):
            _remote_identity("https://user:secret@dev.azure.com/org/project/_git/repo")

    def test_metadata_identity_and_snapshot_are_required(self):
        raw = snapshot("a" * 40, "b" * 40)
        requested = {"repo": "repo", "project": "project", "pr_id": 1}
        for field, value in (("pullRequestId", 2), ("lastMergeSourceCommit", None), ("sourceRefName", "dev")):
            bad = copy.deepcopy(raw)
            bad[field] = value
            with self.subTest(field=field), self.assertRaises(PreparationError):
                _metadata(bad, requested, self.config())

    def test_file_index_handles_renames_and_special_names_as_data(self):
        files = _changed_files(b"R100\0old name\0new name\0M\0line\nname\0")
        self.assertEqual(files[0], {"status": "R100", "path": "new name", "old_path": "old name"})
        self.assertEqual(files[1]["path"], "line\nname")

    def test_loader_preserves_repository_mapping_and_model_limits(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        configs = []
        for name in ("frontend", "backend"):
            schedule = review_schedule(root, name)
            self.assertIsNotNone(schedule.task.pr_context)
            self.assertEqual(schedule.timeout_minutes, 30)
            self.assertEqual(schedule.task.model, MODEL)
            self.assertEqual(schedule.retry.max_retries, 0)
            self.assertEqual(schedule.task.pr_context.repositories["web"], str(root / "web"))
            configs.append(schedule.task.pr_context)
        self.assertEqual(configs[0], configs[1])
        with self.assertRaises(ValueError):
            parse_task_ref({"task": {"type": "inline", "prompt": "review", "pr_context": {"bogus": True}}})


if __name__ == "__main__":
    unittest.main()
