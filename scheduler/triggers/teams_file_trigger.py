"""Consume Workflow JSON from a local OneDrive folder, without Teams/Graph.

Single-machine, at-least-once queue: keep the input until the task finishes,
write a durable receipt before archiving, and lock each inbox across processes.
A crash during review can replay that review (external effects are not atomic).
"""

import hashlib
import html
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from .base import BaseTrigger, TriggerResult

log = logging.getLogger(__name__)
MAX_BYTES = 1024 * 1024
PR_LINK = re.compile(
    r"https://(?:(?P<legacy_org>[a-z0-9-]+)\.visualstudio\.com/"
    r"|dev\.azure\.com/(?P<modern_org>[^/\s<>\"?#]+)/)"
    r"(?P<project>[^/\s<>\"?#]+)/_git/(?P<repo>[^/\s<>\"?#]+)/"
    r"pullrequests?/(?P<pr_id>\d+)(?=$|[\s\"'<>?#/).,])",
    re.IGNORECASE,
)
GITHUB_PR_LINK = re.compile(
    r"(?<![a-z0-9_./:=?&%-])https://github\.com/"
    r"(?P<org>[a-z0-9-]+)/(?P<repo>[a-z0-9_.-]+)/pull/"
    r"(?P<pr_id>[1-9]\d*)(?=$|[\s\"'<>?#/).,\]])",
    re.IGNORECASE,
)


