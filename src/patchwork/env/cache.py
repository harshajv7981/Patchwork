"""Env image cache: `pw-env:<sha256(repo, recipe_hash)[:16]>` in the local Docker store, and in a
registry when PW_ENV_REGISTRY is set (e.g. ghcr.io/<owner>/pw-env, a private package).

A recipe hash covers every dependency file and install step, so a re-audit with unchanged
dependencies starts warm and a changed lockfile builds fresh. EnvFailed events carry the same
hash with a 14-day TTL: a broken repo is retried only once its dependencies change or the TTL ends.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta

from patchwork.env import sandbox

FAIL_TTL_DAYS = 14
LABEL = "pw.variant"


def tag(repo: str, recipe_hash: str) -> str:
    return "pw-env:" + hashlib.sha256(f"{repo}\0{recipe_hash}".encode()).hexdigest()[:16]


def _remote(local: str) -> str | None:
    reg = os.environ.get("PW_ENV_REGISTRY")
    return f"{reg}:{local.split(':', 1)[1]}" if reg else None


def lookup(local: str) -> bool:
    if sandbox.docker("image", "inspect", local).returncode == 0:
        return True
    remote = _remote(local)
    if remote and sandbox.docker("pull", "-q", remote, timeout=900).returncode == 0:
        sandbox.docker("tag", remote, local)
        return True
    return False


def variant(local: str) -> dict:
    out = sandbox.docker("image", "inspect", "--format", f'{{{{index .Config.Labels "{LABEL}"}}}}', local)
    try:
        return json.loads(out.stdout.decode().strip() or "{}")
    except ValueError:
        return {}


def store(image: str, local: str, variant: dict) -> None:
    """Squash nothing, just relabel: the final layer stack becomes the cached image."""
    name = f"pw-s-{local.split(':', 1)[1]}"
    sandbox.docker("rm", "-f", name)
    sandbox.docker("create", "--name", name, image)
    sandbox.docker("commit", "--change", f"LABEL {LABEL}={json.dumps(json.dumps(variant))}", name, local)
    sandbox.docker("rm", "-f", name)
    remote = _remote(local)
    if remote:
        sandbox.docker("tag", local, remote)
        sandbox.docker("push", "-q", remote, timeout=1800)


def drop(images: list[str]) -> None:
    """Remove the work-in-progress images, newest first: a docker commit chain only frees a
    parent once its child is gone (oldest first just untags them and leaves dangling layers).
    Layers the cached image uses stay."""
    if images:
        sandbox.docker("rmi", *reversed(images))


def failed_recently(log: list[dict], repo: str, recipe_hash: str, now: datetime) -> bool:
    """True when the event log has an unexpired EnvFailed for this repo and recipe hash."""
    for e in reversed(log):
        d = e.get("data", {})
        if d.get("repo") != repo or d.get("recipe_hash") != recipe_hash:
            continue
        if e["type"] == "EnvBuilt":
            return False
        if e["type"] == "EnvFailed":
            ts = datetime.fromisoformat(e["ts"])
            return now - ts < timedelta(days=d.get("ttl_days", FAIL_TTL_DAYS))
    return False
