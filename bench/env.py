#!/usr/bin/env python3
"""Env success of the current skill on discovered repos: the Phase 0 number Phase 2 must beat.

  env.py --discover FILE [FILE ...] [--count 50] [--seed 0] [--dep-timeout 300]
  env.py --repos FILE   # re-run a previous result's repos at the same commits (Phase 2 reuses this)
  env.py --repos FILE --v2 [--agent] [--only REPO ...]   # the Phase 2 env layer on the same repos
  env.py --repos FILE --v2 --shard 2/5                     # every 5th repo from the 3rd (parallel jobs)
  env.py --merge FILE ...                                   # one summary for the shards' results

Pools the `eligible` repos of the given discover.py outputs, samples --count of them, and for
each does what the skill's step 2 (baseline) does: shallow-clone the default branch, pick one
small test file, and run `sandbox.py <checkout> --tests <file>` once. The plan's definition of
env success is "tests collected and a sampled file passing"; both rates are reported.

Verdicts: ok (collected and the file passed), tests_fail (collected, the file failed),
no_tests_collected, setup_error, no_test_files, clone_failed.
--v2 builds each repo with src/patchwork/env (recipe, fixups, and with --agent the env agent),
then starts it again from the cache (warm start) and runs the egress canary in the test sandbox.
It adds cold/warm medians and canary hits to the summary; the verdicts mean the same.
With PW_ENV_REGISTRY set, a repo whose image is already in the registry is pulled, not built:
it counts as a cache hit with pull_seconds, outside the cold medians. Unset it to measure cold builds.
--agent stops calling the model once the Claude usage window is spent: those repos get the
verdict agent_limited, and `--only` re-runs just them after the reset.
Writes bench/results/env-<UTC time>.json with every repo's commit and test file, so a later
run can replay exactly the same 50 with --repos. Needs git, docker, the sandbox images.
"""
from __future__ import annotations

import argparse
import json
import random
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from build_history import is_test_file
from check import BENCH, SANDBOX, git

sys.path.insert(0, str(BENCH.parent / "src"))

SMALL = 20_000  # bytes; the skill asks for "one or two small test files"


def pool(files: list[Path]) -> list[str]:
    repos: list[str] = []
    for f in files:
        data = json.loads(f.read_text())
        for e in data.get("eligible", []) if isinstance(data, dict) else []:
            if e["repo"] not in repos:
                repos.append(e["repo"])
    return repos


def pick_test(repo: Path, rng: random.Random) -> str | None:
    files = git(repo, "ls-files").stdout.splitlines()
    tests = sorted(f for f in files if is_test_file(f) and (repo / f).is_file())
    small = [f for f in tests if (repo / f).stat().st_size <= SMALL] or tests
    return rng.choice(small) if small else None


