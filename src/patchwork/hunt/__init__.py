"""The hunt portfolio: generators that each turn a scope of the package into candidate bugs.

  Candidate{fp, kind, target_qualname, check_source, evidence}
  run(ctx, generators) -> [Candidate]            every generator over ctx.scope, deduped by fp
  reproduce(ctx, cand) -> oracle report          verdict "reproduced" when the bug is real

A candidate's `check_source` is an executable pytest file. A candidate without one cannot be
built: Candidate() refuses source that doesn't parse or defines no test function, so a prose
finding never reaches the oracle. Generators run the file once in the test sandbox before they
emit it, keep only tests that fail with a `failure` (not an `error`), and split a file with
several failing tests into one candidate per test.

The Phase 3 oracle then decides: reproduce() runs prove() with no fix, so `no_fix` there means
every base-side check passed (fails 3 of 3 then 7 more, `failure` not `error`, the failing frame
is the package's code or the test's own assert). Generators:
  doctest    the package's documented examples (no model)
  pbt        Hypothesis properties written by the model, ranked targets
  static     Semgrep and CodeQL alarms plus IRIS-style mined source/sink specs, triaged to PoCs
  llm_lens   the bot's bug-hunter lens, which must now return failing tests
"""
from __future__ import annotations

import ast
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from patchwork.prove import oracle


class NotExecutable(ValueError):
    pass


@dataclass
class Candidate:
    fp: str
    kind: str
    target_qualname: str
    check_source: str
    evidence: dict = field(default_factory=dict)

    def __post_init__(self):
        try:
            tree = ast.parse(self.check_source)
        except SyntaxError as e:
            raise NotExecutable(f"check_source does not parse: {e}") from None
        if not tests_in(tree):
            raise NotExecutable("check_source defines no test function")


@dataclass
class Context:
    """What every generator gets: the env image (with hypothesis and coverage: impact.tools), the
    checkout, the variant that runs tests, the scope (package files to hunt in) and where new
    test files go. `issue` is a bug report text, for reproduction-test generation (SWT-bench)."""
    repo: str
    image: str
    checkout: Path
    variant: dict
    scope: list[str]
    test_dir: str
    issue: str = ""
    llm: Callable | None = None  # llm.call, or a fake in tests
    budget: dict = field(default_factory=lambda: {"targets": 6, "rounds": 2, "alarms": 8})


def tests_in(tree: ast.Module) -> list[str]:
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            out.append(node.name)
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            out += [f"{node.name}::{f.name}" for f in node.body
                    if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name.startswith("test")]
    return out


def only(source: str, test: str) -> str:
    """`source` with every top-level test function or Test class removed except the one holding
    `test` (a name or Class::name), so a candidate carries exactly one failing test."""
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    keep = test.split("::")[0]
    drop = []
    for node in tree.body:
        name = getattr(node, "name", "")
        is_test = (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and name.startswith("test")) or \
                  (isinstance(node, ast.ClassDef) and name.startswith("Test"))
        if is_test and name != keep:
            start = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
            drop.append((start - 1, node.end_lineno))
    for a, b in sorted(drop, reverse=True):
        del lines[a:b]
    return "".join(lines)


def fingerprint(repo: str, module: str, qualname: str, exc_type: str, input_shape: str = "") -> str:
    """sha256(repo, module, qualname, exc_type, input_shape), the dedupe key of section 4.2."""
    return hashlib.sha256("\0".join([repo, module, qualname, exc_type or "", input_shape]).encode()).hexdigest()


def module_of(path: str) -> str:
    p = Path(path).with_suffix("")
    parts = [x for x in p.parts if x not in ("src", "lib")]
    return ".".join(parts[:-1] if parts and parts[-1] == "__init__" else parts)


def test_path(ctx: Context, tag: str) -> str:
    return str(Path(ctx.test_dir) / f"test_pw_{re.sub(r'[^A-Za-z0-9_]', '_', tag)[:40]}.py")


def new_file_patch(path: str, text: str) -> str:
    """A git diff that creates `path` with `text` (what the oracle takes as a test patch)."""
    if not text.endswith("\n"):
        text += "\n"
    body = "".join("+" + l for l in text.splitlines(keepends=True))
    return (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
            f"@@ -0,0 +1,{len(text.splitlines())} @@\n{body}")


def try_once(ctx: Context, path: str, source: str) -> dict[str, dict]:
    """Run a new test file once in the test sandbox: {node id: result}, {} when it wrote no report."""
    runs = oracle.pytest_runs(ctx.image, {path: source.encode()}, [oracle.relpath(path, ctx.variant["cwd"])], 1,
                              ctx.variant)
    return runs[0] if runs else {}


def failing(results: dict[str, dict]) -> dict[str, dict]:
    return {k: r for k, r in results.items() if r["outcome"] == "failure"}


def feedback(results: dict[str, dict]) -> str:
    """What a model needs to hear about its test file's single run."""
    if not results:
        return "pytest wrote no report: the file did not run (a syntax error, a hang or a crash)."
    lines = []
    for k, r in results.items():
        lines.append(f"{k}: {r['outcome']}" + (f" ({r.get('exc')} at {r.get('frame')})" if r.get("exc") else ""))
        if r["outcome"] == "error":
            lines.append("  " + " ".join(r.get("text", "").split())[-600:])
    return "\n".join(lines)


