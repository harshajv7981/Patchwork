"""The mechanical proof: a candidate becomes `Proven` only when every check below passes.

  prove(image, checkout, test_patch, fix_patch, variant=..., exc_types=()) -> report

`image` is an EnvBuilt image of the base commit (env.build); `checkout` is that commit on the
host. Patches are applied on the host to copies of the files they touch, and those files are
laid over /work inside each test container, so one image serves every run.

1. Candidates: the tests in the patched test files that don't pass with the test patch and
   did pass (or didn't exist) without it. Pre-existing failures are not candidates.
2. Base runs, 3 of 3, then 7 more: every run must give each candidate the same outcome,
   exception and failing frame. Any difference is `flaky`.
3. JUnit (xunit1) outcome must be `failure`. `error` (collection, import, fixture setup or
   teardown) is rejected on first sight.
4. Reason: the innermost traceback frame inside the repo must be package code raising any
   exception but an import or name error, or test code raising AssertionError (or pytest's
   Failed, as in `pytest.raises` DID NOT RAISE), or test code compiling or running Python the
   package generated, when that code is what broke. A declared exception type narrows that.
5. Fix: may not touch test files; minimize.ddmin drops hunks the candidates don't need; then
   the candidates pass 3 of 3 with the minimal fix. A Hypothesis test can pass while the input it
   reported still fails: shrinking may end at another bug, one that random inputs rarely hit. So
   that exact input is replayed too, and must pass (`example_still_fails`). Such a test stops at
   its first bad input before the fix and runs every example after it, so when it then hits the
   time limit it is judged on FEWER examples plus that replay. No report even so is `no_report`.
6. impact.check: tests covering the changed lines fail no more after the fix than before.
7. minimize.lint: the repo's linter flags no line the fix adds.

The report's `verdict` is `proven` or the first check that failed.

Tests run under pytest, or, with a variant whose `runner` is "django", under Django's own
tests/runtests.py (Django's suite is unittest-based and needs its runner's settings and apps).
Its verbose output is read into the same {node id: result} shape, with pytest's meaning of an
outcome: an exception inside a test is a `failure`, and only class or module setup is an `error`.
"""
from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from patchwork.env import sandbox

RUNS, CONFIRM = 3, 7  # 3/3 per the plan, plus 7: a 1-in-3 flake then gets through ~1 in 200,000
# What a test's own frame may raise. matplotlib's is an AssertionError; JSON that doesn't decode is most likely the package's output.
TEST_RAISES = {"AssertionError", "Failed", "ImageComparisonFailure", "JSONDecodeError"}
NEVER = {"ImportError", "ModuleNotFoundError", "NameError", "SyntaxError", "IndentationError"}
RUN_TIMEOUT = 300
FEWER = 50  # examples for a hunt/pbt.py test too slow for its 500


def quote(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


def relpath(path: str, cwd: str) -> str:
    """A repo path as the variant's cwd sees it."""
    return os.path.relpath(path, cwd) if cwd else path


def is_test_code(path: str) -> bool:
    p = Path(path)
    return p.name == "conftest.py" or p.name.startswith("test_") or p.name.endswith("_test.py") \
        or any(d in ("tests", "test", "testing") for d in p.parts[:-1])


DATA_DIRS = {"data", "testdata", "test_data", "fixtures", "resources", "snapshots"}


def is_test_module(path: str) -> bool:
    """Test code that is run, not read: Black's tests/data/*.py are inputs the tests format,
    and pytest importing them as modules is an error unrelated to any bug."""
    p = Path(path)
    return p.suffix == ".py" and is_test_code(path) and p.name != "conftest.py" \
        and not any(d in DATA_DIRS for d in p.parts[:-1])


def overlay(checkout: Path, patches: list[str]) -> dict[str, bytes]:
    """The files `patches` touch, with the patches applied in order: {repo path: content}.
    `git apply` refuses paths outside the directory, so a patch can't write elsewhere.
    ponytail: a file a patch deletes is left in place in the container."""
    patches = [p for p in patches if p and p.strip()]
    if not patches:
        return {}
    from patchwork.prove.minimize import files
    tmp = Path(tempfile.mkdtemp(prefix="pw-ov-"))
    try:
        touched = sorted({f for p in patches for f in files(p)})
        for f in touched:
            src = checkout / f
            if src.is_file() and not src.is_symlink():
                (tmp / f).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, tmp / f)
        for p in patches:
            r = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=tmp, input=p,
                               capture_output=True, text=True)
            if r.returncode:
                raise PatchError(r.stderr.strip()[-500:])
        return {f: (tmp / f).read_bytes() for f in touched if (tmp / f).is_file()}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class PatchError(Exception):
    pass


