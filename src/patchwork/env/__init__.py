"""The env layer: turn a checkout into a sandbox image whose tests run with no network.

  build(repo, checkout, test_file) -> dict   (the EnvBuilt / EnvFailed payload, plus timings)

1. cache: an image for (repo, recipe hash) is a warm start; only the checkout is refreshed.
2. recipe: recipe.resolve() steps run in the build sandbox (PyPI-only egress), one layer each.
3. fixups: deterministic installs read from the test output (`No module named 'yaml'` ->
   pyyaml, `fixture 'mocker' not found` -> pytest-mock), at most FIXUPS rounds.
4. agent: when a proposer is given and the env still fails, agent.run() (Repo2Run pattern).

Success, as the Phase 2 gate defines it: the sampled test file collects at least one test and
passes, run with `--network none`. `variant` records the pytest flags that made it work, so
later stages run tests the same way.
"""
from __future__ import annotations

import re
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable

from patchwork.env import cache, recipe, sandbox

BASE_IMAGE = "pw-base"
FIXUPS = 10
FIXTURES = {"mocker": "pytest-mock", "benchmark": "pytest-benchmark", "httpx_mock": "pytest-httpx",
            "snapshot": "syrupy", "freezer": "pytest-freezer", "requests_mock": "requests-mock",
            "respx_mock": "respx", "datadir": "pytest-datadir", "subtests": "pytest-subtests",
            "aiohttp_client": "pytest-aiohttp", "anyio_backend": "anyio", "event_loop": "pytest-asyncio",
            "fs": "pyfakefs", "time_machine": "time-machine", "mock_env": "pytest-env",
            "xprocess": "pytest-xprocess", "loop": "pytest-aiohttp", "qtbot": "pytest-qt"}

VERIFY = r"""
cd "/work/$1"
F="$2"; shift 2
python -m pytest --collect-only -q -p no:cacheprovider -p no:randomly "$@" "$F" > /tmp/c.txt 2>&1
echo "PW_COLLECT_RC=$?"; tail -c 4000 /tmp/c.txt; echo
timeout 420 python -m pytest -q -p no:cacheprovider -p no:randomly "$@" --junitxml=/tmp/j.xml "$F" > /tmp/r.txt 2>&1
echo "PW_RUN_RC=$?"; tail -c 4000 /tmp/r.txt; echo
echo PW_JUNIT; head -c 400000 /tmp/j.xml 2>/dev/null
"""


def _junit(text: str) -> dict:
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return {}
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    n = {k: sum(int(s.get(k, 0) or 0) for s in suites) for k in ("tests", "failures", "errors", "skipped")}
    return {"tests": n["tests"], "failed": n["failures"], "errors": n["errors"], "skipped": n["skipped"],
            "passed": n["tests"] - n["failures"] - n["errors"] - n["skipped"]}


def parse_verify(out: str) -> dict:
    m = re.search(r"PW_COLLECT_RC=(\d+)\n(.*?)PW_RUN_RC=(\d+)\n(.*?)PW_JUNIT\n(.*)", out, re.S)
    if not m:
        return {"ok": False, "collected": 0, "out": out[-4000:], "collect_rc": None, "run_rc": None}
    collect_out = m.group(2)
    c = re.search(r"(\d+) tests? collected", collect_out) or re.search(r"collected (\d+) items?", collect_out)
    per_file = re.findall(r"^\S+\.py: (\d+)$", collect_out, re.M)  # pytest 9's -q collect format
    collected = int(c.group(1)) if c else sum(map(int, per_file)) if per_file \
        else sum("::" in l for l in collect_out.splitlines())
    if re.search(r"(\d+) errors? during collection|^ERROR ", collect_out, re.M) and not c:
        collected = 0
    j = _junit(m.group(5))
    run_rc = int(m.group(3))
    # the Phase 0 definition: tests collected and the file's run exits 0 (all-skipped counts, flagged)
    ok = collected > 0 and run_rc == 0
    return {"ok": ok, "all_skipped": ok and not j.get("passed"), "collected": collected, "collect_rc": int(m.group(1)), "run_rc": run_rc, **j,
            "out": (collect_out[-2000:] + "\n" + m.group(4))[-4000:]}


