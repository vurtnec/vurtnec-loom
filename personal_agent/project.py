"""Optional project boundary and on-demand, read-only MCP tools for a single PA."""

import os
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

TOOLS = ["project_list", "project_read", "project_search"]
SKIP = {
    "node_modules", "vendor", "__pycache__", "site-packages", "venv", "target", "dist", "build",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "keystore", "keychain", "auth.json",
}
PRIVATE = re.compile(r"(^|[._-])(credentials?|secrets?|passwords?|tokens?|private[_-]?key)([._-]|$)")
KEY_EXTENSIONS = {".pem", ".p12", ".pfx", ".key", ".jks", ".kdbx", ".keystore"}
MAX_BYTES = 2 * 1024 * 1024
PAGE = 60


def allowed(name):
    name = name.casefold()
    return (
        not name.startswith(".")
        and name not in SKIP
        and not PRIVATE.search(name)
        and Path(name).suffix not in KEY_EXTENSIONS
    )


def state_path(root, name):
    if not root.is_dir() or any(part.casefold() == ".loom" for part in root.parts):
        raise ValueError("Choose an existing project directory outside .loom")
    path = root
    for part in (".loom", "personal-agents", name):
        path = path / part
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError("Project agent state requires real directories")
    return path


def prepare_state(path):
    """Ignore generated files locally without editing the project's own .gitignore."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Do not merge names that alias the same directory on a case-insensitive volume.
    if path.name not in os.listdir(path.parent):
        raise ValueError("Agent name conflicts with another project state directory")
    try:
        with (path / ".gitignore").open("x", encoding="utf-8") as stream:
            stream.write("*\n")
    except FileExistsError:
        pass


class Project:
    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("Expected a project directory")

    def path(self, relative):
        part = Path(relative)
        if part.is_absolute() or any(not allowed(name) for name in part.parts):
            raise ValueError("Use a permitted project-relative path")
        current = self.root
        for name in part.parts:
            current = current / name
            if current.is_symlink():
                raise ValueError("Project links are excluded")
        if not current.resolve().is_relative_to(self.root):
            raise ValueError("Outside the project")
        return current

    def source(self, path):
        return "project:///" + quote(path.relative_to(self.root).as_posix())

    def has_source(self, value):
        url = urlsplit(value)
        if not value.startswith("project:///") or url.netloc or url.query:
            return False
        try:
            path = self.path(unquote(url.path[1:]))
            return path.is_file() and path.stat().st_nlink == 1
        except (ValueError, OSError):
            return False

    def text(self, path):
        path = self.path(path.relative_to(self.root))
        if not path.is_file():
            raise ValueError("Expected a regular file")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
                raise ValueError("Expected a single-link UTF-8 text file up to 2 MiB")
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES or b"\0" in raw:
            raise ValueError("Expected UTF-8 text up to 2 MiB")
        return raw.decode("utf-8-sig")

    def entries(self, relative, recursive):
        start = self.path(relative)
        if not start.is_dir():
            raise ValueError("Expected a directory")
        for base, dirs, files in os.walk(start, followlinks=False):
            parent = Path(base)
            dirs[:] = sorted(d for d in dirs if allowed(d) and not (parent / d).is_symlink())
            for name in [*dirs, *sorted(files)]:
                if not allowed(name):
                    continue
                path = parent / name
                try:
                    info = path.lstat()
                except OSError:
                    continue
                if stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
                    yield path, info
            if not recursive:
                break

    def project_list(
        self, path: str = ".", recursive: bool = False, modified_since: str = "", offset: int = 0
    ) -> dict:
        """List one folder. Optionally recurse or filter by modification time (ISO 8601 with zone).
        This reports current files, not deletions or a Git diff. Use next_offset for the next page."""
        since = datetime.fromisoformat(modified_since) if modified_since else None
        if offset < 0 or (since and not since.tzinfo):
            raise ValueError("Use a nonnegative offset and a timestamp with timezone")
        items = []
        skipped = 0
        for entry, info in self.entries(path, recursive):
            modified = datetime.fromtimestamp(info.st_mtime, timezone.utc)
            if since and modified <= since:
                continue
            if skipped < offset:
                skipped += 1
                continue
            if len(items) == PAGE:
                return dict(items=items, next_offset=offset + PAGE)
            items.append(
                dict(
                    path=entry.relative_to(self.root).as_posix(),
                    directory=stat.S_ISDIR(info.st_mode),
                    modified=modified.isoformat(),
                )
            )
        return dict(items=items, next_offset=None)

    def project_read(self, path: str, start: int = 1, lines: int = 80) -> dict:
        """Read a bounded, one-based line range in a project-relative UTF-8 file. Cite source_url."""
        if start < 1 or not 1 <= lines <= 200:
            raise ValueError("Use start >= 1 and 1 to 200 lines")
        entry = self.path(path)
        contents = self.text(entry).splitlines()
        excerpt = "\n".join(contents[start - 1:start - 1 + lines])
        return dict(
            source_url=self.source(entry),
            start=start,
            total_lines=len(contents),
            text=excerpt[:16000],
            truncated=len(excerpt) > 16000,
        )

    def project_search(self, query: str, path: str = ".", offset: int = 0) -> dict:
        """Find literal text under a relative directory. Case insensitive. Continue with next_offset."""
        if not query.strip() or offset < 0:
            raise ValueError("Expected text and a nonnegative file offset")
        needle = query.casefold()
        matches = []
        size = 0
        for index, (entry, info) in enumerate(self.entries(path, True)):
            if index < offset:
                continue
            if index - offset >= 1000 or size >= 16 * MAX_BYTES or len(matches) >= 30:
                return dict(matches=matches, next_offset=index)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
                continue
            size += info.st_size
            try:
                contents = self.text(entry)
            except (OSError, ValueError):
                continue
            for number, line in enumerate(contents.splitlines(), 1):
                pos = line.casefold().find(needle)
                if pos >= 0:
                    matches.append(
                        dict(
                            path=entry.relative_to(self.root).as_posix(),
                            source_url=self.source(entry),
                            line=number,
                            excerpt=line[max(0, pos - 100):pos + 220],
                        )
                    )
                    break
        return dict(matches=matches, next_offset=None)


def main():
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    project = Project(sys.argv[1])
    server = FastMCP("Loom project")
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
    for name in TOOLS:
        server.tool(annotations=read)(getattr(project, name))
    server.run()


if __name__ == "__main__":
    main()
