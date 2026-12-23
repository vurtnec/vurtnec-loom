"""Offline publication and delivery contracts, with no live models or recipients."""
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch, AsyncMock

import yaml

from integrations.glance import Cards, layout
from personal_agent import dataset
from personal_agent.project import prepare_state
from personal_agent.result import TurnResult
from scheduler.agent_executor import deliver_outputs
from scheduler.execution_log import ExecutionLog
from scheduler.runner import TaskRunner
from scheduler.schedule_loader import load_schedule


class OutputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.schedules = self.root / "schedules"
        self.schedules.mkdir()

    def job(self, name, **options):
        path = self.schedules / (name + ".yaml")
        path.write_text(yaml.safe_dump(dict(name=name, type="personal_agent",
                                            instructions="Find changes", project=str(self.root), **options)))
        job = load_schedule(path)
        prepare_state(job.task.agent.state)
        return job

    async def test_quiet_publications_are_per_agent_and_hide_private_fields(self):
        agents = ["one", "two"]
        spec = {"pages": [{"name": "Home", "widgets": [
            {"type": "personal_agent", "agent": name} for name in agents
        ]}]}
        _, widgets = layout(spec, 8080, 8081)
        cards = Cards(self.schedules, widgets)
        for route, name in zip(widgets, agents):
            job = self.job(name, publish={"glance": True}, notify={"channel": "feishu", "target": "me"})
            agent = job.task.agent
            stamp = datetime.now(timezone.utc).isoformat()
            dataset.store(agent.latest, dict(headline=name, generated=stamp, sections=[],
                                            context="private", alerts=[
                dict(finding="changed", impact="read", checked=stamp)
            ]))
            with patch("scheduler.notifiers.personal.deliver", new_callable=AsyncMock) as send:
                status = await deliver_outputs(job, TurnResult("quiet", latest=str(agent.latest)), {})
                send.assert_not_awaited()
            self.assertEqual(status["publication"], "published")
            cfg, _ = cards.get(route)
            public = dataset.read(cfg.state / "glance.json")
            self.assertEqual(public["headline"], name)
            self.assertNotIn("context", public)
            self.assertEqual(public["sections"][0]["target"], "investigation-" + stamp)
        self.job("one", publish={"glance": False})
        with self.assertRaises(KeyError):
            cards.get(next(iter(widgets)))

    async def test_unbound_personal_alias_never_falls_back_to_group(self):
        job = self.job("reader", notify={"channel": "feishu", "target": "personal"})
        decision = TurnResult("published", True, "private", notice_key="one")
        config = {"feishu": {"webhook_url": "https://example.invalid"}}
        with patch("scheduler.notifiers.personal._send_direct") as direct:
            details = await deliver_outputs(job, decision, config)
            direct.assert_not_called()
        self.assertEqual(details["notification"], "failed")

    async def test_repeated_subject_does_not_send_twice(self):
        job = self.job("reader", notify={"channel": "feishu", "target": "me"})
        with patch("scheduler.notifiers.personal.deliver", return_value=True) as send:
            for text in ("old", "reworded"):
                decision = TurnResult("published", True, text, notice_key="one")
                details = await deliver_outputs(job, decision, {})
            self.assertEqual(details["notification"], "duplicate")
            self.assertEqual(send.await_count, 1)

    async def test_legacy_webhook_cannot_see_a_private_summary(self):
        job = self.job("reader", notifications={"on_success": [{"type": "feishu"}]})
        runner = TaskRunner(self.root, {}, ExecutionLog(self.root / "journal.json"))
        runner._send_notifications = AsyncMock(return_value=True)
        with patch("scheduler.agent_executor.run_process", return_value=TurnResult("published", True, "private")):
            await runner._execute_schedule(job, {})
        context = runner._send_notifications.await_args.args[1]
        self.assertEqual(context["last_response"], "Personal agent completed")
