"""patchwork kernel CLI (Phase 1: shadow only, nothing here writes to GitHub).

  python -m patchwork migrate STATE_JSON EVENTS_JSONL [--check-github]
  python -m patchwork status EVENTS_JSONL

migrate: one Imported event from the bot's state.json; refuses an existing log. With
--check-github, compares each item's recorded status with GitHub (read-only, via gh).
status: verifies the hash chain and prints the counts state.py's summary prints.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from patchwork import events, policy


def github_status(url: str) -> str:
    """merged | open | closed, for an issue or PR URL."""
    repo, number = url.split("github.com/", 1)[1].split("/issues/" if "/issues/" in url else "/pull/")
    issue = json.loads(subprocess.run(["gh", "api", f"repos/{repo}/issues/{number.strip('/')}"],
                                      capture_output=True, text=True, check=True).stdout)
    if issue["state"] == "open":
        return "open"
    return "merged" if (issue.get("pull_request") or {}).get("merged_at") else "closed"


def expected(status: str) -> str:
    return {"merged": "merged", "rejected": "closed", "closed": "closed"}.get(status, "open")


def summary(state: dict, now: datetime) -> dict:
    today = now.date().isoformat()
    return {
        "submitted_today": sum(i["created_at"][:10] == today for i in state["items"]),
        "daily_cap": policy.DAILY_NEW_SUBMISSIONS,
        "open": sum(i["status"] in policy.OPEN_STATUSES for i in state["items"]),
        "merged": sum(i["status"] == "merged" for i in state["items"]),
        "rejected": sum(i["status"] == "rejected" for i in state["items"]),
        "trusted_repos": sorted(r for r, v in state["repos"].items() if v.get("status") == "trusted"),
        "dnc_repos": sorted(r for r, v in state["repos"].items() if v.get("status") == "dnc"),
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("migrate")
    m.add_argument("state", type=Path)
    m.add_argument("log", type=Path)
    m.add_argument("--check-github", action="store_true")
    s = sub.add_parser("status")
    s.add_argument("log", type=Path)
    args = p.parse_args(argv)

    if args.cmd == "migrate":
        if args.log.exists():
            print(f"{args.log} already exists; migrate runs once", file=sys.stderr)
            return 1
        state = json.loads(args.state.read_text())
        state.setdefault("deferred", {})
        log: list[dict] = []
        events.append(args.log, log, "Imported", "state.json", state)
        if events.project(events.load(args.log)) != state:
            print("projection of the imported log differs from state.json", file=sys.stderr)
            return 1
        print(f"imported {len(state['items'])} items, {len(state['repos'])} repos, {len(state['seen'])} seen")
        if args.check_github:
            bad = [(i["id"], i["status"], gh) for i in state["items"]
                   if expected(i["status"]) != (gh := github_status(i["url"]))]
            for item_id, ours, theirs in bad:
                print(f"mismatch {item_id}: state says {ours}, GitHub says {theirs}")
            print(f"github check: {len(state['items']) - len(bad)}/{len(state['items'])} match")
            return 1 if bad else 0
        return 0

    try:
        log = events.load(args.log)
    except events.ChainError as e:
        print(e, file=sys.stderr)
        return 1
    print(json.dumps({"events": len(log), **summary(events.project(log), datetime.now(timezone.utc))}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