def env_case(name: str, sha: str | None, test: str | None, rng: random.Random, dep_timeout: int) -> dict:
    result = {"repo": name, "sha": sha, "test": test}
    work = Path(tempfile.mkdtemp(prefix="pw-env-"))
    try:
        repo = work / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        git(repo, "remote", "add", "origin", f"https://github.com/{name}.git")
        if git(repo, "fetch", "-q", "--depth", "1", "origin", sha or "HEAD").returncode \
                or git(repo, "checkout", "-q", "FETCH_HEAD").returncode:
            return {**result, "verdict": "clone_failed"}
        result["sha"] = git(repo, "rev-parse", "HEAD").stdout.strip()
        result["test"] = test = test or pick_test(repo, rng)
        if not test:
            return {**result, "verdict": "no_test_files"}
        run = subprocess.run([sys.executable, str(SANDBOX), str(repo), "--dep-timeout", str(dep_timeout),
                              "--tests", test], capture_output=True, text=True)
        try:
            report = json.loads(run.stdout)
        except json.JSONDecodeError:
            report = {"setup_error": True, "reason": (run.stdout + run.stderr)[-500:]}
        tests = report.get("tests") or {}
        verdict = ("setup_error" if report.get("setup_error") else "no_tests_collected" if not tests.get("tests_run")
                   else "ok" if report.get("passed") else "tests_fail")
        return {**result, "verdict": verdict, "python": report.get("python"), "tests_run": tests.get("tests_run"),
                "failed_count": tests.get("failed_count"),
                # setup errors explain themselves in tests.summary/output, sandbox.py crashes in reason
                "reason": " | ".join(str(x) for x in (report.get("reason"), tests.get("summary"),
                                                      str(tests.get("output") or "")[-400:]) if x)[-600:]}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def env_case_v2(name: str, sha: str | None, test: str | None, rng: random.Random, propose) -> dict:
    from patchwork import env
    result = {"repo": name, "sha": sha, "test": test}
    work = Path(tempfile.mkdtemp(prefix="pw-env-"))
    try:
        repo = work / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        git(repo, "remote", "add", "origin", f"https://github.com/{name}.git")
        if git(repo, "fetch", "-q", "--depth", "1", "origin", sha or "HEAD").returncode \
                or git(repo, "checkout", "-q", "FETCH_HEAD").returncode:
            return {**result, "verdict": "clone_failed"}
        result["sha"] = git(repo, "rev-parse", "HEAD").stdout.strip()
        result["test"] = test = test or pick_test(repo, rng)
        if not test:
            return {**result, "verdict": "no_test_files"}
        try:
            cold = env.build(name, repo, test, propose=propose, step_timeout=600)
        except Exception as e:  # one repo's docker failure must not end the whole bench
            return {**result, "verdict": "setup_error", "reason": f"{type(e).__name__}: {e}"[:500]}
        v = cold.pop("verify", {})
        limited = any(a.get("stopped") == "usage_limit" for a in cold.get("agent", []))
        verdict = ("ok" if v.get("ok") else "agent_limited" if limited
                   else "setup_error" if cold.get("failed_step") and not v.get("collected")
                   else "no_tests_collected" if not v.get("collected") else "tests_fail")
        # a registry hit is a pull, not a cold build: it stays out of the cold medians
        result.update(cache=cold.get("cache"), pushed=cold.get("pushed"),
                      **({"pull_seconds": cold["warm_seconds"]} if cold.get("warm") else {"cold_seconds": cold["seconds"]}))
        result.update(verdict=verdict, python=cold["python"], runtime=cold["runtime"],
                      tests_run=v.get("tests"), passed=v.get("passed"), failed_count=v.get("failed"),
                      errors=v.get("errors"), skipped=v.get("skipped"), all_skipped=v.get("all_skipped"),
                      variant=v.get("variant"), reason=cold.get("reason", ""),
                      steps=cold["steps"], fixups=cold["fixups"],
                      agent=[{k: a.get(k) for k in ("command", "ok", "stopped")} for a in cold["agent"]],
                      tail=v.get("out", "")[-1500:] if not v.get("ok") else "")
        if v.get("ok"):
            warm = env.build(name, repo, test)
            result.update(warm_seconds=warm.get("warm_seconds"), warm_ok=warm.get("ok"),
                          canary=env.sandbox.canary(cold["image"]),
                          image_mb=round(int(env.sandbox.docker("image", "inspect", "--format", "{{.Size}}", cold["image"])
                                             .stdout or 0) / 1e6))
            env.sandbox.docker("rmi", cold["image"])
        return result
    finally:
        shutil.rmtree(work, ignore_errors=True)


