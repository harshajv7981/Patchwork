"""Append-only, hash-chained event log, and its projection into the state.py dict shape.

One JSON object per line: {seq, ts, type, key, data, prev, hash}, where hash is the sha256
of the canonical JSON of the other fields. Any edit, deletion or reorder breaks the chain,
and load() refuses the whole log, so nothing can be written on top of a bad history.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

GENESIS = "0" * 64


class ChainError(ValueError):
    pass


# One encoder for every hash: json.dumps builds a new one per call, which is a third of a replay.
_CANON = json.JSONEncoder(sort_keys=True, separators=(",", ":")).encode
FIELDS = ("seq", "ts", "type", "key", "data", "prev")


def _hash(body: dict) -> str:
    return hashlib.sha256(_CANON(body).encode()).hexdigest()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load(path: Path) -> list[dict]:
    try:
        text = Path(path).read_text()
    except FileNotFoundError:
        return []
    lines = text.splitlines()
    parsed = None
    # One parse for the whole log is several times faster than one per line. It is only used when
    # every line is a single object, so a line can never borrow text from its neighbour.
    if all(line[:1] == "{" and line[-1:] == "}" for line in lines):
        try:
            parsed = json.loads("[" + ",".join(lines) + "]")
        except ValueError:
            pass
    if parsed is None or len(parsed) != len(lines):
        parsed = []
        for line in lines:
            try:
                parsed.append(json.loads(line))
            except ValueError:
                parsed.append(None)
    log, prev = [], GENESIS
    for n, e in enumerate(parsed, 1):
        try:
            ok = (len(e) == 7 and e["seq"] == n and e["prev"] == prev
                  and _hash({k: e[k] for k in FIELDS}) == e["hash"])
        except (KeyError, TypeError):
            ok = False
        if not ok:
            raise ChainError(f"{path}:{n}: hash chain broken; refusing the log")
        prev = e["hash"]
        log.append(e)
    return log


def append(path: Path, log: list[dict], type: str, key: str, data: dict, ts: str | None = None) -> dict:
    """Write one event durably (fsync) and add it to the in-memory `log`."""
    e = {"seq": len(log) + 1, "ts": ts or now(), "type": type, "key": key, "data": data,
         "prev": log[-1]["hash"] if log else GENESIS}
    e["hash"] = _hash(e)
    with open(path, "a") as f:
        f.write(json.dumps(e, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())
    log.append(e)
    return e


def project(log: list[dict]) -> dict:
    """Fold the log into the {repos, items, seen, deferred} dict that policy (and state.py) read."""
    state = {"repos": {}, "items": [], "seen": {}, "deferred": {}}
    for e in log:
        d = e["data"]
        if e["type"] == "Imported":  # the one-time state.json snapshot
            state = copy.deepcopy(d)
            state.setdefault("deferred", {})
        elif e["type"] == "WriteConfirmed" and d["op"] in ("issue", "pr"):
            item = {"id": f"pb-{len(state['items']) + 1:04d}", "repo": d["repo"], "type": d["op"],
                    "title": d["title"], "url": d["url"], "number": d["number"], "fingerprint": d["fp"],
                    "kind": d.get("kind", ""), "file": d.get("file", ""), "branch": d.get("branch", ""),
                    "status": f"{d['op']}_open", "review_rounds": 0, "ci_attempts": 0,
                    "created_at": e["ts"], "updated_at": e["ts"]}
            state["items"].append(item)
            state["seen"][d["fp"]] = {"outcome": "submitted", "item": item["id"], "at": e["ts"]}
            state["deferred"].get(d["repo"], {}).pop(d["fp"], None)
            state["repos"].setdefault(d["repo"], {"status": "new"})
    return state
