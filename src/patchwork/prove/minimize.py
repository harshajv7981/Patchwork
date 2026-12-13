"""Patch hunks, ddmin over them, and the repo's own linter on the lines a fix adds.

  hunks(patch) -> [(file header, hunk)]      join(hunks) -> patch
  ddmin(items, keeps) -> the smallest subset `keeps` still accepts (Zeller 2002)
  lint(image, checkout, fix) -> {"tool", "new": [diagnostics on added lines]}
"""
from __future__ import annotations

import configparser
import re
from math import ceil
from pathlib import Path
from typing import Callable, Sequence

from patchwork.prove import oracle

HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)


def hunks(patch: str) -> list[tuple[str, str]]:
    """Split a unified git diff into (file header, hunk) pairs. A file diff with no hunks (a mode
    change, a binary file) is one pair with an empty hunk, kept whole."""
    out: list[tuple[str, str]] = []
    for part in re.split(r"(?m)^(?=diff --git )", patch):
        if not part.strip():
            continue
        starts = [m.start() for m in HUNK.finditer(part)]
        if not starts:
            out.append((part, ""))
            continue
        header = part[:starts[0]]
        for a, b in zip(starts, starts[1:] + [len(part)]):
            out.append((header, part[a:b]))
    return out


def join(pairs: Sequence[tuple[str, str]]) -> str:
    """Hunks back into one patch, one header per file, in their original order. `git apply`
    finds a hunk at its offset when an earlier hunk of the same file was dropped."""
    text, last = "", None
    for header, hunk in pairs:
        if header != last:
            text += header
            last = header
        text += hunk
    return text


def files(patch: str) -> list[str]:
    return [line.split(" b/", 1)[1] for line in patch.splitlines() if line.startswith("diff --git ")]


def changed_lines(patch: str, side: str) -> dict[str, set[int]]:
    """side "old": every base line a hunk spans (context included), for coverage lookups.
    side "new": the line numbers of added lines in the patched file, for lint."""
    out: dict[str, set[int]] = {}
    for header, hunk in hunks(patch):
        m = HUNK.match(hunk)
        if not m:
            continue
        path = files(header)[0]
        a, b, c = int(m.group(1)), int(m.group(2) or 1), int(m.group(3))
        if side == "old":
            out.setdefault(path, set()).update(range(a, a + b) if b else {max(a, 1)})
            continue
        n = c
        for line in hunk.splitlines()[1:]:
            if line.startswith("+"):
                out.setdefault(path, set()).add(n)
                n += 1
            elif line.startswith(" "):
                n += 1
    return out


def ddmin(items: Sequence, keeps: Callable[[list], bool]) -> list:
    """The 1-minimal subset of `items` that `keeps` accepts, assuming it accepts all of them.
    Each subset is tested once (memoized), in the original order."""
    seen: dict[tuple, bool] = {}

    def test(idx: list[int]) -> bool:
        key = tuple(idx)
        if key not in seen:
            seen[key] = keeps([items[i] for i in idx])
        return seen[key]

    cur, n = list(range(len(items))), 2
    while len(cur) >= 2:
        size = ceil(len(cur) / n)
        parts = [cur[i:i + size] for i in range(0, len(cur), size)]
        for p in parts:
            if test(p):
                cur, n = p, 2
                break
        else:
            for p in parts:
                rest = [i for i in cur if i not in p]
                if len(parts) > 2 and test(rest):
                    cur, n = rest, max(n - 1, 2)
                    break
            else:
                if n >= len(cur):
                    break
                n = min(len(cur), n * 2)
    return [items[i] for i in cur]


def linter(checkout: Path) -> str | None:
    """The linter the repo itself configures: ruff, else flake8, else None."""
    def text(name: str) -> str:
        p = checkout / name
        return p.read_text(errors="replace") if p.is_file() else ""
    precommit = text(".pre-commit-config.yaml")
    if "[tool.ruff" in text("pyproject.toml") or (checkout / "ruff.toml").is_file() \
            or (checkout / ".ruff.toml").is_file() or "ruff" in precommit:
        return "ruff"
    for name in ("setup.cfg", "tox.ini", ".flake8"):
        cfg = configparser.ConfigParser(interpolation=None)
        try:
            cfg.read_string(text(name))
        except configparser.Error:
            continue
        if cfg.has_section("flake8"):
            return "flake8"
    return "flake8" if "flake8" in precommit else None


LINT = {"ruff": "python -m ruff check --no-cache --no-fix --output-format concise",
        "flake8": "python -m flake8"}
DIAG = re.compile(r"^(?:\./|/work/)?(.+?\.py):(\d+):\d+: (.+)$", re.M)


def lint(image: str, checkout: Path, fix: str, test_patch: str = "") -> dict:
    """Run the repo's linter on the files the fix changes (with the fix and the test applied) and
    keep only diagnostics on lines the fix adds: what CI would newly flag. `image` must have the
    linter (impact.tools() installs it)."""
    tool = linter(checkout)
    py = [f for f in files(fix) if f.endswith(".py")]
    if not tool or not py:
        return {"tool": tool, "new": []}
    out = oracle.exec_script(image, f"cd /work && {LINT[tool]} " + " ".join(oracle.quote(f) for f in py),
                             oracle.overlay(checkout, [test_patch, fix]))[1]
    if re.search(r"No module named (ruff|flake8)", out):
        return {"tool": tool, "new": [], "skipped": f"{tool} not installed"}
    added = changed_lines(fix, "new")
    new = [f"{m.group(1)}:{m.group(2)}: {m.group(3)}" for m in DIAG.finditer(out)
           if int(m.group(2)) in added.get(m.group(1), ())]
    return {"tool": tool, "new": new}
