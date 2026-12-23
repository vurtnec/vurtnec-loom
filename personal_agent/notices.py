"""Return a delivery decision for this turn only. The scheduler owns transport."""

from . import dataset, watchlist
from .result import TurnResult


def notice_key(value, fallback):
    subject = watchlist.normalized(value.get("subject_key", ""))
    return dataset.digest(subject or value[fallback].strip())


def notify_after_publish(cfg, archive, now, summary):
    from .timing import Timing

    meta = archive.manifest if archive else {}
    key = meta.get("notice_key")
    expires = watchlist.instant(meta.get("notice_expires"))
    allowed = (
        bool(key and summary)
        and meta.get("status") == "complete"
        and meta.get("challenge") in ("keep", "revise")
        and meta.get("attention") == "notify"
        and (not expires or now < expires)
        and Timing(cfg).active(now)
    )
    return TurnResult(
        status="published" if summary else "quiet",
        should_notify=allowed,
        summary=summary,
        latest=str(cfg.latest),
        notice_key=key if allowed else "",
    )
