"""Bench-only environments from each benchmark's own pins, for the Phase 4 gate sets.

  build(case, checkout, test_file) -> dict   (env.build's shape: ok, image, verify{variant}, reason)

BugsInPy and SWT-bench Lite bugs date from 2015 to 2022 and need Python 3.6 to 3.9 with packages of
their time, which Patchwork's own env layer (Python 3.10+, newest compatible releases) can't give
them. So the gate builds what each benchmark itself pins, and scores the hunters, not the env layer:

- BugsInPy: the case's `pins` (build_external.py pins): bug.info's Python, the bug's frozen
  requirements (installed --no-deps, one by one when the set fails, the nearest version standing in
  for a pin that can't be installed) and its setup.sh lines.
- SWT-bench Lite: the instance's SWE-bench version (looked up once on HuggingFace and cached in
  bench/results), then that version's SWE-bench spec from bench/swe_specs.json: Python, packages,
  pip_packages, pre_install and install. Django runs its own runner (oracle's `django` variant).

Each Python gets a plain base image (`pw-bench:<python>`, from the official python image plus the
sandbox user); steps run in the same build sandbox as env.build (PyPI and Debian egress only).
Success is env.build's need_pass=False: the sampled test file collects and runs.
ponytail: no image cache; every group builds from scratch (pandas compiles for ~15 minutes).
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
import urllib.request
import uuid
from pathlib import Path

BENCH = Path(__file__).resolve().parent
sys.path.insert(0, str(BENCH.parent / "src"))
from patchwork import env  # noqa: E402
from patchwork.env import sandbox  # noqa: E402
from patchwork.prove import oracle  # noqa: E402

SPECS = json.loads((BENCH / "swe_specs.json").read_text())
VERSIONS = BENCH / "results" / "swe_versions.json"
SWE_LITE = ("https://datasets-server.huggingface.co/rows?dataset=princeton-nlp/SWE-bench_Lite"
            "&config=default&split=test")
SETS = ("bugsinpy", "swt_lite")
STEP_TIMEOUT = 2400
# Today's gcc warns where the gcc these projects were written for didn't, and old pandas builds
# with -Werror; pw-cc drops a bare -Werror (named -Werror=... switches stay) and passes the rest on
BASE = """FROM python:{py}
RUN useradd -m -u 1000 pw && mkdir -p /work /venv /cache && chown pw:pw /work /venv /cache
RUN printf '#!/bin/sh\\nfor a; do shift; [ "$a" = -Werror ] || set -- "$@" "$a"; done\\nexec gcc "$@"\\n' \\
      > /usr/local/bin/pw-cc && chmod 755 /usr/local/bin/pw-cc
