"""Checks for mandatory independent review and private evaluation artifacts."""

import json
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import PropertyMock, patch

from personal_agent import dataset, research, schema
from personal_agent.config import AgentConfig
from personal_agent.feedback import Feedback
from personal_agent.runtime import Agent


@contextmanager
def state(folder):
    with patch.object(AgentConfig, "state", new_callable=PropertyMock, return_value=folder):
        yield


class TeamTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.agent = Agent(AgentConfig("test", "test"))
        self.now = datetime.now(self.agent.cfg.zone)
        self.day = self.now.date().isoformat()
        self.plan = dict(at="", reason="无需继续")
        self.schema = schema.obj(next_work=schema.NEXT_WORK, update=schema.DAY_FINDING)
        self.candidate = dict(
            next_work=self.plan,
            update=dict(finding="需要复核", impact="时间临近", evidence_url="https://example.org/pr"),
        )
        self.draft = dict(candidate=self.candidate, evidence=[])

    def test_two_processes_and_late_correction_can_veto(self):
        (self.root / "config.toml").touch()
        binary = self.root / "codex"
        binary.touch()
        mark = dict(mark="correct", note="已转交", annotated_at=self.now.isoformat())
        seen = []

        def execute(argv, **kwargs):
            seen.append(argv)
            self.assertEqual(argv[argv.index("-s") + 1], "read-only")
            self.assertEqual(argv[argv.index("shell_tool") - 1], "--disable")
            if len(seen) == 1:
                self.assertEqual(argv[argv.index("multi_agent") - 1], "--enable")
                self.assertNotIn("已转交", kwargs["input"])
                event = dict(
                    type="item.completed",
                    item=dict(
                        type="collab_tool_call",
                        id="1",
                        tool="spawn_agent",
                        prompt="private test",
                        status="completed",
                    ),
                )
                kwargs["stdout"].write((json.dumps(event) + "\n").encode())
                answer = self.draft
            else:
                self.assertEqual(argv[argv.index("multi_agent") - 1], "--disable")
                self.assertIn("已转交", kwargs["input"])
                self.assertEqual(json.loads(kwargs["input"].splitlines()[-1])["current_marks"], [mark])
                self.assertIn("需要复核", kwargs["input"])
                self.assertIn("独立审阅者", kwargs["input"])
                answer = dict(verdict="suppress", note="已转交", final=self.candidate)
            Path(argv[argv.index("-o") + 1]).write_text(json.dumps(answer))
            return subprocess.CompletedProcess(argv, 0)

        with (
            state(self.root),
            patch.object(research.shutil, "which", return_value=str(binary)),
            patch.object(Feedback, "recent_marks", return_value=[mark]),
            patch.object(research.subprocess, "run", side_effect=execute),
            dataset.recording(self.root, self.now, "day-work", self.day) as run,
        ):
            result = self.agent.research.ask_model(
                "prompt", {"user_annotations": [], "current_marks": []}, self.schema, run, team=True
            )
        self.assertEqual(len(seen), 2)
        self.assertNotEqual(*(args[args.index("-C") + 1] for args in seen))
        self.assertFalse(any(result["update"].values()))
        self.assertNotIn("note", result)
        case = dataset.load_case(run.path)
        self.assertEqual(case["response"], result)
        self.assertEqual(case["draft"], self.draft)
        self.assertEqual(case["challenge"]["response"]["verdict"], "suppress")
        self.assertEqual(case["tools"]["calls"][0]["tool"], "spawn_agent")
        self.assertNotIn("private test", str(case))

    def test_failed_review_never_returns_draft_or_marks_run_complete(self):
        with (
            patch.object(self.agent.research, "run_agent", side_effect=[self.draft, TimeoutError()]),
            self.assertRaises(TimeoutError),
            dataset.recording(self.root, self.now, "day-work", self.day) as run,
        ):
            self.agent.research.ask_model("prompt", {}, self.schema, run, team=True)
        case = dataset.load_case(run.path)
        self.assertEqual(case["manifest"]["status"], "failed")
        self.assertEqual(case["challenge"]["manifest"]["status"], "failed")
        self.assertNotIn("response", case)
        self.assertNotIn("accepted", case)

    def test_feedback_only_does_not_open_investigations(self):
        with patch.object(
            self.agent.research, "run_agent", return_value={"next_work": self.plan}
        ) as agent:
            self.agent.research.ask_model(
                "prompt", {}, schema.obj(next_work=schema.NEXT_WORK), team=True, replay=True
            )
        agent.assert_called_once()
        self.assertTrue(agent.call_args.kwargs["replay"])
        self.assertFalse(agent.call_args.kwargs.get("delegate"))

    def test_revision_can_rescue_a_missed_alert_and_suppression_cannot_notify(self):
        self.assertEqual(
            self.agent.research.adjudicate(
                {}, dict(verdict="revise", note="仍需处理", final=self.candidate)
            ),
            self.candidate,
        )
        with self.assertRaises(ValueError):
            self.agent.research.adjudicate(
                dict(outcome="notify"),
                dict(verdict="suppress", note="重复", final=dict(outcome="notify")),
            )
        brief = dict(headline="过时消息", sections=[{"text": "重复"}])
        result = self.agent.research.adjudicate(
            brief, dict(verdict="suppress", note="重复", final=brief.copy())
        )
        self.assertFalse(result["sections"])
        self.assertNotEqual(result["headline"], brief["headline"])
