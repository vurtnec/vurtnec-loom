"""End-to-end Loom dispatch with disposable state and a local stand-in Codex CLI."""

import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from personal_agent import dataset, watchlist
from personal_agent.config import AgentConfig
from personal_agent.notices import notice_key
from personal_agent.runtime import Agent
from personal_agent.timing import Timing
from scheduler.daemon import SchedulerDaemon
from scheduler.schedule_loader import parse_task_ref


def at(hour, minute=0, day=22):
    return datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai"))


def proposal(**extra):
    item = dict(
        subject_key="trip/hotel/booking",
        question="started?",
        check_for="stage",
        decision="booking",
        baseline="pending",
        source_url="https://example.org/a",
        check_at=at(16, 30).isoformat(),
        expires_at=at(18).isoformat(),
        window_at=at(17).isoformat(),
    )
    return item | extra


class WatchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.report = dict(generated=at(8).isoformat(), headline="title", sections=[])
        self.patch = patch.dict(os.environ, HOME=tmp.name)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def add(self, *items):
        watchlist.migrate(self.path)
        return watchlist.propose(self.path, items, at(10), self.report)

    def test_cross_day_import_does_not_replay_or_require_edition(self):
        path = self.path / "2026-12-21.json"
        item = proposal(status="pending", created=at(10, day=21).isoformat(), reviews=[], attempts=0)
        del item["subject_key"]
        dataset.store(path, dict(self.report, investigations=[item]))
        before = path.read_bytes()
        watchlist.migrate(self.path)
        self.assertEqual(before, path.read_bytes())
        self.assertEqual(self.add(proposal(question="Has this begun?")), [])
        dest, task, reason = watchlist.next_task(self.path, at(16, 31))
        self.assertEqual(reason, "time")
        watchlist.resolve(
            task,
            dict(finding="deferred", outcome="wait", next_check=at(16, 50).isoformat()),
            at(16, 32),
            reason,
        )
        dataset.store(dest, task)
        watchlist.migrate(self.path)
        self.assertIsNone(watchlist.next_task(self.path, at(16, 40)))
        path.unlink()
        _, resumed, _ = watchlist.next_task(self.path, at(16, 50))
        self.assertEqual(len(resumed["reviews"]), 1)
        self.assertEqual(task["id"], resumed["id"])

    def test_same_subject_across_urls_but_distinct_regions(self):
        self.assertEqual(
            len(
                self.add(
                    proposal(),
                    proposal(
                        subject_key=" TRIP/hotel/booking ",
                        question="reworded",
                        source_url="https://example.org/b",
                    ),
                    proposal(subject_key="trip/train/booking"),
                )
            ),
            2,
        )
        self.assertEqual(
            notice_key(proposal(), "question"), notice_key(proposal(question="reworded"), "question")
        )

    def test_window_and_event_reminders(self):
        self.add(proposal())
        _, task, _ = watchlist.next_task(self.path, at(16, 30))
        old = dict(
            finding="pending",
            impact="booking",
            outcome="notify",
            evidence_url=task["source_url"],
            evidence_at=at(9).isoformat(),
        )
        for now, pending in [(at(16, 10), True), (at(16, 31), False), (at(17), True)]:
            with self.assertRaises(ValueError):
                watchlist.resolve(task, dict(old, window_pending=pending), now, "time")
        watchlist.resolve(task, dict(old, window_pending=True), at(16, 32), "time")
        self.assertEqual(task["status"], "notify")

    def test_expiry_without_model_and_approved_day_followup(self):
        cfg = AgentConfig("one", "test")
        cfg.state.mkdir(parents=True)
        watchlist.migrate(cfg.state)
        report = dict(self.report, next_work=dict(at=at(11).isoformat(), reason="review"))
        path = cfg.state / "2026-12-22.json"
        dataset.store(path, report)
        agent = Agent(cfg)
        result = dict(update={}, proposals=[proposal()], next_work=dict(at="", reason="stop"))
        with (
            patch("personal_agent.runtime.datetime", wraps=datetime) as dt,
            patch.object(agent.research, "ask_model", return_value=result) as model,
        ):
            dt.now.return_value = at(11)
            agent.run()
            self.assertEqual(len(list(watchlist.records(cfg.state))), 1)
            self.assertNotIn("booking", cfg.latest.read_text())
            self.assertNotIn("proposals", dataset.read(path))
            dt.now.return_value = at(18, 1)
            agent.run()
            self.assertEqual(model.call_count, 1)
            self.assertEqual(next(watchlist.records(cfg.state))[1]["status"], "expired")

    def test_validation(self):
        for invalid in [
            dict(prompt=""),
            dict(argv=["/bin/echo"]),
            dict(backend="other"),
            dict(cron="every hour"),
            dict(cron="0 2 * * *", daily_at="04:00"),
            dict(adaptive="true"),
            dict(active_hours=["00:00", "00:00"]),
            dict(active_weekdays=[0]),
            dict(profile="../outside"),
            dict(timezone="No/Such"),
            dict(profile="invalid"),
            dict(context_file="../x"),
        ]:
            with self.assertRaises(ValueError):
                parse_task_ref(
                    dict(name="one", task=dict({"type": "personal_agent", "prompt": "go"}, **invalid))
                )
        with self.assertRaises(ValueError):
            parse_task_ref(dict(name="../outside", task=dict(type="personal_agent", prompt="go")))
        self.assertIsNone(parse_task_ref(dict(task=dict(type="inline", prompt="x"))).agent)
        cfg = AgentConfig("no-poll", "brief", active_hours=("07:00", "20:00"))
        self.assertFalse(Timing(cfg).due(at(22))["due"])


