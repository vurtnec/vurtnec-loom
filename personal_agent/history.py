"""Translate existing agent outputs, feedback and approved inputs into chronological records."""

from datetime import datetime

from . import dataset


def annotations(cfg, now):
    for path in sorted((cfg.state / "annotations").glob("????-??-??*.json")):
        for key, mark in dataset.read(path).items():
            if not mark.get("domain") and datetime.fromisoformat(mark["annotated_at"]) <= now:
                yield dict(at=mark["annotated_at"], kind="feedback", body=dict(mark, target=key))


def outcomes(state):
    for path in sorted(state.glob("????-??-??.json")):
        report = dataset.read(path)
        if report.get("preview"):
            continue
        body = {k: report[k] for k in ("headline", "sections", "context", "summary") if report.get(k)}
        yield dict(at=report["generated"], kind="briefing", body=body)
        for row in report.get("quiet_reviews", []):
            yield dict(at=row["finished"], kind="review", body=row["summary"])
        for row in report.get("day_updates", []):
            yield dict(at=row["checked"], kind="finding", body=row)
    for path in sorted((state / "watchlist").rglob("*.json")):
        task = dataset.read(path)
        for review in task["reviews"]:
            yield dict(
                at=review["checked"], kind="investigation", body=dict(review, question=task["question"])
            )


def archived(state, name):
    for path in sorted(
        (state / "dataset").glob("????-??-??/*/" + name),
        key=lambda p: (p.parent.parent.name, p.parent.name.split("-")[-2:]),
    ):
        if not path.parent.name.startswith(("briefing-", "day-work-", "investigation-")):
            continue
        meta = dataset.read(path.parent / "manifest.json")
        if meta["status"] == "complete":
            yield meta["finished"], dataset.read(path)


def context_changes(state):
    last = None
    for finished, request in archived(state, "request.json.gz"):
        value = request["inputs"].get("context")
        if isinstance(value, str) and value != last:
            yield dict(at=finished, kind="context", body=value)
            last = value


def records(cfg, now):
    rows = list(annotations(cfg, now))
    rows.extend(outcomes(cfg.state))
    if cfg.context_file:
        rows.extend(context_changes(cfg.state))
    return sorted(
        (r for r in rows if datetime.fromisoformat(r["at"]) <= now),
        key=lambda r: datetime.fromisoformat(r["at"]),
    )


def visible(data):
    marks = {m["annotated_at"] for m in data.get("user_annotations", [])}
    dates = {r["generated"][:10] for r in data.get("previous", [])}

    def already_present(row):
        kind, body = row["kind"], row["body"]
        if kind == "feedback":
            return row["at"] in marks
        if kind == "context":
            return body == data.get("context")
        return kind in ("briefing", "review", "finding") and row["at"][:10] in dates

    return already_present
