"""Offline subprocess fixture: never contacts a model or external service."""
import json
import os
from pathlib import Path
import sys
import time

prompt = sys.argv[sys.argv.index("--prompt") + 1]


def emit(kind, **fields):
    print(json.dumps({"type": kind, "sessionId": "sess_fixture", **fields}), flush=True)


if prompt in {"secret-stream", "secret-stderr"}:
    config = json.loads(Path(os.environ["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"]).read_text())
    key = config["config"]["providerConfigRules"]["providerRules"][0]["config"]["access"]["apiKey"]
    if prompt == "secret-stderr":
        print(key, file=sys.stderr)
        sys.exit(1)
    emit("result", response=key, projection={"status": "idle"})
    sys.exit(0)

if prompt == "wait":
    time.sleep(60)
    sys.exit(0)
if prompt == "exit-error":
    print("fixture runtime error", file=sys.stderr)
    sys.exit(1)
if prompt == "malformed":
    print("not-json", flush=True)
if prompt == "permission":
    emit("permission.resolved", payload={"decision": "deny", "reason": "approval required"})
if prompt == "turn-error":
    emit("turn.failed", payload={"error": {"message": "Select a model before continuing"}})
if prompt == "no-result":
    sys.exit(0)
emit("model.streaming", payload={"kind": "text_delta", "delta": "intermediate reasoning"})
emit("tool.updated", payload={"kind": "started", "toolName": "Read", "input": {"path": "fixture"}})
emit("tool.updated", payload={"kind": "result", "toolName": "Read", "result": "x" * 70000})
emit("unknown.future.event", payload={"future": True})
emit("result", response="" if prompt == "empty" else "Review completed",
     projection={"status": "running" if prompt == "running" else "idle", "turnCount": 1})
if prompt == "duplicate":
    emit("result", response="Duplicate", projection={"status": "idle"})