# a project's own assert helpers (pandas/_testing.py): every kind of bug fails in the same few functions
ASSERT_HELPER = re.compile(r"(^|/)_?testing\.py:")


def emit(ctx: Context, kind: str, qualname: str, source: str, results: dict[str, dict],
         evidence: dict, input_shape: str = "") -> list[Candidate]:
    """One Candidate per failing test in a file that ran once."""
    out = []
    for node, r in failing(results).items():
        test = node.split(".py::", 1)[-1]
        frame = r.get("frame") or ""
        where = "" if ASSERT_HELPER.search(frame) else qualname_at(ctx.checkout, frame)
        where = where or qualname  # the failing package function, if any
        # ponytail: a test that fails at its own assert with no known target is keyed by its test
        # file and name, which the model chose; two runs may name one bug twice and dedupe's search can't help.
        key = where or f"{kind}:{node}"
        try:
            src = only(source, test)
            out.append(Candidate(fingerprint(ctx.repo, key.rsplit(".", 1)[0], key, r.get("exc") or "", input_shape),
                                 kind, where, src, {**evidence, "test": test, "exc": r.get("exc"),
                                                    "frame": r.get("frame"), "output": r.get("text", "")[-1200:]}))
        except (NotExecutable, SyntaxError):
            continue
    return out


def qualname_at(checkout: Path, frame: str | None) -> str:
    """"pkg.mod.Class.method" for a "path:line" frame in package code, "" for test code or none."""
    if not frame or oracle.is_test_code(frame.rsplit(":", 1)[0]):
        return ""
    path, line = frame.rsplit(":", 1)
    try:
        tree = ast.parse((Path(checkout) / path).read_text())
    except (OSError, SyntaxError, ValueError):
        return module_of(path)
    names, body = [], tree.body
    while True:
        node = next((n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                     and n.lineno <= int(line) <= (n.end_lineno or n.lineno)), None)
        if node is None:
            break
        names.append(node.name)
        body = node.body
    return ".".join([module_of(path), *names])


def converse(ctx: Context, kind: str, prompt: str, prompt_hash: str, qualname: str, tag: str,
             evidence: dict, prelude: str = "", shape: Callable[[dict], str] | None = None) -> list[Candidate]:
    """The model writes a test file; it runs once; failures become candidates; otherwise the run's
    outcome goes back to the model for another round (ctx.budget["rounds"] in all). The model has
    no tools: it only ever returns text, and the sandbox runs what it wrote with no network."""
    from patchwork import llm
    path = test_path(ctx, f"{kind}_{tag}")
    history = ""
    for _ in range(ctx.budget["rounds"]):
        reply = llm.ask(ctx.llm, prompt + history, stage=f"hunt.{kind}", tier="large", fp=tag,
                        prompt_name=kind, prompt_hash=prompt_hash)
        source = llm.block(reply)
        if source is None:
            if re.search(r"\bNO_BUG\b", reply):
                return []
            history = "\n\nYour reply had no ```python block. Reply with one test file in a ```python block."
            continue
        source = prelude + source
        try:
            ast.parse(source)
        except SyntaxError as e:
            history = f"\n\nYour file does not parse: {e}. Reply with the corrected file."
            continue
        results = try_once(ctx, path, source)
        found = emit(ctx, kind, qualname, source, results, evidence,
                     shape(failing(results)) if shape else "")
        if found:
            return found
        history = (f"\n\nYou wrote:\n```python\n{source[len(prelude):][-6000:]}\n```\nRun once in the sandbox:\n"
                   f"{feedback(results)}\n\nNo test failed with an assertion or an exception from the package. "
                   "Fix tests that error, or look for a different bug. Reply with a complete new file, or NO_BUG.")
    return []


def run(ctx: Context, generators: list) -> list[Candidate]:
    """Every generator in order over the scope. A generator that crashes costs its candidates, not
    the hunt; UsageLimit stops the hunt (the caller resumes after the reset)."""
    from patchwork.env.agent import UsageLimit
    seen: dict[str, Candidate] = {}
    for gen in generators:
        try:
            found = gen.hunt(ctx)
        except UsageLimit:
            raise
        except Exception as e:  # one generator's failure must not end the portfolio
            found = []
            ctx.budget.setdefault("errors", []).append(f"{gen.__name__}: {type(e).__name__}: {e}"[:300])
        for c in found:
            seen.setdefault(c.fp, c)
    return list(seen.values())


def reproduce(ctx: Context, cand: Candidate) -> dict:
    """The Phase 3 oracle, base side only. verdict "reproduced" (prove's `no_fix`: every check up
    to the fix passed) or the check that failed. `test_patch` is what the fix stage proves with."""
    path = test_path(ctx, cand.fp[:12])
    patch = new_file_patch(path, cand.check_source)
    report = oracle.prove(ctx.image, ctx.checkout, patch, "", variant=ctx.variant, tools_image=ctx.image)
    if report["verdict"] == "no_fix":
        report["verdict"] = "reproduced"
    return report | {"test_patch": patch, "test_path": path}
