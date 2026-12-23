"""Use the same local scheduling decision in the poller and under the worker lock."""

import time
from datetime import datetime, timedelta

from . import dataset, extension, watchlist
from .feedback import Feedback


class Timing:
    def __init__(self, cfg):
        self.cfg = cfg
        self.feedback = Feedback(cfg)

    def deadline(self, now):
        local = now.astimezone(self.cfg.zone)
        return local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=self.cfg.window[1])

    def active(self, now):
        local = now.astimezone(self.cfg.zone)
        start, end = self.cfg.window
        return local.isoweekday() in self.cfg.active_weekdays and start <= local.hour * 60 + local.minute < end

    def next_open(self, now):
        local = now.astimezone(self.cfg.zone)
        start = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=self.cfg.window[0])
        for offset in range(8):
            candidate = start + timedelta(days=offset)
            if candidate > local and candidate.isoweekday() in self.cfg.active_weekdays:
                return candidate
        raise ValueError("No enabled weekdays")

    def slot(self, now):
        """Catch up at most once, for the most recent eligible slot of this local date."""
        local = now.astimezone(self.cfg.zone)
        if not self.active(local):
            return None
        if self.cfg.cron:
            from croniter import croniter

            after = local.replace(second=0, microsecond=0) + timedelta(minutes=1)
            slot = croniter(self.cfg.cron, after).get_prev(datetime)
        else:
            hour, minute = divmod(self.cfg.daily_minute, 60)
            slot = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if slot.date() == local.date() and slot <= local and self.active(slot):
            return slot
        return None

    def unpublished(self):
        reports = self.cfg.state.glob("????-??-??.json")
        if not self.cfg.latest.is_file():
            return any(reports)
        published = self.cfg.latest.stat().st_mtime_ns
        return any(p.stat().st_mtime_ns > published for p in reports) or any(
            p.stat().st_mtime_ns > published for p in (self.cfg.state / "watchlist").glob("*.json")
        )

    def due(self, now, read_source=None):
        if self.cfg.profile != "generic":
            return extension(self.cfg.profile).readiness(self.cfg, now, read_source)
        if not self.active(now):
            return {"due": False, "resume_at": self.next_open(now).timestamp()}
        return {"due": bool(self.next_unit(now) or self.unpublished())}

    def next_unit(self, now):
        if not self.active(now):
            return None
        day = now.astimezone(self.cfg.zone).date().isoformat()
        path = self.cfg.state / (day + ".json")
        slot = self.slot(now)
        if not path.exists():
            attempt = self.cfg.state / "attempt"
            if slot and (not attempt.exists() or time.time() - attempt.stat().st_mtime > 600):
                return "briefing", slot
        else:
            today = dataset.read(path)
            reason = self.day_work_reason(today, now)
            if reason:
                return "day-work", (today, reason, slot)
        if self.cfg.adaptive:
            work = watchlist.next_task(self.cfg.state, now)
            if work:
                return "investigation", work
        return None

    def day_work_reason(self, report, now):
        local = now.astimezone(self.cfg.zone)
        if not self.active(local) or report["generated"][:10] != local.date().isoformat():
            return None
        retry = watchlist.instant(report.get("work_retry_after"))
        if retry and local < retry:
            return None
        slot = self.slot(local)
        previous = watchlist.instant(report.get("schedule_slot") or report["generated"])
        if slot and previous and previous < slot:
            return "scheduled"
        if not self.cfg.adaptive:
            return None
        if "next_work" not in report:
            return "initial"
        at = watchlist.instant(report["next_work"]["at"])
        if at and at.astimezone(self.cfg.zone).date() == local.date() and self.active(at) and at <= local:
            return "scheduled"
        if self.feedback.recent_marks(now, 0) != report.get("work_feedback", []):
            return "feedback"
        return None

    def work_plan(self, value, now):
        local = now.astimezone(self.cfg.zone)
        if not self.cfg.adaptive or not self.active(local):
            return dict(at="", reason="没有安排额外复查。")
        reason = value["reason"].strip()
        at = watchlist.instant(value["at"])
        if not reason or (value["at"] and (
            not at or at <= local or not self.active(at) or at.astimezone(self.cfg.zone).date() != local.date()
        )):
            raise ValueError("Expected a reason and a later time within today's active hours, or an empty time")
        return dict(at=at.astimezone(self.cfg.zone).isoformat() if at else "", reason=reason)
