"""Use a trip and a reading list to check isolated, task-independent handoffs."""

import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import patch

from personal_agent import continuity, dataset, runtime
from personal_agent.config import AgentConfig
from personal_agent.feedback import Feedback
from personal_agent.research import Research


class HandoffTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict(os.environ, HOME=tmp.name))
        self.cfg = AgentConfig("trip", "Plan a trip", compaction=True)
        self.root = self.cfg.state
        self.root.mkdir(parents=True)
        self.now = datetime.now(self.cfg.zone)
        self.deadline = self.now + timedelta(minutes=5)
        self.old = self.now - timedelta(days=20)
        self.report(self.old, "Drive to the lake")
        self.marks = self.root / "annotations" / (self.old.date().isoformat() + ".json")
        self.marks.parent.mkdir()
        self.mark = dict(
            mark="correct",
            note="Train only",
            annotated_at=(self.old + timedelta(hours=2)).isoformat(),
            generated=self.old.isoformat(),
            original="Drive to the lake",
            target="headline",
        )
        dataset.store(self.marks, {"headline": self.mark})
        self.ai = self.enterContext(
            patch.object(Research, "run_agent", return_value={"summary": "Take the train"})
        )

    def report(self, at, text):
        dataset.store(
            self.root / (at.date().isoformat() + ".json"),
            dict(generated=at.isoformat(), headline=text, sections=[]),
        )

    def save(self):
        return continuity.checkpoint(self.cfg, self.now, self.deadline)

    def test_retain_then_roll_forward_without_repeating_the_prefix(self):
        raw = self.save()
        self.ai.assert_not_called()
        self.assertEqual(raw["count"], 0)
        self.assertEqual(len(raw["pending"]), 2)
        with patch.object(continuity, "TRIGGER", 10):
            first = self.save()
            self.assertEqual(self.save(), first)
            self.ai.assert_called_once()
            self.assertTrue(self.ai.call_args.kwargs["replay"])
            self.assertTrue(self.ai.call_args.kwargs["public_only"])
            self.assertEqual(first["retained"][0]["body"]["note"], "Train only")
            self.report(self.old + timedelta(days=1), "Track closed")
            self.save()
        self.assertEqual(self.ai.call_count, 2)
        inputs = self.ai.call_args.args[1]
        self.assertEqual(inputs["previous_summary"], "Take the train")
        self.assertEqual(len(inputs["new_records"]), 1)
        self.assertEqual(inputs["new_records"][0]["body"]["headline"], "Track closed")
        self.assertEqual(inputs["retained"], first["retained"])
        self.assertEqual(
            runtime.Agent(self.cfg).inputs(self.now)["handoff"]["summary"], "Take the train"
        )
        self.assertNotIn("handoff", runtime.Agent(self.cfg).inputs(self.now, []))

    def test_withdrawn_label_invalidates_summary_and_rebuilds_from_source(self):
        with patch.object(continuity, "TRIGGER", 10):
            self.save()
            dataset.store(self.marks, {})
            self.assertNotIn("train", str(runtime.Agent(self.cfg).inputs(self.now)).lower())
            self.ai.return_value = {"summary": "No transport confirmed"}
            snapshot = self.save()
            self.assertEqual(self.ai.call_args.args[1]["previous_summary"], "")
            self.assertFalse(snapshot["retained"])
            self.assertEqual(snapshot["count"], 1)

    def test_latest_correction_arrives_after_checkpoint(self):
        with patch.object(continuity, "TRIGGER", 10):
            self.save()
        data = dict(self.mark, annotated_at=self.now.isoformat(), note="Taking the bus")
        dataset.store(self.marks, {"headline": data})
        actual = runtime.Agent(self.cfg).inputs(self.now)
        self.assertEqual(actual["user_annotations"], [data])
        self.assertNotIn("train", str(actual).lower())

    def test_timeout_corruption_and_budget_do_not_lose_sources(self):
        before = self.save()
        self.ai.side_effect = TimeoutError
        with patch.object(continuity, "TRIGGER", 10):
            continuity.maintain(self.cfg, self.now, self.deadline)
        path = self.root / "memory/trip.json"
        self.assertEqual(dataset.read(path), before)
        path.write_text("{")
        self.assertNotIn("handoff", runtime.Agent(self.cfg).inputs(self.now))
        self.assertEqual(before, self.save())
        self.ai.reset_mock()
        with patch.object(continuity, "TRIGGER", 10):
            continuity.maintain(self.cfg, self.now, self.now + timedelta(seconds=2))
        self.ai.assert_not_called()
        self.assertTrue(self.marks.is_file())

    def test_generic_agent_uses_own_goal_notes_and_only_its_history(self):
        self.save()
        book = AgentConfig(
            "reading", "Read novels", context_file="notes", project_dir=str(self.root), compaction=True
        )
        book.state.mkdir(parents=True)
        (self.root / "notes").write_text("Short novels")
        for i, value in enumerate(["Poetry", "Poetry", "Short novels"]):
            stamp = self.old + timedelta(hours=i)
            with dataset.recording(book.state, stamp, "briefing", stamp.date().isoformat()) as run:
                run.save("request.json.gz", dict(inputs=dict(context=value)))
        now = datetime.now(book.zone)
        stored = continuity.checkpoint(book, now, self.deadline)
        self.assertEqual([x["body"] for x in stored["pending"]], ["Poetry", "Short novels"])
        inputs = runtime.Agent(book).inputs(now)
        self.assertEqual(len(inputs["handoff"]["new_records"]), 1)
        self.assertNotIn("lake", str(inputs))
        prompt = Research(book).prompt()
        self.assertIn("Read novels", prompt)
        self.assertNotIn("Plan a trip", prompt)

    def test_opt_out_and_disabled_suggestions_do_not_reappear_in_history(self):
        self.assertFalse(AgentConfig.parse("reading", dict(prompt="novels")).compaction)
        with self.assertRaises(ValueError):
            AgentConfig.parse("reading", dict(prompt="novels", compaction="true"))
        self.save()
        self.assertNotIn("handoff", runtime.Agent(replace(self.cfg, compaction=False)).inputs(self.now))
        at = self.now - timedelta(days=1)
        folder = self.root / "feedback-targets"
        folder.mkdir()
        dataset.store(
            folder / (at.date().isoformat() + ".json"),
            {at.isoformat(): dict(items={"idea-test": dict(shown_at=at.isoformat())})},
        )
        self.assertFalse(Feedback(self.cfg).feedback_history(dict(generated=self.now.isoformat())))

    def test_normal_delivery_precedes_memory_and_does_not_publish_private_notes(self):
        morning = self.now.replace(year=2026, month=12, day=23, hour=8, minute=10)
        agent = runtime.Agent(self.cfg)
        report = dict(
            generated=morning.isoformat(),
            headline="Trip",
            sections=[],
            next_work=dict(at="", reason="done"),
        )

        def check(*args):
            self.assertEqual(dataset.read(self.cfg.latest)["headline"], "Trip")
            self.assertNotIn("handoff", dataset.read(self.cfg.latest))
            notify.assert_called_once()

        with (
            patch.object(runtime, "datetime", wraps=datetime) as clock,
            patch.object(agent, "generate", return_value=report),
            patch.object(runtime, "notify_after_publish") as notify,
            patch.object(continuity, "maintain", side_effect=check) as maintenance,
        ):
            clock.now.return_value = morning
            agent.run()
            maintenance.assert_called_once()
