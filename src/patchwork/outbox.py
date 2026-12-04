"""Exactly-once GitHub writes: policy, then WriteIntent, then find-or-create by marker, then WriteConfirmed.

Every body carries a hidden marker. A crash anywhere leaves either nothing, an intent whose
write did not happen (retried later), or an intent whose write did happen (found by its
marker and confirmed, never written twice).

`github` is any object with:
  find(repo, marker) -> (url, number) | None   must see writes made a moment ago: list the
                                                operator's issues/PRs in the repo, not the
                                                search API, whose index lags
  create(op, repo, title, body) -> (url, number)
"""
from __future__ import annotations

from datetime import datetime

from patchwork import events, policy

OPS = ("issue", "pr")


def marker(fp: str, op: str) -> str:
    return f"<!-- pw:{fp}:{op} -->"


def _confirm(path, log, github, intent: dict) -> dict | None:
    found = github.find(intent["data"]["repo"], intent["key"])
    if found is None:
        return None
    url, number = found
    # the item is dated when it was decided, so caps count it on the day policy allowed it
    return events.append(path, log, "WriteConfirmed", intent["key"], {**intent["data"], "url": url, "number": number},
                         ts=intent["ts"])


def reconcile(path, log: list[dict], github) -> int:
    """Confirm every intent whose write reached GitHub. Run before anything else; returns how many."""
    confirmed = {e["key"] for e in log if e["type"] == "WriteConfirmed"}
    pending = {e["key"]: e for e in log if e["type"] == "WriteIntent" and e["key"] not in confirmed}
    return sum(_confirm(path, log, github, e) is not None for e in pending.values())


def submit(path, log: list[dict], github, *, op: str, repo: str, fp: str, title: str, body: str,
           now: datetime, **extra: str) -> dict:
    """Open one issue or PR at most once per (fp, op). `extra` (kind, file, branch) is recorded on the item."""
    if op not in OPS:
        raise ValueError(f"op must be one of {OPS}")
    reconcile(path, log, github)  # a write that already landed counts toward the caps below
    m = marker(fp, op)
    done = next((e for e in log if e["type"] == "WriteConfirmed" and e["key"] == m), None)
    if done:
        return {"ok": True, "url": done["data"]["url"], "reused": True}
    ts = now.isoformat(timespec="seconds")
    # Ask GitHub even with no intent on record: a rolled-back log (state commit never pushed)
    # forgets writes that did land, and only the marker remembers them.
    found = github.find(repo, m)
    if found:
        url, number = found
        events.append(path, log, "WriteConfirmed", m, {"op": op, "repo": repo, "fp": fp, "title": title, **extra,
                                                       "url": url, "number": number}, ts=ts)
        return {"ok": True, "url": url, "reused": True}
    ok, reason = policy.may_submit(events.project(log), repo, now)
    if not ok:
        return {"ok": False, "reason": reason}
    if not any(e["type"] == "WriteIntent" and e["key"] == m for e in log):
        events.append(path, log, "WriteIntent", m, {"op": op, "repo": repo, "fp": fp, "title": title, **extra}, ts=ts)
    url, number = github.create(op, repo, title, f"{body}\n\n{m}\n")
    confirmed = events.append(path, log, "WriteConfirmed", m,
                              {"op": op, "repo": repo, "fp": fp, "title": title, **extra, "url": url, "number": number},
                              ts=ts)
    return {"ok": True, "url": confirmed["data"]["url"]}
