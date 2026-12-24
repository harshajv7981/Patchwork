"""Test impact analysis: a fix may not make any test fail that passed before it.

  tools(image, checkout) -> image with coverage, pytest-cov and the repo's linter
  check(image, checkout, test_patch, fix) -> {ok, mode, impacted, before, after, broken}

The whole suite of the base commit runs once per image under `pytest --cov --cov-context=test`,
and its coverage data serves every proof on that image. The tests whose contexts cover the base
lines the fix's hunks span, plus the test files the test patch touches, are the impacted set.
That set runs with the fix; if anything fails it also runs without it, and
`failures_after ⊆ failures_before` must hold.
A suite that hits its time limit still counts for the tests it got to. If it can't be measured at
all, the impacted set is the test patch's files alone. `mode` says which of these happened.
"""
from __future__ import annotations

import base64
import gzip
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

SUITE = r"""
cd "/work/$1"; t=$2; shift 2
export COVERAGE_FILE=/tmp/pw/.coverage
# a test that waits on the network it doesn't have would hold the whole suite to its time limit
per_test=(); python -c "import pytest_timeout" 2>/dev/null && per_test=(--timeout=60)
# INT at the time limit lets pytest stop cleanly; pytest-cov saves only when the test loop ends by itself
cat > /tmp/pw/pw_save_cov.py <<'EOF'
def pytest_sessionfinish(session, exitstatus):
    if exitstatus == 2:
        session.config.pluginmanager.getplugin("_cov").cov_controller.finish()
EOF
PYTHONPATH=/tmp/pw timeout -s INT -k 60 "$t" python -m pytest -q -p no:cacheprovider -p no:randomly -p pw_save_cov --cov=/work --cov-context=test \
  --cov-report= --continue-on-collection-errors "${per_test[@]}" "$@" > /tmp/pw/o.txt 2>&1
echo "PW_RC=$?"; tail -c 1500 /tmp/pw/o.txt; echo
[ -s /tmp/pw/.coverage ] && { echo -n "PW_DB "; gzip -c /tmp/pw/.coverage | base64 -w0; echo; }
"""

COVERING = r"""
python - <<'EOF'
import json, coverage
want = json.loads(open("/tmp/pw/ids").read())
data = coverage.CoverageData("/tmp/pw/overlay/.pw-coverage")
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


_suite: dict[tuple, tuple[str, bytes | None]] = {}  # the last image's suite run: a run works one image at a time


def suite(image: str, variant: dict) -> tuple[str, bytes | None]:
    """(mode, coverage database) from the base commit's whole suite, run once per image. The
    database stays opaque here: the repo's code wrote it, so only the sandbox opens it."""
    key = (image, variant["cwd"], *variant["args"])
    if key not in _suite:
        _, out = oracle.exec_script(image, SUITE, {}, [], [variant["cwd"], str(SUITE_TIMEOUT), *variant["args"]],
                                    timeout=SUITE_TIMEOUT + 300)
        rc, db = re.search(r"^PW_RC=(\d+)", out, re.M), re.findall(r"^PW_DB (\S+)$", out, re.M)
        mode = {"0": "coverage", "1": "coverage", "124": "coverage (suite hit its time limit)"}.get(rc.group(1) if rc else "")
        _suite.clear()
        _suite[key] = (mode, base64.b64decode(db[-1])) if mode and db else ("test files (suite not measured)", None)
    return _suite[key]


def impacted(image: str, test_patch: str, fix: str, variant: dict) -> tuple[str, list[str]]:
    """(mode, what to run): the test files the test patch touches, and the node ids of the other
    tests that execute a base line the fix's hunks span."""
    touched = set(minimize.files(test_patch))
    ids = [oracle.relpath(f, variant["cwd"]) for f in sorted(touched) if oracle.is_test_module(f)]
    if variant.get("runner") == "django":  # ponytail: coverage contexts are pytest's; Django's runner falls back
        return "test files (suite not measured)", ids
    mode, db = suite(image, variant)
    if db is None:
        return mode, ids
    lines = {f: sorted(ns) for f, ns in minimize.changed_lines(fix, "old").items()}
    _, out = oracle.exec_script(image, COVERING, {".pw-coverage": gzip.decompress(db)}, [json.dumps(lines)])
    m = re.search(r"^PW_IMPACT (.*)$", out, re.M)
    if not m:
        return "test files (suite not measured)", ids
    prefix = variant["cwd"].rstrip("/") + "/" if variant["cwd"] else ""
    hit = [n[len(prefix):] if prefix and n.startswith(prefix) else n for n in json.loads(m.group(1))]
    skip = {oracle.relpath(f, variant["cwd"]) for f in touched}  # their ids may be gone with the patch on
    return mode, ids + [n for n in hit if n.split("::", 1)[0] not in skip]


def check(image: str, checkout: Path, test_patch: str, fix: str, variant: dict | None = None) -> dict:
    v = variant or {"cwd": "", "args": []}
    mode, ids = impacted(image, test_patch, fix, v)
    if not ids:
        return {"ok": True, "mode": mode, "impacted": 0, "before": [], "after": [], "broken": []}

    def failing(patches: list[str]) -> set[str] | None:
        files = oracle.overlay(Path(checkout), patches)
        rs = oracle.pytest_runs(image, files, ids, 1, v, timeout=SUITE_TIMEOUT)
        if not rs:
            return None
        # one node id that is gone (an unstable parameter id) stops pytest before any test of its run
        lost = {i.split("::", 1)[0] for i in ids} - {k.split("::", 1)[0] for k in rs[0]}
        again = oracle.pytest_runs(image, files, sorted(lost), 1, v, timeout=SUITE_TIMEOUT) if lost else []
        got = rs[0] | (again[0] if again else {})
        return {k for k, x in got.items() if x["outcome"] in ("failure", "error")} if got else None

    after = failing([test_patch, fix])
    before = failing([test_patch]) if after else set()  # nothing fails with the fix: nothing to compare
    if before is None or after is None:
        return {"ok": False, "mode": mode, "impacted": len(ids), "before": [], "after": [],
                "broken": ["impacted tests wrote no report (timeout or crash)"]}
    broken = sorted(after - before)
    return {"ok": not broken, "mode": mode, "impacted": len(ids), "before": sorted(before),
            "after": sorted(after), "broken": broken}
