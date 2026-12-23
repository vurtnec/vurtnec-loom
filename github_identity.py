"""Child-only GitHub environment; never change saved accounts or copy tokens."""

import asyncio
import os
from pathlib import Path
import shutil


async def github_environment(account: str | None, project_dir: str | Path) -> dict[str, str] | None:
    if account is None:
        return None
    env = os.environ.copy()
    env.pop("GITHUB_TOKEN", None)
    env.pop("GH_TOKEN", None)
    gh = shutil.which("gh", path=env.get("PATH"))
    if not gh:
        raise RuntimeError("GitHub identity check failed: gh CLI is unavailable")
    proc = await asyncio.create_subprocess_exec(
        gh, "api", "--hostname", "github.com", "user", "--jq", ".login",
        cwd=str(project_dir), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        try:
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        except asyncio.TimeoutError:
            raise RuntimeError("GitHub identity check timed out; agent was not started") from None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("GitHub identity check failed; check the saved company gh login")
    if stdout.decode("utf-8", errors="replace").strip().casefold() != account.casefold():
        raise RuntimeError(f"GitHub account mismatch: expected {account}; agent was not started")
    return env
