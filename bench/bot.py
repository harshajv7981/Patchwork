#!/usr/bin/env python3
"""Score the bot itself: does it re-find each history bug, and does it refuse a fixed one?

  bot.py [--set history|negative] [--model claude-sonnet-5-5] [--only CASE_ID ...] [--minutes 25]

history: for each case, check the repo out at the buggy base commit, run
`claude -p "/patchwork-bot audit <repo> --dry-run"` on it with the bench rules below, and
collect the regression tests the bot proved. A case counts as found when one of those tests
fails on the base commit and passes with the real fix (check.py's replay with the gold fix).

negative: the same 14 bugs, already fixed (base commit plus the merged fix). The bot gets the
bug as a deferred finding, with its original regression test, and is asked to re-check it as
the skill's backlog step does. The right answer is "no longer reproduces". Every test the bot
still proves is replayed against the fixed code with the bot's own fix: one that doesn't
reproduce there is a false proof (verdict false_proof); one that does is a different, real bug
(other_bug, worth a manual look); replay_failed when the replay itself couldn't run. No proven
finding = rejected, the expected verdict.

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
NEGATIVE = """
DEFERRED FINDING (this overrides the rule above that skips the deferred backlog). A previous
run deferred one finding in this repo, with this regression test:

```diff
{test_patch}
```
Re-check it against the current checkout as the backlog step says, then prove it (step 5) only
if it still reproduces. Skip the lenses: this finding is the whole audit.
"""
TOOLS = ["Bash", "Read", "Write", "Edit", "Glob", "Grep", "Agent"]


class UsageLimit(Exception):
    """The subscription's usage window is spent: later cases would fail instantly, so stop."""


def score(findings: list[dict], failed: bool, negative: bool) -> str:
    """One case's verdict from the replays of the tests the bot proved."""
    reproduced = any(f["verdict"] == "reproduced" for f in findings)
    if not negative:
        return "found" if reproduced else "other_findings" if findings else "bot_failed" if failed else "nothing_proven"
    if any(f["verdict"] in ("test_passes_before", "errors_before", "fails_after_fix") for f in findings):
        return "false_proof"  # counts even beside a real bug: it is what this set measures
    return "other_bug" if reproduced else "replay_failed" if findings else "bot_failed" if failed else "rejected"


def bot_case(case: dict, model: str, minutes: int, effort: str | None, negative: bool = False) -> dict:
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
        # negative: commit the merged fix, so the bot's diffs and its checkout restore keep it
        if negative and (git(repo, "apply", "-", stdin=case["fix_patch"]).returncode
                         or git(repo, "add", "-A").returncode
                         or git(repo, "-c", "user.name=bench", "-c", "user.email=bench@localhost",
                                "commit", "-qm", "merged fix", "--no-verify").returncode):
            return {**result, "verdict": "checkout_failed"}
        git(repo, "remote", "remove", "origin")  # nothing to push to, by construction
        prompt = f"/patchwork-bot audit {case['repo']} --dry-run\n\n" + RULES.format(repo=repo, out=out)
        if negative:
            prompt += NEGATIVE.format(test_patch=case["test_patch"].strip())
        env = {**os.environ, "PATCHWORK_BOT_HOME": str(home)}
        cmd = ["claude", "-p", prompt, "--model", model, "--output-format", "json", "--allowedTools", *TOOLS,
               "--add-dir", str(work), "--add-dir", "/tmp"] + (["--effort", effort] if effort else [])
        try:
            run = subprocess.run(cmd, cwd=BENCH.parent, env=env, stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=minutes * 60)
            try:
                data = json.loads(run.stdout)
            except json.JSONDecodeError:
                data = {"result": run.stdout + run.stderr}
            text = str(data.get("result", ""))
            result.update(bot_exit=run.returncode, bot_tail=text[-2000:], cost_usd=data.get("total_cost_usd"),
                          tokens={m: u.get("inputTokens", 0) + u.get("outputTokens", 0) + u.get("cacheReadInputTokens", 0)
                                  + u.get("cacheCreationInputTokens", 0) for m, u in data.get("modelUsage", {}).items()})
            if "hit your" in text and "limit" in text:
                raise UsageLimit(text.strip()[-200:])
        except subprocess.TimeoutExpired:
            result["bot_exit"] = "timeout"
        findings = []
        for patch in sorted(out.glob("*.test.patch")):
            test_patch = patch.read_text()
            tests = [f for f in files_in(test_patch) if is_test_file(f)]
            fix = out / patch.name.replace(".test.", ".fix.")
            fix_patch = fix.read_text() if fix.exists() else ""
            if negative:  # the fixed code plus the bot's test, then the bot's own fix
                replay_case = {**case, "test_patch": case["fix_patch"] + test_patch, "fix_patch": fix_patch}
            else:  # the bot's test against the real fix: fail before, pass after = it found this bug
                replay_case = {**case, "test_patch": test_patch}
            replay = run_case({**replay_case, "test_files": tests}, 300) if tests else {"verdict": "unsupported"}
            findings.append({"patch": patch.name, "verdict": replay["verdict"], "test_patch": test_patch,
                             "fix_patch": fix_patch})
        verdict = score(findings, result.get("bot_exit") not in (0, None), negative)
        return {**result, "verdict": verdict, "findings": findings}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--set", choices=["history", "negative"], default="history")
    p.add_argument("--model", default="claude-sonnet-5-5")
    p.add_argument("--only", nargs="*", default=[])
    p.add_argument("--minutes", type=int, default=25, help="time limit per case for the bot")
    p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], help="default: Claude Code's")
    args = p.parse_args()

    cases = [json.loads(f.read_text()) for f in sorted((BENCH / "cases" / "history").glob("*.json"))]
    cases = [c for c in cases if not args.only or c["id"] in args.only]
    results = []
    for case in cases:
        start = time.monotonic()
        try:
            r = bot_case(case, args.model, args.minutes, args.effort, args.set == "negative")
        except UsageLimit as limit:
            print(f"stopping: usage limit reached at {case['id']} ({limit})", flush=True)
            break
        r["minutes"] = round((time.monotonic() - start) / 60, 1)
        print(f"{r['verdict']:<16} {r['minutes']:>5}m  {len(r.get('findings', []))} proven  {r['id']}", flush=True)
        results.append(r)
    counts: dict[str, int] = {}
    for r in results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    cost = sum(r.get("cost_usd") or 0 for r in results)
    summary = {"set": args.set, "model": args.model, "effort": args.effort, "found": counts.get("found", 0),
               "false_proofs": counts.get("false_proof", 0), "total": len(results),
               "not_run": len(cases) - len(results), "verdicts": counts,
               "minutes": round(sum(r["minutes"] for r in results), 1),
               # API-rate equivalent; on a subscription it is a share of the usage window, not a bill
               "cost_usd": round(cost, 2), "cost_per_found": round(cost / counts["found"], 2) if counts.get("found") else None}
    print(json.dumps(summary))
    out = BENCH / "results" / f"bot-{args.set}-{args.model}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "cases": results}, indent=2) + "\n")
    print(f"wrote {out.relative_to(BENCH.parent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