ENV CC=pw-cc
WORKDIR /work
"""
# ponytail: setuptools 58 dropped use_2to3 and 60 swapped in its own distutils, both of which
# break builds of this era; a spec's own setuptools pin, installed later, still wins
VENV = "python -m venv /venv && python -m pip install -q -U 'pip<24.1' 'setuptools<58' wheel"
HEAVY_APT = re.compile(r"\b(texlive\S*|cm-super|dvipng|ffmpeg|imagemagick)\b")


# Matplotlib builds against freetype and qhull. Its build downloads both, from hosts outside the
# egress allowlist (SWE-bench's pre_install fetches qhull from qhull.org into /testbed), so build
# against Debian's packages instead, as mplsetup.cfg allows.
MPL_LIBS = ("apt-get -y update; DEBIAN_FRONTEND=noninteractive apt-get install -y pkg-config libpng-dev libqhull-dev"
            " && { apt-get install -y libfreetype-dev || apt-get install -y libfreetype6-dev; }")
MPL_CFG = ("for f in mplsetup.cfg setup.cfg; do if [ -f $f.template ] && [ ! -f $f ]; then"  # 3.3+, then older
           " printf '[libs]\\nsystem_freetype = True\\nsystem_qhull = True\\n' > $f; break; fi; done")
# BugsInPy lists no requirements for matplotlib; these are the 2020 releases its Python 3.8 bugs ran on
MPL_DEPS = "'numpy<1.20' 'cycler<0.11' 'kiwisolver<1.3' 'pyparsing<3' 'python-dateutil<2.9' 'pillow<9' certifi"
# 3.4's setup.py asks setup_requires for setuptools_scm, and easy_install takes the newest, which
# needs a newer setuptools than the venv's; one already installed satisfies it
MPL_SCM = "python -m pip install -q 'setuptools_scm<7' certifi"


# 3.2 and 3.3 also download jquery-ui for the WebAgg backend unless its folder exists; the tests
# don't load it, so an empty folder stands in
MPL_JQUERY = ("if grep -q jquery-ui-1.12.1 setup.py; then"
              " mkdir -p lib/matplotlib/backends/web_backend/jquery-ui-1.12.1; fi")


def matplotlib_steps() -> list[dict]:
    return [{"name": "system libs", "root": True, "cmd": MPL_LIBS},
            {"name": "mplsetup.cfg", "cmd": MPL_CFG + "\n" + MPL_JQUERY + "\n" + MPL_SCM}]


def applies(case: dict) -> bool:
    return case.get("set") in SETS


def base_image(python: str) -> str:
    # DOCKER_DEFAULT_PLATFORM=linux/amd64 on an ARM Mac: old pins (numpy 1.18) have no ARM wheels
    arch = os.environ.get("DOCKER_DEFAULT_PLATFORM", "").rpartition("/")[2]
    tag = f"pw-bench2:{python}" + (f"-{arch}" if arch else "")  # 2: pw-cc
    if sandbox.docker("image", "inspect", tag).returncode:
        r = sandbox.docker("build", "-q", "-t", tag, "-", input=BASE.format(py=python).encode(), timeout=1800)
        if r.returncode:
            raise RuntimeError(f"base image python:{python}: {r.stderr.decode()[-300:]}")
    return tag


def swe_version(instance: str) -> str | None:
    """The SWE-bench version of an SWT-bench Lite instance (SWT-bench Lite is drawn from SWE-bench Lite)."""
    known = json.loads(VERSIONS.read_text()) if VERSIONS.is_file() else {}
    if instance not in known:
        rows, offset = [], 0
        while True:
            with urllib.request.urlopen(f"{SWE_LITE}&offset={offset}&length=100", timeout=60) as r:
                page = json.load(r)["rows"]
            rows += [p["row"] for p in page]
            offset += len(page)
            if len(page) < 100:
                break
        known = {r["instance_id"]: r["version"] for r in rows}
        VERSIONS.parent.mkdir(parents=True, exist_ok=True)
        VERSIONS.write_text(json.dumps(known, indent=1, sort_keys=True))
    return known.get(instance)


def pip(args: list[str]) -> str:
    return "python -m pip install " + " ".join(shlex.quote(a) for a in args)


# near "<name>==<pin>" <pip flags>: install the version closest to a pin that can't be installed (no build
# for this machine, or gone from PyPI): the next ones up, then the next ones down. Ready-built packages
# only, as the pin has usually just failed to compile.
NEAR = r"""near() {
  l=$1; shift
  echo "$l" | grep -Eqx '[A-Za-z0-9._-]+(\[[^]]*\])?==[0-9][0-9A-Za-z.]*' || return 1
  for v in $(python -m pip index versions "${l%%[[=]*}" | sed -n 's/^Available versions: //p' | python -c '
import sys
from pip._vendor.packaging.version import parse
pin, known = parse(sys.argv[1]), sorted(map(parse, sys.stdin.read().replace(",", " ").split()))
print(*[v for v in known if v > pin], *[v for v in reversed(known) if v < pin])' "${l#*==}"); do
    python -m pip install -q "$@" --only-binary :all: "${l%%==*}==$v" && echo "PW_PIN $l -> $v" && return
  done
  return 1
}
"""


def requirements(path: str, flags: str = "") -> str:
    """Install a requirements file whole, or line by line when one line can't be installed: a pin then
    takes the nearest version that can be, and a line with none is skipped. Each prints a PW_PIN line,
    which build() reports."""
    return (f"{NEAR}python -m pip install -q {flags} -r {path} || grep -Ev '^\\s*(#|-|$)' {path} | while read -r l; do "
            f"python -m pip install -q {flags} \"$l\" || near \"$l\" {flags} || echo \"PW_PIN $l -> skipped\"; done")


def linked(cmd: str) -> str:
    """`setup.py install` copies the project into the venv, so tests would run the copy and a fix to
    /work would never reach them; `develop` links to /work instead."""
    return cmd.replace("setup.py install", "setup.py develop")


def bugsinpy_steps(case: dict, checkout: Path) -> tuple[str, list[dict], str]:
    pins = case["pins"]
    steps = []
    if case["repo"] == "matplotlib/matplotlib":
        steps += matplotlib_steps()
        if not pins["requirements"]:
            steps.append({"name": "build deps", "cmd": "python -m pip install -q " + MPL_DEPS})
    if pins["requirements"]:
        reqs = "\n".join(pins["requirements"])
        steps.append({"name": "pinned requirements", "cmd": f"cat > /tmp/req.txt <<'PW_EOF'\n{reqs}\nPW_EOF\n"
                      + requirements("/tmp/req.txt", "--no-deps")})
    setup = [re.sub(r"^(pip3?|python3) ", lambda m: "python -m pip " if m.group(1).startswith("pip") else "python ", l)
             for l in pins["setup"]]
    for line in setup:
        steps.append({"name": f"setup: {line[:60]}", "cmd": linked(line)})
    if not any(re.search(r"setup\.py|pip install (-e )?\.", l) for l in setup) \
            and any((checkout / f).is_file() for f in ("setup.py", "pyproject.toml")):
        steps.append({"name": "project", "cmd": "python -m pip install -q --no-deps -e ."})
    return pins["python"], steps, "pytest"


# SWE-bench built its envs before Cython 3, which old scikit-learn's .pyx files don't compile under
OLD_CYTHON = {"3.6", "3.7"}


def old_cython(pkg: str) -> str:
    return "cython<3" if pkg.lower() == "cython" else pkg


def swt_steps(case: dict, checkout: Path) -> tuple[str, list[dict], str]:
    version = swe_version(case["id"])
    spec = SPECS["specs"][case["repo"]].get(version or "")
    if not spec:
        raise LookupError(f"no SWE-bench spec for {case['repo']} {version}")
    steps = []
    pre = [l for l in spec.get("pre_install", []) if "apt-get -y upgrade" not in l]
    if case["repo"] == "matplotlib/matplotlib":
        steps += matplotlib_steps()
        pre = []  # only the qhull download, which matplotlib_steps replaces
    if pre:
        steps.append({"name": "pre_install", "root": True,
                      "cmd": "\n".join(HEAVY_APT.sub("", l).replace("apt-get -y update && ", "apt-get -y update; ")
                                       for l in pre)})
    packages = spec.get("packages", "")
    if packages == "requirements.txt":
        for req in SPECS["reqs"].get(case["repo"]) or []:
            if (checkout / req).is_file():
                steps.append({"name": f"requirements {req}", "cmd": requirements(shlex.quote(req))})
    elif packages and packages != "environment.yml":  # conda envs are out of reach; pip_packages carry the pins
        if spec["python"] in OLD_CYTHON:
            packages = " ".join(shlex.quote(old_cython(p)) for p in packages.split())
        steps.append({"name": "packages", "cmd": "python -m pip install -q " + packages})
    if spec.get("pip_packages"):
        steps.append({"name": "pip_packages", "cmd": pip(["-q", *map(old_cython, spec["pip_packages"])]
                                                         if spec["python"] in OLD_CYTHON else ["-q", *spec["pip_packages"]])})
    # the checkout is a shallow fetch with no tags, so setuptools_scm would call the project
    # 0.1.dev1 and its own minversion checks (pytest's tox.ini) refuse to run; SWE-bench clones
    # whole histories, so give scm the release the spec is for
    steps.append({"name": "install", "cmd": f"export SETUPTOOLS_SCM_PRETEND_VERSION={version}.0\n" + linked(spec["install"])})
    return spec["python"], steps, "django" if case["repo"] == "django/django" else "pytest"


def verify(image: str, test_file: str, runner: str) -> dict:
    if runner == "django":
        variant = {"cwd": "", "args": [], "runner": "django"}
        runs = oracle.pytest_runs(image, {}, [test_file], 1, variant)
        got = runs[0] if runs else {}
        return {"ok": bool(got), "collected": len(got), "run_rc": 1 if got else None, "variant": variant,
                "out": "" if got else "Django's runner ran no tests"}
    return env.verify(image, test_file)


def build(case: dict, checkout: Path, test_file: str) -> dict:
    t0 = time.monotonic()
    python, steps, runner = (bugsinpy_steps if case["set"] == "bugsinpy" else swt_steps)(case, Path(checkout))
    steps += [{"name": "pytest", "cmd": "python -c 'import pytest' 2>/dev/null || " + pip(["-q", "pytest"])}] \
        if runner == "pytest" else []
    result: dict = {"repo": case["repo"], "python": python, "pinned": True, "warm": False, "steps": [],
                    "changed_pins": []}  # what differs from the pins: versions swapped, lines skipped, steps failed
    sandbox.ensure_proxy()
    volume = f"pw-cache-{uuid.uuid4().hex[:12]}"
    wip: list[str] = []
    try:
        image = sandbox.checkout_image(base_image(python), checkout)
        wip.append(image)
        for s in [{"name": "venv", "cmd": VENV}, *steps]:
            st = time.monotonic()
            ok, out, new = sandbox.build_step(image, s["cmd"], volume, root=s.get("root", False), timeout=STEP_TIMEOUT)
            if ok:
                wip.append(new)
                image = new
            result["steps"].append({"name": s["name"], "ok": ok, "seconds": round(time.monotonic() - st, 1),
                                    **({} if ok else {"tail": out[-800:]})})
            result["changed_pins"] += re.findall(r"(?m)^PW_PIN (.*)$", out) + ([] if ok else [f"{s['name']} -> failed"])
            if not ok and s["name"] == "venv":
                break
        v = verify(image, test_file, runner)
        good = bool(v.get("ok") or (v.get("collected") and v.get("run_rc") == 1))
        result.update(ok=good, image=image, verify=v)
        if good:
            wip.remove(image)  # the caller keeps (and removes) it
        else:
            failed = [s["name"] for s in result["steps"] if not s["ok"]]
            result["reason"] = (f"install failed: {failed[0]}" if failed and not v.get("collected")
                                else "no tests collected" if not v.get("collected") else "sampled file fails")
        return result
    except Exception as e:
        return result | {"ok": False, "reason": f"{type(e).__name__}: {e}"[:300]}
    finally:
        result["build_seconds"] = round(time.monotonic() - t0, 1)
        sandbox.docker("volume", "rm", "-f", volume)
        if wip:
            sandbox.docker("rmi", *reversed(wip))
