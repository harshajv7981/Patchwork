"""Agentic property-based testing (after Maaz et al.): the model writes Hypothesis properties for
the package's largest functions, the sandbox runs them, and a property that fails is a candidate
with the shrunk input Hypothesis found.

Targets are ranked by size (AST nodes), internal functions included. On the 80 BugsInPy and SWT-bench
Lite cases, a function the real fix changed is in the top 6 more often that way (42 times) than with
fan-in, missing tests and docstrings weighed in (37).
Every file gets the PROFILE prelude: 500 examples, no deadline, derandomized and no example
database, so the oracle's 10 base runs see the same failure every time. One bug is reported per test:
two at once come as Hypothesis's own MultipleFailures error, which the oracle rejects.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from patchwork.hunt import Candidate, Context, converse, module_of
from patchwork.prove import oracle

PROFILE = '''from hypothesis import HealthCheck, settings as _pw_settings
_pw_settings.register_profile("pw", max_examples=500, deadline=None, derandomize=True, database=None,
                              suppress_health_check=list(HealthCheck), report_multiple_bugs=False)
_pw_settings.load_profile("pw")
'''


def functions(path: Path, rel: str, internal: bool = False) -> list[tuple[str, ast.AST]]:
    """(qualname, node) for public functions and public methods of public classes, plus the
    `_internal` ones (but no dunders) when asked."""
    def listed(name: str) -> bool:
        return not name.startswith("_") or internal and not name.startswith("__")
    try:
        tree = ast.parse(path.read_text(errors="replace"))
    except (SyntaxError, ValueError):
        return []
    mod = module_of(rel)
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and listed(node.name):
            out.append((f"{mod}.{node.name}", node))
        elif isinstance(node, ast.ClassDef) and listed(node.name):
            out += [(f"{mod}.{node.name}.{f.name}", f) for f in node.body
                    if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and listed(f.name)]
    return out


def targets(ctx: Context, n: int) -> list[tuple[str, str, int]]:
    """The `n` largest (qualname, path, size) in scope."""
    root = Path(ctx.checkout)
    sized = []
    for rel in ctx.scope:
        if not rel.endswith(".py") or oracle.is_test_code(rel) or not (root / rel).is_file():
            continue
        for qual, node in functions(root / rel, rel, internal=True):
            size = sum(1 for _ in ast.walk(node))
            if size >= 12:  # a one-line wrapper has no property worth a model call
                sized.append((qual, rel, size))
    return sorted(sized, key=lambda t: -t[2])[:n]


def reach(path: Path, rel: str, qualname: str) -> str:
    """For an internal function, the prompt's note on testing it the way a user reaches it."""
    if "._" not in qualname[len(module_of(rel)):]:
        return ""
    name = qualname.rsplit(".", 1)[-1]
    text = path.read_text(errors="replace")
    by = [q[len(module_of(rel)) + 1:] for q, node in functions(path, rel, internal=True) if q != qualname
          and re.search(rf"(?<!def )\b{re.escape(name)}\s*\(", ast.get_source_segment(text, node) or "")]
    return (f"`{name}` is internal: users never call it. Test it only through the project's public API, "
            "with a call that reaches it, and state what that public call promises."
            + (f" In this file it is called by: {', '.join(by[:20])}." if by else "") + "\n\n")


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
                               source=source_of(path, rel, qual)[:30000], outline=outline(path),
                               reach=reach(path, rel, qual))
        out += converse(ctx, "pbt", prompt, h, qual, qual.replace(".", "_"), {"target": qual},
                        prelude=PROFILE, shape=shape)
    return out
