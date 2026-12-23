"""
Scheduler Daemon
================

Main entry point for the scheduled task trigger framework.
Runs as a long-lived process that evaluates triggers and dispatches tasks.

Usage:
    python -m scheduler.daemon                                # Run in foreground
    python -m scheduler.daemon --config scheduler_config.yaml # Custom config
    python -m scheduler.daemon --once                         # Evaluate once and exit
    python -m scheduler.daemon --run daily_hk_ipo             # Run specific schedule now
"""

import argparse
import atexit
import asyncio
import os
import signal
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List


# Add parent directory for imports from the existing codebase
sys.path.insert(0, str(Path(__file__).parent.parent))

from .execution_log import ExecutionLog
from .models import OverlapPolicy, ScheduleDefinition
from .schedule_loader import load_all_schedules
from .trigger_engine import TriggerEngine
from .runner import TaskRunner
from . import manual, settings


class SchedulerDaemon:
    """
    Main scheduler daemon.

    Runs an asyncio event loop that:
    1. Loads schedule definitions from schedules/ directory
    2. Evaluates triggers on a configurable polling interval
    3. Dispatches admitted work to the shared TaskRunner
    """

    def __init__(self, config_path: str = "scheduler_config.yaml", *, config=None, base_dir=None):
        self.base_dir = base_dir or settings.ROOT
        self.config = settings.load(config_path) if config is None else config

        daemon_cfg = self.config.get("daemon", {})
        self.poll_interval = daemon_cfg.get("poll_interval_seconds", 30)
        schedules_dir_name = daemon_cfg.get("schedules_dir", "schedules")
        self.schedules_dir = self.base_dir / schedules_dir_name

        history_cfg = self.config.get("history", {})
        self.execution_log = ExecutionLog(
            history_file=str(
                self.base_dir
                / history_cfg.get("history_file", "scheduler_history.json")
            ),
            max_entries=history_cfg.get("max_entries", 1000),
        )

        self.trigger_engine = TriggerEngine()
        self.schedules: List[ScheduleDefinition] = []
        self._schedules_signature = None
        self._running = False
        self._active_tasks: Dict[str, asyncio.Task] = {}

        self.runner = TaskRunner(self.base_dir, self.config, self.execution_log)
        self._evaluating = set()

    def load_schedules(self):
        """Load all schedule definitions and register triggers."""
        if not self.schedules_dir.exists():
            print(f"Schedules directory not found: {self.schedules_dir}")
            print(f"Creating it at: {self.schedules_dir}")
            self.schedules_dir.mkdir(parents=True, exist_ok=True)

        print(f"Loading schedules from {self.schedules_dir}:")
        self.schedules = self.trigger_engine.reconcile(load_all_schedules(self.schedules_dir))
        self._schedules_signature = self._schedule_files_signature()
        print(f"Loaded {len(self.schedules)} active schedule(s)\n")

    def _schedule_files_signature(self):
        """Return a cheap signature for schedule files."""
        if not self.schedules_dir.exists():
            return ()
        signature = []
        for path in sorted(self.schedules_dir.glob("*.yaml")):
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            signature.append((str(path), stat.st_mtime_ns, stat.st_size))
        return tuple(signature)

    def _maybe_reload_schedules(self):
        """Reload schedules when YAML files changed while the daemon is running."""
        current_signature = self._schedule_files_signature()
        if self._schedules_signature is None:
            self._schedules_signature = current_signature
            return
        if current_signature != self._schedules_signature:
            print("Schedule files changed; reloading schedules...")
            self.load_schedules()

    def _start_feishu_bot(self, loop: asyncio.AbstractEventLoop):
        """Optionally start the Feishu bot alongside the daemon."""
        bot_config = self.config.get("feishu_bot", {})
        if not bot_config.get("enabled", False):
            return None

        try:
            from .feishu_bot import FeishuBotServer

            bot = FeishuBotServer(self.config, self.base_dir, scheduler=self)
            bot.start(loop=loop)
            return bot
        except ValueError as e:
            print(f"Warning: Feishu bot not started: {e}")
            return None
        except ImportError as e:
            print(f"Warning: Feishu bot requires lark-oapi: {e}")
            return None

    async def run(self, once: bool = False):
        """Main daemon loop."""
        self._running = True
        print(f"Scheduler daemon started (poll interval: {self.poll_interval}s)")
        print("Press Ctrl+C to stop\n")

        # Handle graceful shutdown via signals
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._shutdown)

        # Optionally start Feishu bot
        if not once:
            self._start_feishu_bot(loop)

        while self._running:
            await self._poll_cycle()

            if once:
                await asyncio.gather(*list(self._active_tasks.values()))
                break

            # Sleep in 1-second ticks so Ctrl+C feels responsive instead of
            # blocking up to `poll_interval` seconds on a single sleep call.
            for _ in range(self.poll_interval):
                if not self._running:
                    break
                await asyncio.sleep(1)

        # Cancel any running tasks on shutdown
        if self._active_tasks:
            print(f"\nCancelling {len(self._active_tasks)} active task(s)...")
            for task in self._active_tasks.values():
                task.cancel()
            await asyncio.gather(*self._active_tasks.values(), return_exceptions=True)

        # Drop the Teams fetch pool — worker threads are daemon, so the
        # process can exit even if a Graph call hasn't returned. Without
        # this, an in-flight `requests.get` would block process exit until
        # its 30s socket timeout fires.
        teams = sys.modules.get("scheduler.triggers.teams_trigger")
        if teams:
            teams._FETCH_POOL.shutdown(wait=False, cancel_futures=True)

        print("Scheduler daemon stopped.")

    def manual_schedules(self, source):
        # May be called from a chat thread. Do not mutate the live trigger engine.
        if self._schedule_files_signature() == self._schedules_signature:
            schedules = self.schedules
        else:
            schedules = load_all_schedules(self.schedules_dir)
        return {s.name: s for s in schedules if manual.allowed(s, source)}

    def _dispatch(self, name, work):
        task = asyncio.create_task(work)
        self._active_tasks[name] = task

        def finished(done):
            if self._active_tasks.get(name) is done:
                self._active_tasks.pop(name)
        task.add_done_callback(finished)
        return task

    async def run_schedule_now(self, schedule_name, source="cli", reply=None):
        schedule = self.manual_schedules(source).get(schedule_name)
        if not schedule:
            raise ValueError("Schedule is disabled, unavailable or needs an original event")
        if schedule_name in self._active_tasks or schedule_name in self._evaluating:
            raise ValueError("Schedule is busy")
        return await self._dispatch(schedule_name, self.runner._execute_schedule(
            schedule, {"trigger_type": "manual", "source": source}, reply
        ))

    async def _poll_cycle(self):
        """Single poll cycle: evaluate all triggers and dispatch as needed."""
        now = datetime.now()
        self._maybe_reload_schedules()

        for schedule in self.schedules:
            # Check shutdown between schedules so Ctrl+C interrupts the
            # cycle quickly instead of waiting for every trigger to evaluate.
            if not self._running:
                break
            if not schedule.enabled:
                continue

            # Check concurrency: skip if task is still running
            if schedule.concurrency.overlap_policy == OverlapPolicy.SKIP:
                if schedule.name in self._active_tasks:
                    continue

            self._evaluating.add(schedule.name)
            try:
                try:
                    await self.runner.recover(schedule)
                except Exception as exc:
                    print(f"  Recovery failed: {type(exc).__name__}")
                result = await asyncio.to_thread(self.trigger_engine.evaluate, schedule.name)
            except Exception as exc:
                print(f"  Poll failed for {schedule.name}: {type(exc).__name__}")
                continue
            finally:
                self._evaluating.discard(schedule.name)

            if result.fired:
                print(
                    f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] "
                    f"Trigger fired: {schedule.name}"
                )

                self._dispatch(schedule.name, self.runner._execute_triggered_schedule(
                    schedule, result.trigger_data, self.trigger_engine.owner(schedule.name),
                ))

    def _shutdown(self):
        """Handle graceful shutdown signal. Second Ctrl+C force exits."""
        if not self._running:
            print("\nForce shutdown...")
            import os

            os._exit(1)
        print("\nShutdown signal received...")
        self._running = False


