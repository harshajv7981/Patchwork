"""Submission limits as a pure function of the projected state and the time.

A port of state.py's check() that takes `now` instead of reading the clock, so it can be
replayed and tested. tests/test_kernel.py holds it equal to state.py on random histories.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta

# Same defaults and operator overrides as state.py.
DAILY_NEW_SUBMISSIONS = int(os.environ.get("PATCHWORK_DAILY_CAP", 2))
OPEN_PER_REPO = int(os.environ.get("PATCHWORK_OPEN_PER_REPO", 1))
NEW_REPOS_PER_WEEK = int(os.environ.get("PATCHWORK_NEW_REPOS_WEEK", 2))
AUDIT_COOLDOWN_DAYS = 14
OPEN_STATUSES = {"issue_open", "invited", "pr_open"}


def may_submit(state: dict, repo: str, now: datetime, new_submission: bool = True,
               audit: bool = False) -> tuple[bool, str]:
    """(allowed, reason). `now` must be timezone-aware UTC."""
    info = state["repos"].get(repo, {})
    if info.get("status") == "dnc":
        return False, f"{repo} is do-not-contact: {info.get('reason', '')}"
    if audit and info.get("audited_at"):
        if now - datetime.fromisoformat(info["audited_at"]) < timedelta(days=AUDIT_COOLDOWN_DAYS):
            return False, f"{repo} was audited {info['audited_at'][:10]} (cool-down {AUDIT_COOLDOWN_DAYS}d)"
    open_here = [i for i in state["items"] if i["repo"] == repo and i["status"] in OPEN_STATUSES]
    if len(open_here) >= OPEN_PER_REPO:
        return False, f"{repo} already has an open item ({open_here[0]['url']})"
    if new_submission:
        today = now.date().isoformat()
        if sum(i["created_at"][:10] == today for i in state["items"]) >= DAILY_NEW_SUBMISSIONS:
            return False, f"daily cap of {DAILY_NEW_SUBMISSIONS} new submissions reached"
        # A repo is "new" until its first item; count repos whose first item is under 7 days old.
        first: dict[str, str] = {}
        for i in state["items"]:
            first[i["repo"]] = min(first.get(i["repo"], i["created_at"]), i["created_at"])
        new_this_week = [r for r, at in first.items() if datetime.fromisoformat(at) > now - timedelta(days=7)]
        if repo not in first and len(new_this_week) >= NEW_REPOS_PER_WEEK:
            return False, (f"already contacted {len(new_this_week)} new repos this week "
                           f"(limit {NEW_REPOS_PER_WEEK}); use a repo we've worked with")
    return True, "ok"
