"""Private per-attempt evaluation records, separate from published output."""

import gzip
import hashlib
import json
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def store(path, value):
    """Replace one private file atomically, including when gzip compression fails."""
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            content = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
            tmp.write(
                gzip.compress(content, compresslevel=5, mtime=0) if path.suffix == ".gz" else content
            )
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def read(path):
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    return json.loads(path.read_text())


class Run:
    def __init__(self, path, manifest):
        self.path = path
        self.manifest = manifest

    def save(self, name, value):
        store(self.path / name, value)

    def request(self, prompt, data, schema, settings):
        inputs = dict(data)
        self.save(
            "request.json.gz", dict(prompt=prompt, inputs=inputs, schema=schema, settings=settings)
        )
        return prompt, data, schema

    @contextmanager
    def capture_tools(self, allowed_tools):
        read_fd, write_fd = os.pipe()

        def collect():
            with os.fdopen(read_fd, "rb") as events:
                self.tool_events(events, allowed_tools)

        with ThreadPoolExecutor(max_workers=1) as pool, os.fdopen(write_fd, "wb") as sink:
            reader = pool.submit(collect)
            try:
                yield sink
            finally:
                sink.close()
                reader.result()

    def tool_events(self, events, allowed_tools):
        calls = {}
        saw_completion = False
        malformed = 0

        def checkpoint():
            self.save(
                "tools.json.gz",
                dict(
                    calls=list(calls.values()), turn_completed=saw_completion, unparsed_lines=malformed
                ),
            )

        for line in events:
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                malformed += 1
                continue
            if not isinstance(event, dict):
                malformed += 1
                continue
            if event.get("type") == "turn.completed":
                saw_completion = True
            if event.get("type") not in ("item.started", "item.updated", "item.completed"):
                continue
            item = event.get("item", {})
            kind = item.get("type")
            if kind == "mcp_tool_call" and item.get("tool") in allowed_tools.get(item.get("server"), ()):
                keys = ("id", "type", "server", "tool", "arguments", "result", "error", "status")
            elif kind == "collab_tool_call":
                # Never persist unfiltered delegation prompts or child transcripts.
                keys = ("id", "type", "tool", "status", "receiver_thread_ids")
            elif kind == "web_search":
                # Some CLI versions expose only the search action, not the returned page or snippets.
                keys = ("id", "type", "query", "action", "result", "results", "status")
            else:
                continue
            row = calls.get(item["id"], {}) | {key: item[key] for key in keys if key in item}
            row["event"] = event["type"]
            if kind == "web_search":
                row["response_available"] = any(
                    row.get(key) is not None for key in ("result", "results")
                )
            calls[item["id"]] = row
            checkpoint()
        checkpoint()

    def response(self, result, *, name="response"):
        self.save(name + ".json.gz", result)
        return result


@contextmanager
def recording(state, now, kind, report_day):
    folder = state / "dataset"
    folder.mkdir(mode=0o700, exist_ok=True)
    day = folder / now.date().isoformat()
    day.mkdir(mode=0o700, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix=kind + "-" + now.strftime("%H%M%S") + "-", dir=day))
    manifest = dict(
        format=1,
        kind=kind,
        started=now.isoformat(),
        status="unfinished",
        report_day=report_day,
        annotations="annotations/" + report_day + ".json",
    )
    run = Run(path, manifest)
    run.save("manifest.json", manifest)
    try:
        yield run
    except BaseException as exc:
        manifest.update(status="failed", error_type=type(exc).__name__)
        raise
    else:
        manifest["status"] = "complete"
    finally:
        manifest["finished"] = datetime.now(now.tzinfo).isoformat()
        run.save("manifest.json", manifest)


def code_version(state, files):
    sources = {path.name: path.read_text() for path in files}
    version = digest(json.dumps(sources, sort_keys=True))
    versions = state / "dataset" / "versions"
    versions.mkdir(mode=0o700, exist_ok=True)
    path = versions / (version + ".json.gz")
    if not path.exists():
        store(path, sources)
    return version


def load_case(path):
    """Read a case offline. Later human labels are returned separately from the model inputs."""
    manifest = read(path / "manifest.json")
    case = {"manifest": manifest}
    for key in ("request", "tools", "draft", "response", "accepted", "notice"):
        file = path / (key + ".json.gz")
        if file.exists():
            case[key] = read(file)
    review = path / "challenge"
    if review.is_dir():
        case["challenge"] = {p.name.split(".")[0]: read(p) for p in review.glob("*.json*")}
    state = path.parents[2]
    labels = state / manifest["annotations"]
    marks = read(labels) if labels.exists() else {}
    case["annotations"] = {
        key: item
        for key, item in marks.items()
        if item["generated"] == manifest.get("report_generated")
        and item.get("domain", "work") == manifest.get("domain", "work")
    }
    return case