def _card_strings(value):
    """Walk inline card JSON (including serialized content), never fetch URLs."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(reversed(list(item.values())))
        elif isinstance(item, list):
            pending.extend(reversed(item))
        elif isinstance(item, str):
            # Teams attachments often carry content as a JSON-encoded string.
            if item.lstrip().startswith(("{", "[")):
                try:
                    decoded = json.loads(item)
                except (ValueError, RecursionError):
                    pass
                else:
                    if isinstance(decoded, (dict, list)):
                        pending.append(decoded)
                        continue
            parsed = _MessageHTML(item)
            yield from parsed.links
            yield "".join(parsed.text)


class _MessageHTML(HTMLParser):
    _VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr",
    }

    def __init__(self, body):
        super().__init__(convert_charrefs=True)
        self.text = []
        self.links = []
        self.has_quote = False
        self._quote_stack = []
        self.feed(body)
        self.close()

    def handle_data(self, data):
        if not self._quote_stack:
            self.text.append(data)

    def handle_starttag(self, tag, attrs):
        # Teams reply excerpts use blockquote and/or the Skype Reply schema.
        # Do not infer quoting from CSS styles or arbitrary class names.
        item_types = (dict(attrs).get("itemtype") or "").lower().split()
        is_quote = tag == "blockquote" or any(
            value.rstrip("/") in {
                "http://schema.skype.com/reply", "https://schema.skype.com/reply",
            }
            for value in item_types
        )
        if is_quote:
            self.has_quote = True
        if self._quote_stack or is_quote:
            if not self._quote_stack:
                self.text.append("\n")
            if tag not in self._VOID_TAGS:
                self._quote_stack.append(tag)
            return
        if tag in {"br", "p", "div", "li"}:
            self.text.append("\n")
        if tag == "a":
            self.links.extend(value for key, value in attrs if key == "href" and value)

    def handle_endtag(self, tag):
        if self._quote_stack:
            # Close the matching ancestor as well as unclosed nested tags.
            # An unclosed quote stays suppressed through EOF (fail closed).
            for index in range(len(self._quote_stack) - 1, -1, -1):
                if self._quote_stack[index] == tag:
                    del self._quote_stack[index:]
                    if not self._quote_stack:
                        self.text.append("\n")
                    break
            return
        if tag in {"p", "div", "li"}:
            self.text.append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self._VOID_TAGS:
            self.handle_endtag(tag)


def validate_message(data):
    """Validate the v1 file contract without any optional Graph dependencies."""
    string_fields = {
        "source", "event_type", "workflow_run_id", "captured_at", "chat_id",
        "chat_topic", "chat_type", "message_id", "sender_id", "sender_name",
        "message_html", "message_text",
    }
    required = string_fields | {"schema_version", "created_at"}
    if (not isinstance(data, dict) or not required <= set(data)
            or set(data) - required - {"attachments"}):
        raise ValueError("unexpected or missing v1 message fields")
    if "attachments" in data and (
        not isinstance(data["attachments"], list)
        or any(not isinstance(item, dict) for item in data["attachments"])
    ):
        raise ValueError("attachments must be a list of objects")
    if any(not isinstance(data[key], str) for key in string_fields):
        raise ValueError("message fields must be strings")
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("unsupported schema_version")
    if (data["source"], data["event_type"], data["chat_type"]) != (
        "teams_workflow", "teams.message.created", "group"
    ):
        raise ValueError("unsupported message source/event/chat type")
    for key in ("workflow_run_id", "chat_id", "chat_topic", "message_id"):
        if not data[key].strip():
            raise ValueError(f"empty {key}")
    if not (data["message_html"].strip() or data["message_text"].strip() or data.get("attachments")):
        raise ValueError("empty message body")
    for key in ("captured_at", "created_at"):
        value = data[key]
        if value is None and key == "created_at":
            continue
        if not isinstance(value, str):
            raise ValueError(f"invalid {key}")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError(f"{key} requires timezone")
    return data


def message_key(data):
    identity = [data[key] for key in ("source", "chat_id", "message_id")]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def extract_trigger_data(data, pr_provider="azure", allowed_repositories=()):
    """Extract PRs from new message content, excluding HTML reply excerpts."""
    parsed = _MessageHTML(data["message_html"])
    html_text = "".join(parsed.text).strip()
    # Connector plain text may flatten the quote into ordinary text, losing
    # its boundaries. Once HTML identifies a quote, never merge that field
    # back in, even when the remaining new HTML body is empty.
    plain = html_text if parsed.has_quote else (data["message_text"].strip() or html_text)
    searchable = "\n".join(parsed.links + [html_text, plain])
    matches, seen = [], set()
    if pr_provider not in {"azure", "github"}:
        raise ValueError("unsupported pr_provider")
    allowed = {repo.casefold() for repo in allowed_repositories}
    if pr_provider == "github":
        if not allowed:
            raise ValueError("GitHub requires exact allowed_repositories")
        # A quoted reply can reference old cards. Do not treat attachments of
        # such replies as fresh PR instructions; explicit new body links work.
        if not parsed.has_quote:
            searchable += "\n" + "\n".join(_card_strings(data.get("attachments", [])))
    pattern = GITHUB_PR_LINK if pr_provider == "github" else PR_LINK
    for match in pattern.finditer(html.unescape(searchable)):
        values = match.groupdict()
        if pr_provider == "github":
            repository = f"{values['org']}/{values['repo']}".casefold()
            if repository not in allowed:
                continue
            values["org"], values["repo"] = repository.split("/")
            values["repository"] = repository
            values["provider"] = "github"
            identity = (repository, values["pr_id"])
            matched_text = f"https://github.com/{repository}/pull/{values['pr_id']}"
        else:
            org = values.pop("legacy_org") or values.pop("modern_org", None)
            values.pop("modern_org", None)
            values["org"] = org
            identity = tuple(values[key].lower() for key in ("org", "project", "repo", "pr_id"))
            matched_text = match.group(0)
        if identity in seen:
            continue
        seen.add(identity)
        values["matched_text"] = matched_text
        matches.append(values)
    if not matches:
        return None
    return {
        **data, **matches[0], "trigger_type": "teams_file", "message_text": plain,
        "matched_count": str(len(matches)),
        "matched_texts": "\n".join(m["matched_text"] for m in matches),
        "matched_summary": ", ".join(f"{m['repo']}#{m['pr_id']}" for m in matches),
        "matches_json": json.dumps(matches, ensure_ascii=False),
    }


GITHUB_RESULT_ACTION = re.compile(
    r"(?:\[[^\]]+\]\(https://github\.com/[^)]+\)\s+)?"
    r"(?:review approved on this pull request|review commented on this pull request|"
    r"reviewed and requested changes on this pull request|(?:merged|closed) the pull request)[.!]?",
    re.IGNORECASE,
)


def github_result_card(attachment):
    """Match the notification header and action, never text from the PR description."""
    card = attachment.get("content")
    if isinstance(card, str):
        try:
            card = json.loads(card)
        except ValueError:
            return False
    body = card.get("body") if isinstance(card, dict) else None
    if not isinstance(body, list) or len(body) < 2:
        return False
    header = any(text.strip().casefold().startswith("update |") for text in _card_strings(body[0]))
    return header and any(GITHUB_RESULT_ACTION.fullmatch(text.strip()) for text in _card_strings(body[1]))


def review_trigger_data(data, pr_provider="azure", allowed_repositories=()):
    attachments = data.get("attachments", [])
    if pr_provider == "github" and attachments and data["sender_name"].casefold() == "github notifications":
        actionable = [card for card in attachments if not github_result_card(card)]
        if len(actionable) != len(attachments):
            if not actionable:
                return None
            # The connector may also flatten ignored cards into the bot's message body.
            data = dict(data, attachments=actionable, message_html="", message_text="")
    return extract_trigger_data(data, pr_provider, allowed_repositories)


class TeamsFileTrigger(BaseTrigger):
    def __init__(self, config):
        super().__init__(config)
        # fcntl is available on the supported company Mac/Linux host. Import
        # lazily so other trigger types remain usable on Windows.
        import fcntl
        self._flock = fcntl
        root = config.get("queue_root")
        name = config.get("queue_name")
        if not root or not Path(root).expanduser().is_absolute():
            raise ValueError("teams_file requires an absolute queue_root")
        if not name or not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
            raise ValueError("teams_file requires a simple queue_name")
        self.root = Path(root).expanduser().resolve()
        self.name = name
        self.inbox = self.root / "inbox" / name
        self.allowed_chats = set(config.get("allowed_chat_ids") or [])
        if not self.allowed_chats:
            raise ValueError("teams_file requires exact allowed_chat_ids")
        self.self_ids = set(config.get("self_sender_ids") or [])
        self.exclude_self = config.get("exclude_self", True)
        if self.exclude_self and not self.self_ids:
            raise ValueError("exclude_self requires self_sender_ids; no Graph identity lookup is performed")
        self.allowed_senders = set(config.get("allowed_sender_ids") or [])
        self.allowed_names = {n.casefold() for n in config.get("allowed_sender_displaynames") or []}
        self.pr_provider = config.get("pr_provider", "azure")
        self.allowed_repositories = config.get("allowed_repositories") or []
        if self.pr_provider not in {"azure", "github"}:
            raise ValueError("teams_file pr_provider must be azure or github")
        if self.pr_provider == "github" and (
            not isinstance(self.allowed_repositories, list)
            or not self.allowed_repositories
            or any(not isinstance(repo, str) or not re.fullmatch(
                r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", repo
            ) for repo in self.allowed_repositories)
        ):
            raise ValueError("GitHub requires exact owner/repo allowed_repositories")
        namespace = hashlib.sha256(str(self.inbox).encode()).hexdigest()
        state_base = Path(config.get("queue_state_dir") or Path.home() / ".claude-long-runner" / "teams-file-queue").expanduser()
        self.state = state_base / namespace
        self.zone = ZoneInfo(config.get("timezone") or "Asia/Singapore")
        self.weekdays = set(config.get("active_weekdays") or [])
        if not self.weekdays <= set(range(7)):
            raise ValueError("active_weekdays must be in 0..6")
        self.windows = []
        for window in config.get("active_windows") or []:
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d", window):
                raise ValueError(f"invalid active window: {window}")
            start, end = [int(t[:2]) * 60 + int(t[3:]) for t in window.split("-")]
            if start >= end:
                raise ValueError("active windows must end after they start")
            self.windows.append((start, end))
        self.poll_interval = max(0, int(config.get("poll_interval_seconds") or 0))
        self.stable_seconds = max(0, int(config.get("debounce_seconds") or 0))
        self._last_poll = None
        self._observed = {}
        self._pending = None
        self._lock = None

    def _is_active_at(self, now=None):
        now = now or datetime.now(self.zone)
        now = now.astimezone(self.zone)
        minute = now.hour * 60 + now.minute
        return (not self.weekdays or now.weekday() in self.weekdays) and (
            not self.windows or any(start <= minute < end for start, end in self.windows)
        )

    @staticmethod
    def _signature(path):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("queue input is not a regular file")
        return (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    def _archive(self, path, category):
        destination = self.root / category / self.name
        destination.mkdir(parents=True, exist_ok=True)
        if destination.resolve() != destination:
            raise ValueError("archive directory must not be a symlink")
        # Never overwrite another event's file, including OneDrive duplicates.
        path.rename(destination / f"{path.stem}-{uuid4().hex}.json")
        self._observed.pop(path, None)

    def _write_receipt(self, key, status):
        fd, temp = tempfile.mkstemp(prefix="receipt-", dir=self.state)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump({"status": status, "completed_at": datetime.now(self.zone).isoformat()}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.state / f"{key}.json")
            directory_fd = os.open(self.state, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def evaluate(self):
        if self._pending or not self._is_active_at():
            return TriggerResult(False)
        now = time.monotonic()
        if self._last_poll is not None and now - self._last_poll < self.poll_interval:
            return TriggerResult(False)
        self._last_poll = now
        # Never create a substitute inbox while OneDrive is missing/offline.
        if not self.inbox.is_dir() or self.inbox.resolve() != self.inbox:
            log.warning("OneDrive inbox unavailable or symlinked: %s", self.inbox)
            return TriggerResult(False)
        try:
            self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._lock = open(self.state / "consumer.lock", "a")
            try:
                self._flock.flock(self._lock, self._flock.LOCK_EX | self._flock.LOCK_NB)
            except BlockingIOError:
                return TriggerResult(False)
            paths = sorted(self.inbox.glob("*.json"))
            current_paths = set(paths)
            self._observed = {p: v for p, v in self._observed.items() if p in current_paths}
            for path in paths:
                try:
                    signature = self._signature(path)
                    old = self._observed.get(path)
                    if old is None or old[0] != signature:
                        self._observed[path] = (signature, now)
                        continue  # Always observe unchanged across two scans.
                    age = now - old[1]
                    if age < self.stable_seconds:
                        continue
                    if signature[1] > MAX_BYTES:
                        raise ValueError("queue file exceeds 1 MiB")
                    # O_NOFOLLOW also protects against replacing a file with a symlink.
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    with os.fdopen(fd, "rb") as handle:
                        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                            raise ValueError("queue input is not a regular file")
                        raw = handle.read(MAX_BYTES + 1)
                    if self._signature(path) != signature:
                        continue
                    if len(raw) > MAX_BYTES:
                        raise ValueError("queue file exceeds 1 MiB")
                    try:
                        data = validate_message(json.loads(raw.decode("utf-8-sig")))
                    except (ValueError, UnicodeError):
                        # Give incomplete sync writes two minutes to settle.
                        if age < 120:
                            continue
                        raise
                    if data["chat_id"] not in self.allowed_chats:
                        raise ValueError("message chat_id is not allowed")
                    key = message_key(data)
                    if (self.state / f"{key}.json").exists():
                        self._archive(path, "processed/duplicates")
                        continue
                    captures = review_trigger_data(data, self.pr_provider, self.allowed_repositories)
                    self_sent = self.exclude_self and data["sender_id"] in self.self_ids
                    sender_allowed = not (self.allowed_senders or self.allowed_names) or (
                        data["sender_id"] in self.allowed_senders
                        or data["sender_name"].casefold() in self.allowed_names
                    )
                    if self.exclude_self and not data["sender_id"]:
                        raise ValueError("sender_id required when exclude_self is enabled")
                    if not captures or self_sent or not sender_allowed:
                        self._write_receipt(key, "skipped")
                        self._archive(path, "processed/skipped")
                        continue
                    # Expose the claimed message to the local read-only dashboard.
                    # The PID scopes this hint to the current daemon after a crash.
                    try:
                        (self.state / f"active-{os.getpid()}").write_text(key)
                    except OSError:
                        log.warning("Review monitor could not record the active message")
                    self._pending = (path, key, signature)
                    return TriggerResult(True, captures)
                except ValueError as exc:
                    log.warning("Invalid queue input %s: %s", path.name, exc)
                    if path.is_file() and not path.is_symlink():
                        self._archive(path, "failed/invalid")
                except OSError as exc:
                    log.warning("Queue file unavailable %s: %s", path.name, exc)
        except (OSError, ValueError) as exc:
            log.warning("Local message queue unavailable: %s", exc)
        finally:
            if self._pending is None:
                self._release()
        return TriggerResult(False)

    def _release(self):
        if self._lock is not None:
            self._lock.close()  # Releases the OS lock, also on process death.
            self._lock = None

    def finish(self, success):
        try:
            if self._pending is None or success is None:
                return  # Interrupted: retain original input for next startup.
            path, key, signature = self._pending
            self._write_receipt(key, "success" if success else "failed")
            if path.exists() and self._signature(path) == signature:
                self._archive(path, "processed" if success else "failed")
        finally:
            if self._pending:
                try:
                    (self.state / f"active-{os.getpid()}").unlink(missing_ok=True)
                except OSError:
                    log.warning("Review monitor could not clear the active message")
            self._pending = None
            self._release()
