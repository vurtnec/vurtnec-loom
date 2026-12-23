"""Scheduling and notification contracts for an agent with no host extensions."""

import json
import os
import tempfile
import unittest
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from personal_agent import dataset, readiness
from personal_agent.config import AgentConfig
from personal_agent.notices import notify_after_publish
from personal_agent.project import Project, prepare_state
from personal_agent.runtime import Agent
from personal_agent.timing import Timing


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.cfg = AgentConfig.parse("reading", dict(
            prompt="Track my reading", cron="0 6,12,21 * * *",
            adaptive=False, active_hours=["06:00", "23:00"], active_weekdays=[6],
        ))
        self.cfg.state.mkdir(parents=True)
        self.now = datetime(2026, 12, 26, 22, 15, tzinfo=self.cfg.zone)

    def test_restart_coalesces_slots_and_ignores_adaptive_appointments(self):
        raw = json.loads(json.dumps(asdict(self.cfg)))
        cfg = AgentConfig.parse(raw.pop("name"), raw)
        self.assertEqual(cfg, self.cfg)
        self.assertFalse(readiness(cfg, self.now.replace(day=25))["due"])
        self.assertFalse(readiness(cfg, self.now.replace(hour=23))["due"])
        self.assertTrue(readiness(cfg, self.now)["due"])
        clock = Timing(cfg)
        slot = clock.slot(self.now)
        self.assertEqual(slot.hour, 21)
        report = dict(generated=self.now.replace(hour=6).isoformat(),
                      next_work=dict(at=self.now.replace(hour=7).isoformat(), reason="watch"))
        self.assertEqual(clock.day_work_reason(report, self.now), "scheduled")
        report["schedule_slot"] = slot.isoformat()
        self.assertIsNone(clock.day_work_reason(report, self.now))

    def test_only_an_approved_current_finding_can_be_sent(self):
        meta = dict(status="complete", challenge="revise", notice_key="reading", attention="notify")

        def decide(**changes):
            return notify_after_publish(self.cfg, dataset.Run(self.home, meta | changes), self.now, "news")

        self.assertTrue(decide().should_notify)
        self.assertEqual(decide().notice_key, "reading")
        for denied in [dict(challenge="suppress"), dict(status="failed"), dict(attention="none"),
                       dict(notice_expires=self.now.isoformat()), dict(notice_key="")]:
            self.assertFalse(decide(**denied).should_notify)
        recovered = notify_after_publish(self.cfg, None, self.now, "")
        self.assertEqual(recovered.status, "quiet")
        self.assertFalse(recovered.should_notify)
        self.assertFalse(recovered.summary)

    def test_no_automatic_project_access_and_private_state_per_agent(self):
        root = self.home / "notes"
        root.mkdir()
        (root / "book.md").write_text("only when requested")
        agents = [AgentConfig.parse(name, dict(prompt="read", project=str(root))) for name in ("a", "b")]
        for cfg in agents:
            prepare_state(cfg.state)
        with patch.object(Project, "entries", side_effect=AssertionError), patch.object(
            Project, "text", side_effect=AssertionError
        ):
            for cfg in [self.cfg, *agents]:
                self.assertNotIn("context", Agent(cfg).inputs(self.now))
        self.assertNotEqual(agents[0].state, agents[1].state)
        self.assertTrue(agents[0].state.is_relative_to(root.resolve()))
        self.assertEqual(Project(root).project_read("book.md")["text"], "only when requested")
        with self.assertRaises(ValueError):
            Project(root).project_read(".loom/personal-agents/a/latest.json")
