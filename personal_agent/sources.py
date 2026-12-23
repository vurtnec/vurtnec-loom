"""Collect this agent's own evidence. A project binding never implies a full scan."""

from datetime import timedelta

from . import dataset, watchlist
from .feedback import Feedback
from .project import Project


def inputs(cfg, now, sources=None):
    data = dict(now=now.isoformat(), user_annotations=Feedback(cfg).recent_marks(now, 7))
    if sources is None:
        today = now.astimezone(cfg.zone).date()
        first = (today - timedelta(days=7)).isoformat()
        data["previous"] = [
            {k: v for k, v in dataset.read(path).items() if k not in ("investigations", "work_feedback")}
            for path in sorted(cfg.state.glob("????-??-??.json"))
            if first <= path.stem < today.isoformat()
        ]
        data["investigation_history"] = watchlist.history(cfg.state, now)
    if cfg.context_file and sources != []:
        data["context"] = (
            Project(cfg.project_root).text(cfg.context_path)
            if cfg.project else cfg.context_path.read_text(encoding="utf-8")
        )
    return data
