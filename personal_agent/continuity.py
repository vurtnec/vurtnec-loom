"""Rolling handoffs derived from local, accepted records. No separate scheduler."""

import json
from datetime import datetime, timedelta

from . import dataset, history
from .research import PROMPTS, Research
from .schema import STR, obj

# Approximate token budgets, including JSON overhead. No tokenizer dependency.
TRIGGER = 32_000
KEEP = 20_000
BATCH = 64_000


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def cost(value):
    return (len(encoded(value).encode()) + 2) // 3


def bounded(rows, budget):
    for row in rows:
        budget -= cost(row)
        if budget < 0:
            break
        yield row


def checkpoint(cfg, now, deadline):
    """Rebuild from the original records if an already compacted prefix changed."""
    root = cfg.state / "memory"
    root.mkdir(mode=0o700, exist_ok=True)
    path = root / (cfg.name + ".json")
    rows = history.records(cfg, now)
    old = None
    try:
        old = dataset.read(path)
        n, summary = old["count"], old["summary"]
        if (
            not isinstance(summary, str)
            or not isinstance(n, int)
            or old["agent"] != cfg.name
            or not 0 <= n <= len(rows)
            or old["prefix"] != dataset.digest(encoded(rows[:n]))
        ):
            n, summary = 0, ""
    except (OSError, ValueError, KeyError, TypeError):
        n, summary = 0, ""

    def recent(end):
        raw = [r for r in rows[:end] if r["kind"] in ("feedback", "user")]
        raw.sort(key=lambda r: datetime.fromisoformat(r["body"].get("at", r["at"])), reverse=True)
        return list(reversed(list(bounded(raw, KEEP))))

    pending = rows[n:]
    if cost(pending) >= TRIGGER and (deadline - datetime.now(cfg.zone)) >= timedelta(seconds=30):
        batch = list(bounded(pending, BATCH))
        if not batch:
            raise ValueError("A single memory record exceeds the compaction budget")
        payload = dict(goal=cfg.prompt, previous_summary=summary, retained=recent(n), new_records=batch)
        with dataset.recording(cfg.state, now, "compact", now.date().isoformat()) as run:
            run.manifest.update(agent=cfg.name, records=len(batch))
            result = Research(cfg).run_agent(
                (PROMPTS / "compact.md").read_text(),
                payload,
                obj(summary=STR),
                run,
                replay=True,
                public_only=True,
                deadline=deadline,
            )
            text = result["summary"].strip()
            if not text or cost(text) > 4000:
                raise ValueError("Invalid handoff")
            summary = text
            n += len(batch)
            run.save("accepted.json.gz", dict(summary=summary, count=n))

    # A failed model call leaves the previous file intact. The authoritative
    # history remains in dated reports and archives, so the next run can retry.
    snapshot = dict(
        agent=cfg.name,
        summary=summary,
        count=n,
        prefix=dataset.digest(encoded(rows[:n])),
        through=rows[n - 1]["at"] if n else None,
        retained=recent(n),
        feedback=[dataset.digest(encoded(r)) for r in rows[:n] if r["kind"] == "feedback"],
        pending=list(reversed(list(bounded(reversed(rows[n:]), TRIGGER)))),
    )
    if old != snapshot:
        dataset.store(path, snapshot)
    return snapshot


def attach(cfg, now, data, *, summary_only=False):
    """Read only. Do not replay records already supplied by the live sources."""
    if not cfg.compaction:
        return
    try:
        state = dataset.read(cfg.state / "memory" / (cfg.name + ".json"))
        if state["agent"] != cfg.name or not isinstance(state["summary"], str):
            return
        marks = {dataset.digest(encoded(r)) for r in history.annotations(cfg, now)}
        valid = set(state["feedback"]).issubset(marks)
        visible = history.visible(data)

        def needed(row):
            if row["kind"] == "feedback" and dataset.digest(encoded(row)) not in marks:
                return False
            return not summary_only and not visible(row)

        data["handoff"] = dict(
            summary=state["summary"] if valid else "",
            through=state["through"] if valid else None,
            retained=[r for r in state["retained"] if needed(r)],
            new_records=[r for r in state["pending"] if needed(r)],
        )
    except FileNotFoundError:
        pass
    except (OSError, TypeError, KeyError, ValueError) as exc:
        print(f"Skipped handoff: {type(exc).__name__}")


def maintain(cfg, now, deadline):
    if not cfg.compaction:
        return
    if datetime.now(cfg.zone) >= deadline:
        return
    try:
        checkpoint(cfg, now, deadline)
    except Exception as exc:
        print(f"Skipped checkpoint: {type(exc).__name__}")