# Single-instance lock for the long-running daemon. One-off commands (--run,
# --once) skip the lock since they exit immediately. Prevents two daemons from
# sharing the same watermark file with divergent in-memory state, which causes
# every Teams message to fire twice (one review per process).
PID_FILE = Path.home() / ".claude-long-runner" / "scheduler.pid"


def _release_pid_lock() -> None:
    try:
        PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def _acquire_pid_lock() -> None:
    """Refuse to start if another daemon is already running."""
    PID_FILE.parent.mkdir(parents=True, exist_ok=True)

    if PID_FILE.exists():
        try:
            old_pid = int(PID_FILE.read_text().strip())
        except (ValueError, OSError):
            old_pid = None
        # os.kill(pid, 0) returns nothing if the process is alive, raises
        # ProcessLookupError if it's gone. "python" or "python3" could be a
        # reused PID, so double-check it still looks like our daemon.
        if old_pid and _is_daemon_running(old_pid):
            print(
                f"Another scheduler daemon is already running (PID {old_pid}).\n"
                f"If this is stale, remove {PID_FILE} or kill that process.",
                file=sys.stderr,
            )
            sys.exit(1)
        # Stale pidfile (process gone) — reclaim it.

    PID_FILE.write_text(str(os.getpid()))
    atexit.register(_release_pid_lock)


def _is_daemon_running(pid: int) -> bool:
    """True if `pid` is a live process running this daemon."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"scheduler.daemon" in f.read()
    except OSError:
        # macOS has no /proc; trust the live signal check above.
        return True


def main():
    parser = argparse.ArgumentParser(
        description="Vurtnec Loom Scheduler Daemon",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Start the scheduler daemon
  python -m scheduler.daemon

  # Use custom config file
  python -m scheduler.daemon --config /path/to/config.yaml

  # Run one poll cycle and exit (for testing)
  python -m scheduler.daemon --once

  # Immediately run a specific schedule
  python -m scheduler.daemon --run daily_hk_ipo
        """,
    )
    parser.add_argument(
        "--config",
        default="scheduler_config.yaml",
        help="Path to scheduler config file (default: scheduler_config.yaml)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one poll cycle and exit (for testing)",
    )
    parser.add_argument(
        "--run",
        type=str,
        metavar="SCHEDULE_NAME",
        help="Immediately run a specific schedule by name",
    )

    args = parser.parse_args()

    # One-shot commands (--run / --once) skip the instance lock; only the
    # long-running daemon mode needs single-instance protection.
    if not args.run and not args.once:
        _acquire_pid_lock()

    daemon = SchedulerDaemon(config_path=args.config)
    daemon.load_schedules()

    if args.run:
        try:
            if not asyncio.run(daemon.run_schedule_now(args.run)):
                sys.exit(1)
        except ValueError as exc:
            parser.error(str(exc))
    else:
        asyncio.run(daemon.run(once=args.once))


if __name__ == "__main__":
    main()
