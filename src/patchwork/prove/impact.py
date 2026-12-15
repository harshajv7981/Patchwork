"""Test impact analysis: a fix may not make any test fail that passed before it.

  tools(image, checkout) -> image with coverage, pytest-cov and the repo's linter
  check(image, checkout, test_patch, fix) -> {ok, mode, impacted, before, after, broken}

The whole suite runs once under `pytest --cov --cov-context=test` with the test patch applied.
The tests whose contexts cover the base lines the fix's hunks span are the impacted set. That
set runs before and after the fix, and `failures_after ⊆ failures_before` must hold.
If the suite can't be measured (it times out, or coverage can't be installed), the impacted set
falls back to the test files the test patch touches, and `mode` says so.
ponytail: the coverage map is rebuilt per proof; caching it per (image, test patch) is the upgrade.
"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

from patchwork.env import sandbox
from patchwork.prove import minimize, oracle

SUITE_TIMEOUT = 1800

HAVE = "python -c 'import coverage, pytest_cov, pytest_timeout, hypothesis' && python -m {lint} --version >/dev/null && echo PW_HAVE"
PKGS = ('coverage pytest-cov pytest-timeout hypothesis {lint} '
        '"pytest==$(python -c "import pytest; print(pytest.__version__)")"')
INSTALL = f"uv pip install -q {PKGS} || python -m pip install -q {PKGS}"  # pip: bench images of old Pythons

COVER = r"""
cd "/work/$1"; t=$2; shift 2
export COVERAGE_FILE=/tmp/pw/.coverage
# a test that waits on the network it doesn't have would hold the whole suite to its time limit
per_test=(); python -c "import pytest_timeout" 2>/dev/null && per_test=(--timeout=60)
timeout "$t" python -m pytest -q -p no:cacheprovider -p no:randomly --cov=/work --cov-context=test \
  --cov-report= "${per_test[@]}" "$@" > /tmp/pw/o.txt 2>&1
echo "PW_RC=$?"; tail -c 1500 /tmp/pw/o.txt; echo
python - <<'EOF'
import json, coverage
want = json.loads(open("/tmp/pw/ids").read())
data = coverage.CoverageData("/tmp/pw/.coverage")
data.read()
hit = set()
for path, lines in want.items():
    by_line = data.contexts_by_lineno("/work/" + path)
    for n in lines:
        hit.update(c.split("|")[0] for c in by_line.get(n, ()) if c)
print("PW_IMPACT", json.dumps(sorted(hit)))
EOF
"""


def tools(image: str, checkout: Path) -> str:
    """`image` if it already has coverage, pytest-cov and the repo's linter; else a new image with
    them installed in a build step (PyPI egress only). pytest stays at the version the repo has.
    Returns `image` unchanged when the install fails: impact then falls back to the test files."""
    lint = minimize.linter(Path(checkout)) or ""
    _, out = oracle.exec_script(image, HAVE.format(lint=lint or "pytest"), {})
    if "PW_HAVE" in out:
        return image
    sandbox.ensure_proxy()
    volume = f"pw-cache-{uuid.uuid4().hex[:12]}"
    try:
        ok, _, new = sandbox.build_step(image, INSTALL.format(lint=lint), volume, timeout=600)
    finally:
        sandbox.docker("volume", "rm", "-f", volume)
    return new if ok else image


def impacted(image: str, checkout: Path, test_patch: str, fix: str, variant: dict) -> list[str] | None:
    """Node ids of the tests that execute a base line the fix's hunks span, or None when the
    suite couldn't be measured."""
    if variant.get("runner") == "django":  # ponytail: coverage contexts are pytest's; Django's runner falls back
        return None
    lines = {f: sorted(ns) for f, ns in minimize.changed_lines(fix, "old").items()}
    files = oracle.overlay(Path(checkout), [test_patch])
    rc, out = oracle.exec_script(image, COVER, files, [json.dumps(lines)],
                                 [variant["cwd"], str(SUITE_TIMEOUT), *variant["args"]], timeout=SUITE_TIMEOUT + 300)
    m = re.search(r"^PW_IMPACT (.*)$", out, re.M)
    rc_m = re.search(r"PW_RC=(\d+)", out)
    if not m or not rc_m or rc_m.group(1) not in ("0", "1"):  # timeout, interrupted collection, no tests
        return None
    prefix = variant["cwd"].rstrip("/") + "/" if variant["cwd"] else ""
    return [n[len(prefix):] if prefix and n.startswith(prefix) else n for n in json.loads(m.group(1))]


def check(image: str, checkout: Path, test_patch: str, fix: str, variant: dict | None = None) -> dict:
    v = variant or {"cwd": "", "args": []}
    ids = impacted(image, checkout, test_patch, fix, v)
    mode = "coverage"
    if ids is None:
        mode = "test files (suite not measured)"
        ids = [oracle.relpath(f, v["cwd"]) for f in minimize.files(test_patch) if oracle.is_test_module(f)]
    if not ids:
        return {"ok": True, "mode": mode, "impacted": 0, "before": [], "after": [], "broken": []}

    def failing(patches: list[str]) -> set[str] | None:
        rs = oracle.pytest_runs(image, oracle.overlay(Path(checkout), patches), ids, 1, v, timeout=SUITE_TIMEOUT)
        return {k for k, x in rs[0].items() if x["outcome"] in ("failure", "error")} if rs else None

    before, after = failing([test_patch]), failing([test_patch, fix])
    if before is None or after is None:
        return {"ok": False, "mode": mode, "impacted": len(ids), "before": [], "after": [],
                "broken": ["impacted tests wrote no report (timeout or crash)"]}
    broken = sorted(after - before)
    return {"ok": not broken, "mode": mode, "impacted": len(ids), "before": sorted(before),
            "after": sorted(after), "broken": broken}
