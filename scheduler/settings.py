"""Service switches overlay the existing machine config without editing it."""
from pathlib import Path
import yaml
from .schedule_loader import resolve_env_vars

ROOT = Path(__file__).resolve().parents[1]


def read(path):
    path = ROOT / Path(path).expanduser()
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Expected a mapping in {path.name}")
    return resolve_env_vars(data)


def _merge(base, overlay):
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value
    return base


def load(config_path="scheduler_config.yaml"):
    cfg = read(config_path)
    if config_path == "scheduler_config.yaml":
        _merge(cfg, read("loom.yaml"))
    services = cfg.get("services", {})
    for name in ("scheduler", "feishu", "glance"):
        options = services.get(name, {})
        if not isinstance(options, dict) or any(type(options.get(k, False)) is not bool
                                                for k in ("enabled", "autostart")):
            raise ValueError(f"Invalid services.{name} settings")
    if "enabled" in services.get("feishu", {}):
        cfg.setdefault("feishu_bot", {})["enabled"] = services["feishu"]["enabled"]
    return cfg
