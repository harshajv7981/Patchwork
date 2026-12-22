"""Agentic property-based testing (after Maaz et al.): the model writes Hypothesis properties for
the package's most promising public functions, the sandbox runs them, and a property that
fails is a candidate with the shrunk input Hypothesis found.

Targets are ranked by fan-in (how often the repo calls the name), size (AST nodes) and how sparsely
the tests mention it, with a bonus for a docstring, because a stated invariant is what a property
checks. Every file gets the PROFILE prelude: 500 examples, no deadline, derandomized and no example
database, so the oracle's 10 base runs see the same failure every time. One bug is reported per test:
two at once come as Hypothesis's own MultipleFailures error, which the oracle rejects.
"""
from __future__ import annotations

import ast
import math
import re
from collections import Counter
from pathlib import Path

from patchwork.hunt import Candidate, Context, converse, module_of
from patchwork.prove import oracle

PROFILE = '''from hypothesis import HealthCheck, settings as _pw_settings
_pw_settings.register_profile("pw", max_examples=500, deadline=None, derandomize=True, database=None,
                              suppress_health_check=list(HealthCheck), report_multiple_bugs=False)
_pw_settings.load_profile("pw")
'''
CALL = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
MAX_FILES = 4000


def functions(path: Path, rel: str) -> list[tuple[str, ast.AST]]:
    """(qualname, node) for public functions and public methods of public classes."""
    try:
        tree = ast.parse(path.read_text(errors="replace"))
    except (SyntaxError, ValueError):
        return []
    mod = module_of(rel)
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            out.append((f"{mod}.{node.name}", node))
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            out += [(f"{mod}.{node.name}.{f.name}", f) for f in node.body
                    if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and not f.name.startswith("_")]
    return out


def targets(ctx: Context, n: int) -> list[tuple[str, str, float]]:
    """The top `n` (qualname, path, score) in scope."""
    root = Path(ctx.checkout)
    every = [p for p in root.rglob("*.py") if ".git" not in p.parts][:MAX_FILES]
    calls, tested = Counter(), set()
    for p in every:
        text = p.read_text(errors="replace")
        calls.update(CALL.findall(text))
        if oracle.is_test_code(str(p.relative_to(root))):
            tested.update(CALL.findall(text))
    scored = []
    for rel in ctx.scope:
        if not rel.endswith(".py") or oracle.is_test_code(rel) or not (root / rel).is_file():
            continue
        for qual, node in functions(root / rel, rel):
            name = qual.rsplit(".", 1)[-1]
            size = sum(1 for _ in ast.walk(node))
            if size < 12:  # a one-line wrapper has no property worth a model call
                continue
            score = (1 + math.log1p(max(calls[name] - 1, 0))) * math.sqrt(size) \
                * (1.5 if name not in tested else 1.0) * (1.3 if ast.get_docstring(node) else 1.0)
            scored.append((qual, rel, score))
    return sorted(scored, key=lambda t: -t[2])[:n]


def source_of(path: Path, rel: str, qualname: str) -> str:
    text = path.read_text(errors="replace")
    body, node = ast.parse(text).body, None
    for name in qualname[len(module_of(rel)) + 1:].split("."):
        node = next((n for n in body if getattr(n, "name", None) == name), None)
        if node is None:
            return ""
        body = getattr(node, "body", [])
    return ast.get_source_segment(text, node) or ""


def outline(path: Path) -> str:
    """The module's imports and signatures, so the model knows what else it can call."""
    text = path.read_text(errors="replace")
    keep = [l for l in text.splitlines() if re.match(r"\s*(import |from \S+ import |def |async def |class )", l)]
    return "\n".join(keep)[:6000]


def shape(failures: dict) -> str:
    """The type skeleton of Hypothesis's falsifying example: x=[0, ''] -> x:list[int|str]."""
    for r in failures.values():
        m = re.search(r"Falsifying example: \w+\((.*?)\n\)", r.get("text", ""), re.S)
        if not m:
            continue
        parts = []
        for arg in re.findall(r"^\s*(\w+)=(.*?),?$", m.group(1), re.M):
            try:
                parts.append(f"{arg[0]}:{skeleton(ast.literal_eval(arg[1]))}")
            except (ValueError, SyntaxError):
                parts.append(f"{arg[0]}:?")
        return ",".join(parts)
    return ""


def skeleton(v) -> str:
    if isinstance(v, (list, tuple, set, frozenset)):
        inner = "|".join(sorted({skeleton(x) for x in v}))
        return f"{type(v).__name__}[{inner}]"
    if isinstance(v, dict):
        return f"dict[{'|'.join(sorted({skeleton(k) for k in v}))}:{'|'.join(sorted({skeleton(x) for x in v.values()}))}]"
    return type(v).__name__


def hunt(ctx: Context) -> list[Candidate]:
    from patchwork import llm
    out = []
    for qual, rel, _ in targets(ctx, ctx.budget["targets"]):
        path = Path(ctx.checkout) / rel
        prompt, h = llm.render("hunt_pbt", repo=ctx.repo, qualname=qual, path=rel,
                               source=source_of(path, rel, qual)[:12000], outline=outline(path))
        out += converse(ctx, "pbt", prompt, h, qual, qual.replace(".", "_"), {"target": qual},
                        prelude=PROFILE, shape=shape)
    return out
