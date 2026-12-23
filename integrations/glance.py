"""Translate PA widgets to native Glance iframes and serve local publications."""
from copy import deepcopy
from datetime import datetime
import fcntl
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import signal
import subprocess
from threading import Lock, Thread
from urllib.parse import urlsplit
from uuid import uuid4

import yaml

from scheduler import settings


def publish(cfg):
    """Store just the display contract in the agent's private state directory."""
    from personal_agent import dataset
    raw = dataset.read(cfg.latest)
    if raw.get("preview"):
        return
    sections = []
    for alert in raw.get("alerts", []):
        sections.append({"title": alert["finding"], "text": alert["impact"],
                         "target": alert.get("target") or "investigation-" + alert["checked"],
                         "checked": alert["checked"], "expires_at": alert.get("expires_at")})
    sections.extend({"title": s["title"], "text": s["text"], "target": s.get("target", str(i))}
                    for i, s in enumerate(raw["sections"]))
    dataset.store(cfg.state / "glance.json", dict(
        name=cfg.name, generated=raw["generated"], headline=raw["headline"],
        sections=sections, next_at=(raw.get("next_work") or {}).get("at", "")
    ))


def layout(template, port, card_port):
    """Pass native Glance widgets through. Only declared PA widgets get routes."""
    config = deepcopy(template)
    config.setdefault("server", {}).update(host="127.0.0.1", port=port)
    cards = {}
    for page in config["pages"]:
        if "widgets" in page:
            if "columns" in page:
                raise ValueError("A page accepts either widgets or columns")
            page["columns"] = [{"size": "full", "widgets": page.pop("widgets")}]
        for column in page["columns"]:
            for i, widget in enumerate(column["widgets"]):
                if widget["type"] != "personal_agent":
                    continue
                if type(widget.get("collapsed", True)) is not bool:
                    raise ValueError("collapsed must be boolean")
                route = "/card/" + uuid4().hex
                cards[route] = widget
                column["widgets"][i] = {
                    "type": "iframe", "title": widget.get("title", widget["agent"]),
                    "source": f"http://127.0.0.1:{card_port}{route}",
                    "height": widget.get("height", 180), "hide-header": True,
                }
    return config, cards


class Cards:
    def __init__(self, schedules_dir, widgets):
        from scheduler.schedule_loader import load_all_schedules
        self.widgets = widgets
        self.folder = schedules_dir
        self.signature = None
        self.lock = Lock()
        self.refresh = load_all_schedules

    def get(self, route):
        if route not in self.widgets:
            raise KeyError(route)
        signature = tuple(sorted((p.name, p.stat().st_mtime_ns, p.stat().st_size)
                                 for p in self.folder.glob("*.yaml")))
        with self.lock:
            if self.signature != signature:
                self.agents = {s.name: s.task.agent for s in self.refresh(self.folder)
                               if s.publish_glance and s.task.agent}
                self.signature = signature
            widget = self.widgets[route]
            return self.agents[widget["agent"]], widget


def handler(cards, port, dashboard_port):
    html = Path(__file__).with_name("card.html").read_bytes()
    host = f"127.0.0.1:{port}"

    class CardHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Keep the private route out of logs.

        def respond(self, status, data=b"", mime="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             f"default-src 'none'; frame-ancestors http://127.0.0.1:{dashboard_port} http://localhost:{dashboard_port}; "
                             "script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.process(False)

        def do_POST(self):
            self.process(True)

        def process(self, write):
            if self.headers.get("Host") != host:
                return self.respond(403)
            route = urlsplit(self.path).path
            api = route.endswith("/report")
            if write and (not api or self.headers.get("Origin") != "http://" + host
                          or self.headers.get_content_type() != "application/json"):
                return self.respond(403)
            from personal_agent.feedback import Feedback, FeedbackConflict
            try:
                if not api and route in cards.widgets:
                    return self.respond(200, html, "text/html")
                if not api:
                    return self.respond(404)
                cfg, widget = cards.get(route.removesuffix("/report"))
                path = cfg.state / "glance.json"
                if cfg.latest.is_file() and (not path.exists() or cfg.latest.stat().st_mtime_ns > path.stat().st_mtime_ns):
                    publish(cfg)
                report = json.loads(path.read_text())
                now = datetime.now(cfg.zone)
                report["sections"] = [s for s in report["sections"] if not s.get("expires_at")
                                      or datetime.fromisoformat(s["expires_at"]) > now]
                if report["name"] != cfg.name:
                    return self.respond(404)
                feedback = Feedback(cfg)
                targets = {"headline"} | {s["target"] for s in report["sections"] if "target" in s}
                if write:
                    length = int(self.headers.get("Content-Length", 0))
                    if not 0 < length <= 16384:
                        return self.respond(413)
                    body = json.loads(self.rfile.read(length))
                    if body["generated"] != report["generated"] or body["target"] not in targets:
                        return self.respond(409)
                    feedback.save_feedback(body)
                marks = feedback.read_feedback(report["generated"])
                report["feedback"] = {k: {f: mark.get(f, "") for f in ("mark", "note", "annotated_at")}
                                      for k, mark in marks.items() if k in targets}
                report.update(title=widget.get("title", cfg.name), collapsed=widget.get("collapsed", True))
                self.respond(200, json.dumps(report, ensure_ascii=False).encode())
            except FeedbackConflict:
                self.respond(409)
            except (FileNotFoundError, KeyError):
                self.respond(404)
            except (TypeError, ValueError, OSError):
                self.respond(400)
    return CardHandler


def serve(config):
    runtime = settings.ROOT / "local/runtime"
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (runtime / "glance.lock").open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Glance is already managed by this Loom installation")
            return 0
        lock.truncate(0)
        lock.write(str(os.getpid()))
        lock.flush()
        return _launch(config, runtime)


def _launch(config, runtime):
    options = config["services"]["glance"]
    base = settings.ROOT
    binary = shutil.which(str(Path(options.get("binary", "glance")).expanduser()))
    if not binary:
        raise ValueError("Install Glance or set services.glance.binary")
    template = base / Path(options.get("config", "local/glance.yaml")).expanduser()
    spec = yaml.safe_load(template.read_text())
    port = options.get("port", spec.get("server", {}).get("port", 8080))
    card_port = options.get("card_port", port + 1)
    if (port == card_port or any(type(p) is not int or not 0 < p <= 65535 for p in (port, card_port))):
        raise ValueError("Choose two distinct local ports for Glance and its cards")
    native, widgets = layout(spec, port, card_port)
    generated = runtime / "glance.yml"
    cards = Cards(base / config.get("daemon", {}).get("schedules_dir", "schedules"), widgets)
    server = None
    if widgets:
        server = ThreadingHTTPServer(("127.0.0.1", card_port), handler(cards, card_port, port))
        Thread(target=server.serve_forever, daemon=True).start()
    try:
        with generated.open("w") as file:
            os.fchmod(file.fileno(), 0o600)
            yaml.safe_dump(native, file, allow_unicode=True, sort_keys=False)
        with subprocess.Popen([binary, "--config", str(generated)], cwd=template.parent) as child:
            signal.signal(signal.SIGTERM, lambda *_: child.terminate())
            signal.signal(signal.SIGINT, lambda *_: child.terminate())
            return child.wait()
    finally:
        if server:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    raise SystemExit(serve(settings.load()))
