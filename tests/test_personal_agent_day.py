import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import PropertyMock, patch

from personal_agent import dataset, feedback, runtime
from personal_agent.config import AgentConfig
from personal_agent.runtime import Agent


@contextmanager
def state(folder):
    with patch.object(AgentConfig, "state", new_callable=PropertyMock, return_value=folder):
        yield


def at(hour, minute=0, day=22):
    return datetime(2026, 12, day, hour, minute, tzinfo=AgentConfig("test", "prompt").zone)


class DayWorkTest(unittest.TestCase):
    def setUp(self):
        self.agent = Agent(AgentConfig("test", "test", active_hours=("08:00", "18:00"),
                                       active_weekdays=(1, 2, 3, 4, 5)))
        self.feedback = self.agent.clock.feedback
        fake = patch.object(feedback, "datetime", wraps=datetime)
        self.clock = fake.start()
        self.addCleanup(fake.stop)

    def test_plan_window(self):
        for timestamp in (at(11), at(8, 29, 23), at(19), at(9, day=23)):
            with self.subTest(timestamp=timestamp), self.assertRaises(ValueError):
                self.agent.clock.work_plan(dict(at=timestamp.isoformat(), reason="查看进展"), at(11))
        plan = self.agent.clock.work_plan(dict(at="2026-12-22T00:30:00Z", reason="开始工作"), at(8))
        self.assertEqual(plan["at"], at(8, 30).isoformat())
        self.assertEqual(self.agent.clock.work_plan(plan, at(8, day=26))["at"], "")
        for now in (at(7, 59), at(19), at(12, day=23), at(12, day=26)):
            self.assertFalse(
                self.agent.clock.day_work_reason(dict(generated=at(8).isoformat(), next_work=plan), now)
            )

    def test_existing_briefing_plans_reviews_and_stops_without_republishing_an_edition(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            original = dict(
                generated=at(8).isoformat(), headline="原报告", sections=[], investigations=[]
            )
            path = folder / "2026-12-22.json"
            dataset.store(path, original)
            plan = dict(at=at(11, 15).isoformat(), reason="上午讨论后")
            later = dict(at=at(15, 10).isoformat(), reason="下午回看")
            stop = dict(at="", reason="今天已没有需要再看的事")
            finding = dict(
                finding="发现新约束", impact="调整今天的选择", evidence_url="https://example.com/design"
            )
            with (
                state(folder),
                patch.object(sys, "argv", ["report"]),
                patch.object(self.agent, "inputs", return_value={}),
                patch.object(
                    self.agent.research,
                    "ask_model",
                    side_effect=[
                        {"next_work": plan},
                        {"next_work": later, "update": finding},
                        {
                            "next_work": stop,
                            "update": dict.fromkeys(finding, ""),
                            "review_summary": "设计已更正，无需跟进。",
                        },
                    ],
                ) as ai,
                patch.object(runtime, "datetime", new=self.clock) as clock,
            ):
                for now, expected_count in [
                    (at(8, 30), 1),
                    (at(10), 1),
                    (at(11, 17), 2),
                    (at(11, 18), 2),
                    (at(15, 10), 3),
                    (at(16), 3),
                ]:
                    clock.now.return_value = now
                    self.agent.run()
                    self.assertEqual(ai.call_count, expected_count)
                    if now == at(11, 17):
                        self.assertTrue(dataset.read(self.agent.cfg.latest)["last_review"]["added"])
                public = dataset.read(self.agent.cfg.latest)
                self.assertEqual(public["generated"], original["generated"])
                self.assertEqual(public["headline"], original["headline"])
                self.assertEqual(public["next_work"], stop)
                self.assertNotIn("last_scan", public)
                self.assertEqual(
                    public["last_review"],
                    dict(
                        started=at(15, 10).isoformat(),
                        finished=at(15, 10).isoformat(),
                        added=False,
                        summary="设计已更正，无需跟进。",
                    ),
                )
                self.assertEqual([alert["finding"] for alert in public["alerts"]], [finding["finding"]])
                self.assertNotIn("quiet_reviews", public)
                post, quiet = public["replies"]
                self.assertEqual(post["target"], public["alerts"][0]["target"])
                self.assertEqual(quiet["summary"], public["last_review"]["summary"])
                self.assertFalse(self.agent.clock.due(at(17))["due"])
                for row in (post, quiet):
                    self.feedback.save_feedback(
                        dict(
                            generated=original["generated"],
                            target=row["target"],
                            mark="agree",
                            note="",
                            revision="",
                        )
                    )
                self.assertEqual(
                    set(self.feedback.read_feedback(original["generated"])),
                    {post["target"], quiet["target"]},
                )
                self.assertEqual(
                    self.agent.clock.day_work_reason(dataset.read(path), at(17)), "feedback"
                )
                self.assertEqual(len(list((folder / "dataset" / path.stem).glob("day-work-*"))), 3)

    def test_quiet_checks_survive_later_checks_and_feedback_without_extra_replies(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            state(Path(tmp)),
            patch.object(self.agent, "inputs", return_value={}),
            patch.object(self.agent.research, "ask_model") as ai,
            patch.object(runtime, "datetime", new=self.clock) as clock,
        ):
            path = Path(tmp) / "2026-12-22.json"
            report = dict(generated=at(8).isoformat(), headline="原报告", sections=[])
            for hour, trigger in [(10, "scheduled"), (11, "feedback"), (12, "scheduled")]:
                clock.now.return_value = at(hour, 4)
                ai.return_value = dict(
                    next_work=dict(at=at(14).isoformat(), reason="下午回看"),
                    review_summary=f"{hour} 时核对完成",
                )
                with dataset.recording(Path(tmp), at(hour), "day-work", path.stem) as archive:
                    self.agent.run_day_work(path, report, at(hour), archive, trigger)
                    self.assertNotIn("notice_key", archive.manifest)
                report = dataset.read(path)
            self.assertEqual(
                [row["summary"] for row in feedback.thread_replies(report)],
                ["10 时核对完成", "12 时核对完成"],
            )

    def test_retry_does_not_start_early_or_on_the_next_day(self):
        report = dict(
            generated=at(8).isoformat(),
            next_work=dict(at=at(12).isoformat(), reason="午间回看"),
            work_retry_after=at(12, 10).isoformat(),
        )
        self.assertFalse(self.agent.clock.day_work_reason(report, at(12, 9)))
        self.assertTrue(self.agent.clock.day_work_reason(report, at(12, 10)))
        self.assertFalse(self.agent.clock.day_work_reason(report, at(9, day=23)))

    def test_corrections_replan_between_scans_and_can_reopen_a_finished_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / "2026-12-22.json"
            original_plan = dict(at=at(15).isoformat(), reason="下午讨论后")
            stamp = at(8).isoformat()
            finding = dict(target="day-test", finding="设计有新约束", impact="影响选型")
            last_scan = dict(
                at=at(10).isoformat(), finished=at(10, 4).isoformat(), summary="已核对设计", added=True
            )
            report = dict(
                generated=stamp,
                headline="原稿",
                sections=[],
                next_work=original_plan,
                last_scan=last_scan,
                last_work_at=at(10).isoformat(),
                day_updates=[finding],
            )
            dataset.store(path, report)
            with state(folder), patch.object(runtime, "datetime", new=self.clock) as clock:
                clock.now.return_value = at(11)
                self.assertIsNone(self.agent.clock.day_work_reason(report, at(11)))
                self.feedback.save_feedback(
                    dict(
                        generated=stamp,
                        target=feedback.plan_target(original_plan),
                        mark="correct",
                        note="讨论改到中午",
                        revision="",
                    )
                )
                self.assertEqual(self.agent.clock.day_work_reason(report, at(11)), "feedback")
                read_inputs = self.agent.inputs
                with (
                    patch.object(self.agent, "inputs", wraps=read_inputs) as snapshots,
                    patch.object(
                        self.agent.research,
                        "ask_model",
                        return_value={"next_work": dict(at=at(12).isoformat(), reason="中午讨论")},
                    ) as ai,
                    dataset.recording(folder, at(11), "day-work", path.stem) as archive,
                ):
                    self.agent.run_day_work(path, report, at(11), archive, "feedback")
                    self.assertEqual(ai.call_args.args[1]["current_marks"][0]["note"], "讨论改到中午")
                    snapshots.assert_called_once_with(at(11), sources_requested=[])
                    self.assertTrue(ai.call_args.kwargs["replay"])
                self.assertIsNone(self.agent.clock.day_work_reason(report, at(11)))
                self.assertEqual(self.agent.clock.day_work_reason(report, at(12)), "scheduled")
                self.assertEqual(report["last_work_at"], at(10).isoformat())
                self.assertEqual(report["last_scan"]["finished"], at(10, 4).isoformat())
                report["next_work"] = dict(at="", reason="已结束")
                dataset.store(path, report)
                clock.now.return_value = at(13)
                agreed = self.feedback.save_feedback(
                    dict(generated=stamp, target="day-test", mark="agree", note="", revision="")
                )
                self.assertEqual(agreed["original"], "设计有新约束 影响选型")
                self.assertEqual(self.agent.clock.day_work_reason(report, at(13)), "feedback")
                self.assertIsNone(self.agent.clock.day_work_reason(report, at(19)))
                with self.assertRaises(feedback.FeedbackConflict):
                    self.feedback.save_feedback(
                        dict(
                            generated=stamp,
                            target=feedback.plan_target(original_plan),
                            mark="agree",
                            note="",
                            revision="",
                        )
                    )

    def test_late_feedback_stays_with_the_published_round_and_is_consumed_on_receipt(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            state(Path(tmp)),
            patch.object(runtime, "datetime", new=self.clock) as clock,
        ):
            path = self.agent.cfg.state / "2026-12-22.json"
            original = dict(at=at(15, 30).isoformat(), reason="查车站入口")
            first = dict(generated=at(8).isoformat(), headline="报告", sections=[], next_work=original)
            later = dict(first, next_work=dict(at=at(17).isoformat(), reason="查预订结果"))
            for report in (first, later):
                clock.now.return_value = at(16)
                dataset.store(path, report)
                runtime.publish(self.agent.cfg, report, clock.now.return_value)
            target = feedback.plan_target(original)
            history = dataset.read(self.agent.cfg.latest)["feedback_history"]
            self.assertTrue(any(i["target"] == target and "15:30" in i["original"] for i in history))
            payload = dict(
                generated=first["generated"],
                target=target,
                mark="correct",
                note="这项由小李跟进",
                revision="",
            )
            correction = self.feedback.save_feedback(payload)
            self.assertIn("15:30", correction["original"])
            self.assertNotIn("17:00", correction["original"])
            self.assertEqual(self.agent.clock.day_work_reason(later, at(16)), "feedback")
            later["work_feedback"] = [correction]
            self.assertIsNone(self.agent.clock.day_work_reason(later, at(16)))
            clock.now.return_value = at(20)
            edit = self.feedback.save_feedback(
                dict(payload, note="小李负责，我只看结果", revision=correction["annotated_at"])
            )
            self.assertIsNone(self.agent.clock.day_work_reason(later, at(20)))
            self.assertIn(
                edit, self.agent.inputs(at(8, day=23), sources_requested=[])["user_annotations"]
            )
            tomorrow = dict(generated=at(8, day=23).isoformat(), next_work=dict(at="", reason="已结束"))
            clock.now.return_value = at(10, day=23)
            self.feedback.save_feedback(dict(payload, mark="agree", revision=edit["annotated_at"]))
            self.assertEqual(self.agent.clock.day_work_reason(tomorrow, at(10, day=23)), "feedback")
