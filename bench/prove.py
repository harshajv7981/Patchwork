#!/usr/bin/env python3
"""The Phase 3 gate: run the proof oracle (src/patchwork/prove) on bench cases.

  prove.py [--set history negative oracle] [--only CASE_ID ...] [--trials N] [--agent] [--shard i/n]
  prove.py --merge FILE ...   # one summary for the shards' results

history: the 14 merged bugs; every one must be proven.
negative: the same bugs already fixed (-prefixed) or without their fix (-nofix); none may be.
oracle: synthetic repos (bench/cases/oracle): a real bug that must be proven, a 1-in-3 flake that
must be rejected, import-error and fixture tests that must be classified `error`, and a fix that
leaves the input Hypothesis reported failing (`example_still_fails`), in every one of the case's
`trials`.
bugsinpy, swt_lite: each benchmark bug's own test and fix, which should be proven. Not part of
the Phase 3 gate (not in the default sets): the share proven is the env-and-oracle ceiling for the
Phase 4 hunt gate, which can't find a bug whose repo it can't set up. Their environments come from
each benchmark's own pins (bench/pins.py), not the env layer.

Cases that share a repo and base commit share one env build (env.build with need_pass=False:
the sampled file must collect and run, prior failures are allowed). No Claude is used unless
--agent lets the env agent fix a build. Writes bench/results/prove-<UTC>-<pid>.json, which
.gitignore keeps out of this public repo. Exit 1 when the gate fails. Needs git, docker, pw-base.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pins
from check import BENCH, git, results_file
from env import pick_test

from patchwork import env
from patchwork.env import sandbox
from patchwork.prove import impact, minimize, oracle

SETS = ("history", "negative", "oracle", "bugsinpy", "swt_lite")


def checkout_for(case: dict, root: Path) -> Path | None:
    repo = root / "repo"
    if "files" in case:  # synthetic
        for name, text in case["files"].items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)  # pick_test lists tracked files
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=bench", "-c", "user.email=bench@localhost", "commit", "-qm", "base")
        return repo
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git(repo, "remote", "add", "origin", f"https://github.com/{case['repo']}.git")
    if git(repo, "fetch", "-q", "--depth", "1", "origin", case["base_sha"]).returncode \
            or git(repo, "checkout", "-q", "FETCH_HEAD").returncode:
        return None
    return repo


def test_side(case: dict) -> tuple[str, str]:
    """(test patch, fix patch) with the fix's test-code files moved to the test side: build_history
    splits PRs by test file name, so test data a new test reads (radicale/tests/static/*.ics)
    lands in the fix, and the oracle rejects any fix that edits test code."""
    test, fix = case["test_patch"], []
    for part in re.split(r"(?m)^(?=diff --git )", case["fix_patch"]):
        if part.strip() and oracle.is_test_code(minimize.files(part)[0]):
            test += part if test.endswith("\n") or not test else "\n" + part
        elif part.strip():
            fix.append(part)
    return test, "".join(fix)


def passed(case: dict, verdicts: list[str]) -> bool:
    if case["set"] in ("history", "bugsinpy", "swt_lite"):
        return verdicts == ["proven"]
    if case["set"] == "negative":
        return "proven" not in verdicts
    expect = case["expect"]
    return all(v == expect for v in verdicts) if expect in ("proven", "error", "example_still_fails") else "proven" not in verdicts


def environment(first: dict, work: Path, propose) -> dict:
    """Checkout, env build and tools image for a group of cases on one commit. On success
    {repo, image, tools, variant, images (to remove), env_seconds, warm}; else {verdict, detail}."""
    start = time.monotonic()
    repo = checkout_for(first, work)
    if repo is None:
        return {"verdict": "clone_failed", "env_seconds": 0}
    sample = next((f for f in first.get("test_files", []) if (repo / f).is_file()), None) \
        or next((f for f in sorted(minimize.files(first.get("test_patch", "")),  # tests.py before models.py
                                   key=lambda f: not Path(f).name.startswith("test"))
                 if oracle.is_test_module(f) and (repo / f).is_file()), None) \
        or pick_test(repo, random.Random(0))  # Django's tests.py files aren't pytest-named test_files
    try:
        build = pins.build(first, repo, sample) if pins.applies(first) else \
            env.build(first["repo"], repo, sample, propose=propose, step_timeout=600, need_pass=False)
    except Exception as e:  # one repo's docker failure must not end the whole bench
        build = {"ok": False, "reason": f"{type(e).__name__}: {e}"[:300]}
    env_seconds = round(time.monotonic() - start)
    changed = {"changed_pins": build["changed_pins"]} if build.get("changed_pins") else {}
    if not build.get("ok"):
        out = (build.get("verify") or {}).get("out", "")
        errors = "\n".join(l for l in out.splitlines() if l.startswith(("E   ", "ImportError", "ModuleNotFoundError")))
        tail = next((st.get("tail", "") for st in build.get("steps", []) if not st.get("ok")), "") \
            or errors or out
        return {"verdict": "env_failed", "env_seconds": env_seconds, **changed,
                "detail": (build.get("reason", "") + ("\n" + tail[-600:] if tail else ""))}
    image = build["image"] if build.get("pinned") else \
        sandbox.checkout_image(build["image"], repo)  # a warm cache hit holds another commit's source
    tools = impact.tools(image, repo)
    return {"repo": repo, "image": image, "tools": tools, "variant": build["verify"]["variant"],
            "images": [image] + ([tools] if tools != image else []), "env_seconds": env_seconds,
            "warm": build.get("warm"), **changed}


def run_group(cases: list[dict], propose, trials: int | None) -> list[dict]:
    work = Path(tempfile.mkdtemp(prefix="pw-prove-"))
    results = []
    images: list[str] = []
    try:
        e = environment(cases[0], work, propose)
        if "verdict" in e:
            return [{"id": c["id"], "set": c["set"], "verdicts": [e["verdict"]], "ok": False,
                     "env_seconds": e["env_seconds"], **{k: e[k] for k in ("detail", "changed_pins") if k in e}}
                    for c in cases]
        repo, image, tools, variant, env_seconds = e["repo"], e["image"], e["tools"], e["variant"], e["env_seconds"]
        images = e["images"]
        build = {"warm": e["warm"]}
        for case in cases:
            n = (trials or case.get("trials", 1)) if case["set"] == "oracle" else 1
            reports = []
            t = time.monotonic()
            for _ in range(n):
                try:
                    reports.append(oracle.prove(image, repo, *test_side(case), variant=variant, tools_image=tools))
                except Exception as e:
                    reports.append({"verdict": "crashed", "detail": f"{type(e).__name__}: {e}"[:300]})
            verdicts = [r["verdict"] for r in reports]
            last = reports[-1]
            results.append({"id": case["id"], "set": case["set"], "ok": passed(case, verdicts),
                            "verdicts": verdicts if n > 1 else verdicts[:1],
                            "counts": {v: verdicts.count(v) for v in sorted(set(verdicts))},
                            "expect": case.get("expect"), "env_seconds": env_seconds, "warm": build.get("warm"),
                            **({"changed_pins": e["changed_pins"]} if "changed_pins" in e else {}),
                            "seconds": round(time.monotonic() - t),
                            **{k: last[k] for k in ("candidates", "failures", "hunks", "impact", "lint", "detail", "node")
                               if k in last}})
            r = results[-1]
            print(f"{'PASS' if r['ok'] else 'FAIL'} {r['verdicts'][-1]:<16} {r['seconds']:>4}s  {case['id']}"
                  f"  {' '.join(str(r.get('detail', '')).split())[:100]}", flush=True)
        return results
    finally:
        if images:
            sandbox.docker("rmi", *reversed(images))
        shutil.rmtree(work, ignore_errors=True)


def summarize(results: list[dict]) -> dict:
    out: dict = {"total": len(results), "minutes": round(sum(r.get("seconds", 0) + r.get("env_seconds", 0)
                                                               for r in results) / 60, 1)}
    for s in SETS:
        rs = [r for r in results if r["set"] == s]
        if not rs:
            continue
        counts: dict[str, int] = {}
        for r in rs:
            for v in r["verdicts"]:
                counts[v] = counts.get(v, 0) + 1
        out[s] = {"cases": len(rs), "passed": sum(r["ok"] for r in rs), "verdicts": counts,
                  "failed": [r["id"] for r in rs if not r["ok"]]}
    out["gate"] = all(r["ok"] for r in results)
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--set", nargs="+", default=list(SETS[:3]), choices=SETS)
    p.add_argument("--only", nargs="*", default=[])
    p.add_argument("--trials", type=int, help="oracle set: trials per case (default: each case's own)")
    p.add_argument("--agent", action="store_true", help="env agent fallback via the Claude CLI")
    p.add_argument("--shard", default="0/1", help="i/n: every n-th repo from the i-th")
    p.add_argument("--merge", nargs="+", type=Path)
    args = p.parse_args()
    if args.merge:
        print(json.dumps(summarize([c for f in args.merge for c in json.loads(f.read_text())["cases"]]), indent=2))
        return 0
    propose = None
    if args.agent:
        from patchwork.env.agent import propose_claude as propose

    cases = []
    for s in args.set:
        for f in sorted((BENCH / "cases" / s).glob("*.json")):
            c = json.loads(f.read_text()) | {"set": s}
            if not args.only or c["id"] in args.only:
                cases.append(c)
    groups: dict[tuple, list[dict]] = {}
    for c in cases:
        groups.setdefault((c["repo"], c.get("base_sha", c["id"])), []).append(c)
    i, n = map(int, args.shard.split("/"))
    repos = sorted({c["repo"] for c in cases})
    mine = set(repos[i::n])  # by repo, so a repo's later commits reuse its cached env on the same runner
    # pinned envs are built fresh per commit and share no cache, so deal their groups out one by one
    # (by repo, one shard got Django, pandas, sympy and sklearn: 46 of the 80 cases)
    pinned = sorted((g for g in groups.values() if pins.applies(g[0])), key=lambda g: (g[0]["repo"], g[0]["id"]))
    plan = [g for g in groups.values() if not pins.applies(g[0]) and g[0]["repo"] in mine] + pinned[i::n]

    results: list[dict] = []
    out = results_file("prove", "" if n == 1 else f"-{i}of{n}")
    out.parent.mkdir(exist_ok=True)
    for group in plan:
        results += run_group(group, propose, args.trials)
        out.write_text(json.dumps({"summary": summarize(results), "cases": results}, indent=2) + "\n")
    summary = summarize(results)
    out.write_text(json.dumps({"summary": summary, "cases": results}, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    print(f"wrote {out.relative_to(BENCH.parent)}")
    return 0 if summary["gate"] else 1


if __name__ == "__main__":
    sys.exit(main())
