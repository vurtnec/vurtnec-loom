"""Isolation and delivery checks using a temporary Loom installation."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from personal_agent import dataset, exploration, runtime, sources
from personal_agent.config import AgentConfig
from personal_agent.feedback import Feedback
from personal_agent.publisher import publish
from personal_agent.research import Research
from personal_agent.timing import Timing


class DomainTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        home = patch.dict(os.environ, HOME=root.name)
        home.start()
        self.addCleanup(home.stop)
        self.cfg = AgentConfig("test", "work", exploration=True)
        self.cfg.state.mkdir(parents=True)
        self.feedback = Feedback(self.cfg)
        self.now = datetime(2026, 12, 23, 8, 15, tzinfo=self.cfg.zone)
        self.report = dict(
            generated=self.now.isoformat(),
            headline="work",
            sections=[dict(title="release", text="check", sources=[])],
            next_work=dict(at="", reason="end"),
        )
        self.day = self.report["generated"][:10]
        self.file = self.cfg.state / (self.day + ".json")
        dataset.store(self.file, self.report)
        self.signals = {
            "1": dict(at="2026-12-20", url="codex://threads/a", text="first"),
            "2": dict(at="2026-12-22", url="codex://threads/b", text="second"),
        }
        self.idea = dict(
            topic="review", title="new idea", text="try it", validation="compare", evidence=["1", "2"]
        )
        self.vote = dict(index=0, publish=True, reason="confirmed")

    def test_evidence_and_review_gates(self):
        def choose(domain="workflow", idea=None, votes=None, history=()):
            return exploration.select(
                domain,
                [idea or self.idea],
                [self.vote] if votes is None else votes,
                history,
                self.signals,
                self.now,
            )

        self.assertEqual(len(choose()), 1)
        for bad in [["1", "1"], ["1"], ["1", "missing"]]:
            self.assertFalse(choose(idea=dict(self.idea, evidence=bad)))
        self.assertFalse(choose(history=[dict(topic="REVIEW ")]))
        self.assertFalse(choose(votes=[]))
        self.assertFalse(choose(votes=[dict(self.vote, publish=False)]))
        self.assertFalse(choose(votes=[self.vote, self.vote]))
        self.assertFalse(choose(idea=dict(self.idea, validation="")))
        for bad in [
            "http://site.example/a",
            "https://127.0.0.1/a",
            "https://app.local/a",
            "javascript:bad",
            "codex://threads/a",
        ]:
            self.assertFalse(choose("knowledge", dict(self.idea, evidence=[bad])))

    def test_late_feedback_routing_and_versioned_display(self):
        cases = {}
        for domain in exploration.DOMAINS:
            record = dict(self.idea, domain=domain, sources=[], shown_at=self.now.isoformat())
            path = self.cfg.state / "exploration" / domain / (self.day + ".json")
            path.parent.mkdir(parents=True)
            dataset.store(path, dict(generated=self.report["generated"], items=[record]))
            with dataset.recording(self.cfg.state, self.now, domain, self.day) as run:
                run.manifest.update(domain=domain, report_generated=self.report["generated"])
                cases[domain] = run.path
        publish(self.cfg, self.report, self.now)
        self.assertEqual(len(self.report["sections"]), 1)
        public = dataset.read(self.cfg.latest)
        self.assertEqual(public["headline"], "work")
        self.assertEqual(len(public["sections"]), 3)
        self.assertFalse(public["alerts"])
        with patch("personal_agent.feedback.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now + timedelta(hours=1)
            for i, domain in enumerate(exploration.DOMAINS, 1):
                saved = self.feedback.save_feedback(
                    dict(
                        generated=self.report["generated"],
                        target=public["sections"][i]["target"],
                        mark="correct",
                        note=domain,
                        revision="",
                    )
                )
                self.assertEqual(saved["domain"], domain)
        later = self.now + timedelta(hours=2)
        self.assertIsNone(Timing(self.cfg).day_work_reason(self.report, later))
        self.assertEqual(sources.inputs(self.cfg, later, [])["user_annotations"], [])
        for i, domain in enumerate(exploration.DOMAINS, 1):
            self.assertEqual(
                [a["note"] for a in self.feedback.recent_marks(later, 30, domain)], [domain]
            )
            self.assertEqual(
                list(dataset.load_case(cases[domain])["annotations"]), [public["sections"][i]["target"]]
            )
        self.assertNotIn("new idea", json.dumps(sources.inputs(self.cfg, later + timedelta(days=1))))
        revised = dict(self.report, generated=later.isoformat())
        self.assertEqual(exploration.display_sections(self.cfg, revised), self.report["sections"])

    def test_knowledge_has_no_work_signals_or_team_access(self):
        calls = []

        def answer(prompt, data, schema, archive, **kwargs):
            calls.append((data, kwargs))
            if "draft" in data:
                archive.save("tools.json.gz", {"calls": [{"type": "web_search"}]})
                return dict(reviews=[self.vote])
            return dict(ideas=[dict(self.idea, evidence=["https://example.org/paper"])])

        with (
            patch.object(Research, "run_agent", side_effect=answer),
            patch.object(exploration, "work_signals", side_effect=AssertionError),
            patch.object(exploration, "datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = self.now
            for _ in range(2):
                exploration.explore(
                    self.cfg, "knowledge", self.report, None, self.now + timedelta(minutes=5)
                )
        self.assertEqual(len(calls), 2)
        self.assertNotIn("user_annotations", calls[0][0])
        for data, kwargs in calls:
            self.assertNotIn("signals", data)
            self.assertTrue(kwargs["public_only"])
            self.assertFalse(kwargs["replay"])
        self.assertEqual(len(exploration.memory(self.cfg, "knowledge", self.now)), 1)
        self.assertFalse(exploration.memory(self.cfg, "workflow", self.now))

    def test_work_is_published_before_exploration_failure(self):
        self.file.unlink()
        seen = []

        def fail(cfg, domain, *args):
            seen.append(domain)
            self.assertEqual(dataset.read(cfg.latest)["headline"], "work")
            raise TimeoutError()

        agent = runtime.Agent(self.cfg)
        with (
            patch.object(agent, "generate", return_value=self.report),
            patch.object(exploration, "explore", side_effect=fail),
            patch.object(runtime, "notify_after_publish") as notify,
            patch.object(runtime, "datetime", wraps=datetime) as clock,
            patch.object(exploration, "datetime", wraps=datetime) as other,
        ):
            clock.now.return_value = other.now.return_value = self.now
            agent.run()
            agent.run()
            notify.assert_called_once()
        self.assertEqual(seen, list(exploration.DOMAINS))
        self.assertEqual(dataset.read(self.file), self.report)

    def test_broken_workflow_does_not_hide_or_renumber_knowledge(self):
        for domain in exploration.DOMAINS:
            path = self.cfg.state / "exploration" / domain / (self.day + ".json")
            path.parent.mkdir(parents=True)
            entry = dict(self.idea, domain=domain, sources=[], shown_at=self.now.isoformat())
            dataset.store(path, dict(generated=self.report["generated"], items=[entry]))
        publish(self.cfg, self.report, self.now)
        target = dataset.read(self.cfg.latest)["sections"][-1]["target"]
        (self.cfg.state / "exploration/workflow" / (self.day + ".json")).write_text("{")
        publish(self.cfg, self.report, self.now)
        public = dataset.read(self.cfg.latest)
        self.assertEqual(len(public["sections"]), 2)
        self.assertEqual(public["sections"][1]["target"], target)
        self.assertFalse(any(row["target"] == target for row in public["feedback_history"]))

    def test_no_public_lookup_no_knowledge_card(self):
        def answer(prompt, data, schema, archive, **kwargs):
            if "draft" in data:
                archive.save("tools.json.gz", {"calls": []})
                return dict(reviews=[self.vote])
            return dict(ideas=[dict(self.idea, evidence=["https://example.org/paper"])])

        with (
            patch.object(Research, "run_agent", side_effect=answer),
            patch.object(exploration, "datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = self.now
            exploration.explore(
                self.cfg, "knowledge", self.report, None, self.now + timedelta(minutes=5)
            )
        self.assertEqual(exploration.display_sections(self.cfg, self.report), self.report["sections"])

    def test_disabled_and_config(self):
        self.assertFalse(AgentConfig.parse("generic", dict(prompt="p")).exploration)
        with self.assertRaises(ValueError):
            AgentConfig.parse("a", dict(prompt="p", exploration="true"))
