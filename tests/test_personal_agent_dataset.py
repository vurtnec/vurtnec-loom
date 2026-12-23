"""Regression checks for time-correct personal evaluation cases."""

import json
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import PropertyMock, patch

from personal_agent import dataset, feedback, research, schema
from personal_agent.config import AgentConfig
from personal_agent.runtime import Agent


@contextmanager
def state(folder):
    with patch.object(AgentConfig, "state", new_callable=PropertyMock, return_value=folder):
        yield


class DatasetTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.state = Path(folder.name)
        self.now = datetime(2026, 12, 22, 8, tzinfo=timezone.utc)
        self.day = self.now.date().isoformat()
        self.agent = Agent(AgentConfig("test", "test"))
        self.feedback = self.agent.clock.feedback

    def test_archived_inputs_do_not_include_later_feedback(self):
        stamp = self.now.isoformat()
        with dataset.recording(self.state, self.now, "briefing", self.day) as run:
            run.manifest["report_generated"] = stamp
            run.request("prompt", {"context": "book", "user_annotations": []}, {}, {})
            run.response({"headline": "example"})
        labels = self.state / "annotations"
        labels.mkdir()
        dataset.store(
            labels / (self.day + ".json"), {"headline": {"generated": stamp, "note": "later correction"}}
        )
        case = dataset.load_case(run.path)
        self.assertEqual(case["annotations"]["headline"]["note"], "later correction")
        self.assertNotIn("later correction", str(case["request"]))

    def test_revised_briefing_keeps_the_original_marks(self):
        first = self.now.isoformat()
        later = self.now.replace(minute=15).isoformat()
        path = self.state / (self.day + ".json")
        mark = dict(target="headline", mark="correct", note="design pending", revision="")
        with state(self.state):
            dataset.store(path, dict(generated=first, headline="First draft", sections=[]))
            saved = self.feedback.save_feedback(dict(mark, generated=first))
            original_path = self.feedback.feedback_file(first)[1]
            dataset.store(
                path, dict(generated=later, revised_from=first, headline="Revised", sections=[])
            )
            self.assertEqual(self.feedback.read_feedback(later), {})
            second = self.feedback.save_feedback(dict(mark, generated=later, mark="agree"))
            self.assertEqual(self.feedback.read_feedback(later)["headline"]["mark"], "agree")
            self.assertEqual(dataset.read(original_path), {"headline": saved})
            with self.assertRaises(feedback.FeedbackConflict):
                self.feedback.save_feedback(dict(mark, generated=first))
            as_of = datetime.fromisoformat(second["annotated_at"])
            self.assertEqual(len(self.agent.inputs(as_of, [])["user_annotations"]), 2)

    def test_failed_query_and_retry_keep_distinct_records(self):
        item = {"id": "lookup", "type": "mcp_tool_call", "server": "loom_project", "tool": "project_read"}
        events = [
            {"type": "item.started", "item": dict(item, arguments={"key": "TEST-1"})},
            {
                "type": "item.completed",
                "item": dict(item, result={"content": [{"type": "text", "text": "old value"}]}),
            },
            {"type": "item.completed", "item": {"id": "search", "type": "web_search", "query": "test"}},
            {
                "type": "item.completed",
                "item": {"id": "internal", "type": "reasoning", "text": "not evidence"},
            },
        ]
        with self.assertRaises(TimeoutError):
            with dataset.recording(self.state, self.now, "investigation", self.day) as failed:
                with failed.capture_tools({"loom_project": ["project_read"]}) as sink:
                    for event in events:
                        sink.write((json.dumps(event) + "\n").encode())
                    raise TimeoutError()
        with dataset.recording(self.state, self.now, "investigation", self.day) as retry:
            retry.save("accepted.json.gz", {"status": "expired"})
        case = dataset.load_case(failed.path)
        self.assertEqual(case["manifest"]["status"], "failed")
        self.assertFalse(case["tools"]["turn_completed"])
        lookup, search = case["tools"]["calls"]
        self.assertEqual(lookup["arguments"], {"key": "TEST-1"})
        self.assertEqual(lookup["result"], events[1]["item"]["result"])
        self.assertFalse(search["response_available"])
        self.assertNotEqual(failed.path, retry.path)
        self.assertEqual(dataset.load_case(retry.path)["manifest"]["status"], "complete")

    def test_collecting_cli_version_needs_no_second_process(self):
        binary = self.state / "Caskroom/codex/0.132.0/codex"
        binary.parent.mkdir(parents=True)
        binary.touch()
        (self.state / "config.toml").touch()

        def model_exec(argv, **kwargs):
            self.assertEqual(argv[1], "exec")
            Path(argv[argv.index("-o") + 1]).write_text('{"headline":"ready"}')
            return subprocess.CompletedProcess(argv, 0)

        with (
            state(self.state),
            patch.dict(research.os.environ, CODEX_BIN=str(binary)),
            patch.object(research.subprocess, "run", side_effect=model_exec) as child,
            dataset.recording(self.state, self.now, "briefing", self.day) as run,
        ):
            result = self.agent.research.ask_model("test", {}, schema.obj(headline=schema.STR), run)
        child.assert_called_once()
        self.assertEqual(result, {"headline": "ready"})
        self.assertEqual(dataset.load_case(run.path)["request"]["settings"]["cli"], "codex-cli 0.132.0")