def variants(subdir: str, test_file: str = "") -> list[dict]:
    """Ways to run the file: from the repo root, then from its own project dir in a monorepo
    (tests that import `tests.helpers` expect that cwd), then from the folder that holds its
    `tests` package, each with and without the ini addopts."""
    parts = Path(test_file).parts
    top = next((str(Path(*parts[:i])) for i, p in enumerate(parts) if p in ("tests", "test") and i), "")
    cwds = list(dict.fromkeys(["", *(c for c in (subdir, top) if c)]))
    return [{"cwd": c, "args": a} for c in cwds for a in ([], ["-o", "addopts="])]


def verify(image: str, test_file: str, variant: dict | None = None, subdir: str = "") -> dict:
    """Run the sampled file with no network. Without a known variant, try the next way to run
    it while nothing is collected (a collection error or a usage error), and keep the best."""
    best: dict = {}
    for v in [variant] if variant else variants(subdir, test_file):
        rel = str(Path(test_file).relative_to(v["cwd"])) if v["cwd"] else test_file
        args = " ".join(quote(a) for a in [v["cwd"], rel, *v["args"]])
        rc, out = sandbox.run_test(image, f"bash -c {quote(VERIFY)} _ {args}")
        res = parse_verify(out) | {"variant": v}
        if not best or (res["ok"], res["collected"], res.get("passed", 0)) > \
                (best["ok"], best["collected"], best.get("passed", 0)):
            best = res
        if res["ok"] or res["collected"]:
            break
    return best


