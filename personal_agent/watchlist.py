"""Independent, private follow-ups. All writes run under the agent's lock."""

import re
import unicodedata
from datetime import datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

from . import dataset
from .project import Project


def instant(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def reference(value, project_root=None):
    try:
        url = urlsplit(value)
        if url.scheme == "project":
            return project_root is not None and Project(project_root).has_source(value)
        return bool(
            url.hostname
            and (
                url.scheme == "https"
                or (url.scheme == "codex" and url.hostname == "threads")
                or (url.scheme == "http" and url.hostname == "127.0.0.1")
            )
        )
    except (OSError, ValueError):
        return False


def normalized(key):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", key).casefold())


def identity(row):
    # A stable object key can span source URLs. Different stages of a release
    # can share a URL, so never conflate two explicit, distinct keys.
    key = normalized(row.get("subject_key", ""))
    if not key:
        url = urlsplit(row["source_url"])
        key = urlunsplit((url.scheme, url.netloc.lower(), url.path.rstrip("/"), url.query, ""))
    return dataset.digest(key)


def records(folder):
    for path in sorted((folder / "watchlist").glob("*.json")):
        yield path, dataset.read(path)


def migrate(folder):
    """Import once, leaving the original dated briefings unchanged. Restart safe."""
    root = folder / "watchlist"
    root.mkdir(mode=0o700, exist_ok=True)
    marker = root / "migration-v1"
    if marker.exists():
        return
    for path in sorted(folder.glob("????-??-??.json"), reverse=True):
        report = dataset.read(path)
        for old in report.get("investigations", []):
            key = identity(old)
            target = root / (key + ".json")
            if target.exists():
                continue
            origin = old.get("origin_edition") or report
            row = dict(
                old,
                id=key,
                origin_edition={k: origin[k] for k in ("generated", "revised_from") if k in origin},
            )
            dataset.store(target, row)
    marker.touch(mode=0o600)


def history(folder, now):
    recent = (now - timedelta(days=7)).date().isoformat()
    return [
        task
        for _, task in records(folder)
        if task["status"] == "pending" or max(task["created"], task.get("checked", ""))[:10] >= recent
    ]


def propose(folder, proposals, now, report, *, project_root=None):
    if not proposals:
        return []
    items = dict((t["id"], t) for _, t in records(folder))
    accepted = []
    for p in proposals:
        due, end = instant(p["check_at"]), instant(p["expires_at"])
        if (
            not p["question"].strip()
            or not due
            or not end
            or not max(now, due) < end
            or not p["baseline"].strip()
            or not p["decision"].strip()
            or not p["check_for"].strip()
            or not reference(p["source_url"], project_root)
        ):
            continue
        window = instant(p.get("window_at"))
        if p.get("window_at") and (not window or not max(now, due) < window <= end):
            continue
        key = identity(p)
        # Preserve IDs when an old URL-only appointment gains an explicit subject key.
        for existing in items.values():
            if not existing.get("subject_key") and identity(existing) == identity(
                dict(p, subject_key="")
            ):
                key = existing["id"]
                break
        old = items.get(key)
        if old and (
            old["status"] == "pending"
            or instant(old["expires_at"]) > now
            or normalized(old["baseline"]) == normalized(p["baseline"])
        ):
            continue
        task = dict(
            p,
            id=key,
            status="pending",
            created=now.isoformat(),
            origin_edition={"generated": report["generated"]},
            check_at=max(due, now).isoformat(),
            attempts=0,
            reviews=[],
        )
        if old:
            archive = folder / "watchlist" / "history"
            archive.mkdir(mode=0o700, exist_ok=True)
            dataset.store(archive / (key + "-" + dataset.digest(old["created"]) + ".json"), old)
        dataset.store(folder / "watchlist" / (key + ".json"), task)
        items[key] = task
        accepted.append(key)
    return accepted


def next_task(folder, now):
    pending = sorted(
        (entry for entry in records(folder) if entry[1]["status"] == "pending"),
        key=lambda entry: instant(entry[1]["check_at"]),
    )
    for path, task in pending:
        if now >= instant(task["expires_at"]):
            return path, task, "expired"
        retry = instant(task.get("retry_after"))
        if retry and now < retry:
            continue
        if now >= instant(task["check_at"]):
            return path, task, "time"
    return None


def resolve(task, result, now, reason, *, project_root=None):
    finding = result["finding"].strip()
    if not finding:
        raise ValueError("Missing investigation result")
    status = result["outcome"]
    end = instant(task["expires_at"])
    if now >= end:
        status = "expired"
    elif status == "notify":
        at = instant(result["evidence_at"])
        window = instant(task.get("window_at"))
        pending = result.get("window_pending", False)
        actionable = window and instant(task["check_at"]) <= now < window <= end and reason == "time"
        if (
            not at
            or at > now
            or (not actionable if pending else at <= instant(task["created"]))
            or not reference(result["evidence_url"], project_root)
            or not result["impact"].strip()
        ):
            raise ValueError("Reminder needs dated new evidence, source and impact")
    elif status == "wait":
        later = instant(result["next_check"])
        if not later or not now < later < end:
            raise ValueError("Invalid next check")
        task["check_at"] = later.isoformat()
    elif status != "close":
        raise ValueError("Unknown investigation result")
    task["reviews"].append(dict(result, outcome=status, checked=now.isoformat(), trigger=reason))
    task.update(
        status="pending" if status == "wait" else status,
        checked=now.isoformat(),
        attempts=0,
        retry_after=None,
    )


def alerts(folder, now):
    result = []
    for _, task in records(folder):
        if task["status"] == "notify" and instant(task["expires_at"]) > now:
            last = task["reviews"][-1]
            result.append(
                {key: last[key] for key in ("finding", "impact", "evidence_url", "checked")}
                | {"expires_at": task["expires_at"], "subject_key": task.get("subject_key", "")}
            )
    return sorted(result, key=lambda r: r["checked"], reverse=True)