def median(xs: list[float]) -> float | None:
    xs = sorted(xs)
    return None if not xs else xs[len(xs) // 2] if len(xs) % 2 else (xs[len(xs) // 2 - 1] + xs[len(xs) // 2]) / 2


def summarize(results: list[dict], pool_size: int | None) -> dict:
    counts: dict[str, int] = {}
    for r in results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    n = len(results) or 1
    collected = counts.get("ok", 0) + counts.get("tests_fail", 0)
    return {"total": len(results), "pool": pool_size, "verdicts": counts,
            "env_success": counts.get("ok", 0), "env_success_rate": round(counts.get("ok", 0) / n, 3),
            "collected_rate": round(collected / n, 3), "minutes": round(sum(r["seconds"] for r in results) / 60, 1),
            **({"cold_median_seconds": median([r["cold_seconds"] for r in results if "cold_seconds" in r]),
                "cold_median_seconds_ok": median([r["cold_seconds"] for r in results if r.get("verdict") == "ok" and "cold_seconds" in r]),
                "warm_median_seconds": median([r["warm_seconds"] for r in results if r.get("warm_seconds")]),
                "pull_median_seconds": median([r["pull_seconds"] for r in results if "pull_seconds" in r]),
                "cache_hits": sum(r.get("cache") == "registry" for r in results),
                "pushed": sum(r.get("pushed") is True for r in results),
                "push_failed": sum(r.get("pushed") is False for r in results),
                "image_mb_median": median([r["image_mb"] for r in results if r.get("image_mb")]),
                "canary_checked": sum("canary" in r for r in results),
                "canary_hits": sorted({h for r in results for h in r.get("canary", [])})}
               if any("cold_seconds" in r or "pull_seconds" in r for r in results) else {})}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--discover", nargs="+", type=Path)
    src.add_argument("--repos", type=Path, help="an earlier env-*.json: same repos, commits and test files")
    src.add_argument("--merge", nargs="+", type=Path, help="print one summary for several env-*.json (shards)")
    p.add_argument("--count", type=int, default=50)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--dep-timeout", type=int, default=300)
    p.add_argument("--v2", action="store_true", help="build with the Phase 2 env layer (src/patchwork/env)")
    p.add_argument("--agent", action="store_true", help="with --v2: env agent fallback via the Claude CLI")
    p.add_argument("--only", nargs="+", help="only these repos (e.g. the agent_limited ones after a reset)")
    p.add_argument("--shard", default="0/1", help="i/n: every n-th repo from the i-th, for parallel jobs")
    args = p.parse_args()
    if args.merge:
        cases = [c for f in args.merge for c in json.loads(f.read_text())["cases"]]
        print(json.dumps(summarize(cases, None), indent=2))
        return 0
    propose = None
    if args.agent:
        from patchwork.env.agent import propose_claude as propose

    rng = random.Random(args.seed)
    if args.repos:
        plan = [(c["repo"], c["sha"], c["test"]) for c in json.loads(args.repos.read_text())["cases"]]
        pool_size = None
    else:
        repos = pool(args.discover)
        pool_size = len(repos)
        if pool_size < args.count:
            print(f"only {pool_size} discovered repos; measuring all of them", flush=True)
        plan = [(r, None, None) for r in rng.sample(repos, min(args.count, pool_size))]

    if args.only:
        plan = [c for c in plan if c[0] in args.only]
    i, n = map(int, args.shard.split("/"))
    plan = plan[i::n]
    results = []
    out = BENCH / "results" / f"env-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}{'' if n == 1 else f'-{i}of{n}'}.json"
    out.parent.mkdir(exist_ok=True)

    def write():
        out.write_text(json.dumps({"summary": summarize(results, pool_size), "seed": args.seed,
                                   "cases": results}, indent=2) + "\n")

    write()  # a shard with no repos (a short --only list) still leaves a results file
    for name, sha, test in plan:
        start = time.monotonic()
        r = env_case_v2(name, sha, test, rng, propose) if args.v2 else env_case(name, sha, test, rng, args.dep_timeout)
        r["seconds"] = round(time.monotonic() - start)
        print(f"{r['verdict']:<20} {r['seconds']:>4}s  {name}  {r.get('reason', '')[:80]}", flush=True)
        results.append(r)
        write()  # after every repo, so a run cut off by a job timeout still leaves its results

    print(json.dumps(summarize(results, pool_size)))
    print(f"wrote {out.relative_to(BENCH.parent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
