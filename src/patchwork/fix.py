"""Fix a reproduced candidate. Architecture §4.2 `fix.py`.

  fix(ctx, cand, test_patch, notes="") -> {verdict: fixed | unfixed | docs_only, fix_patch, report, rounds, tried}
  same_bug(ctx, test_patch, test_path, fixes) -> fp of the finding whose fix already covers this one

Localize from the failing frame and the target, ask the model for PATCHES candidate fixes in
parallel (search/replace edits, never test code), keep the ones that turn the test green in one
run, prove those with the Phase 3 oracle (which also minimizes them and runs the impacted tests
and the linter), and keep the smallest proven fix. Up to ROUNDS rounds, each told why the last
round's fixes failed. `notes` carries a reviewer's REVISE request into the first round.

A documented example that only documentation edits put right is a wrong doc, not a bug: "docs_only".
"""
from __future__ import annotations

import ast
import difflib
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from patchwork.hunt import Candidate, Context
from patchwork.prove import minimize, oracle

PATCHES, ROUNDS, AROUND, MAX_FILE = 3, 3, 60, 40_000
EDIT = re.compile(r"<<<<<<< SEARCH[ \t]+(\S+)[ \t]*\n(.*?)\n?=======[ \t]*\n(.*?)\n?>>>>>>> REPLACE", re.S)


def localize(ctx: Context, cand: Candidate) -> list[str]:
    """Package files the fix most likely belongs in: the failing frame's file, then the target's."""
    out = []
    frame = (cand.evidence.get("frame") or "").rsplit(":", 1)[0]
    if frame and not oracle.is_test_code(frame):
        out.append(frame)
    mod = cand.target_qualname.split(".")
    for i in range(len(mod), 0, -1):  # pkg.mod.Class.func -> pkg/mod.py, src/pkg/mod.py, ...
        rel = "/".join(mod[:i])
        for path in (f"{rel}.py", f"{rel}/__init__.py", f"src/{rel}.py", f"src/{rel}/__init__.py"):
            if (ctx.checkout / path).is_file() and path not in out:
                out.append(path)
                break
        else:
            continue
        break
    return out or [f for f in ctx.scope if f.endswith(".py")][:2]


def sources(ctx: Context, files: list[str]) -> str:
    parts = []
    for f in files:
        text = (ctx.checkout / f).read_text(errors="replace")
        parts.append(f'<file path="{f}">\n{text[:MAX_FILE]}\n</file>')
    return "\n\n".join(parts)


def to_patch(checkout: Path, reply: str) -> str | None:
    """A git diff from the reply's search/replace edits, or None if one doesn't apply (an edit
    to test code, a missing file, a SEARCH text that isn't in the file exactly once)."""
    files: dict[str, str] = {}
    for path, old, new in EDIT.findall(reply):
        path = path.strip("`\"'")
        if oracle.is_test_code(path) or ".." in Path(path).parts or not (checkout / path).is_file():
            return None
        text = files.get(path, (checkout / path).read_text(errors="replace"))
        if text.count(old) != 1:
            return None
        files[path] = text.replace(old, new, 1)
    if not files:
        return None
    out = []
    for path, text in files.items():
        before = (checkout / path).read_text(errors="replace")
        # ponytail: a file without a final newline gets one; git apply would refuse the diff otherwise
        a, b = before.rstrip("\n") + "\n", text.rstrip("\n") + "\n"
        lines = list(difflib.unified_diff(a.splitlines(True), b.splitlines(True), f"a/{path}", f"b/{path}"))
        if lines:
            out.append(f"diff --git a/{path} b/{path}\n" + "".join(lines))
    return "".join(out) or None


def green(ctx: Context, test_patch: str, fix_patch: str, test: str) -> bool:
    """The test file passes with the fix. One that hits the time limit gets a second run on fewer examples."""
    try:
        files = oracle.overlay(ctx.checkout, [test_patch, fix_patch])
    except Exception:  # PatchError, or a diff git can't read
        return False
    runs = oracle.pytest_runs(ctx.image, files, [oracle.relpath(test, ctx.variant["cwd"])], 1, ctx.variant)
    if not runs and oracle.fewer(test_patch) != test_patch:
        return green(ctx, oracle.fewer(test_patch), fix_patch, test)
    return bool(runs and runs[0]) and all(r["outcome"] == "passed" for r in runs[0].values())