def quote(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


def first_party(checkout: Path, module: str) -> bool:
    top = module.split(".")[0]
    return any((checkout / d / top).exists() or (checkout / d / f"{top}.py").exists() for d in ("", "src"))


def fixup(out: str, checkout: Path, done: set[str]) -> str | None:
    """One deterministic install for the first fixable error in the test output, or None."""
    for m in re.finditer(r"No module named '([\w.]+)'", out):
        mod = m.group(1)
        if first_party(checkout, mod):
            continue
        dist = recipe.DIST.get(mod) or recipe.DIST.get(mod.split(".")[0]) or mod.split(".")[0].replace("_", "-")
        if dist not in done:
            return dist
    for m in re.finditer(r"fixture '(\w+)' not found", out):
        dist = FIXTURES.get(m.group(1))
        if dist and dist not in done:
            return dist
    for m in re.finditer(r"pip install ['\"]?([A-Za-z][\w.\-]*(?:\[[\w,\-]+\])?)", out):  # an error's own hint
        if m.group(1) not in done:
            return m.group(1)
    m = re.search(r"requires that the Python '([\w\-]+)' library is installed", out)
    if m and m.group(1) not in done:
        return m.group(1)
    if re.search(r"async def functions are not natively supported|'asyncio' not found in `markers`", out) \
            and "pytest-asyncio" not in done:
        return "pytest-asyncio"
    return None


def build(repo: str, checkout: Path, test_file: str, *, propose: Callable[[str], str] | None = None,
          max_agent_steps: int = 12, base: str = BASE_IMAGE, step_timeout: float = 900,
          budget: float = 1800, need_pass: bool = True) -> dict:
    """`budget` caps the recipe steps' total time: past it, the remaining install steps are skipped
    (a Rust or C++ project compiled from source can take an hour per attempt).
    need_pass=False accepts an env whose sampled file collects and runs with some tests failing
    (pytest exit 1): the proof oracle only needs tests to run, and subtracts prior failures."""
    t0 = time.monotonic()

    def good(v: dict) -> bool:
        return bool(v["ok"] or (not need_pass and v["collected"] and v.get("run_rc") == 1))

    checkout = Path(checkout)
    rec = recipe.resolve(checkout, test_file)
    tag = cache.tag(repo, rec.hash)
    result = {"repo": repo, "python": rec.python, "recipe_hash": rec.hash, "image": tag,
              "runtime": sandbox.runtime_name(), "steps": [], "fixups": [], "agent": []}
    sandbox.ensure_proxy()
    volume = f"pw-cache-{uuid.uuid4().hex[:12]}"
    wip: list[str] = []
    try:
        cached = cache.lookup(tag)
        if cached:
            image = sandbox.checkout_image(tag, checkout)  # same deps, fresh source
            wip.append(image)
            v = verify(image, test_file, cache.variant(tag) or None, rec.subdir)
            result.update(warm=True, cache=cached, warm_seconds=round(time.monotonic() - t0, 1), verify=v, ok=good(v),
                          build_seconds=0)
            return result
        result["warm"] = False
        image = sandbox.checkout_image(base, checkout)
        wip.append(image)
        ok, out, image = step(image, f"uv venv -q --allow-existing /venv --python {rec.python}", volume, wip)
        if not ok:
            result.update(ok=False, failed_step="venv", reason="install failed: venv", verify={"ok": False,
                          "collected": 0, "out": out[-2000:]})
            return result
        failed_required = None
        for s in rec.steps:
            st = time.monotonic()
            ok, alt = False, s.alternatives[0]
            for alt in s.alternatives:
                left = budget - (time.monotonic() - t0)
                if left < 60 and s.name != "pytest":
                    out = "skipped: build time budget used up"
                    break
                ok, out, image = step(image, alt, volume, wip, root=s.root, timeout=min(step_timeout, max(left, 300)))
                if ok:
                    break
            result["steps"].append({"name": s.name, "command": alt, "ok": ok,
                                    "seconds": round(time.monotonic() - st, 1),
                                    **({} if ok else {"tail": out[-1500:]})})
            if not ok and not s.optional:
                failed_required = failed_required or s.name
                if s.name == "pytest":  # an uninstallable project can still be tested from source
                    break
        v = verify(image, test_file, subdir=rec.subdir)
        done: set[str] = set()
        while not good(v) and len(done) < FIXUPS:
            dist = fixup(v["out"], checkout, done)
            if not dist:
                break
            done.add(dist)
            ok, out, image = step(image, f"uv pip install '{dist}'", volume, wip)
            result["fixups"].append({"install": dist, "ok": ok})
            if ok:
                v = verify(image, test_file, subdir=rec.subdir)
        result["build_seconds"] = round(time.monotonic() - t0, 1)
        if not good(v) and propose:
            from patchwork.env import agent
            image, result["agent"], v = agent.run(
                repo, checkout, rec, image, v | {"test_file": test_file}, propose=propose, max_steps=max_agent_steps,
                step=lambda img, cmd, root: step(img, cmd, volume, wip, root=root, timeout=step_timeout),
                verify=lambda img: verify(img, test_file, subdir=rec.subdir))
        result.update(verify=v, ok=good(v), seconds=round(time.monotonic() - t0, 1),
                      failed_step=failed_required)
        if result["ok"]:
            result["pushed"] = cache.store(image, tag, v["variant"])
        else:
            result["reason"] = reason(result)
        return result
    finally:
        result["seconds"] = round(time.monotonic() - t0, 1)
        sandbox.docker("volume", "rm", "-f", volume)
        cache.drop(wip)


def step(image: str, cmd: str, volume: str, wip: list[str], root: bool = False,
         timeout: float = 900) -> tuple[bool, str, str]:
    ok, out, new = sandbox.build_step(image, cmd, volume, root=root, timeout=timeout)
    if ok:
        wip.append(new)
    return ok, out, new


def reason(result: dict) -> str:
    v = result.get("verify") or {}
    if result.get("failed_step") and not v.get("collected"):
        return f"install failed: {result['failed_step']}"
    if not v.get("collected"):
        return "no tests collected"
    if v.get("run_rc") == 124:
        return "test run timed out"
    return "sampled file fails"


def event(result: dict) -> tuple[str, dict]:
    """The kernel event for a build: EnvBuilt{image_digest, recipe_hash} or EnvFailed{reason, ttl}."""
    if result.get("ok"):
        return "EnvBuilt", {"repo": result["repo"], "image": result["image"], "recipe_hash": result["recipe_hash"]}
    return "EnvFailed", {"repo": result["repo"], "recipe_hash": result["recipe_hash"],
                         "reason": result.get("reason", ""), "ttl_days": cache.FAIL_TTL_DAYS}
