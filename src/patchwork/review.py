"""Judge a proven finding before anyone sees it. Architecture §4.2 `review.py`.

  review(ctx, cand, test_patch, test_path, fixed) -> {verdict: PASS | FAIL, rounds, judges, fixed, nearby}

Two judges on the mid tier, each with the test, its output and the proven fix: a maintainer
(would I merge this and thank the reporter?) and an adversarial critic (argue it isn't a real
bug: undocumented behaviour, a misread spec, a test of the test's own helper, a fix that breaks
the API, an input no ordinary use produces). Both also see how the project is used (`usage`).
Both must say PASS. One REVISE cycle: the notes go back to fix.fix() and the new fix
is judged once more. A security candidate also needs the exploitability judge to say an
attacker can reach it through real entry points.

A fix that passed is then widened to nearby code with the same mistake (fix.nearby). The wider one needs
every judge's PASS as well; without it the first fix stands.
"""
from __future__ import annotations

import ast
import re
from dataclasses import replace
from pathlib import Path

from patchwork import fix as fixer
from patchwork.env import recipe
from patchwork.hunt import Candidate, Context
from patchwork.prove import minimize, oracle

VERDICTS = ("PASS", "REVISE", "FAIL")
PART = 10_000  # characters of each file, and of the calls


def inside(root: Path, path: Path | str) -> str:
    """The file's text, or "" for one outside the checkout: the repo names these paths and links."""
    p = (root / path).resolve()
    return p.read_text(errors="replace") if p.is_relative_to(root.resolve()) and p.is_file() else ""


def usage(ctx: Context, fix_patch: str) -> str:
    """How the project is used, for the reachability question: its README, the code behind its
    console commands, and the calls to the functions the fix changes."""
    root, parts = Path(ctx.checkout), []
    for readme in sorted(root.glob("README*"), key=lambda p: len(p.name))[:1]:
        parts.append(f'<file path="{readme.name}">\n{inside(root, readme)[:PART]}\n</file>')
    project = recipe._toml(root / "pyproject.toml")
    scripts = {**project.get("project", {}).get("scripts", {}),
               **project.get("tool", {}).get("poetry", {}).get("scripts", {})}
    for mod in sorted({str(v).split(":")[0].replace(".", "/") for v in scripts.values()}):
        for path in (f"{mod}.py", f"src/{mod}.py", f"{mod}/__init__.py", f"src/{mod}/__init__.py"):
            if text := inside(root, path):
                parts.append(f'<file path="{path}">\n{text[:PART]}\n</file>')
                break
    names = set()
    for path, lines in minimize.changed_lines(fix_patch, "old").items():
        try:
            tree = ast.parse(inside(root, path))
        except (SyntaxError, ValueError):
            continue
        names |= {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                  and not n.name.startswith("__") and lines & set(range(n.lineno, n.end_lineno + 1))}
    if names:
        call, calls = re.compile(r"(?<!def )\b(" + "|".join(sorted(names)) + r")\s*\("), []
        for p in sorted(root.rglob("*.py")):
            rel = str(p.relative_to(root))
            if ".git" in p.parts or oracle.is_test_code(rel):
                continue
            text = inside(root, p).splitlines()
            calls += [f"{rel}:{i + 1}\n" + "\n".join(text[max(i - 3, 0):i + 3]) for i, l in enumerate(text) if call.search(l)]
        parts.append("<calls>\n" + "\n\n".join(calls)[:PART] + "\n</calls>")
    return "\n\n".join(parts)


def judge(ctx: Context, name: str, cand: Candidate, fixed: dict, use: str) -> dict:
    from patchwork import llm
    prompt, h = llm.render(name, repo=ctx.repo, target=cand.target_qualname or "(unknown)", test=cand.check_source,
                           output=(cand.evidence.get("output") or "")[-3000:], fix=fixed["fix_patch"], usage=use,
                           context=fixer.sources(ctx, fixer.shown(ctx, cand)))
    reply = llm.json_reply(llm.ask(ctx.llm, prompt, stage=f"review.{name}", tier="mid", fp=cand.fp,
                                   prompt_name=name, prompt_hash=h)) or {}
    v = str(reply.get("verdict", "")).upper() if isinstance(reply, dict) else ""
    return {"judge": name, "verdict": v if v in VERDICTS else "FAIL",
            "notes": str(reply.get("notes", ""))[:2000] if isinstance(reply, dict) else "unreadable reply"}


def panel(ctx: Context, cand: Candidate, fixed: dict) -> list[dict]:
    names = ["review_maintainer", "review_critic"] + (["review_exploit"] if cand.evidence.get("security") else [])
    use = usage(ctx, fixed["fix_patch"])
    return [judge(ctx, n, cand, fixed, use) for n in names]


def review(ctx: Context, cand: Candidate, test_patch: str, test_path: str, fixed: dict) -> dict:
    judges = panel(ctx, cand, fixed)
    rounds = 1
    if all(j["verdict"] != "FAIL" for j in judges) and any(j["verdict"] == "REVISE" for j in judges):
        notes = "\n".join(f"- {j['notes']}" for j in judges if j["verdict"] == "REVISE")
        again = fixer.fix(ctx, cand, test_patch, test_path, notes=notes)
        rounds = 2
        if again["verdict"] != "fixed":
            return {"verdict": "FAIL", "rounds": rounds, "judges": judges, "fixed": fixed,
                    "detail": "no proven fix after the reviewers' changes"}
        fixed, judges = again, judges + panel(ctx, cand, again)
    last = judges[-(3 if cand.evidence.get("security") else 2):]
    if not all(j["verdict"] == "PASS" for j in last):
        return {"verdict": "FAIL", "rounds": rounds, "judges": judges, "fixed": fixed}
    near = wide = fixer.nearby(ctx, cand, test_patch, fixed)
    if wide["verdict"] == "fixed":
        both = replace(cand, check_source=f"{cand.check_source}\n\n# the same mistake nearby\n{wide['test']}",
                       evidence=cand.evidence | {"output": f"{cand.evidence.get('output') or ''}\n\n{wide['output']}"})
        more = panel(ctx, both, wide)
        ok = all(j["verdict"] == "PASS" for j in more)
        near = {"verdict": "PASS" if ok else "FAIL", "tried": wide["tried"], "test": wide["test"],
                "first_fix": fixed["fix_patch"], "wider_fix": wide["fix_patch"], "judges": more}
        fixed = wide if ok else fixed
    return {"verdict": "PASS", "rounds": rounds, "judges": judges, "fixed": fixed, "nearby": near}