def code(text: str) -> str:
    """What `text` runs: its syntax tree without comments and the strings that hold documented examples
    (docstrings, and docs kept in variables, as pandas does)."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return text
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and ">>>" in node.value:
            node.value = ""
    return ast.dump(tree)


def docs_only(checkout: Path, patch: str) -> bool:
    return all(path.endswith((".md", ".rst")) or path.endswith(".py")
               and code((checkout / path).read_text(errors="replace")) == code(after.decode(errors="replace"))
               for path, after in oracle.overlay(checkout, [patch]).items())


def same_bug(ctx: Context, test_patch: str, test_path: str, fixes: dict[str, str]) -> str | None:
    """Two tests can show one bug under different names. `fixes` maps the findings already fixed to
    their patches; the first patch that also turns this test green makes it the same bug."""
    return next((fp for fp, patch in fixes.items() if green(ctx, test_patch, patch, test_path)), None)


def fix(ctx: Context, cand: Candidate, test_patch: str, test_path: str, notes: str = "") -> dict:
    from patchwork import llm
    files = localize(ctx, cand)
    prompt, h = llm.render("fix", repo=ctx.repo, test=cand.check_source, test_path=test_path,
                           output=(cand.evidence.get("output") or "")[-3000:], sources=sources(ctx, files))
    history = f"\n\nA reviewer asked for changes to the last fix:\n{notes}" if notes else ""
    tried: list[dict] = []
    seen: set[str] = set()  # the same patch twice is proven once
    best = None
    for rnd in range(1, ROUNDS + 1):
        def ask(i: int) -> str:
            return llm.ask(ctx.llm, prompt + history, stage="fix", tier="large", fp=cand.fp,
                           prompt_name="fix", prompt_hash=h)
        with ThreadPoolExecutor(PATCHES) as pool:
            replies = list(pool.map(ask, range(PATCHES)))
        why = []
        for reply in replies:
            patch = to_patch(ctx.checkout, reply)
            if patch is None:
                tried.append({"round": rnd, "verdict": "unusable"})
                why.append("edits that didn't apply (SEARCH text not found exactly once, or a test file)")
                continue
            if patch in seen:
                tried.append({"round": rnd, "verdict": "same"})
                continue
            seen.add(patch)
            # only for documented examples: any other test that a docstring turns green reads it at run time (docopt)
            if cand.kind == "doctest" and docs_only(ctx.checkout, patch):
                tried.append({"round": rnd, "verdict": "docs_only"})
                continue
            if not green(ctx, test_patch, patch, test_path):
                tried.append({"round": rnd, "verdict": "still_fails", "lines": patch.count("\n")})
                why.append(f"a fix after which the test still fails:\n{patch[-1500:]}")
                continue
            rep = oracle.prove(ctx.image, ctx.checkout, test_patch, patch, variant=ctx.variant, tools_image=ctx.image)
            tried.append({"round": rnd, "verdict": rep["verdict"], "lines": patch.count("\n")})
            if rep["verdict"] == "proven":
                size = sum(len(v) for v in minimize.changed_lines(rep["fix"], "new").values())
                if best is None or size < best[0]:
                    best = (size, rep)
            else:
                why.append(f"a fix the oracle rejected ({rep['verdict']}: {rep.get('detail', '')[:400]}):\n{patch[-1500:]}")
        if best:
            return {"verdict": "fixed", "fix_patch": best[1]["fix"], "report": best[1], "rounds": rnd, "tried": tried}
        if any(t["verdict"] == "docs_only" for t in tried):
            return {"verdict": "docs_only", "fix_patch": "", "report": None, "rounds": rnd, "tried": tried}
        history += f"\n\nRound {rnd} produced:\n" + "\n---\n".join(dict.fromkeys(why)) + \
                   "\n\nWrite a different fix."
    return {"verdict": "unfixed", "fix_patch": "", "report": None, "rounds": ROUNDS, "tried": tried}
