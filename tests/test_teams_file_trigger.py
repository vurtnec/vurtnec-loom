import asyncio
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from scheduler.models import ScheduleDefinition, TaskRef
from scheduler.runner import TaskRunner
from scheduler.schedule_loader import parse_trigger_config
from scheduler.trigger_engine import create_trigger, TriggerEngine
from scheduler.triggers.teams_file_trigger import (
    TeamsFileTrigger, extract_trigger_data, validate_message,
)


LEGACY = "https://org.visualstudio.com/Project/_git/service/pullrequest/123"
MODERN = "https://dev.azure.com/org/Project/_git/web/pullrequest/456"
GITHUB_REPOS = ["sample-org/web", "sample-org/web-portal"]
GITHUB = "https://github.com/sample-org/web-portal/pull/26"


def message(**changes):
    data = {
        "schema_version": 1, "source": "teams_workflow",
        "event_type": "teams.message.created", "workflow_run_id": "run-1",
        "captured_at": "2026-10-19T08:00:00Z", "chat_id": "chat-1",
        "chat_topic": "Code Review", "chat_type": "group", "message_id": "msg-1",
        "created_at": None, "sender_id": "developer", "sender_name": "Developer",
        "message_html": f'<p>Review <a href="{LEGACY}">PR</a></p>',
        "message_text": "",
    }
    data.update(changes)
    return data


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "AIReview"
        self.inbox = self.root / "inbox" / "frontend"
        self.inbox.mkdir(parents=True)
        self.config = {
            "type": "teams_file", "queue_root": str(self.root),
            "queue_name": "frontend", "queue_state_dir": str(Path(self.temp.name) / "state"),
            "allowed_chat_ids": ["chat-1"], "self_sender_ids": ["me"],
            "exclude_self": True,
        }
        self.clock = patch("scheduler.triggers.teams_file_trigger.time.monotonic", return_value=0)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.trigger = self.new_trigger()

    def new_trigger(self, **overrides):
        trigger = TeamsFileTrigger({**self.config, **overrides})
        self.addCleanup(trigger.finish, None)
        return trigger

    def write(self, data=None, name="event.json"):
        path = self.inbox / name
        path.write_text(json.dumps(data if data is not None else message()), encoding="utf-8-sig")
        return path

    def ready(self, trigger=None):
        trigger = trigger or self.trigger
        self.assertFalse(trigger.evaluate().fired)
        self.now.return_value += 30
        return trigger.evaluate()

    def archives(self, folder):
        return list((self.root / folder / "frontend").glob("*.json"))

    def test_success_ack_archives_and_duplicate_survives_restart(self):
        path = self.write()
        result = self.ready()
        self.assertTrue(result.fired)
        self.assertTrue(path.exists(), "do not archive before successful review")
        self.assertFalse(self.trigger.evaluate().fired)
        self.trigger.finish(True)
        self.assertFalse(path.exists())
        self.assertEqual(len(self.archives("processed")), 1)
        self.write(message(workflow_run_id="retry-run"), "duplicate.json")
        restarted = self.new_trigger()
        self.assertFalse(self.ready(restarted).fired)
        self.assertEqual(len(self.archives("processed/duplicates")), 1)

    def test_final_failure_does_not_automatically_repeat(self):
        self.write()
        self.assertTrue(self.ready().fired)
        self.trigger.finish(False)
        self.assertEqual(len(self.archives("failed")), 1)
        self.write(name="redelivery.json")
        self.assertFalse(self.ready(self.new_trigger()).fired)

    def test_quoted_reply_is_skipped_without_blocking_next_pr(self):
        self.write(message(
            message_html=f"<blockquote>{LEGACY}</blockquote><p>收到</p>",
            message_text=f"{LEGACY}\n收到",
        ), "a-quoted.json")
        self.write(message(message_id="new-message"), "b-new.json")
        result = self.ready()
        self.assertTrue(result.fired)
        self.assertEqual(result.trigger_data["message_id"], "new-message")
        skipped = self.archives("processed/skipped")
        self.assertEqual(len(skipped), 1)
        self.assertIn("<blockquote>", json.loads(skipped[0].read_text(encoding="utf-8-sig"))["message_html"])

    def test_interruption_retains_input_for_recovery(self):
        path = self.write()
        self.assertTrue(self.ready().fired)
        self.trigger.finish(None)
        self.assertTrue(path.exists())
        self.assertTrue(self.ready(self.new_trigger()).fired)

    def test_two_consumers_cannot_dispatch_same_inbox(self):
        self.write()
        self.assertTrue(self.ready().fired)
        second = self.new_trigger()
        self.assertFalse(second.evaluate().fired)
        self.trigger.finish(True)
        self.assertFalse(second.evaluate().fired)

    def test_partial_write_recovers_without_quarantine(self):
        path = self.inbox / "event.json"
        path.write_text('{"schema_version":')
        self.assertFalse(self.ready().fired)
        self.write()
        self.assertFalse(self.trigger.evaluate().fired)
        self.now.return_value += 30
        self.assertTrue(self.trigger.evaluate().fired)
        self.assertEqual(self.archives("failed/invalid"), [])

    def test_invalid_file_waits_two_minutes_and_does_not_block_valid_file(self):
        path = self.inbox / "a-invalid.json"
        path.write_text("{")
        self.write(name="b-valid.json")
        self.assertTrue(self.ready().fired)
        self.trigger.finish(True)
        self.now.return_value = 121
        self.assertFalse(self.trigger.evaluate().fired)
        self.assertEqual(len(self.archives("failed/invalid")), 1)

    def test_wrong_chat_and_missing_sender_fail_closed(self):
        self.write(message(chat_id="other"), "a.json")
        self.write(message(sender_id=""), "b.json")
        self.assertFalse(self.ready().fired)
        self.assertEqual(len(self.archives("failed/invalid")), 2)

    def test_self_and_no_pr_are_skipped_without_ai(self):
        self.write(message(sender_id="me"), "a.json")
        self.write(message(message_id="other", message_html="OK"), "b.json")
        self.assertFalse(self.ready().fired)
        self.assertEqual(len(self.archives("processed/skipped")), 2)

    def test_same_message_id_in_different_chats_is_not_duplicate(self):
        self.trigger = self.new_trigger(allowed_chat_ids=["chat-1", "chat-2"])
        self.write(name="a.json")
        self.write(message(chat_id="chat-2"), "b.json")
        self.assertTrue(self.ready().fired)
        self.trigger.finish(True)
        self.assertTrue(self.trigger.evaluate().fired)

    def test_receipt_prevents_replay_if_archive_failed(self):
        path = self.write()
        self.assertTrue(self.ready().fired)
        with patch.object(self.trigger, "_archive", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                self.trigger.finish(True)
        self.assertTrue(path.exists())
        self.assertFalse(self.ready(self.new_trigger()).fired)
        self.assertEqual(len(self.archives("processed/duplicates")), 1)

    def test_changed_input_is_not_moved_by_completion(self):
        path = self.write()
        self.assertTrue(self.ready().fired)
        self.write(message(message_id="replacement"))
        self.trigger.finish(True)
        self.assertTrue(path.exists())
        self.assertTrue(self.ready().fired)

    def test_symlinks_never_consumed_or_followed(self):
        outside = Path(self.temp.name) / "outside.json"
        outside.write_text(json.dumps(message()))
        (self.inbox / "link.json").symlink_to(outside)
        self.assertFalse(self.ready().fired)
        self.assertTrue(outside.exists())

    def test_oversized_input_is_quarantined(self):
        (self.inbox / "large.json").write_text("x" * (1024 * 1024 + 1))
        self.assertFalse(self.ready().fired)
        self.assertEqual(len(self.archives("failed/invalid")), 1)

    def test_receipt_failure_keeps_input_and_releases_lock(self):
        path = self.write()
        self.assertTrue(self.ready().fired)
        with patch.object(self.trigger, "_write_receipt", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.trigger.finish(True)
        self.assertTrue(path.exists())
        self.assertTrue(self.ready(self.new_trigger()).fired)

    def test_missing_inbox_is_not_created(self):
        trigger = self.new_trigger(queue_name="missing")
        self.assertFalse(trigger.evaluate().fired)
        self.assertFalse(trigger.inbox.exists())

    def test_poll_interval_and_debounce(self):
        trigger = self.new_trigger(poll_interval_seconds=30, debounce_seconds=10)
        self.write()
        self.assertFalse(trigger.evaluate().fired)
        self.now.return_value = 15
        self.assertFalse(trigger.evaluate().fired)
        self.now.return_value = 30
        self.assertTrue(trigger.evaluate().fired)

    def test_hours_keep_messages_queued(self):
        trigger = self.new_trigger(active_weekdays=[0, 1, 2, 3, 4], active_windows=["09:30-12:00", "13:30-18:30"])
        tz = ZoneInfo("Asia/Singapore")
        for hour, minute, expected in [(9, 29, False), (9, 30, True), (12, 0, False), (13, 29, False), (13, 30, True), (18, 30, False)]:
            self.assertEqual(trigger._is_active_at(datetime(2026, 10, 19, hour, minute, tzinfo=tz)), expected)
        self.assertFalse(trigger._is_active_at(datetime(2026, 10, 18, 10, tzinfo=tz)))
        path = self.write()
        with patch.object(trigger, "_is_active_at", return_value=False):
            self.assertFalse(trigger.evaluate().fired)
        self.assertTrue(path.exists())

    def test_factory_never_initializes_graph_client(self):
        with patch("scheduler.teams_client.get_teams_client", side_effect=AssertionError("Graph forbidden")), patch("scheduler.triggers.teams_trigger.get_teams_client", side_effect=AssertionError("Graph forbidden")):
            trigger = create_trigger(parse_trigger_config(self.config))
            self.addCleanup(trigger.finish, None)
            self.write()
            self.assertTrue(self.ready(trigger).fired)
            trigger.finish(True)

    def test_required_scope_and_identity_configuration(self):
        for changes in [{"allowed_chat_ids": []}, {"self_sender_ids": []}, {"queue_name": "../escape"}, {"queue_root": "relative"}]:
            with self.assertRaises(ValueError):
                self.new_trigger(**changes)

    def test_github_config_roundtrip_and_card_queue(self):
        config = {**self.config, "pr_provider": "github", "allowed_repositories": GITHUB_REPOS}
        trigger = create_trigger(parse_trigger_config(config))
        self.addCleanup(trigger.finish, None)
        self.write(message(message_html="", attachments=[{
            "content": json.dumps({"potentialAction": [{"targets": [{"uri": GITHUB + "/changes"}]}]})
        }]))
        result = self.ready(trigger)
        self.assertTrue(result.fired)
        self.assertEqual(result.trigger_data["matched_texts"], GITHUB)
        trigger.finish(True)
        self.assertEqual(len(self.archives("processed")), 1)

    def test_github_disallowed_repo_skipped_and_next_message_processed(self):
        trigger = self.new_trigger(pr_provider="github", allowed_repositories=GITHUB_REPOS)
        self.write(message(message_html="https://github.com/sample-org/backend/pull/4"), "a.json")
        self.write(message(message_id="allowed", message_html=GITHUB), "b.json")
        self.assertEqual(self.ready(trigger).trigger_data["message_id"], "allowed")
        self.assertEqual(len(self.archives("processed/skipped")), 1)

    def test_github_requires_exact_repository_scope(self):
        for repos in ([], ["*"], ["sample-org/*"], ["repo"], ["owner/repo/extra"]):
            with self.subTest(repos=repos), self.assertRaises(ValueError):
                self.new_trigger(pr_provider="github", allowed_repositories=repos)
        with self.assertRaises(ValueError):
            self.new_trigger(pr_provider="unknown")

    def test_queues_have_independent_receipt_namespaces(self):
        secondary = self.new_trigger(queue_name="secondary", pr_provider="github", allowed_repositories=GITHUB_REPOS)
        self.assertNotEqual(secondary.state, self.trigger.state)


class MessageTests(unittest.TestCase):
    def github(self, **changes):
        return extract_trigger_data(message(**changes), "github", GITHUB_REPOS)

    def test_github_dedup_body_and_adaptive_card(self):
        result = self.github(message_html=f'<a href="{GITHUB}/changes">PR</a>',
                             message_text=GITHUB + "?tab=files",
                             attachments=[{"content": {"actions": [{"url": GITHUB}]}}])
        self.assertEqual(result["matched_count"], "1")
        self.assertEqual(result["matched_texts"], GITHUB)
        item = json.loads(result["matches_json"])[0]
        self.assertEqual(item["provider"], "github")
        self.assertEqual(item["repository"], GITHUB_REPOS[1])
        self.assertNotIn("project", item)

    def test_serialized_card_with_escaped_slashes_and_empty_body(self):
        card = json.dumps({"actions": [{"url": GITHUB}]}).replace("/", "\\/")
        data = message(message_html="", attachments=[{"content": card}])
        validate_message(data)
        self.assertEqual(extract_trigger_data(data, "github", GITHUB_REPOS)["matched_texts"], GITHUB)

    def test_github_update_action_filters_results_only(self):
        from scheduler.triggers.teams_file_trigger import review_trigger_data
        for action, wanted in [
            ("Review approved on this pull request", False),
            ("Reviewed and requested changes on this pull request", False),
            ("Review commented on this pull request", False),
            ("merged the pull request", False),
            ("closed the pull request", False),
            ("requested a review on this pull request", True),
            ("pushed new commits to this pull request", True),
        ]:
            with self.subTest(action=action):
                body = [{"text": "Update | " + GITHUB},
                        {"text": "[dev](https://github.com/dev) " + action},
                        {"text": "Review approved on this pull request"}]
                msg = message(sender_name="GitHub Notifications", message_html=GITHUB,
                              attachments=[{"content": json.dumps({"body": body})}])
                self.assertEqual(bool(review_trigger_data(msg, "github", GITHUB_REPOS)), wanted)

    def test_github_exact_owner_repo_host_and_positive_number(self):
        invalid = [
            "https://github.com/sample-org/web-extra/pull/26",
            "https://github.com/other/web/pull/26",
            "https://github.com.evil.test/sample-org/web/pull/26",
            "https://github.com@evil.test/sample-org/web/pull/26",
            GITHUB + "invalid", GITHUB.replace("/26", "/0"),
            "https://evil.test/" + GITHUB,
        ]
        for url in invalid:
            with self.subTest(url=url):
                self.assertIsNone(self.github(message_html=url))

    def test_github_both_allowed_repos_case_insensitive(self):
        result = self.github(message_html=GITHUB.upper(), message_text=(
            GITHUB.upper() + " https://github.com/sample-org/web/pull/77"))
        self.assertEqual(result["matched_count"], "2")
        self.assertEqual(json.loads(result["matches_json"])[0]["repository"], GITHUB_REPOS[1])

    def test_github_quote_suppresses_flattened_text_and_old_attachment(self):
        self.assertIsNone(self.github(message_html=f"<blockquote>{GITHUB}</blockquote>",
                                     message_text=GITHUB, attachments=[{"content": {"url": GITHUB}}]))
        self.assertIsNone(self.github(message_html="", attachments=[{"content": f"<blockquote>{GITHUB}</blockquote>"}]))

    def test_provider_isolation_and_attachment_validation(self):
        self.assertIsNone(extract_trigger_data(message(message_html=GITHUB)))
        self.assertIsNone(extract_trigger_data(message(message_html="", attachments=[{"url": LEGACY}])))
        self.assertIsNone(self.github(message_html=LEGACY))
        for attachment in (None, "[]", {}, ["bad"]):
            with self.subTest(attachment=attachment), self.assertRaises(ValueError):
                validate_message(message(attachments=attachment))
        with self.assertRaises(ValueError):
            validate_message(message(message_html="", attachments=[]))
        with self.assertRaises(ValueError):
            extract_trigger_data(message(message_html=GITHUB), "github")

    def test_quote_only_pr_does_not_trigger_from_flattened_plain_text(self):
        data = message(
            message_html=f'<blockquote><a href="{LEGACY}">Old PR</a></blockquote><p>已改</p>',
            message_text=f"Old PR {LEGACY}\n已改",
        )
        self.assertIsNone(extract_trigger_data(data))

    def test_quote_with_empty_new_body_does_not_fall_back_to_plain_text(self):
        self.assertIsNone(extract_trigger_data(message(
            message_html=f"<blockquote>{LEGACY}</blockquote>",
            message_text=LEGACY,
        )))

    def test_new_pr_survives_and_quoted_context_is_removed(self):
        original_html = (
            f'<blockquote><p>Old PR <a href="{LEGACY}">{LEGACY}</a></p></blockquote>'
            f'<p>请看新版 <a href="{MODERN}">New PR</a></p>'
        )
        data = message(message_html=original_html, message_text=f"{LEGACY}\n{MODERN}")
        result = extract_trigger_data(data)
        self.assertEqual(result["matched_count"], "1")
        self.assertEqual(result["matched_texts"], MODERN)
        self.assertEqual(result["message_text"], "请看新版 New PR")
        self.assertEqual(data["message_html"], original_html)

    def test_explicit_repost_of_same_pr_outside_quote_still_triggers(self):
        result = extract_trigger_data(message(
            message_html=f'<blockquote>{LEGACY}</blockquote><p>再看下：{LEGACY}</p>',
        ))
        self.assertEqual(result["matched_texts"], LEGACY)
        self.assertEqual(result["matched_count"], "1")

    def test_teams_reply_schema_on_container_is_filtered(self):
        for scheme in ("http", "https"):
            with self.subTest(scheme=scheme):
                result = extract_trigger_data(message(
                    message_html=(
                        f'<div itemscope itemtype="{scheme}://schema.skype.com/Reply">'
                        f'<div><a href="{LEGACY}">Old PR</a><br><img src="avatar"></div>'
                        f'</div><p>{MODERN}</p>'
                    ),
                    message_text=f"{LEGACY}\n{MODERN}",
                ))
                self.assertEqual(result["matched_texts"], MODERN)

    def test_nested_quotes_and_void_tags_do_not_hide_new_body(self):
        result = extract_trigger_data(message(
            message_html=(
                f'<blockquote><div><br/><img src="x"/><blockquote>{LEGACY}'
                f'</blockquote>{LEGACY}</div></blockquote><p>{MODERN}</p>'
            ),
        ))
        self.assertEqual(result["matched_texts"], MODERN)

    def test_missing_inner_closing_tag_recovers_at_quote_boundary(self):
        result = extract_trigger_data(message(
            message_html=f'<blockquote><p><a href="{LEGACY}">old</blockquote><p>{MODERN}</p>',
        ))
        self.assertEqual(result["matched_texts"], MODERN)

    def test_unclosed_quote_does_not_leak_links(self):
        self.assertIsNone(extract_trigger_data(message(
            message_html=f'<blockquote><a href="{LEGACY}">old',
            message_text=LEGACY,
        )))

    def test_plain_only_message_is_still_supported(self):
        result = extract_trigger_data(message(message_html="", message_text=MODERN))
        self.assertEqual(result["matched_texts"], MODERN)

    def test_html_links_plain_links_and_cross_format_duplicates(self):
        data = message(message_html=f'<a href="{LEGACY}">PR</a><a href="{MODERN}?x=1&amp;y=2">PR2</a>', message_text=f"{LEGACY}\nhttps://dev.azure.com/org/Project/_git/service/pullrequest/123")
        result = extract_trigger_data(data)
        self.assertEqual(result["matched_count"], "2")
        self.assertEqual(result["matched_texts"], f"{LEGACY}\n{MODERN}")
        self.assertEqual(result["matched_summary"], "service#123, web#456")
        self.assertEqual(len(json.loads(result["matches_json"])), 2)

    def test_plain_text_fallback_and_non_azure_url(self):
        result = extract_trigger_data(message())
        self.assertEqual(result["message_text"], "Review PR")
        self.assertIsNone(extract_trigger_data(message(message_html="https://evil.example/Project/_git/repo/pullrequest/1")))

    def test_invalid_contract(self):
        for changes in [{"message_id": " "}, {"schema_version": True}, {"created_at": "yesterday"}, {"captured_at": "2026-10-19"}, {"message_html": "", "message_text": " "}, {"extra": "field"}]:
            with self.assertRaises(ValueError):
                validate_message(message(**changes))


class DaemonQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_busy_queue_and_reload_ack_original_trigger(self):
        from scheduler.daemon import SchedulerDaemon
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            inbox = root / "inbox" / "frontend"
            inbox.mkdir(parents=True)
            path = inbox / "event.json"
            path.write_text(json.dumps(message()))
            schedule = ScheduleDefinition(
                "local", "", True,
                parse_trigger_config({
                    "type": "teams_file", "queue_root": str(root),
                    "queue_name": "frontend", "queue_state_dir": str(root / "state"),
                    "allowed_chat_ids": ["chat-1"], "self_sender_ids": ["me"],
                }), TaskRef(task_type="inline", prompt="{{matched_texts}}"),
            )
            daemon = SchedulerDaemon(config={}, base_dir=root)
            daemon._running = True
            daemon.schedules = [schedule]
            daemon._maybe_reload_schedules = Mock()
            daemon.trigger_engine = TriggerEngine()
            daemon.trigger_engine.register(schedule)
            original = daemon.trigger_engine._triggers["local"]
            gate = asyncio.Event()
            async def review(*args):
                await gate.wait()
                return True
            daemon.runner._execute_schedule = AsyncMock(side_effect=review)
            await daemon._poll_cycle()  # Observe file stability.
            await daemon._poll_cycle()  # Dispatch, not archive.
            task = daemon._active_tasks["local"]
            await asyncio.sleep(0)
            await daemon._poll_cycle()  # Busy: do not consume a second time.
            self.assertEqual(daemon.runner._execute_schedule.await_count, 1)
            self.assertTrue(path.exists())
            daemon.trigger_engine = TriggerEngine()  # Simulate YAML reload.
            daemon.trigger_engine.register(schedule)
            gate.set()
            await task
            self.assertIsNone(original._pending)
            self.assertFalse(path.exists())
            self.assertEqual(len(list((root / "processed" / "frontend").glob("*.json"))), 1)

    async def test_ack_after_retries_and_notifications(self):
        runner = TaskRunner(Path.cwd(), {}, Mock())
        runner._execute_inline = AsyncMock(side_effect=[{"success": False, "error": "retry"}, {"success": True, "response_text": "review complete"}])
        trigger = Mock()
        async def notify(*args):
            trigger.finish.assert_not_called()
        runner._send_notifications = AsyncMock(side_effect=notify)
        schedule = ScheduleDefinition("test", "", True, parse_trigger_config({"type": "cron"}), TaskRef(task_type="inline", prompt="review"))
        schedule.notifications_on_success = [Mock()]
        schedule.retry.max_retries = 1
        schedule.retry.retry_delay_minutes = 0
        await runner._execute_triggered_schedule(schedule, {}, trigger)
        self.assertEqual(runner._execute_inline.await_count, 2)
        runner._send_notifications.assert_awaited_once()
        trigger.finish.assert_called_once_with(True)

    async def test_failure_and_cancellation_acknowledgments(self):
        for error, expected in [(RuntimeError("failed"), False), (asyncio.CancelledError(), None)]:
            runner = TaskRunner(Path.cwd(), {}, Mock())
            runner._execute_schedule = AsyncMock(side_effect=error)
            trigger = Mock()
            schedule = Mock(name="schedule")
            if isinstance(error, asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):
                    await runner._execute_triggered_schedule(schedule, {}, trigger)
            else:
                await runner._execute_triggered_schedule(schedule, {}, trigger)
            trigger.finish.assert_called_once_with(expected)


if __name__ == "__main__":
    unittest.main()
