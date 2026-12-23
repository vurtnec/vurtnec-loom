"""A worker writes exactly one result to stdout. Diagnostics go to stderr."""

import json
import sys
from contextlib import redirect_stdout
from dataclasses import asdict

from . import run
from .config import AgentConfig
from .result import TurnResult


def main():
    with redirect_stdout(sys.stderr):
        try:
            args = json.load(sys.stdin)
            result = run(AgentConfig.parse(args.pop("name"), args))
        except Exception as exc:
            # Do not include request bodies, project contents or subprocess arguments.
            result = TurnResult(status="failed", error=type(exc).__name__)
    print(json.dumps(asdict(result), ensure_ascii=False), flush=True)
    return int(result.status == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
