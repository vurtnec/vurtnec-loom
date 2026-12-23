"""Machine-local review policy. A missing grant never implies approval."""
from pathlib import Path
import hashlib
import json
import re

import yaml


def _policy(section, key):
    path = Path(__file__).resolve().parents[1] / "local/review.yaml"
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text()).get(section, {}).get(key, {})


def approval_scope(org, project):
    policy = _policy("azure", f"{org}/{project}".casefold())
    branches = policy.get("branches", [])
    excluded = policy.get("excluded_repositories", [])
    if not isinstance(branches, list) or not isinstance(excluded, list):
        raise ValueError("Review scope requires lists of branch kinds and exclusions")
    return set(branches), {name.casefold() for name in excluded}


def scope_version(config):
    """A locally pinned pre-migration scope keeps already-waiting jobs valid."""
    from .pr_context import _organization
    org = _organization(config.organization)
    branches, excluded = approval_scope(org, config.project)
    version = hashlib.sha256(json.dumps([sorted(branches), sorted(excluded)]).encode()).hexdigest()
    original = _policy("azure", f"{org}/{config.project}".casefold()).get("legacy_scope_digest")
    return None if version == original else version


def receipt_policy(name):
    policy = _policy("receipts", name)
    namespace = policy.get("namespace", "")
    repositories = policy.get("repositories")
    if not re.fullmatch(r"[\w.-]+", namespace) or not isinstance(repositories, list) or not repositories:
        raise ValueError(f"Missing or invalid local/review.yaml receipt policy for {name}")
    return namespace, set(repositories)
