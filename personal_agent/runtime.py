"""Run one due unit under the schedule lock. All output goes through the final review."""

import fcntl
import os
import sys
from datetime import datetime, timedelta

from . import continuity, dataset, exploration, sources, watchlist
from .notices import notice_key, notify_after_publish
from .project import prepare_state
from .publisher import publish
from .research import Research
from .result import TurnResult
from .schema import DAY_FINDING, NEXT_WORK, PROPOSAL, REVIEW, SCHEMA, STR, array, obj
from .timing import Timing


class Agent:
    def __init__(self, cfg):
        self.cfg = cfg
        self.clock = Timing(cfg)
        self.project_root = cfg.project_root if cfg.project else None
        self.research = Research(cfg)

    def inputs(self, now, sources_requested=None):
        data = sources.inputs(self.cfg, now, sources_requested)
        if sources_requested is None:
            continuity.attach(self.cfg, now, data)
        elif sources_requested:
            continuity.attach(self.cfg, now, data, summary_only=True)
        return data

    def accept(self, report, proposals, now, archive):
        if not self.cfg.adaptive:
            return
        ids = watchlist.propose(
            self.cfg.state, proposals, now, report, project_root=self.project_root
        )
        if ids:
            archive.manifest["watch_ids"] = ids

    def generate(self, now, archive=None):
        data = self.inputs(now)
        prompt = self.research.prompt()
        report = self.research.ask_model(
            prompt,
            data,
            SCHEMA,
            archive,
            team=True,
            deadline=self.clock.deadline(now) if archive else None,
        )
        proposed = report.pop("next_work")
        report["work_feedback"] = [
            m for m in data["user_annotations"] if m["annotated_at"][:10] == now.date().isoformat()
        ]
        try:
            report["next_work"] = self.clock.work_plan(proposed, datetime.now(self.cfg.zone))
        except ValueError:
            # Publish the briefing on time. The runner will ask again just for today's plan.
            pass
        report.update(
            generated=now.isoformat(timespec="minutes"),
            preview=False,
            model=self.cfg.model,
            effort=self.cfg.effort,
        )
        if not report["headline"].strip() or not all(s["text"].strip() for s in report["sections"]):
            raise ValueError("Incomplete briefing")
        if archive:
            self.accept(report, report.pop("proposals", []), datetime.now(self.cfg.zone), archive)
            archive.manifest["notice_key"] = notice_key(report, "headline")
        return report

    def run_day_work(self, path, report, now, archive, trigger, slot=None):
        planning = trigger != "scheduled"
        deadline = self.clock.deadline(now)
        archive.manifest.update(
            report_generated=report["generated"],
            annotations="annotations/" + self.clock.feedback.annotation_name(report),
            planning_only=planning,
            trigger=trigger,
        )
        report["work_retry_after"] = (now + timedelta(minutes=10)).isoformat()
        dataset.store(path, report)
        data = self.inputs(now, sources_requested=[]) if trigger == "feedback" else self.inputs(now)
        data["today_briefing"] = {k: report[k] for k in ("headline", "sections", "generated")}
        data["last_work_at"] = report.get(
            "last_work_at", report.get("evidence_as_of", report["generated"])
        )
        data["appointment"] = report.get("next_work")
        data["last_scan"] = report.get("last_scan")
        data["previously_considered_marks"] = report.get("work_feedback", [])
        marks = [
            m
            for m in data.get("user_annotations", [])
            if m["annotated_at"][:10] == now.date().isoformat()
        ]
        data["current_marks"] = marks
        data["reported_today"] = [*watchlist.alerts(self.cfg.state, now), *report.get("day_updates", [])]
        prompt = self.research.prompt()
        schema = obj(next_work=NEXT_WORK)
        if planning:
            prompt += "\n今天的报告已发布。这一轮只决定下次工作时间，用现有输入即可。"
            if trigger == "feedback":
                prompt += "\n用户在两次扫描之间改了标注。对照新旧标注、上一次扫描结果和已有预约，重新决定是否保留原时间、提前、推迟、重开或结束。"
        else:
            prompt += "\n核对本次出现的新事实。对照 reported_today，避免重复提醒。保留原报告，另写本次检查结果。"
            schema = obj(
                next_work=NEXT_WORK, update=DAY_FINDING, review_summary=STR, proposals=array(PROPOSAL)
            )
        result = self.research.ask_model(
            prompt,
            data,
            schema,
            archive,
            replay=trigger == "feedback",
            deadline=deadline,
            team=not planning,
        )
        finished = datetime.now(self.cfg.zone)
        plan = self.clock.work_plan(result["next_work"], finished)
        update = result.get("update", {})
        added = False
        if update.get("finding", "").strip() and finished < deadline:
            if not update["impact"].strip() or not watchlist.reference(
                update["evidence_url"], self.project_root
            ):
                raise ValueError("A daytime finding needs a source and impact")
            if not any(
                notice_key(a, "finding") == notice_key(update, "finding") for a in data["reported_today"]
            ):
                report.setdefault("day_updates", []).append(
                    dict(
                        update,
                        target="day-" + finished.isoformat(),
                        checked=finished.isoformat(),
                        expires_at=deadline.isoformat(),
                    )
                )
                archive.manifest["notice_key"] = notice_key(update, "finding")
                added = True
        if not planning:
            self.accept(report, result.get("proposals", []), finished, archive)
            summary = result.get("review_summary", "").strip() or plan["reason"]
            # Findings already have a permanent reply in day_updates. Quiet checks never trigger notices.
            if not added:
                report.setdefault("quiet_reviews", []).append(
                    dict(finished=finished.isoformat(), summary=summary)
                )
            report.update(
                last_work_at=now.isoformat(),
                last_scan=dict(
                    at=now.isoformat(),
                    finished=finished.isoformat(),
                    added=added,
                    summary=summary,
                    update=update,
                    reason=plan["reason"],
                ),
            )
        report.update(next_work=plan, work_feedback=marks, planned_at=finished.isoformat())
        if slot:
            report["schedule_slot"] = slot.isoformat()
        report.pop("work_retry_after", None)
        archive.save(
            "accepted.json.gz",
            dict(next_work=plan, day_updates=report.get("day_updates", []), work_feedback=marks),
        )
        dataset.store(path, report)
        return update["finding"] if added else ""

    def investigate(self, work, archive=None):
        path, task, reason = work
        now = datetime.now(self.cfg.zone)
        if archive is not None:
            origin = task["origin_edition"]
            archive.manifest["watch_id"] = task["id"]
            archive.manifest.update(
                report_generated=origin["generated"],
                trigger=reason,
                question=task["question"],
                annotations="annotations/" + self.clock.feedback.annotation_name(origin),
            )
        if reason == "expired":
            task.update(status="expired", checked=now.isoformat())
            if archive is not None:
                archive.save("accepted.json.gz", task)
            dataset.store(path, task)
            return
        # Save a retry time before calling the model, including across runner restarts.
        task["attempts"] += 1
        delay = min(60, 5 * 2 ** min(4, task["attempts"] - 1))
        task["retry_after"] = (now + timedelta(minutes=delay)).isoformat()
        dataset.store(path, task)
        data = self.inputs(now, sources_requested=["context"])
        data.update(investigation=task, trigger=reason)
        deadline = min(
            self.clock.deadline(now),
            watchlist.instant(task.get("expires_at")) or now + timedelta(minutes=16),
        )
        result = self.research.ask_model(
            self.research.prompt(), data, REVIEW, archive, team=True, deadline=deadline
        )
        watchlist.resolve(task, result, datetime.now(self.cfg.zone), reason, project_root=self.project_root)
        if archive is not None:
            if task["status"] == "notify":
                archive.manifest["notice_key"] = task["id"]
                archive.manifest["notice_expires"] = task["expires_at"]
            archive.save("accepted.json.gz", task)
        dataset.store(path, task)
        return result["finding"] if task["status"] == "notify" else ""

    def run(self):
        state = self.cfg.state
        if self.cfg.project:
            prepare_state(state)
        else:
            state.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (state / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            now = datetime.now(self.cfg.zone)
            if not self.clock.active(now):
                return TurnResult()
            watchlist.migrate(state)
            unit = self.clock.next_unit(now)
            dest = state / (now.date().isoformat() + ".json")
            summary = ""
            archive = None
            if unit:
                kind, payload = unit
                origin = payload[1]["origin_edition"]["generated"][:10] if kind == "investigation" else dest.stem
                with dataset.recording(state, now, kind, origin) as archive:
                    if kind == "briefing":
                        (state / "attempt").touch()
                        report = self.generate(now, archive)
                        report["schedule_slot"] = payload.isoformat()
                        archive.manifest["report_generated"] = report["generated"]
                        archive.save("accepted.json.gz", report)
                        dataset.store(dest, report)
                        if archive.manifest.get("challenge") != "suppress":
                            summary = report["headline"]
                    elif kind == "day-work":
                        today, trigger, slot = payload
                        summary = self.run_day_work(dest, today, now, archive, trigger, slot)
                    else:
                        summary = self.investigate(payload, archive) or ""
            elif not self.clock.unpublished():
                return TurnResult()

            latest = max(state.glob("????-??-??.json"), default=None)
            if not latest:
                return TurnResult("quiet")
            report = dataset.read(latest)
            finished = datetime.now(self.cfg.zone)
            publish(self.cfg, report, finished)
            result = notify_after_publish(self.cfg, archive, finished, summary)
            # Urgent decisions must reach the parent before optional model work.
            if result.should_notify is True:
                return result
            if archive and latest == dest and not archive.manifest.get("planning_only"):
                try:
                    self.maintain(now, report, archive)
                except Exception as exc:
                    print(f"Optional maintenance failed: {type(exc).__name__}", file=sys.stderr)
            return result

    def maintain(self, now, report, archive):
        briefing = archive.manifest["kind"] == "briefing"
        if not (self.cfg.compaction or (briefing and self.cfg.exploration)):
            return
        cutoff = min(now + timedelta(minutes=16), self.clock.deadline(now))
        if deadline := os.environ.get("LOOM_WORKER_DEADLINE"):
            cutoff = min(cutoff, datetime.fromtimestamp(float(deadline), self.cfg.zone))
        if cutoff <= datetime.now(self.cfg.zone):
            return
        appointments = [report.get("next_work", {}).get("at")]
        appointments.extend(t["check_at"] for _, t in watchlist.records(self.cfg.state) if t["status"] == "pending")
        for appointment in appointments:
            at = watchlist.instant(appointment)
            if at:
                cutoff = min(cutoff, at - timedelta(minutes=1))
        if briefing and self.cfg.exploration:
            exploration.supplement(self.cfg, report, archive.path, cutoff)
            if len(exploration.display_sections(self.cfg, report)) > len(report["sections"]):
                publish(self.cfg, report, datetime.now(self.cfg.zone))
        if self.cfg.compaction:
            continuity.maintain(self.cfg, datetime.now(self.cfg.zone), cutoff)
