"""Keep original wording and revisions for late feedback."""

import fcntl
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import dataset
from .config import AgentConfig


def plan_target(plan, issued=None):
    fields = [plan["at"], plan["reason"]]
    if issued:
        fields.append(issued)
    content = json.dumps(fields, ensure_ascii=False).encode()
    return "plan-" + hashlib.sha256(content).hexdigest()[:20]


def thread_replies(report, extra_alerts=()):
    rows = []
    for alert in [*report.get("day_updates", []), *extra_alerts]:
        checked = alert.get("checked", report["generated"])
        target = alert.get("target") or "investigation-" + checked
        rows.append(
            dict(
                checked=checked,
                target=target,
                finding=alert["finding"],
                impact=alert["impact"],
                evidence_url=alert.get("evidence_url", ""),
            )
        )
    for review in report.get("quiet_reviews", []):
        rows.append(
            dict(
                checked=review["finished"],
                target="review-" + review["finished"],
                summary=review["summary"],
            )
        )
    return sorted(rows, key=lambda row: datetime.fromisoformat(row["checked"]))


def feedback_items(report, replies=None):
    stamp = report["generated"]
    items = {"headline": dict(title="一句话总结", original=report["headline"], shown_at=stamp)}
    for i, section in enumerate(report["sections"]):
        item = dict(title=section["title"], original=section["text"], shown_at=stamp)
        if section.get("domain") in ("workflow", "knowledge"):
            item.update(domain=section["domain"], topic=section["topic"], shown_at=section["shown_at"])
        items[section.get("target", str(i))] = item
    if plan := report.get("next_work"):
        items[plan_target(plan, report.get("planned_at"))] = dict(
            title="回看安排",
            original=(plan["at"][11:16] or "今天结束") + " · " + plan["reason"],
            shown_at=report.get("planned_at", report.get("last_work_at", stamp)),
        )
    for row in thread_replies(report) if replies is None else replies:
        finding = "finding" in row
        items[row["target"]] = dict(
            title="回看发现" if finding else "日内跟进",
            original=row["finding"] + " " + row["impact"] if finding else row["summary"],
            shown_at=row["checked"],
        )
    return items


class FeedbackConflict(Exception):
    pass


@dataclass
class Feedback:
    cfg: AgentConfig

    def remember_feedback_items(self, report, replies=None):
        # A later plan or an editorial revision may replace items on screen while someone is reading them.
        folder = self.cfg.state / "feedback-targets"
        folder.mkdir(mode=0o700, exist_ok=True)
        stamp = report["generated"]
        path = folder / (stamp[:10] + ".json")
        editions = dataset.read(path) if path.exists() else {}
        edition = editions.setdefault(stamp, dict(file=self.annotation_name(report), items={}))
        fresh = {k: v for k, v in feedback_items(report, replies).items() if k not in edition["items"]}
        if fresh:
            edition["items"].update(fresh)
            dataset.store(path, editions)

    def feedback_history(self, report):
        day = datetime.fromisoformat(report["generated"]).astimezone(self.cfg.zone).date()
        first_day = (day - timedelta(days=6)).isoformat()
        rows = []
        for path in (self.cfg.state / "feedback-targets").glob("????-??-??.json"):
            if not first_day <= path.stem <= day.isoformat():
                continue
            for stamp, edition in dataset.read(path).items():
                for key, item in edition["items"].items():
                    if not self.cfg.exploration and key.startswith("idea-"):
                        continue
                    if stamp == report["generated"] and (
                        key == "headline" or key.isdigit() or key.startswith("idea-")
                    ):
                        continue
                    rows.append(dict(item, generated=stamp, target=key))
        return sorted(rows, key=lambda row: row["shown_at"], reverse=True)

    def annotation_name(self, report):
        stamp = datetime.fromisoformat(report["generated"]).astimezone(self.cfg.zone)
        return stamp.strftime(
            "%Y-%m-%d_%H%M%S%f.json" if report.get("revised_from") else "%Y-%m-%d.json"
        )

    def feedback_file(self, generated):
        stamp = datetime.fromisoformat(generated)
        if stamp.tzinfo is None:
            raise ValueError("Invalid report date")
        day = stamp.astimezone(self.cfg.zone).date().isoformat()
        report = dataset.read(self.cfg.state / (day + ".json"))
        catalog = self.cfg.state / "feedback-targets" / (day + ".json")
        saved = dataset.read(catalog).get(generated) if catalog.exists() else None
        if saved:
            return saved["items"], self.cfg.state / "annotations" / saved["file"]
        if not report.get("preview") and report["generated"] == generated:
            return feedback_items(report), self.cfg.state / "annotations" / self.annotation_name(report)
        raise FeedbackConflict("找不到这版报告的原文，请刷新")

    def read_feedback(self, generated):
        _, path = self.feedback_file(generated)
        return dataset.read(path) if path.exists() else {}

    def save_feedback(self, payload):
        generated, key, mark, note = (payload[k] for k in ("generated", "target", "mark", "note"))
        if not all(isinstance(s, str) for s in (generated, key, mark, note)) or mark not in (
            "agree",
            "correct",
            "",
        ):
            raise ValueError("Invalid annotation")
        items, path = self.feedback_file(generated)
        if key not in items:
            raise FeedbackConflict("找不到这条原文，请刷新")
        item = items[key]
        path.parent.mkdir(exist_ok=True, mode=0o700)
        with (path.parent / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            records = dataset.read(path) if path.exists() else {}
            old = records.get(key, {})
            note = note.strip() if mark == "correct" else ""
            if (old.get("mark", ""), old.get("note", "")) == (mark, note):
                return old
            if old.get("annotated_at", "") != payload["revision"]:
                raise FeedbackConflict("标注已在另一页更新，请刷新后再试")
            if mark:
                records[key] = dict(
                    item,
                    generated=generated,
                    target=key,
                    mark=mark,
                    note=note,
                    annotated_at=datetime.now(self.cfg.zone).isoformat(),
                )
            else:
                records.pop(key, None)
            dataset.store(path, records)
            return records.get(key, {})

    def recent_marks(self, now, days, domain="work"):
        day = now.astimezone(self.cfg.zone).date()
        since = day - timedelta(days=days)
        history_start = (min(since, day - timedelta(days=6))).isoformat()
        marks = []
        for path in (self.cfg.state / "annotations").glob("????-??-??*.json"):
            if (
                path.stem[:10] < history_start
                and datetime.fromtimestamp(path.stat().st_mtime, self.cfg.zone).date() < since
            ):
                continue
            for item in dataset.read(path).values():
                if item.get("domain", "work") != domain:
                    continue
                received = datetime.fromisoformat(item["annotated_at"]).astimezone(self.cfg.zone)
                if since <= received.date() and received <= now:
                    marks.append(item)
        return sorted(
            marks, key=lambda item: (item["annotated_at"], item["generated"], item.get("target", ""))
        )
