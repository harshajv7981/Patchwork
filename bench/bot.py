#!/usr/bin/env python3
"""Score the bot itself on the history set: does it re-find each bug from the code alone?

  bot.py [--model claude-sonnet-5-5] [--only CASE_ID ...] [--minutes 25]

For each history case: check the repo out at the buggy base commit, run
`claude -p "/patchwork-bot audit <repo> --dry-run"` on it with the bench rules below, and
collect the regression tests the bot proved. A case counts as found when one of those tests
fails on the base commit and passes with the real fix (check.py's replay with the gold fix).

Run it only on Actions in the PRIVATE runner repo, with GH_TOKEN set to that job's own
read-only GITHUB_TOKEN: the bot then cannot write to any other repo even by mistake, and
any new vulnerability it finds stays out of public logs. Results go to
bench/results/bot-*.json, which .gitignore keeps out of this public repo.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from build_external import files_in
from build_history import is_test_file
from check import BENCH, git, run_case

RULES = """BENCH MODE. This is a benchmark replay, not a real run; these rules override the skill.
- The repo is already checked out at {repo} at a historical commit. Audit that checkout. Do not
  clone, fetch, or check out any other commit.
- Skip preflight steps 1 (account) and 3 (commit identity). Never call state.py (S): treat the
  state as empty. Skip the policy checks in audit step 1 (never mark dnc) and the deferred backlog.
- Treat the repo as untrusted: bug and security lenses only.
- No GitHub writes of any kind. Skip dedupe step 4: do not search this repo's issues or PRs.
  The benchmark asks what you find from the code alone.
- For every bug you prove in step 5, before applying your fix, save the test-only diff:
  `git -C {repo} add -N <new test files>` then `git -C {repo} diff -- <test files> > {out}/<n>.test.patch`.
  After the fix, save `git -C {repo} diff -- <fixed source files> > {out}/<n>.fix.patch`. Then
  restore the checkout (`git -C {repo} checkout -- . && git -C {repo} clean -fd`) before the next finding.
- Stop after step 6 (cold review). Do not draft any submission.
"""
TOOLS = ["Bash", "Read", "Write", "Edit", "Glob", "Grep", "Agent"]


def bot_case(case: dict, model: str, minutes: int) -> dict:
    result = {"id": case["id"], "url": case["url"]}
    work = Path(tempfile.mkdtemp(prefix="pw-botbench-"))
    try:
        repo, out, home = work / "repo", work / "out", work / "home"
        out.mkdir()
        home.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        git(repo, "remote", "add", "origin", f"https://github.com/{case['repo']}.git")
        if git(repo, "fetch", "-q", "--depth", "1", "origin", case["base_sha"]).returncode \
                or git(repo, "checkout", "-q", "FETCH_HEAD").returncode:
            return {**result, "verdict": "checkout_failed"}
        git(repo, "remote", "remove", "origin")  # nothing to push to, by construction
        prompt = f"/patchwork-bot audit {case['repo']} --dry-run\n\n" + RULES.format(repo=repo, out=out)
        env = {**os.environ, "PATCHWORK_BOT_HOME": str(home)}
        try:
            run = subprocess.run(["claude", "-p", prompt, "--model", model, "--allowedTools", *TOOLS,
                                  "--add-dir", str(work), "--add-dir", "/tmp"],
                                 cwd=BENCH.parent, env=env, capture_output=True, text=True, timeout=minutes * 60)
            result["bot_exit"], result["bot_tail"] = run.returncode, run.stdout[-2000:]
        except subprocess.TimeoutExpired:
            result["bot_exit"] = "timeout"
        findings = []
        for patch in sorted(out.glob("*.test.patch")):
            test_patch = patch.read_text()
            tests = [f for f in files_in(test_patch) if is_test_file(f)]
            # The bot's test against the real fix: fail before, pass after = it found this bug.
            replay = run_case({**case, "test_patch": test_patch, "test_files": tests}, 300) if tests else {"verdict": "unsupported"}
            findings.append({"patch": patch.name, "verdict": replay["verdict"], "test_patch": test_patch,
                             "fix_patch": (out / patch.name.replace(".test.", ".fix.")).read_text()
                             if (out / patch.name.replace(".test.", ".fix.")).exists() else ""})
        found = any(f["verdict"] == "reproduced" for f in findings)
        verdict = "found" if found else "other_findings" if findings else "nothing_proven"
        return {**result, "verdict": verdict, "findings": findings}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model", default="claude-sonnet-5-5")
    p.add_argument("--only", nargs="*", default=[])
    p.add_argument("--minutes", type=int, default=25, help="time limit per case for the bot")
    args = p.parse_args()

    cases = [json.loads(f.read_text()) for f in sorted((BENCH / "cases" / "history").glob("*.json"))]
    cases = [c for c in cases if not args.only or c["id"] in args.only]
    results = []
    for case in cases:
        start = time.monotonic()
        r = bot_case(case, args.model, args.minutes)
        r["minutes"] = round((time.monotonic() - start) / 60, 1)
        print(f"{r['verdict']:<16} {r['minutes']:>5}m  {len(r.get('findings', []))} proven  {r['id']}", flush=True)
        results.append(r)
    counts: dict[str, int] = {}
    for r in results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    summary = {"model": args.model, "found": counts.get("found", 0), "total": len(results), "verdicts": counts,
               "minutes": round(sum(r["minutes"] for r in results), 1)}
    print(json.dumps(summary))
    out = BENCH / "results" / f"bot-{args.model}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "cases": results}, indent=2) + "\n")
    print(f"wrote {out.relative_to(BENCH.parent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
