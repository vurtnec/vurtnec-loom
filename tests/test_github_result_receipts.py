"""Offline result/timeout/restart tests: never access a real GitHub PR."""

import asyncio
import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from scheduler.github_result_receipts import GitHubResultReceipts
from scheduler.schedule_loader import parse_task_ref
from scheduler.runner import TaskRunner
from tests.review_fixture import REPOSITORY as REPO, review_schedule


SHA = "a" * 40
ACCOUNT = "company"


class ReceiptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.schedule = SimpleNamespace(
            name="example", timeout_minutes=30,
            task=SimpleNamespace(action_lock_file=str(Path(self.tmp.name).resolve() / "action.flock"),
                                 project_dir=self.tmp.name, github_account=ACCOUNT),
            trigger=SimpleNamespace(allowed_repositories=[REPO]),
        )
        self.enterContext(patch("scheduler.github_result_receipts.receipt_policy",
                                return_value=("fixture-review", {REPO})))
        self.tracker = GitHubResultReceipts(self.schedule)
        self.assertEqual(self.tracker.marker, "<!-- fixture-review:receipt -->")
        self.trigger = {"matches_json": json.dumps([
            {"provider": "github", "repository": REPO, "pr_id": "84"}])}
        self.pr = {"state": "open", "draft": False, "head": {"sha": SHA}}
        self.comments, self.reviews, self.writes = [], [], []
        self.identity = patch("scheduler.github_result_receipts.github_environment", AsyncMock(return_value={"PATH": "test"}))
        self.identity.start()
        self.addCleanup(self.identity.stop)
        self.tracker._api = AsyncMock(side_effect=self.api)

    def comment(self, body, number=1, author=ACCOUNT):
        return {"id": number, "user": {"login": author}, "body": body,
                "html_url": f"https://github.com/{REPO}/pull/84#issuecomment-{number}"}

    async def api(self, env, endpoint, method="GET", body=None, paginate=False):
        if method != "GET":
            self.writes.append((method, endpoint, body))
            if method == "PATCH":
                item = next(c for c in self.comments if str(c["id"]) == endpoint.split("/")[-1])
                item["body"] = body["body"]
            else:
                item = self.comment(body["body"], len(self.comments) + 1)
                self.comments.append(item)
            return copy.deepcopy(item)
        if endpoint.endswith("/reviews"):
            return copy.deepcopy(self.reviews)
        if "/issues/comments/" in endpoint:
            return copy.deepcopy(next(c for c in self.comments if str(c["id"]) == endpoint.split("/")[-1]))
        if endpoint.endswith("/comments"):
            return copy.deepcopy(self.comments)
        return copy.deepcopy(self.pr)

    def approval(self, sha=SHA, state="APPROVED"):
        return {"id": 3, "user": {"login": ACCOUNT}, "commit_id": sha,
                "state": state, "html_url": "https://github.com/review/3"}

    async def test_silent_success_gets_incomplete_comment_not_approval(self):
        path = self.tracker.begin(self.trigger)
        self.assertFalse(await self.tracker.finish(path, True, None))
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0][0], "POST")
        self.assertIn("AI 审查未完成", self.comments[0]["body"])
        self.assertIn(self.tracker.marker, self.comments[0]["body"])
        self.assertEqual(json.loads(path.read_text())["targets"][0]["state"], "incomplete")

    async def test_timeout_redacts_error_and_deduplicates(self):
        path = self.tracker.begin(self.trigger)
        await self.tracker.finish(path, False, "Task timed out: secret-token")
        self.assertIn("超过任务时限", self.comments[0]["body"])
        self.assertNotIn("secret-token", path.read_text() + self.comments[0]["body"])
        await self.tracker.finish(path, False, "Task timed out")
        self.assertEqual(len(self.writes), 1)

    async def test_current_approval_or_issue_comment_needs_no_fallback(self):
        for mode in ("approve", "request_changes", "comment"):
            with self.subTest(mode=mode):
                self.comments, self.reviews, self.writes = [], [], []
                if mode == "comment":
                    self.comments = [self.comment(f"P2 issue <!-- fixture-review:head={SHA} -->")]
                else:
                    self.reviews = [self.approval(state="APPROVED" if mode == "approve" else "CHANGES_REQUESTED")]
                self.assertTrue(await self.tracker.finish(self.tracker.begin(self.trigger), True, None))
                self.assertEqual(self.writes, [])

    async def test_empty_approval_body_is_visible_without_extra_comment(self):
        for body in (None, ""):
            with self.subTest(body=body):
                self.reviews = [{**self.approval(), "body": body}]
                path = self.tracker.begin(self.trigger)
                self.assertTrue(await self.tracker.finish(path, True, None))
                self.assertEqual(json.loads(path.read_text())["targets"][0]["state"], "visible")
                self.assertEqual(self.writes, [])

    async def test_old_head_other_author_and_dismissed_reviews_do_not_count(self):
        self.reviews = [self.approval("b" * 40), self.approval(state="DISMISSED")]
        self.comments = [self.comment(f"<!-- fixture-review:head={SHA} -->", author="someone")]
        self.assertFalse(await self.tracker.finish(self.tracker.begin(self.trigger), True, None))
        self.assertEqual(len(self.writes), 1)

    async def test_model_status_prevents_duplicate_fallback(self):
        self.comments = [self.comment(f"AI 审查未完成：缺接口契约 <!-- fixture-review:status={SHA} -->")]
        self.assertFalse(await self.tracker.finish(self.tracker.begin(self.trigger), True, None))
        self.assertEqual(self.writes, [])

    async def test_later_success_updates_previous_failure_receipt(self):
        await self.tracker.finish(self.tracker.begin(self.trigger), False, "error")
        self.reviews = [self.approval()]
        self.assertTrue(await self.tracker.finish(self.tracker.begin(self.trigger), True, None))
        self.assertEqual([w[0] for w in self.writes], ["POST", "PATCH"])
        self.assertNotIn("AI 审查未完成", self.comments[0]["body"])

    async def test_closed_draft_no_write(self):
        for status in ({"state": "closed"}, {"draft": True}):
            self.pr.update(state="open", draft=False)
            self.pr.update(status)
            self.assertTrue(await self.tracker.finish(self.tracker.begin(self.trigger), False, "error"))
        self.assertEqual(self.writes, [])

    async def test_network_failure_is_persisted_and_bounded(self):
        self.tracker._api.side_effect = RuntimeError("secret raw response")
        path = self.tracker.begin(self.trigger)
        await self.tracker.finish(path, False, "error")
        await self.tracker.deliver(path)
        await self.tracker.deliver(path)
        await self.tracker.deliver(path)
        self.assertEqual(self.tracker._api.await_count, 3)
        data = json.loads(path.read_text())
        self.assertEqual(data["targets"][0]["state"], "delivery_failed")
        self.assertNotIn("secret", path.read_text())

    async def test_ambiguous_post_is_read_before_retry(self):
        path = self.tracker.begin(self.trigger)
        async def ambiguous(*args, **kwargs):
            result = await self.api(*args, **kwargs)
            if kwargs.get("method") == "POST":
                raise TimeoutError()
            return result
        self.tracker._api.side_effect = ambiguous
        await self.tracker.finish(path, False, "error")
        await self.tracker.deliver(path)
        self.assertEqual([w[0] for w in self.writes], ["POST"])
        self.assertEqual(json.loads(path.read_text())["targets"][0]["state"], "incomplete")

    async def test_restart_recovers_interrupted_run(self):
        path = self.tracker.begin(self.trigger)
        data = json.loads(path.read_text())
        data["next_attempt"] = 0
        self.tracker._save(path, data)
        restarted = GitHubResultReceipts(self.schedule)
        restarted._api = self.tracker._api
        await restarted.retry_pending()
        self.assertIn("上次任务被中断", self.comments[0]["body"])

    async def test_newer_receipt_not_overwritten_by_delayed_old_run(self):
        older = self.tracker.begin(self.trigger)
        await self.tracker.finish(self.tracker.begin(self.trigger), False, "error")
        self.assertTrue(await self.tracker.finish(older, False, "error"))
        self.assertEqual(len(self.writes), 1)

    async def test_identity_failure_never_calls_api(self):
        with patch("scheduler.github_result_receipts.github_environment", AsyncMock(side_effect=RuntimeError("wrong account"))):
            await self.tracker.finish(self.tracker.begin(self.trigger), False, "error")
        self.tracker._api.assert_not_awaited()

    async def test_head_change_before_comment_defers_without_writing(self):
        reads = 0
        async def changed(*args, **kwargs):
            nonlocal reads
            result = await self.api(*args, **kwargs)
            if args[1].endswith("/pulls/84"):
                reads += 1
                if reads == 2:
                    result["head"]["sha"] = "b" * 40
            return result
        self.tracker._api.side_effect = changed
        path = self.tracker.begin(self.trigger)
        self.assertFalse(await self.tracker.finish(path, True, None))
        self.assertEqual(self.writes, [])
        self.assertEqual(json.loads(path.read_text())["targets"][0]["state"], "pending")

    async def test_failed_patch_of_old_receipt_remains_retryable(self):
        await self.tracker.finish(self.tracker.begin(self.trigger), False, "error")
        self.reviews = [self.approval()]
        async def fail_patch(*args, **kwargs):
            if kwargs.get("method") == "PATCH":
                raise TimeoutError()
            return await self.api(*args, **kwargs)
        self.tracker._api.side_effect = fail_patch
        path = self.tracker.begin(self.trigger)
        self.assertFalse(await self.tracker.finish(path, True, None))
        self.assertEqual(json.loads(path.read_text())["targets"][0]["state"], "pending")
        self.tracker._api.side_effect = self.api
        self.assertTrue(await self.tracker.deliver(path))

    async def test_lock_busy_defers_without_api_writes(self):
        from scheduler.action_lock import action_lock
        path = self.tracker.begin(self.trigger)
        with action_lock(Path(self.schedule.task.action_lock_file)):
            self.assertFalse(await self.tracker.finish(path, False, "error"))
        self.tracker._api.assert_not_awaited()

    async def test_failed_readback_is_not_claimed_delivered(self):
        async def wrong_readback(*args, **kwargs):
            result = await self.api(*args, **kwargs)
            if "/issues/comments/" in args[1] and kwargs.get("method", "GET") == "GET":
                result["body"] = "unexpected"
            return result
        self.tracker._api.side_effect = wrong_readback
        path = self.tracker.begin(self.trigger)
        self.assertFalse(await self.tracker.finish(path, False, "error"))
        self.assertEqual(json.loads(path.read_text())["targets"][0]["state"], "pending")

    async def test_scope_and_empty_targets_rejected_before_run(self):
        for raw in ([], [{"provider": "github", "repository": "other/repo", "pr_id": "1"}],
                    [{"provider": "github", "repository": REPO, "pr_id": "../1"}]):
            with self.assertRaises(ValueError):
                self.tracker.begin({"matches_json": json.dumps(raw)})

    async def test_all_prs_get_individual_result(self):
        raw = json.loads(self.trigger["matches_json"])
        raw.append({**raw[0], "pr_id": "85"})
        # Fake endpoint shares comments; first gives visible approval, second no review.
        async def per_pr(*args, **kwargs):
            endpoint = args[1]
            if endpoint.endswith("84/reviews"):
                return [self.approval()]
            return await self.api(*args, **kwargs)
        self.tracker._api.side_effect = per_pr
        path = self.tracker.begin({"matches_json": json.dumps(raw)})
        self.assertFalse(await self.tracker.finish(path, True, None))
        self.assertEqual([t["state"] for t in json.loads(path.read_text())["targets"]], ["visible", "incomplete"])


class RunnerReceiptTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.runner = TaskRunner(self.root, {}, Mock())

    async def test_timeout_runs_receipt_before_history_and_ack(self):
        schedule = review_schedule(self.root, github=True)
        self.runner._execute_inline = AsyncMock(side_effect=asyncio.TimeoutError)
        self.runner._send_notifications = AsyncMock()
        receipt = Mock()
        trigger = Mock()

        async def finish(*args):
            self.runner.execution_log.record_end.assert_not_called()
            trigger.finish.assert_not_called()
            return False

        receipt.finish = AsyncMock(side_effect=finish)
        with patch("scheduler.github_result_receipts.GitHubResultReceipts", return_value=receipt):
            await self.runner._execute_triggered_schedule(schedule, {}, trigger)
        trigger.finish.assert_called_once_with(False)
        receipt.finish.assert_awaited_once()
        self.assertIn("timed out", receipt.finish.call_args.args[2])
        self.assertFalse(self.runner.execution_log.record_end.call_args.kwargs["success"])

    async def test_cancellation_defers_durable_receipt(self):
        schedule = SimpleNamespace(task=SimpleNamespace(github_result_receipts=True))
        self.runner._execute_schedule_body = AsyncMock(side_effect=asyncio.CancelledError)
        receipt = Mock()
        with patch("scheduler.github_result_receipts.GitHubResultReceipts", return_value=receipt):
            with self.assertRaises(asyncio.CancelledError):
                await self.runner._execute_schedule(schedule, {})
        receipt.defer.assert_called_once_with(receipt.begin.return_value, "interrupted")

    async def test_silent_success_is_not_logged_as_success(self):
        schedule = review_schedule(self.root, github=True)
        self.runner._execute_inline = AsyncMock(return_value={"success": True, "response_text": "All passed; no actions."})
        self.runner._send_notifications = AsyncMock()
        receipt = Mock()
        receipt.finish = AsyncMock(return_value=False)
        with patch("scheduler.github_result_receipts.GitHubResultReceipts", return_value=receipt):
            self.assertFalse(await self.runner._execute_schedule(schedule, {}))
        self.assertFalse(self.runner.execution_log.record_end.call_args.kwargs["success"])

    async def test_unmanaged_schedule_has_no_receipt_side_effects(self):
        schedule = SimpleNamespace(task=SimpleNamespace(github_result_receipts=False))
        self.runner._execute_schedule_body = AsyncMock(return_value=True)
        with patch("scheduler.github_result_receipts.GitHubResultReceipts") as receipt:
            self.assertTrue(await self.runner._execute_schedule(schedule, {}))
        receipt.assert_not_called()

    def test_config_requires_company_identity_and_lock(self):
        with self.assertRaises(ValueError):
            parse_task_ref({"task": {"type": "inline", "prompt": "read", "github_result_receipts": True}})
