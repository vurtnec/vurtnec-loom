import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from scheduler.schedule_loader import parse_task_ref, parse_trigger_config
from scheduler.teams_client import TeamsMessage
from scheduler.triggers.teams_trigger import TeamsMessageTrigger


PR_URL = "https://org.visualstudio.com/Project/_git/repo/pullrequests/123"
PR_PATTERN = (
    r"https://(?P<org>[^.]+)\.visualstudio\.com/"
    r"(?P<project>[^/]+)/_git/(?P<repo>[^/]+)/pullrequests?/(?P<pr_id>\d+)"
)


def message(
    *,
    chat_id: str = "chat-1",
    chat_topic: str = "General",
    sender_name: str = "Someone Else",
    sender_id: str = "sender-1",
    body: str = PR_URL,
) -> TeamsMessage:
    return TeamsMessage(
        id=f"{chat_id}-msg",
        chat_id=chat_id,
        chat_topic=chat_topic,
        chat_type="group",
        created_at="2026-05-21T01:02:03.000Z",
        sender_name=sender_name,
        sender_id=sender_id,
        body_html=body,
        body_text=body,
        raw={},
    )


class FakeTeamsClient:
    def __init__(self, *, chats=None, messages_by_chat=None, watermarks=None):
        self.chats = chats or []
        self.messages_by_chat = messages_by_chat or {}
        self.watermarks = watermarks or {}
        self.fetched_chat_ids = []
        self.fetched_tops = []

    def get_my_identity(self):
        return "me-id", "Me"

    def is_self_chat(self, chat_id):
        return False

    def list_chats(self, top=50):
        return self.chats[:top]

    def get_watermark(self, owner, chat_id):
        return self.watermarks.get((owner, chat_id))

    def set_watermark(self, owner, chat_id, ts):
        self.watermarks[(owner, chat_id)] = ts

    def initialize_watermark_to_now(self, owner, chat_id):
        self.watermarks[(owner, chat_id)] = "2026-05-21T00:00:00.000Z"

    def get_chat_messages(self, chat_id, since=None, top=50):
        self.fetched_chat_ids.append(chat_id)
        self.fetched_tops.append(top)
        return self.messages_by_chat.get(chat_id, [])


class TeamsMessageTriggerAllowlistTests(unittest.TestCase):
    def test_sender_allowlist_blocks_untrusted_pr_links(self):
        trigger = TeamsMessageTrigger(
            {
                "content_pattern": PR_PATTERN,
                "allowed_sender_displaynames": ["Example Reviewer"],
            },
            client=FakeTeamsClient(),
        )

        self.assertIsNotNone(
            trigger._matches(message(sender_name="Example Reviewer", sender_id="reviewer-id"))
        )
        self.assertIsNone(
            trigger._matches(message(sender_name="Unrelated User", sender_id="other-id"))
        )

    def test_allowlist_matches_sender_or_chat_topic(self):
        trigger = TeamsMessageTrigger(
            {
                "content_pattern": PR_PATTERN,
                "allowed_sender_displaynames": ["Example Reviewer"],
                "allowed_chat_topic_contains": ["Example PR Review"],
            },
            client=FakeTeamsClient(),
        )

        self.assertIsNotNone(
            trigger._matches(
                message(
                    chat_topic="Example PR Review Squad",
                    sender_name="Unrelated User",
                    sender_id="other-id",
                )
            )
        )

    def test_multiple_pr_links_in_one_message_are_all_captured(self):
        trigger = TeamsMessageTrigger(
            {
                "content_pattern": PR_PATTERN,
                "allowed_chat_ids": ["chat-1"],
            },
            client=FakeTeamsClient(),
        )
        body = "\n".join(
            [
                "service:",
                "https://org.visualstudio.com/Project/_git/service/pullrequests/101",
                "data:",
                "https://org.visualstudio.com/Project/_git/data/pullrequest/202",
                "channel:",
                "https://org.visualstudio.com/Project/_git/channel/pullrequests/303",
            ]
        )

        captures = trigger._matches(message(chat_id="chat-1", body=body))

        self.assertIsNotNone(captures)
        self.assertEqual(captures["matched_count"], "3")
        self.assertEqual(captures["repo"], "service")
        self.assertEqual(captures["pr_id"], "101")
        self.assertIn("_git/service/pullrequests/101", captures["matched_texts"])
        self.assertIn("_git/data/pullrequest/202", captures["matched_texts"])
        self.assertIn("_git/channel/pullrequests/303", captures["matched_texts"])
        self.assertEqual(
            captures["matched_summary"],
            "service#101, data#202, channel#303",
        )
        self.assertIn('"repo": "service"', captures["matches_json"])

    def test_chat_allowlist_avoids_fetching_untrusted_chats(self):
        client = FakeTeamsClient(
            chats=[
                {"id": "trusted", "topic": "Example PR Review"},
                {"id": "large-group", "topic": "Large Unrelated Group"},
            ],
            messages_by_chat={
                "trusted": [
                    message(
                        chat_id="trusted",
                        chat_topic="Example PR Review",
                        sender_name="Reviewer",
                    )
                ],
                "large-group": [
                    message(
                        chat_id="large-group",
                        chat_topic="Large Unrelated Group",
                        sender_name="Reviewer",
                    )
                ],
            },
            watermarks={
                ("review-job", "trusted"): "2026-05-21T00:00:00.000Z",
                ("review-job", "large-group"): "2026-05-21T00:00:00.000Z",
            },
        )
        trigger = TeamsMessageTrigger(
            {
                "content_pattern": PR_PATTERN,
                "allowed_chat_topic_contains": ["Example PR Review"],
            },
            client=client,
        )
        trigger.owner_name = "review-job"

        result = trigger.evaluate()

        self.assertTrue(result.fired)
        self.assertEqual(client.fetched_chat_ids, ["trusted"])

    def test_loader_parses_allowlist_fields(self):
        config = parse_trigger_config(
            {
                "type": "teams_message",
                "allowed_sender_displaynames": "Example Reviewer",
                "allowed_sender_ids": ["aad-1"],
                "allowed_chat_topic_contains": ["Example PR Review"],
                "allowed_chat_ids": ["chat-1"],
                "scan_chat_limit": 30,
                "timezone": "Asia/Singapore",
                "active_weekdays": [0, 1, 2, 3, 4],
                "active_windows": ["09:30-12:00", "13:30-18:30"],
                "poll_interval_seconds": 120,
                "message_fetch_limit": 7,
            }
        )

        self.assertEqual(config.allowed_sender_displaynames, ["Example Reviewer"])
        self.assertEqual(config.allowed_sender_ids, ["aad-1"])
        self.assertEqual(config.allowed_chat_topic_contains, ["Example PR Review"])
        self.assertEqual(config.allowed_chat_ids, ["chat-1"])
        self.assertEqual(config.scan_chat_limit, 30)
        self.assertEqual(config.timezone, "Asia/Singapore")
        self.assertEqual(config.active_weekdays, [0, 1, 2, 3, 4])
        self.assertEqual(config.active_windows, ["09:30-12:00", "13:30-18:30"])
        self.assertEqual(config.poll_interval_seconds, 120)
        self.assertEqual(config.message_fetch_limit, 7)


class TeamsMessageTriggerPollingPolicyTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeTeamsClient(
            watermarks={
                ("review-job", "review-chat"): "2026-05-21T00:00:00.000Z"
            }
        )
        self.trigger = TeamsMessageTrigger(
            {
                "allowed_chat_ids": ["review-chat"],
                "timezone": "Asia/Singapore",
                "active_weekdays": [0, 1, 2, 3, 4],
                "active_windows": ["09:30-12:00", "13:30-18:30"],
                "poll_interval_seconds": 120,
                "message_fetch_limit": 7,
            },
            client=self.client,
        )
        self.trigger.owner_name = "review-job"

    def test_work_windows_include_start_and_exclude_end(self):
        tz = ZoneInfo("Asia/Singapore")

        self.assertFalse(
            self.trigger._is_active_at(datetime(2026, 8, 24, 9, 29, tzinfo=tz))
        )
        self.assertTrue(
            self.trigger._is_active_at(datetime(2026, 8, 24, 9, 30, tzinfo=tz))
        )
        self.assertFalse(
            self.trigger._is_active_at(datetime(2026, 8, 24, 12, 0, tzinfo=tz))
        )
        self.assertTrue(
            self.trigger._is_active_at(datetime(2026, 8, 24, 13, 30, tzinfo=tz))
        )
        self.assertFalse(
            self.trigger._is_active_at(datetime(2026, 8, 24, 18, 30, tzinfo=tz))
        )

    def test_weekends_are_inactive(self):
        tz = ZoneInfo("Asia/Singapore")

        self.assertFalse(
            self.trigger._is_active_at(datetime(2026, 8, 22, 10, 0, tzinfo=tz))
        )

    def test_poll_interval_and_fetch_limit_reduce_graph_calls(self):
        self.trigger._is_active_at = lambda now=None: True

        first = self.trigger.evaluate()
        second = self.trigger.evaluate()

        self.assertFalse(first.fired)
        self.assertFalse(second.fired)
        self.assertEqual(self.client.fetched_chat_ids, ["review-chat"])
        self.assertEqual(self.client.fetched_tops, [7])

    def test_invalid_window_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "active window"):
            TeamsMessageTrigger(
                {"active_windows": ["12:00-09:30"]},
                client=FakeTeamsClient(),
            )


class ScheduleTaskRefTests(unittest.TestCase):
    def test_loader_rejects_unknown_task_type(self):
        with self.assertRaisesRegex(ValueError, "Unsupported task.type"):
            parse_task_ref({"task": {"type": "inlineopus-4.8", "prompt": "hi"}})

    def test_loader_rejects_standard_task_without_name(self):
        with self.assertRaisesRegex(ValueError, "Standard tasks require task.name"):
            parse_task_ref({"task": {"type": "standard"}})

    def test_loader_rejects_inline_task_without_prompt(self):
        with self.assertRaisesRegex(ValueError, "Inline tasks require task.prompt"):
            parse_task_ref({"task": {"type": "inline"}})


if __name__ == "__main__":
    unittest.main()
