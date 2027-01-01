"""The Phase 4a bench: the hunters on BugsInPy and SWT-bench Lite.

  hunt.py [--set bugsinpy swt_lite] [--only CASE_ID ...] [--shard i/n] [--budget targets=6 ...]
  hunt.py --merge bench/results/hunt-*.json

bugsinpy  doctest, pbt, static and lens hunt in the non-test files the gold fix touches: the
          localization is given at file level, and the summary says so. A candidate the oracle
          reproduces is *found* when it fails on the buggy commit and the gold fix makes it pass:
          the hunt found that bug.
swt_lite  the issue generator writes a test from the issue text. f2p: it failed before and passes
          with the gold fix (SWT-bench's metric); strict: the oracle proves it with the gold fix.

With --stage fix (the default), each reproduced candidate also goes through fix.py and review.py.
A *proven and passed* finding has its own proven fix and both judges' PASS; a bugsinpy case
counts end to end when one of those is also found and its fix passes the project's own test for the
bug, not only the finding's test: that one may show half of it. A candidate an earlier passed
fix already covers is the same bug (`same_as`) and isn't fixed or counted again. The 4a numbers (--stage hunt)
stop at reproduction. --stage match fixes only the candidates the gold fix makes pass, until one
counts: the end-to-end count for a fraction of the cost. A pass outside the first 12 candidates, which
a full run would not reach, goes to `e2e_late_ids` instead. Precision and cost per finding need full runs.

Every model call is in the cost ledger (src/patchwork/llm.py). Dedupe is local only: these bugs are
historic, so every one already has an issue. Reproduced candidates go to the results file's
`samples`, which the 4b review stage and the labelling sheet start from. Results stay in
bench/results/, which .gitignore keeps out of this public repo. Exit 3 when the Claude usage
window ran out: the summary lists the cases left, to rerun with --only. Needs git, docker,
pw-base, the claude CLI and semgrep (CodeQL is used when it is on PATH).
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from check import BENCH, results_file
from prove import environment, test_side

from patchwork import fix, hunt, llm, review
from patchwork.env import sandbox
from patchwork.env.agent import UsageLimit
from patchwork.hunt import doctest, llm_lens, pbt, static
from patchwork.prove import minimize, oracle

SETS = ("bugsinpy", "swt_lite")
GENERATORS = {"bugsinpy": [doctest, pbt, static, llm_lens], "swt_lite": [llm_lens]}
SWT = "https://datasets-server.huggingface.co/rows?dataset=eth-sri/SWT-bench_Lite_bm25_27k_zsb&config=default&split=test"
REPRODUCE = 12  # candidates per case that go on to be fixed; the rest are counted, not proven. The other stages prove all


def issues() -> dict[str, str]:
    """SWT-bench Lite problem statements by instance id (cached in bench/results)."""
    cache = BENCH / "results" / "swt_issues.json"
    if cache.exists():
        return json.loads(cache.read_text())
    rows: list[dict] = []
    while True:
        with urllib.request.urlopen(f"{SWT}&offset={len(rows)}&length=100", timeout=60) as r:
            page = json.load(r)["rows"]
        if not page:
            break
        rows += [p["row"] for p in page]
    out = {r["instance_id"]: r["problem_statement"] for r in rows}
    cache.write_text(json.dumps(out))
    return out


def test_dir(case: dict, repo: Path) -> str:
    for f in case.get("test_files", []):
        return str(Path(f).parent)
    return next((d for d in ("tests", "test", "testing") if (repo / d).is_dir()), "")


def hit(sample: dict) -> bool:
    """The gold fix made this test pass. The oracle's later checks judge the gold fix, not the finding:
    a real fix often changes old tests too (`breaks_tests`), or leaves a second bug the test also met
    (`example_still_fails`)."""
    return sample.get("gold") in ("proven", "example_still_fails", "breaks_tests", "lint")


def own_test(case: dict, repo: Path, image: str, variant: dict, patch: str) -> list[str]:
    """The project's own tests for the bug that pass with the gold fix and not with `patch`. Empty: `patch`
    fixes all of the bug they check."""
    test, gold = test_side(case)
    targets = [oracle.relpath(f, variant["cwd"]) for f in minimize.files(test) if oracle.is_test_module(f)]
    real, ours = ({k: r["outcome"] for run in oracle.pytest_runs(image, oracle.overlay(repo, [test, p]), targets, 1, variant)
                   for k, r in run.items()} for p in (gold, patch))
    good = [k for k, outcome in real.items() if outcome == "passed"]
    return [k for k in good if ours.get(k) != "passed"] if good else ["(no test passes with the gold fix)"]


def in_turn(cands: list[hunt.Candidate]) -> list[hunt.Candidate]:
    """Each generator's first candidate, then each one's second and so on, so that one with many can't
    take every place. Documented examples come last: a scope can have more of them than there are places."""
    nth: dict[str, int] = {}
    order = []
    for c in cands:
        nth[c.kind] = nth.get(c.kind, -1) + 1
        order.append((c.kind == "doctest", nth[c.kind]))
    return [cands[i] for i in sorted(range(len(cands)), key=order.__getitem__)]


def run_case(case: dict, budget: dict, issue: str, stage: str = "fix") -> dict:
    work = Path(tempfile.mkdtemp(prefix="pw-hunt-"))
    images: list[str] = []
    start, before = time.monotonic(), len(llm.ledger())
    res: dict = {"id": case["id"], "set": case["set"], "stage": stage}
    try:
        e = environment(case, work, None)
        res["env_seconds"], res["changed_pins"] = e["env_seconds"], e.get("changed_pins", [])
        if "verdict" in e:
            res.update(verdict=e["verdict"], detail=e.get("detail", ""))
            return res
        images = e["images"]
        repo, image, variant = e["repo"], e["tools"], e["variant"]
        gold = test_side(case)[1]
        scope = [f for f in minimize.files(gold) if not oracle.is_test_code(f)]
        ctx = hunt.Context(case["repo"], image, repo, variant, scope, test_dir(case, repo), issue=issue,
                           budget=dict(budget))
        cands = hunt.run(ctx, GENERATORS[case["set"]])
        res.update({"verdict": "hunted", "scope": scope, "candidates": len(cands),
                "by_kind": {k: sum(c.kind == k for c in cands) for k in sorted({c.kind for c in cands})},
                "errors": ctx.budget.get("errors", []), "static": ctx.budget.get("static", {})})
        samples, fixes, own = [], {}, {}  # fixes: fp -> patch of each proven and passed finding; own: fp -> its own_test
        for place, c in enumerate(in_turn(cands)[:REPRODUCE if stage == "fix" else None], 1):
            rep = hunt.reproduce(ctx, c)
            s = {"case": case["id"], "place": place, "kind": c.kind, "fp": c.fp, "target": c.target_qualname,
                 "verdict": rep["verdict"], "exc": c.evidence.get("exc"), "frame": c.evidence.get("frame"),
                 "security": bool(c.evidence.get("security")), "test": c.check_source,
                 "output": c.evidence.get("output", "")}
            if rep["verdict"] == "reproduced":
                # the tools image, as in reproduce(): a pbt candidate imports hypothesis
                g = oracle.prove(image, repo, rep["test_patch"], gold, variant=variant, tools_image=image)
                s["gold"] = g["verdict"]
                if case["set"] == "swt_lite":
                    ov = oracle.overlay(repo, [rep["test_patch"], gold])
                    after = oracle.pytest_runs(image, ov, [oracle.relpath(rep["test_path"], variant["cwd"])], 1, variant)
                    s["f2p"] = bool(after and after[0]) and all(r["outcome"] == "passed" for r in after[0].values())
                fixing = stage == "fix" or stage == "match" and hit(s) and [] not in own.values()
                same = fix.same_bug(ctx, rep["test_patch"], rep["test_path"], fixes) if fixing else None
                if same:
                    s["same_as"] = same
                elif fixing:
                    f = fix.fix(ctx, c, rep["test_patch"], rep["test_path"])
                    s["fix"], s["fix_tried"] = f["verdict"], f["tried"]
                    if f["verdict"] == "fixed":
                        rv = review.review(ctx, c, rep["test_patch"], rep["test_path"], f)
                        s |= {"review": rv["verdict"], "judges": rv["judges"], "fix_patch": rv["fixed"]["fix_patch"],
                              "nearby": rv.get("nearby")}
                    s["proven_pass"] = s.get("review") == "PASS"
                    if s["proven_pass"]:
                        fixes[c.fp] = s["fix_patch"]
                fp = same or (c.fp if s.get("proven_pass") else None)
                if fp and hit(s):
                    if fp not in own:
                        own[fp] = own_test(case, repo, image, variant, fixes[fp])
                    s["own_test"] = own[fp]
            samples.append(s)
        res["reproduced"] = sum(s["verdict"] == "reproduced" for s in samples)
        res["found"] = any(hit(s) for s in samples)
        res["proven_pass"] = sum(bool(s.get("proven_pass")) for s in samples)
        passed = [s["place"] for s in samples if s.get("own_test") == []]
        res["e2e"] = any(p <= REPRODUCE for p in passed)
        res["e2e_late"] = bool(passed) and not res["e2e"]
        if case["set"] == "swt_lite":
            res["f2p"] = any(s.get("f2p") for s in samples)
        res["verdicts"] = {v: sum(s["verdict"] == v for s in samples) for v in sorted({s["verdict"] for s in samples})}
        res["samples"] = samples
        return res
    except UsageLimit:
        raise
    except Exception as e:  # one case's crash must not end the bench
        res.update(verdict="crashed", detail=f"{type(e).__name__}: {e}"[:300])
        return res
    finally:
        res["cost"] = llm.costs(llm.ledger()[before:])
        res["seconds"] = round(time.monotonic() - start)
        if images:
            sandbox.docker("rmi", *reversed(images))
        shutil.rmtree(work, ignore_errors=True)


def median(xs: list[float]) -> float | None:
    xs = sorted(xs)
    return None if not xs else (xs[len(xs) // 2] if len(xs) % 2 else (xs[len(xs) // 2 - 1] + xs[len(xs) // 2]) / 2)


def summarize(results: list[dict], left: list[str] = ()) -> dict:
    out: dict = {"cases": len(results), "left": list(left),
                 "minutes": round(sum(r.get("seconds", 0) for r in results) / 60, 1),
                 "cost_usd": round(sum(r.get("cost", {}).get("cost_usd", 0) for r in results), 2),
                 "calls": sum(r.get("cost", {}).get("calls", 0) for r in results)}
    for s in SETS:
        rs = [r for r in results if r["set"] == s]
        if not rs:
            continue
        hunted = [r for r in rs if r.get("verdict") == "hunted"]
        found = [r for r in hunted if r.get("found")]
        full = [r for r in rs if r.get("stage") != "match"]  # match leaves most findings unfixed
        row = {"cases": len(rs), "hunted": len(hunted), "found": len(found),
               "reproduced": sum(r.get("reproduced", 0) for r in hunted),
               "candidates": sum(r.get("candidates", 0) for r in hunted),
               "not_hunted": {v: sum(r.get("verdict") == v for r in rs) for v in
                              sorted({r.get("verdict") for r in rs} - {"hunted"})},
               "found_ids": [r["id"] for r in found],
               # cost per case where the hunt reproduced something, the nearest 4a figure to the
               # gate's "per proven finding" (which needs 4b's fix and review)
               "median_cost_per_reproduced": median([r["cost"]["cost_usd"] / r["reproduced"]
                                                     for r in hunted if r.get("reproduced")]),
               "cost_per_found": round(sum(r["cost"]["cost_usd"] for r in rs) / len(found), 2) if found else None,
               "proven_pass": sum(r.get("proven_pass", 0) for r in full),
               "e2e": sum(bool(r.get("e2e")) for r in hunted),
               "e2e_ids": [r["id"] for r in hunted if r.get("e2e")],
               "e2e_late_ids": [r["id"] for r in hunted if r.get("e2e_late")],
               # the gate's cost figure: per case, its cost over its proven and passed findings
               "median_cost_per_proven_pass": median([r["cost"]["cost_usd"] / r["proven_pass"]
                                                      for r in full if r.get("proven_pass")]),
               "cost_per_proven_pass": round(sum(r["cost"]["cost_usd"] for r in full)
                                             / max(sum(r.get("proven_pass", 0) for r in full), 1), 2) if full else None}
        if s == "swt_lite":
            row["f2p"] = sum(bool(r.get("f2p")) for r in hunted)
        out[s] = row
    return out


def labels(results: list[dict], n: int = 30) -> str:
    """A Markdown sheet of up to n proven and passed findings (seeded sample) to mark by hand:
    the gate's precision is how many of them are true bugs."""
    import random
    found = [s for r in results if r.get("stage") != "match" for s in r.get("samples", []) if s.get("proven_pass")]
    pick = sorted(random.Random(0).sample(found, min(n, len(found))), key=lambda s: (s["case"], s["fp"]))
    out = [f"# Phase 4 precision labels: {len(pick)} of {len(found)} proven and passed findings",
           "", "Mark each one: put an x in exactly one box. A true bug is behaviour the project",
           "documents or clearly intends that the code gets wrong, reachable by a user.", ""]
    for i, s in enumerate(pick, 1):
        near = s.get("nearby") or {}
        second = f"\n\n# a second test, for the same mistake nearby\n{near['test'].rstrip()}" if near.get("verdict") == "PASS" else ""
        out += [f"## {i}. {s['case']}: `{s['target'] or '(no target)'}` ({s['kind']}{', security' if s['security'] else ''})",
                "", "- [ ] true bug", "- [ ] not a bug", "- note: ", "",
                f"Fails with `{s.get('exc')}` at `{s.get('frame')}`. "
                + ("The benchmark's own fix also makes it pass." if hit(s)
                   else "The benchmark's own fix does not make it pass, so this is a different bug."),
                "", "```python", s["test"].rstrip() + second, "```", "", "```diff", s.get("fix_patch", "").rstrip(), "```", "",
                *[f"> {j['judge'].removeprefix('review_')}: {j['verdict']}, {j['notes']}" for j in s.get("judges", [])], ""]
    return "\n".join(out)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--set", nargs="+", default=list(SETS), choices=SETS)
    p.add_argument("--only", nargs="*", default=[])
    p.add_argument("--shard", default="0/1", help="i/n: every n-th case from the i-th")
    p.add_argument("--budget", nargs="*", default=[], help="key=n: targets, rounds, alarms")
    p.add_argument("--stage", default="fix", choices=("hunt", "match", "fix"),
                   help="hunt: stop at reproduction (4a); match: fix only the benchmark's own bug")
    p.add_argument("--merge", nargs="+", type=Path)
    p.add_argument("--labels", action="store_true", help="with --merge: write the 30-finding label sheet")
    args = p.parse_args()
    if args.merge:
        data = [json.loads(f.read_text()) for f in args.merge]
        if args.labels:
            sheet = BENCH / "results" / "hunt-labels.md"
            sheet.write_text(labels([c for d in data for c in d["cases"]]))
            print(f"wrote {sheet.relative_to(BENCH.parent)}")
        print(json.dumps(summarize([c for d in data for c in d["cases"]],
                                   [x for d in data for x in d["summary"].get("left", [])]), indent=2))
        return 0
    budget = {"targets": 6, "rounds": 2, "alarms": 3} | {k: int(v) for k, v in (b.split("=") for b in args.budget)}
    cases = [json.loads(f.read_text()) | {"set": s} for s in args.set
             for f in sorted((BENCH / "cases" / s).glob("*.json"))]
    cases = [c for c in cases if not args.only or c["id"] in args.only]
    i, n = map(int, args.shard.split("/"))
    cases = cases[i::n]
    (BENCH / "results").mkdir(exist_ok=True)
    text = issues() if any(c["set"] == "swt_lite" for c in cases) else {}
    out = results_file("hunt", "" if n == 1 else f"-{i}of{n}")
    results: list[dict] = []
    left: list[str] = []
    for k, case in enumerate(cases):
        try:
            r = run_case(case, budget, text.get(case["id"], ""), args.stage)
        except UsageLimit:
            left = [c["id"] for c in cases[k:]]
            print(f"usage window spent; {len(left)} cases left", flush=True)
            break
        results.append(r)
        print(f"{r['verdict']:<12} found={r.get('found', False)!s:<5} e2e={r.get('e2e', False)!s:<5} "
              f"cand={r.get('candidates', 0):>2} repro={r.get('reproduced', 0)} pass={r.get('proven_pass', 0)} "
              f"${r['cost']['cost_usd']:.2f} {r['seconds']:>5}s  {case['id']}", *(f"  PIN {c}" for c in r.get("changed_pins", [])),
              *(f"  ERROR {e}" for e in r.get("errors", [])), sep="\n", flush=True)
        out.write_text(json.dumps({"summary": summarize(results), "cases": results}, indent=2) + "\n")
    summary = summarize(results, left)
    out.write_text(json.dumps({"summary": summary, "cases": results, "budget": budget}, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    print(f"wrote {out.relative_to(BENCH.parent)}")
    return 3 if left else 0


if __name__ == "__main__":
    sys.exit(main())
