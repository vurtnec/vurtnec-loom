"""Only publish display fields. Research and evaluation stay private."""

import html
import os
import tempfile

from . import dataset, watchlist
from .exploration import display_sections
from .feedback import Feedback, plan_target, thread_replies


def review_status(scan):
    return dict(
        started=scan["at"], finished=scan["finished"], added=scan["added"], summary=scan["summary"]
    )


def publish(cfg, report, now):
    feedback = Feedback(cfg)
    report = dict(report, sections=display_sections(cfg, report))
    # Keep a stable, human-readable report that Codex can open on request.
    headline = html.escape(report["headline"])
    lines = [
        "# " + cfg.name + " · " + report["generated"][:10],
        "",
        "<details>",
        f"<summary>{headline}</summary>",
        "",
    ]
    for section in report["sections"]:
        lines.extend(["## " + section["title"], "", section["text"], ""])
        for source in section["sources"]:
            lines.append(f"- [{source['label']}]({source['url']})")
        lines.append("")
    lines.extend(["</details>", ""])
    with tempfile.NamedTemporaryFile(dir=cfg.markdown.parent, mode="w", delete=False) as out:
        out.write("\n".join(lines))
    os.replace(out.name, cfg.markdown)
    public = {
        k: v
        for k, v in report.items()
        if k
        not in (
            "subject_key",
            "schedule_slot",
            "investigations",
            "proposals",
            "day_updates",
            "quiet_reviews",
            "work_retry_after",
            "work_feedback",
            "last_scan",
        )
    }
    if not report.get("preview") and report.get("last_scan", {}).get("finished"):
        public["last_review"] = review_status(report["last_scan"])
    public["alerts"] = watchlist.alerts(cfg.state, now)
    public["replies"] = thread_replies(report, public["alerts"])
    public["alerts"].extend(report.get("day_updates", []))
    public["alerts"] = [
        {k: v for k, v in alert.items() if k != "subject_key"} for alert in public["alerts"]
    ]
    public["alerts"].sort(key=lambda alert: alert["checked"], reverse=True)
    if "next_work" in report:
        public["plan_target"] = plan_target(report["next_work"], report.get("planned_at"))
    if not report.get("preview"):
        feedback.remember_feedback_items(report, public["replies"])
        public["feedback_history"] = feedback.feedback_history(report)
    public["sections"] = [
        {k: v for k, v in section.items() if k not in ("topic", "shown_at")}
        for section in report["sections"]
    ]
    dataset.store(cfg.latest, public)
