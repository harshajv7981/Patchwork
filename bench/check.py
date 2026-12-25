#!/usr/bin/env python3
"""Replay bench cases through the current Docker sandbox and score them.

  check.py [--set history|swt_lite|bugsinpy] [--only CASE_ID ...] [--dep-timeout SECONDS]

For each case in bench/cases/<set>: fetch the repo at its base commit, apply the test patch
and run the test files (they must FAIL), then apply the fix patch and run them again (they
must PASS). Writes bench/results/<set>-<UTC time>-<pid>.json and prints a summary.

Exit 1 when a case the last committed result reproduced no longer does, or when a negative
case is "proven". Verdicts: reproduced, test_passes_before, errors_before, fails_after_fix, setup_error, no_tests,
apply_failed, unsupported (no pytest-named test file).
Needs: git, docker, built patchwork-sandbox images. Run with the Patchwork venv's python.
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

BENCH = Path(__file__).resolve().parent
SANDBOX = BENCH.parent / ".claude" / "skills" / "patchwork-bot" / "scripts" / "sandbox.py"


def results_file(name: str, shard: str = "") -> Path:
    """The process id keeps apart runs started in the same second."""
    return BENCH / "results" / f"{name}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{os.getpid()}{shard}.json"


def verdict(before: dict, after: dict | None) -> str:
    """Score one case from the sandbox reports before and after the fix."""
    if before.get("setup_error"):
        return "setup_error"
    if not before.get("tests", {}).get("tests_run"):
        return "no_tests"
    if before.get("passed"):
        return "test_passes_before"
    if not before["tests"].get("failed_count"):  # import/collection errors only: the test never ran
        return "errors_before"
    if after is None or after.get("setup_error"):
        return "setup_error"
    return "reproduced" if after.get("passed") else "fails_after_fix"


def git(repo: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], input=stdin, capture_output=True, text=True)


def sandbox(repo: Path, tests: list[str], changed: list[str], dep_timeout: int) -> dict:
    cmd = [sys.executable, str(SANDBOX), str(repo), "--dep-timeout", str(dep_timeout), "--tests", *tests]
    if changed:
        cmd += ["--changed", *changed]
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return {"setup_error": True, "passed": False, "reason": out[-500:]}


def run_case(case: dict, dep_timeout: int) -> dict:
    result = {"id": case["id"], "url": case["url"]}
    if not case["test_files"]:
        return {**result, "verdict": "unsupported"}
    work = Path(tempfile.mkdtemp(prefix="pw-bench-"))
    try:
        repo = work / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        git(repo, "remote", "add", "origin", f"https://github.com/{case['repo']}.git")
        fetched = git(repo, "fetch", "-q", "--depth", "1", "origin", case["base_sha"])
        if fetched.returncode or git(repo, "checkout", "-q", "FETCH_HEAD").returncode:
            return {**result, "verdict": "apply_failed", "reason": "fetch: " + fetched.stderr[-300:]}
        applied = git(repo, "apply", "-", stdin=case["test_patch"])
        if applied.returncode:
            return {**result, "verdict": "apply_failed", "reason": "test patch: " + applied.stderr[-300:]}
        before = sandbox(repo, case["test_files"], [], dep_timeout)
        after = None
        if not before.get("setup_error") and not before.get("passed"):
            applied = git(repo, "apply", "-", stdin=case["fix_patch"]) if case["fix_patch"] else None
            if applied and applied.returncode:
                return {**result, "verdict": "apply_failed", "reason": "fix patch: " + applied.stderr[-300:]}
            changed = [l[6:] for l in case["fix_patch"].splitlines() if l.startswith("+++ b/") and l.endswith(".py")]
            after = sandbox(repo, case["test_files"], changed, dep_timeout)
        return {**result, "verdict": verdict(before, after), "python": before.get("python"),
                "before": before.get("tests"), "after": (after or {}).get("tests"),
                "syntax_after": (after or {}).get("syntax")}  # a failed syntax check also fails the case
    finally:
        shutil.rmtree(work, ignore_errors=True)


RAN = {"reproduced", "test_passes_before", "fails_after_fix"}  # the environment built and the test ran


def summarize(results: list[dict]) -> dict:
    """The plan's metrics: env build success, fail-to-pass rate, wall time per proven case."""
    counts: dict[str, int] = {}
    for r in results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    minutes = sum(r["seconds"] for r in results) / 60
    proven = counts.get("reproduced", 0)
    return {"reproduced": proven, "total": len(results), "verdicts": counts,
            "env_ok": sum(counts.get(v, 0) for v in RAN), "minutes": round(minutes, 1),
            "minutes_per_reproduced": round(minutes / proven, 1) if proven else None}


def regressions(results: list[dict], baseline: list[dict], name: str) -> list[str]:
    """Cases the last committed run reproduced and this one didn't; on the negative set,
    any reproduced case at all (a false proof)."""
    if name == "negative":
        return [f"{r['id']}: false proof" for r in results if r["verdict"] == "reproduced"]
    was = {c["id"] for c in baseline if c["verdict"] == "reproduced"}
    return [f"{r['id']}: {r['verdict']} (was reproduced)" for r in results if r["id"] in was and r["verdict"] != "reproduced"]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--set", default="history")
    p.add_argument("--only", nargs="*", default=[])
    p.add_argument("--dep-timeout", type=int, default=300)
    args = p.parse_args()

    cases = [json.loads(f.read_text()) for f in sorted((BENCH / "cases" / args.set).glob("*.json"))]
    cases = [c for c in cases if not args.only or c["id"] in args.only]
    results = []
    for case in cases:
        start = time.monotonic()
        r = run_case(case, args.dep_timeout)
        r["seconds"] = round(time.monotonic() - start)
        print(f"{r['verdict']:<20} {r['seconds']:>4}s  {r['id']}", flush=True)
        results.append(r)

    summary = summarize(results)
    print(json.dumps(summary))
    baseline = sorted((BENCH / "results").glob(f"{args.set}-*.json"))
    out = results_file(args.set)
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "cases": results}, indent=2) + "\n")
    print(f"wrote {out.relative_to(BENCH.parent)}")
    if args.only:  # a partial run is not comparable with the baseline
        return 0
    bad = regressions(results, json.loads(baseline[-1].read_text())["cases"] if baseline else [], args.set)
    for line in bad:
        print(f"REGRESSION {line}")
    return 1 if bad else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
