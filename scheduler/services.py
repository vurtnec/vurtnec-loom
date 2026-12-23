"""Optional process launcher. Glance is independent of the scheduler lifecycle."""
import argparse
import os
import subprocess
import sys

from . import settings


def _module(name):
    return [sys.executable, "-m", name]


def main():
    parser = argparse.ArgumentParser(prog="loom")
    parser.add_argument("action", choices=["start", "glance"])
    args = parser.parse_args()
    cfg = settings.load()
    services = cfg.get("services", {})
    dashboard = services.get("glance", {})
    if args.action == "glance":
        from integrations.glance import serve
        if not dashboard.get("enabled", False):
            parser.error("Set services.glance.enabled to true first")
        return serve(cfg)

    scheduler = services.get("scheduler", {}).get("enabled", True)
    chat = cfg.get("feishu_bot", {}).get("enabled", False)
    if dashboard.get("enabled", False) and dashboard.get("autostart", True):
        if not scheduler and not chat:
            from integrations.glance import serve
            return serve(cfg)
        # The independent Glance process owns its lock and native child.
        folder = settings.ROOT / "local/runtime"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (folder / "glance.log").open("a") as log:
            child = subprocess.Popen(_module("integrations.glance"), cwd=settings.ROOT,
                                     stdin=subprocess.DEVNULL, stdout=log,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        print(f"Glance process {child.pid}, diagnostics in {folder / 'glance.log'}", flush=True)
    if scheduler or chat:
        module = "scheduler.daemon" if scheduler else "scheduler.feishu_bot"
        os.execv(sys.executable, _module(module))
    parser.error("No service enabled for start")


if __name__ == "__main__":
    raise SystemExit(main())
