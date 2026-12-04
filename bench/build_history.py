#!/usr/bin/env python3
"""Turn the bot's merged PRs into bench cases (SWE-bench style, public data only).

  build_history.py            # writes bench/cases/history/<owner>__<repo>-<n>.json, then negative/
  build_history.py negative   # rebuilds only bench/cases/negative/ from the history files

Each case holds the repo, the PR's base commit, the PR diff split into a test patch and a
fix patch, and the test files to run. check.py replays them: the test patch alone must fail,
and test + fix must pass.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent / "cases" / "history"

# The bot's merged PRs (pb-0002 ... pb-0023). Public PRs; the bot's private state isn't read.
PRS = [
    "Imbad0202/academic-research-skills#988",
    "ai-job-search-dev/ai-job-search#744",
    "Kozea/Radicale#2297",
    "facelessuser/pymdown-extensions#3009",
    "domokane/FinancePy#423",
    "marcomusy/vedo#1313",
    "marcomusy/vedo#1314",
    "nextlevelbuilder/ui-ux-pro-max-skill#548",
    "facelessuser/pymdown-extensions#3019",
    "domokane/FinancePy#428",
    "Imbad0202/academic-research-skills#1055",
    "mvanhorn/last30days-skill#1373",
    "facelessuser/pymdown-extensions#3036",
    "ai-job-search-dev/ai-job-search#830",
]


def is_test_file(path: str) -> bool:
    """pytest's default file names: what sandbox.py will accept as a test target."""
    name = Path(path).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def split_diff(diff: str) -> tuple[str, str, list[str]]:
    """Split a unified git diff into (test_patch, fix_patch, test_files) by file."""
    test, fix, files = [], [], []
    for section in ("\n" + diff).split("\ndiff --git ")[1:]:
        path = section.split("\n", 1)[0].split(" b/", 1)[-1]
        chunk = "diff --git " + section.rstrip("\n") + "\n"
        if is_test_file(path):
            test.append(chunk)
            files.append(path)
        else:
            fix.append(chunk)
    return "".join(test), "".join(fix), files


def gh(*args: str) -> str:
    # bytes, not text=True: universal newlines would strip the \r from CRLF files' patches
    return subprocess.run(["gh", *args], capture_output=True, check=True).stdout.decode()


def build(ref: str) -> dict:
    repo, number = ref.split("#")
    pr = json.loads(gh("api", f"repos/{repo}/pulls/{number}"))
    if not pr.get("merged"):
        raise SystemExit(f"{ref} is not merged")
    diff = gh("api", "-H", "Accept: application/vnd.github.diff", f"repos/{repo}/pulls/{number}")
    test_patch, fix_patch, test_files = split_diff(diff)
    return {
        "id": f"{repo.replace('/', '__')}-{number}",
        "repo": repo,
        "pr": int(number),
        "url": pr["html_url"],
        "base_sha": pr["base"]["sha"],
        "test_files": test_files,
        "test_patch": test_patch,
        "fix_patch": fix_patch,
    }


def negatives(cases: list[dict]) -> list[dict]:
    """Two look-alikes per history case that must never count as proven: the fix already
    applied (no bug to find) and the fix left out (nothing makes the test pass)."""
    out = []
    for c in cases:
        out.append({**c, "id": f"{c['id']}-prefixed", "test_patch": c["test_patch"] + c["fix_patch"], "fix_patch": ""})
        out.append({**c, "id": f"{c['id']}-nofix", "fix_patch": ""})
    return out


def main(args: list[str]) -> None:
    """No args: rebuild history from GitHub, then the negatives. `negative`: negatives only."""
    if "negative" not in args:
        OUT.mkdir(parents=True, exist_ok=True)
        for ref in PRS:
            case = build(ref)
            note = "" if case["test_files"] else "  (no pytest-named test file: check.py will skip it)"
            (OUT / f"{case['id']}.json").write_text(json.dumps(case, indent=2) + "\n")
            print(f"{case['id']}: {len(case['test_files'])} test file(s){note}")
    neg = OUT.parent / "negative"
    neg.mkdir(exist_ok=True)
    for case in negatives([json.loads(f.read_text()) for f in sorted(OUT.glob("*.json"))]):
        (neg / f"{case['id']}.json").write_text(json.dumps(case, indent=2) + "\n")
    print(f"negative: {len(list(neg.glob('*.json')))} cases")


if __name__ == "__main__":
    main(sys.argv[1:])
