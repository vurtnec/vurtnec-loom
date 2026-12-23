"""JSON execution journal shared by the daemon and one-shot commands."""
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4


class ExecutionLog:
    def __init__(self, history_file: str, max_entries: int = 1000):
        self.history_file = Path(history_file)
        self.max_entries = max(1, max_entries)

    def get_all_records(self):
        try:
            records = json.loads(self.history_file.read_text())
        except FileNotFoundError:
            return []
        if not isinstance(records, list):
            raise ValueError("Invalid execution history")
        return records

    @contextmanager
    def _edit(self):
        path = self.history_file
        path.parent.mkdir(parents=True, exist_ok=True)
        # The journal inode changes on replace, so lock a stable sibling.
        with path.with_name(path.name + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            records = self.get_all_records()
            yield records
            excess = len(records) - self.max_entries
            retained = []
            for row in records:
                if excess > 0 and row.get("end_time") is not None:
                    excess -= 1
                else:
                    retained.append(row)
            with NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
                try:
                    json.dump(retained, out, ensure_ascii=False, default=str)
                    out.flush()
                    os.fsync(out.fileno())
                    os.replace(out.name, path)
                finally:
                    Path(out.name).unlink(missing_ok=True)

    def record_start(self, schedule_name: str, trigger_time: datetime) -> str:
        run_id = uuid4().hex
        with self._edit() as records:
            records.append(dict(run_id=run_id, schedule_name=schedule_name,
                                trigger_time=trigger_time.isoformat(), start_time=datetime.now().isoformat(),
                                end_time=None, success=None, iterations=0, error=None))
        return run_id

    def record_end(self, run_id: str, success: bool, iterations=0, error=None, details=None):
        with self._edit() as records:
            row = next((r for r in records if r.get("run_id") == run_id), None)
            if row is None or row["end_time"] is not None:
                return
            row.update(end_time=datetime.now().isoformat(), success=success,
                       iterations=iterations, error=error)
            for key in ("action_state", "session_id", "action_checkpoint", "agent_status",
                        "notification", "publication"):
                if details and key in details:
                    row[key] = details[key]

    def is_running(self, schedule_name: str) -> bool:
        rows = [r for r in self.get_all_records() if r["schedule_name"] == schedule_name]
        if any(r.get("run_id") for r in rows):
            return any(r.get("run_id") and r["end_time"] is None for r in rows)
        return bool(rows and rows[-1]["end_time"] is None)

    def get_last_run(self, schedule_name: str):
        return next((r for r in reversed(self.get_all_records())
                     if r["schedule_name"] == schedule_name and r["end_time"] is not None), None)