def _tar(files: dict[str, bytes], ids: list[str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for name, data in [*((f"overlay/{k}", v) for k, v in files.items()), ("ids", "\n".join(ids).encode())]:
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


PRELUDE = r"""
set -u
mkdir -p /tmp/pw/overlay && tar -C /tmp/pw -xf - && cp -r /tmp/pw/overlay/. /work/
mapfile -t IDS < /tmp/pw/ids
"""

PYTEST = PRELUDE + r"""
cd "/work/$1"; n=$2; t=$3; shift 3
for i in $(seq 1 "$n"); do
  timeout "$t" python -m pytest -q -p no:cacheprovider -p no:randomly --tb=native -o junit_family=xunit1 \
    --junitxml=/tmp/pw/j.xml "$@" "${IDS[@]}" > /tmp/pw/o.txt 2>&1
  echo "PW_RC=$?"; tail -c 1500 /tmp/pw/o.txt; echo; echo PW_JUNIT; cat /tmp/pw/j.xml 2>/dev/null; echo; echo PW_END
  rm -f /tmp/pw/j.xml
done
"""


DJANGO = PRELUDE + r"""
cd "/work/$1"; n=$2; t=$3; shift 3
export LANG=C.UTF-8 LC_ALL=C.UTF-8
for i in $(seq 1 "$n"); do
  timeout "$t" python tests/runtests.py --settings=test_sqlite --parallel 1 -v 2 "$@" "${IDS[@]}" > /tmp/pw/o.txt 2>&1
  echo "PW_RC=$?"; echo PW_UNITTEST; cat /tmp/pw/o.txt; echo; echo PW_END
done
"""


def exec_script(image: str, script: str, files: dict[str, bytes], ids: list[str] = (),
                args: list[str] = (), timeout: float = 900) -> tuple[int, str]:
    """Run `script` (after PRELUDE lays `files` over /work) in the no-network test sandbox."""
    body = script if script.startswith(PRELUDE) else PRELUDE + script
    cmd = f"bash -c {quote(body)} _ " + " ".join(quote(a) for a in args)
    return sandbox.run_test(image, cmd, timeout=timeout, input=_tar(files, list(ids)))


def batches(targets: list[str]) -> list[list[str]]:
    """Split targets so no batch holds two test files with the same name: without __init__.py
    files pytest imports both as one module and stops at "import file mismatch" (a repo that
    vendors the same scripts and tests in three places)."""
    out: list[tuple[dict, list]] = []
    for t in targets:
        path = t.split("::", 1)[0]
        name = Path(path).name
        slot = next((b for b in out if b[0].get(name, path) == path), None)
        if slot is None:
            out.append(slot := ({}, []))
        slot[0][name] = path
        slot[1].append(t)
    return [b for _, b in out]


def pytest_runs(image: str, files: dict[str, bytes], targets: list[str], n: int, variant: dict | None = None,
                timeout: float = RUN_TIMEOUT) -> list[dict[str, dict]]:
    """Run pytest `n` times on `targets` (paths or node ids relative to the variant's cwd).
    Returns one {node id: result} per run that wrote a JUnit report, so fewer than `n` means a
    run timed out or crashed."""
    v = variant or {"cwd": "", "args": []}
    if v.get("runner") == "django":
        _, out = exec_script(image, DJANGO, files, [django_label(t) for t in targets],
                             [v["cwd"], str(n), str(int(timeout)), *v["args"]], timeout=n * (timeout + 30) + 120)
        got = [parse_unittest(x) for x in re.findall(r"PW_UNITTEST\n(.*?)\nPW_END", out, re.S)]
        return [g for g in got if g]
    runs: list[dict[str, dict]] | None = None
    for batch in batches(targets):
        _, out = exec_script(image, PYTEST, files, batch, [v["cwd"], str(n), str(int(timeout)), *v["args"]],
                             timeout=n * (timeout + 30) + 120)
        got = [parse_junit(x, v["cwd"]) for x in re.findall(r"PW_JUNIT\n(.*?)\nPW_END", out, re.S) if x.strip()]
        runs = got if runs is None else [a | b for a, b in zip(runs, got)]
    return runs or []


EXAMPLE = PRELUDE + r"""
cd "/work/$1"; t=$2; shift 2
timeout "$t" python -m pytest -q -p no:cacheprovider -p no:randomly --tb=native "$@" "${IDS[@]}" 2>&1 \
  | grep -ao "reproduce_failure('[^']*', b'[^']*')" | tail -1
"""


def replays(image: str, files: dict[str, bytes], cands: list[str], v: dict) -> tuple[dict[str, bytes], list[str]]:
    """For each candidate from hunt/pbt.py, a copy of its test file that runs only the input Hypothesis
    reported: (files, node ids). Such a test raises DidNotReproduce once that input passes.
    shortcut: no replay under Django's runner or without pbt's profile, the test alone decides there."""
    out, ids = {}, []
    for i, k in enumerate(cands if v.get("runner") != "django" else []):
        path, _, inner = k.partition("::")
        path = os.path.normpath(os.path.join(v["cwd"], path))
        text = files.get(path, b"").decode(errors="replace")
        loud = text.replace("report_multiple_bugs=False)", "report_multiple_bugs=False, print_blob=True)", 1)
        if loud == text:
            continue
        _, said = exec_script(image, EXAMPLE, files | {path: loud.encode()}, [k],
                              [v["cwd"], str(RUN_TIMEOUT), *v["args"]], timeout=RUN_TIMEOUT + 60)
        call = re.search(r"reproduce_failure\('[^']*', b'[^']*'\)", said)
        if call:
            test = inner.split("[")[0].replace("::", ".")
            copy = str(Path(path).with_name(f"test_pw_replay_{i}.py"))
            out[copy] = f"{text}\n\nimport hypothesis as _pw_h\n{test} = _pw_h.{call.group()}({test})\n".encode()
            ids.append(f"{relpath(copy, v['cwd'])}::{inner}")
    return out, ids


def fewer(test_patch: str) -> str:
    """`test_patch` with hunt/pbt.py's 500 examples cut to FEWER; unchanged when it has no such test."""
    return test_patch.replace('register_profile("pw", max_examples=500,', f'register_profile("pw", max_examples={FEWER},')


def django_label(target: str) -> str:
    """tests/app/tests.py::Class::test -> app.tests.Class.test (runtests.py's test label)."""
    path, _, inner = target.partition("::")
    parts = re.sub(r"\.py$", "", path).split("/")
    return ".".join((parts[1:] if parts[0] == "tests" else parts) + (inner.split("::") if inner else []))


HEAD = re.compile(r"^([\w.]+) \(([\w.]+)\)")
STATUS = re.compile(r" \.\.\. (ok|FAIL|ERROR|skipped|expected failure|unexpected success)\b")
OUTCOME = {"ok": "passed", "FAIL": "failure", "ERROR": "failure", "skipped": "skipped",
           "expected failure": "passed", "unexpected success": "failure"}
LEVEL = {"setUpClass", "tearDownClass", "setUpModule", "tearDownModule"}


def unittest_node(name: str, where: str) -> tuple[str, bool]:
    """(node id, test-level?) for unittest's "name (module.Class)" (Python 3.11+ appends .name)."""
    if where.endswith("." + name):
        where = where[:-len(name) - 1]
    if where.startswith("unittest."):  # _FailedTest: `name` is the module that failed to import
        return "tests/" + name.replace(".", "/") + ".py", False
    parts = where.split(".")
    cls = parts.pop() if parts[-1][:1].isupper() else None
    file = "tests/" + "/".join(parts) + ".py"
    if name in LEVEL or not cls:
        return file, False
    return f"{file}::{cls}::{name}", True


def parse_unittest(text: str) -> dict[str, dict]:
    """{node id: {outcome, exc, frame, text}} from `runtests.py -v 2` output; {} when no test ran."""
    if not re.search(r"^Ran \d+ tests?", text, re.M):
        return {}
    out: dict[str, dict] = {}
    pending = None
    for line in text.splitlines():
        h = HEAD.match(line)
        if h:
            pending = h.groups()
        s = STATUS.search(line)
        if s and pending:
            node, test_level = unittest_node(*pending)
            out[node] = {"outcome": OUTCOME[s.group(1)] if test_level else "error"}
            pending = None
    for m in re.finditer(r"^(FAIL|ERROR): ([\w.]+) \(([\w.]+)\)[^\n]*\n-{20,}\n(.*?)(?=^={20,}$|^-{20,}\nRan |\Z)",
                         text, re.M | re.S):
        node, test_level = unittest_node(m.group(2), m.group(3))
        exc, frame = parse_traceback(m.group(4))
        out[node] = {"outcome": "failure" if test_level else "error", "exc": exc, "frame": frame,
                     "text": m.group(4)[-1500:]}
    return out


def parse_junit(text: str, cwd: str = "") -> dict[str, dict]:
    """{node id: {outcome, exc, frame, text}} from a pytest xunit1 report run with --tb=native."""
    try:
        root = ET.fromstring(text.strip())
    except ET.ParseError:
        return {}
    out = {}
    for tc in root.iter("testcase"):
        out[node_id(tc.attrib, cwd)] = outcome(tc)
    return out


def node_id(a: dict, cwd: str = "") -> str:
    path, cls, name = a.get("file", ""), a.get("classname", ""), a.get("name", "")
    if not path:  # pytest always writes file= in xunit1; be safe without it
        return f"{cls}::{name}"
    if not cls:  # a collection error: the file itself
        nid = path
    else:
        mod = re.sub(r"\.py$", "", path).replace("/", ".")
        if not f"{cls}.".startswith(f"{mod}."):  # file= is where the code is: a decorator's or a base class's file
            # shortcut: a class is known by its capital letter, pass the targets' paths in if a lowercase one turns up
            mod = re.sub(r"(\.[A-Z]\w*)+$", "", cls)
            path = mod.replace(".", "/") + ".py"
        inner = cls[len(mod):].lstrip(".")
        nid = "::".join([path, *([*inner.split(".")] if inner else []), name])
    prefix = cwd.rstrip("/") + "/" if cwd else ""
    return nid[len(prefix):] if prefix and nid.startswith(prefix) else nid


def outcome(tc: ET.Element) -> dict:
    err, fail, skip = tc.find("error"), tc.find("failure"), tc.find("skipped")
    el = err if err is not None else fail
    kind = "error" if err is not None else "failure" if fail is not None else "skipped" if skip is not None else "passed"
    if el is None:
        return {"outcome": kind}
    text = (el.text or "") or el.get("message", "")
    exc, frame = parse_traceback(text)
    return {"outcome": kind, "exc": exc, "frame": frame, "text": text[-1500:],
            **({"generated": True} if generated(text) else {})}


FRAME = re.compile(r'^  File "(.+?)", line (\d+), in (.+)$', re.M)


def parse_traceback(text: str) -> tuple[str | None, str | None]:
    """(exception type, innermost frame inside /work as "path:line") from a native traceback.
    Only the last traceback block counts: the exception actually raised."""
    block = text.rsplit("Traceback (most recent call last):", 1)[-1]
    frames = list(FRAME.finditer(block))
    work = [f"{m.group(1)[len('/work/'):]}:{m.group(2)}" for m in frames if m.group(1).startswith("/work/")]
    exc = None
    for line in block[frames[-1].end() if frames else 0:].splitlines():
        if line and not line[0].isspace():
            exc = re.split(r"[:\s]", line, maxsplit=1)[0].rsplit(".", 1)[-1] or None
            break
    return exc, (work[-1] if work else None)


def generated(text: str) -> bool:
    """True when what failed is source compiled at run time: a syntax error in it, or an exception
    from its module level. `<string>` functions don't count: dataclasses and attrs write those,
    and a test that calls one wrongly is the test's own mistake."""
    frames = re.findall(r'^  File "(.+?)", line \d+(?:, in (.+))?$', text.rsplit("Traceback (most recent call last):", 1)[-1], re.M)
    last = max((i for i, (path, _) in enumerate(frames) if path.startswith("/work/")), default=-1)
    return any(re.match(r"<(?!frozen )", path) and where in ("", "<module>") for path, where in frames[last + 1:])


def signature(r: dict) -> tuple:
    return r.get("outcome"), r.get("exc"), r.get("frame")


def wrong_reason(r: dict, exc_types: tuple[str, ...]) -> str | None:
    """None when the failure is the kind a proof needs, else why not."""
    exc, frame = r.get("exc"), r.get("frame")
    if not frame:
        return "no traceback frame inside the repo"
    path = frame.rsplit(":", 1)[0]
    in_test = is_test_code(path)
    if exc_types:
        ok = exc in exc_types and (not in_test or exc in TEST_RAISES)
        return None if ok else f"{exc} at {frame}, expected {'/'.join(exc_types)}"
    if in_test:
        # a missing import or name in exec'd code is as likely the test's namespace as the package's code
        if r.get("generated") and exc not in NEVER - {"SyntaxError", "IndentationError"}:
            return None
        return None if exc in TEST_RAISES else f"{exc} raised by the test itself at {frame}"
    return f"{exc} at {frame} (an import or name problem, not a bug)" if exc in NEVER else None


def prove(image: str, checkout: Path, test_patch: str, fix_patch: str, *, variant: dict | None = None,
          exc_types: tuple[str, ...] = (), tools_image: str | None = None, runs: int = RUNS,
          confirm: int = CONFIRM) -> dict:
    from patchwork.prove import impact, minimize

    checkout = Path(checkout)
    v = variant or {"cwd": "", "args": []}
    rel = (lambda f: relpath(f, v["cwd"]))
    report: dict = {"runs": runs + confirm}

    def done(verdict: str, **kw) -> dict:
        return {**report, "verdict": verdict, **kw}

    test_files = [f for f in minimize.files(test_patch) if is_test_module(f)]
    if not test_files:
        return done("no_test", detail="the test patch changes no test file")
    try:
        with_test = overlay(checkout, [test_patch])
    except PatchError as e:
        return done("apply_failed", detail=f"test patch: {e}")

    # 1. candidates: not passing with the test patch, and not already failing without it
    existing = [f for f in test_files if (checkout / f).is_file()]
    before = pytest_runs(image, {}, [rel(f) for f in existing], 1, v)[0:1] if existing else []
    prior = {k for r in before for k, x in r.items() if x["outcome"] in ("failure", "error")}
    base = pytest_runs(image, with_test, [rel(f) for f in test_files], runs, v)
    if len(base) < runs:
        return done("no_report", detail="pytest wrote no JUnit report (timeout or crash)")
    cands = sorted({k for r in base for k, x in r.items() if x["outcome"] in ("failure", "error")} - prior)
    report["candidates"] = cands
    if not cands:
        return done("test_passes", detail="no new test fails on the base commit")

    # 3. errors first, then 2. identical outcomes, then 4. the reason
    for k in cands:
        for r in base:
            if r.get(k, {}).get("outcome") == "error":
                return done("error", node=k, detail=r[k].get("text", "")[-600:])
    if any(signature(r.get(k, {})) != signature(base[0].get(k, {})) for k in cands for r in base):
        return done("flaky", detail=f"outcomes differ across {runs} runs")
    for k in cands:
        why = wrong_reason(base[0][k], exc_types)
        if why:
            return done("wrong_reason", node=k, detail=why)
    more = pytest_runs(image, with_test, cands, confirm, v) if confirm else []
    if len(more) < confirm or any(signature(r.get(k, {})) != signature(base[0][k]) for k in cands for r in more):
        return done("flaky", detail=f"outcomes differ in {confirm} confirmation runs")
    report["failures"] = {k: {"exc": base[0][k]["exc"], "frame": base[0][k]["frame"]} for k in cands}

    # 5. the fix: no test edits, minimal, green 3 of 3
    if not fix_patch.strip():
        return done("no_fix")
    edits_tests = [f for f in minimize.files(fix_patch) if is_test_code(f)]
    if edits_tests:
        return done("fix_edits_tests", detail=", ".join(edits_tests))

    examples, example_ids = replays(image, with_test, cands, v)

    def fails(pairs: list, n: int = 1) -> dict | None:
        nonlocal test_patch
        try:
            files = overlay(checkout, [test_patch, minimize.join(pairs)])
        except PatchError:
            return {"verdict": "fails_after_fix"}
        rs = pytest_runs(image, files | examples, cands + example_ids, n, v)
        if len(rs) != n:
            if len(example_ids) == len(cands) and fewer(test_patch) != test_patch:
                test_patch, report["examples"] = fewer(test_patch), FEWER  # for every later run too
                return fails(pairs, n)
            return {"verdict": "no_report", "detail": "with the fix, pytest wrote no JUnit report (timeout or crash)"}
        if any(r.get(k, {}).get("outcome") != "passed" for r in rs for k in cands):
            return {"verdict": "fails_after_fix"}
        for x in (r.get(k, {}) for r in rs for k in example_ids):
            if x.get("outcome") == "failure" and x["exc"] != "DidNotReproduce":
                return {"verdict": "example_still_fails",
                        "detail": f"the test passes, but the input it reported still fails: {x['text'][-330:]}"}
        return None

    def green(pairs: list, n: int = 1) -> bool:
        return fails(pairs, n) is None

    pairs = minimize.hunks(fix_patch)
    why = fails(pairs)
    if why:
        return done(**why)
    small = minimize.ddmin(pairs, green) if len(pairs) > 1 else pairs
    report["hunks"] = {"total": len(pairs), "kept": len(small)}
    if not green(small, runs):
        return done("flaky_after_fix", detail=f"the fix doesn't pass {runs} of {runs}")
    fix = minimize.join(small)

    # 6. test impact, 7. lint (both need coverage / the linter: a tools image)
    tools = tools_image or impact.tools(image, checkout)
    try:
        imp = impact.check(tools, checkout, test_patch, fix, variant=v)
        if not imp["ok"] and len(small) < len(pairs):  # a dropped hunk may be what keeps other tests green
            imp = impact.check(tools, checkout, test_patch, fix_patch, variant=v)
            if imp["ok"]:
                fix, report["hunks"]["kept"] = fix_patch, len(pairs)
        report["impact"] = imp
        if not imp["ok"]:
            return done("breaks_tests", detail=", ".join(imp["broken"][:10]))
        report["lint"] = minimize.lint(tools, checkout, fix, test_patch)
        if report["lint"]["new"]:
            return done("lint", detail="; ".join(report["lint"]["new"][:10]))
    finally:
        if tools != image and not tools_image:
            sandbox.docker("rmi", tools)
    return done("proven", fix=fix)
