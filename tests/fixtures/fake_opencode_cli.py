"""Offline JSONL CLI fixture; no models, PR actions or database connections."""

import fcntl
import json
import os
from pathlib import Path
import sys
import time


args = sys.argv[1:]
assert args[:3] == ["run", "--format", "json"]
prompt = args[args.index("--") + 1]
actions = prompt.startswith("review_execution_phase: actions\n")
lock_file = Path(os.environ["LOOM_TEST_ACTION_LOCK"])


def emit(kind, **part):
    print(json.dumps({"type": kind, "sessionID": "ses_fixture", "part": part}), flush=True)


with lock_file.open("a+") as competing:
    if actions:
        assert args[args.index("--session") + 1] == "ses_fixture", "session not resumed"
        identity = lock_file.stat()
        inherited = False
        for fd in range(3, 256):
            try:
                info = os.fstat(fd)
            except OSError:
                continue
            if fd != competing.fileno() and (info.st_dev, info.st_ino) == (identity.st_dev, identity.st_ino):
                inherited = True
                break
        assert inherited, "action CLI did not inherit the locked FD"
        try:
            fcntl.flock(competing.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise AssertionError("actions are not protected by the shared lock")
    else:
        assert "--session" not in args, "review unexpectedly resumed a different session"
        assert prompt.startswith("review_execution_phase: review_only\n")
        fcntl.flock(competing.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

emit("step_start")
emit("text", text="checking recorded PR metadata")
emit("tool_use", tool="read", state={"status": "completed", "output": "x" * 70000})
emit("step_finish", reason="tool-calls")
emit("step_start")
if actions and os.environ.get("LOOM_TEST_ACTION_WAIT") == "1":
    emit("text", text="waiting under action lock")
    time.sleep(30)
else:
    emit("text", text="same session; locked actions verified" if actions else "review done; no actions")
    emit("step_finish", reason="stop")
