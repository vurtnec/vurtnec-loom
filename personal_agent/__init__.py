"""Entry points shared by the scheduler and locked worker."""

from functools import lru_cache
from importlib import import_module
from pathlib import Path


@lru_cache(maxsize=16)
def extension(profile):
    """Only an installed local package can supply a profile, never a task-provided path."""
    root = Path(__file__).resolve().parents[1] / "local/extensions"
    if not isinstance(profile, str) or not profile.isidentifier() or profile.startswith("_"):
        raise ValueError("Invalid personal agent profile")
    entry = root / profile / "personal_agent/__init__.py"
    if not entry.is_file() or not entry.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Personal agent profile {profile!r} is not installed on this host")
    module = import_module(f"local.extensions.{profile}.personal_agent")
    if Path(module.__file__).resolve() != entry.resolve():
        raise ValueError("Unexpected personal agent profile location")
    return module


def readiness(cfg, now):
    if cfg.profile != "generic":
        return extension(cfg.profile).readiness(cfg, now)
    from .timing import Timing

    return Timing(cfg).due(now)


def run(cfg):
    if cfg.profile != "generic":
        return extension(cfg.profile).run(cfg)
    from .runtime import Agent

    return Agent(cfg).run()