class Dispatch(unittest.IsolatedAsyncioTestCase):
    async def test_two_agents_end_to_end(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            schedules = root / "jobs"
            schedules.mkdir()
            config = root / "config.yaml"
            config.write_text(
                json.dumps(
                    dict(
                        daemon=dict(schedules_dir=str(schedules)),
                        history=dict(history_file=str(root / "history.json")),
                    )
                )
            )
            # Choose an IANA zone currently in the morning so the real worker runs once at any UTC hour.
            zone = next(
                z
                for z in (f"Etc/GMT{n:+d}" for n in range(-12, 13))
                if 9 <= datetime.now(ZoneInfo(z)).hour < 12
            )
            for name in ["alpha", "beta"]:
                (root / name).write_text("notes for " + name)
                task = dict(
                    type="personal_agent",
                    prompt="monitor " + name,
                    timezone=zone,
                    project_dir=temp,
                    context_file=name,
                )
                (schedules / (name + ".yaml")).write_text(json.dumps(dict(name=name, task=task)))
            cli = root / "codex"
            cli.write_text("""#!/usr/bin/env python3
import sys,json
from pathlib import Path
from datetime import datetime,timedelta
args=sys.argv
assert args[args.index('-s')+1]=='read-only'
assert not any('.command=' in arg for arg in args)
text=sys.stdin.read()
data=json.loads(text.splitlines()[-1])
assert set(data) <= {'now','context','snapshot_at','draft','user_annotations','previous','investigation_history'}
name=data['context'].split()[-1]
assert 'monitor '+name in text
now=datetime.fromisoformat(data['now'])
if 'draft' in data:
    result=dict(verdict='keep',note='verified',attention='none',final=data['draft']['candidate'])
else:
    watch=dict(subject_key='same',question='pending',baseline='old',decision='check',check_for='change',source_url='https://example.org/test',window_at='',check_at=(now+timedelta(hours=1)).isoformat(),expires_at=(now+timedelta(days=2)).isoformat())
    report=dict(headline=name,sections=[],summary='',context='',subject_key='',next_work=dict(at='',reason='stop'),proposals=[watch])
    result=dict(candidate=report,evidence=[])
Path(args[args.index('-o')+1]).write_text(json.dumps(result))
""")
            cli.chmod(0o700)
            with patch.dict(os.environ, HOME=temp, CODEX_BIN=str(cli)):
                daemon = SchedulerDaemon(str(config))
                daemon.load_schedules()
                self.assertEqual(len(daemon.schedules), 2)
                daemon._running = True
                await daemon._poll_cycle()
                await asyncio.gather(*list(daemon._active_tasks.values()))
                daemon = SchedulerDaemon(str(config))
                daemon.load_schedules()
                for schedule in daemon.schedules:
                    cfg = schedule.task.agent
                    self.assertTrue(daemon.execution_log.get_last_run(cfg.name)["success"])
                    self.assertEqual(dataset.read(cfg.latest)["headline"], cfg.name)
                    self.assertEqual(len(list(watchlist.records(cfg.state))), 1)
                    self.assertFalse(daemon.trigger_engine.evaluate(cfg.name).fired)
                    self.assertEqual(
                        len(list((cfg.state / "dataset").glob("*/*/challenge/manifest.json"))), 1
                    )
