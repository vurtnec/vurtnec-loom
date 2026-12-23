"""Offline checks for the scheduler boundary. All files live in temporary directories."""

from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import yaml

from scheduler.daemon import SchedulerDaemon
from scheduler.execution_log import ExecutionLog
from scheduler.manual import allowed
from scheduler.schedule_loader import load_schedule


class ExecutionHistoryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "history.json"
        self.log = ExecutionLog(self.path, max_entries=2)

    def test_full_legacy_journal_and_interleaved_completions(self):
        legacy = {"schedule_name": "legacy", "success": True, "end_time": "2026-01-01T00:00:00"}
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                self.path.write_text(json.dumps([legacy, legacy]))
                self.assertEqual(self.log.get_last_run("legacy"), legacy)
                first = self.log.record_start("a", datetime.now())
                second = self.log.record_start("b", datetime.now())
                self.assertNotEqual(first, second)
                order = [first, second]
                for run_id in reversed(order) if reverse else order:
                    self.log.record_end(run_id, success=run_id == first, iterations=2 if run_id == first else 5)
                rows = self.log.get_all_records()
                self.assertEqual([(row["run_id"], row["success"], row["iterations"]) for row in rows],
                                 [(first, True, 2), (second, False, 5)])
                self.assertTrue(all(row["end_time"] for row in rows))

    def test_only_completed_runs_are_eligible_for_eviction(self):
        active = [self.log.record_start(name, datetime.now()) for name in ("one", "two", "three")]
        self.assertEqual([row["run_id"] for row in self.log.get_all_records()], active)
        self.log.record_end(active[1], success=True)
        self.assertEqual([row["run_id"] for row in self.log.get_all_records()], [active[0], active[2]])

    def test_one_shot_process_does_not_overwrite_daemon_history(self):
        daemon = self.log.record_start("daemon", datetime.now())
        script = """
from datetime import datetime
from scheduler.execution_log import ExecutionLog
import sys
history = ExecutionLog(sys.argv[1], max_entries=2)
run_id = history.record_start("cli", datetime.now())
history.record_end(run_id, success=False, error="interrupted")
"""
        subprocess.run([sys.executable, "-c", script, str(self.path)],
                       cwd=Path(__file__).resolve().parents[1], timeout=10, check=True)
        self.log.record_end(daemon, success=True, details={"agent_status": "quiet"})
        self.assertEqual(self.log.get_last_run("cli")["error"], "interrupted")
        self.assertEqual(self.log.get_last_run("daemon")["agent_status"], "quiet")


class ScheduleContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.jobs = self.root / "schedules"
        self.jobs.mkdir()
        self.path = self.jobs / "job.yaml"

    def test_short_form_separates_agent_settings_and_delivery(self):
        self.path.write_text("""
name: library
type: personal_agent
instructions: Find new editions
reasoning: high
model: astra-6.3
schedule:
  cron: "0 10 * * *"
  adaptive: false
  timezone: UTC
  active_hours: ["07:00", "21:00"]
  active_weekdays: [6, 7]
notify:
  channel: feishu
  target: reader
publish:
  glance: true
""")
        job = load_schedule(self.path)
        agent = job.task.agent
        self.assertEqual(agent.prompt, "Find new editions")
        self.assertEqual(agent.model, "gpt-6.3-astra")
        self.assertEqual(agent.cron, "0 10 * * *")
        self.assertFalse(agent.adaptive)
        self.assertTrue(agent.compaction)
        self.assertIsNone(agent.project)
        self.assertTrue(job.publish_glance)
        self.assertEqual(job.reminder.settings, {"target": "reader"})
        self.assertFalse(allowed(job, "feishu"))
        self.assertTrue(allowed(job, "cli"))

    async def test_feishu_manual_run_uses_shared_model_and_only_replies_to_chat(self):
        job = dict(name="lookup", trigger={"type": "cron", "cron": "0 10 * * *"},
                   task={"type": "inline", "prompt": "query", "backend": "claude"},
                   notifications={"on_success": [{"type": "email"}]})
        self.path.write_text(yaml.safe_dump(job))
        daemon = SchedulerDaemon(config={"defaults": {"model": "gpt-5.6-sol"}}, base_dir=self.root)
        daemon.load_schedules()
        daemon.runner._execute_inline = AsyncMock(return_value={"success": True, "response_text": "ready"})
        daemon.runner._send_notifications = AsyncMock()
        reply = AsyncMock()
        with patch("scheduler.provider_models._claude_settings_default_model", return_value="glm-5.2[1M]"):
            self.assertTrue(await daemon.run_schedule_now("lookup", "feishu", reply))
        args = daemon.runner._execute_inline.await_args.args
        self.assertEqual(args[1], "glm-5.2[1M]")
        self.assertEqual(args[2]["source"], "feishu")
        reply.assert_awaited_once_with(True, "ready", None)
        daemon.runner._send_notifications.assert_not_awaited()
        self.path.write_text(yaml.safe_dump(dict(job, enabled=False)))
        self.assertNotIn("lookup", daemon.manual_schedules("feishu"))
        with self.assertRaises(ValueError):
            await daemon.run_schedule_now("lookup", "feishu", reply)
        daemon.runner._execute_inline.assert_awaited_once()
