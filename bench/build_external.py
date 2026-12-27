#!/usr/bin/env python3
"""Sample public benchmark bugs into bench cases (same shape as build_history.py's).

  build_external.py swt_lite    # 50 of SWT-bench Lite's 276 instances (HuggingFace)
  build_external.py bugsinpy    # 30 of BugsInPy's bugs (GitHub), less the UNFAIR ones
  build_external.py pins        # add each BugsInPy case's pinned Python, packages and setup
  build_external.py repatch     # re-split each BugsInPy case's buggy..fixed diff with git

Both samples use a fixed seed, so a rebuild picks the same cases. SWT-bench Lite cases store no
pins: bench/pins.py looks their SWE-bench version up at run time.
"""
from __future__ import annotations

import json
import random
import subprocess
import sys
import re
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from build_history import gh, is_test_file, split_diff

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from patchwork.prove.oracle import is_test_code  # noqa: E402

BENCH = Path(__file__).resolve().parent
SWT = "https://datasets-server.huggingface.co/rows?dataset=eth-sri/SWT-bench_Lite_bm25_27k_zsb&config=default&split=test"
BUGSINPY = "soarsmu/BugsInPy"
SIZES = {"swt_lite": 50, "bugsinpy": 30}
UNFAIR = {  # sampled, then dropped and not replaced: a correct finder can't pass them
    "matplotlib-15": "the fix adds a `base` option and leaves the default behaviour as it was",
    "scrapy-23": "fails on Python 3 only; that Scrapy supported Python 2.7 only",
    "scrapy-24": "fails on Python 3 only; that Scrapy supported Python 2.7 only",
    "thefuck-26": "the tests before the fix expect the double space it removes",
    "youtube-dl-21": "bytes input is new; the tests before the fix expect None for non-text input",
}


def files_in(patch: str) -> list[str]:
    return [line.split(" b/", 1)[1] for line in patch.splitlines() if line.startswith("diff --git ")]


def swt_lite() -> list[dict]:
    rows = []
    while len(rows) < 276:
        with urllib.request.urlopen(f"{SWT}&offset={len(rows)}&length=100", timeout=60) as r:
            page = json.load(r)["rows"]
        if not page:
            break
        rows += [p["row"] for p in page]
    cases = []
    for row in random.Random(0).sample(rows, SIZES["swt_lite"]):
        fix = row["patch"].removeprefix("<patch>\n").removesuffix("</patch>").rstrip("\n") + "\n"
        cases.append({"id": row["instance_id"], "repo": row["repo"], "url": f"swt-bench-lite:{row['instance_id']}",
                      "base_sha": row["base_commit"], "test_patch": row["test_patch"], "fix_patch": fix,
                      "test_files": [f for f in files_in(row["test_patch"]) if is_test_file(f)]})
    return cases


def _info(text: str) -> dict:
    return {k.strip(): v.strip().strip('"') for k, _, v in (line.partition("=") for line in text.splitlines()) if v}


RAW = "https://raw.githubusercontent.com/soarsmu/BugsInPy/master/"


def _text(data: bytes) -> str:
    """BugsInPy's requirements files are a mix of UTF-8 and UTF-16 (pip freeze on Windows)."""
    return data.decode("utf-16") if data[:2] in (b"\xff\xfe", b"\xfe\xff") else data.decode("utf-8", "replace")


def _get(path: str) -> str:
    try:
        with urllib.request.urlopen(RAW + path, timeout=60) as r:
            return _text(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return ""
        raise


def bugsinpy_pins(case_id: str) -> dict:
    """The Python version, frozen packages and setup lines BugsInPy pins for one bug. Dropped from
    the freeze: the project itself (often a local dev version), editable and VCS lines, and the
    Ubuntu-only pkg-resources==0.0.0."""
    project, number = case_id.rsplit("-", 1)
    bug = f"projects/{project}/bugs/{number}"
    info = _info(_get(f"{bug}/bug.info"))
    reqs = []
    for line in _get(f"{bug}/requirements.txt").splitlines():
        line = line.strip().lstrip("\ufeff")
        name = re.split(r"[=<>!~ \[]", line, maxsplit=1)[0].lower().replace("_", "-")
        if not line or line.startswith(("#", "-")) or "://" in line or name in (project, "pkg-resources") \
                or re.search(r"==\S*(dev|\+)", line):
            continue
        reqs.append(line)
    setup = [l.strip() for l in _get(f"{bug}/setup.sh").splitlines() if l.strip() and not l.startswith("#")]
    return {"python": ".".join(info["python_version"].split(".")[:2]), "requirements": reqs, "setup": setup}


def _raw(path: str) -> str:
    return gh("api", "-H", "Accept: application/vnd.github.raw", f"repos/{BUGSINPY}/contents/{path}")


def bugsinpy() -> list[dict]:
    tree = json.loads(gh("api", f"repos/{BUGSINPY}/git/trees/HEAD?recursive=1"))["tree"]
    bugs = sorted(t["path"].rsplit("/", 1)[0] for t in tree if t["path"].endswith("/bug.info"))
    random.Random(0).shuffle(bugs)
    cases = []
    for bug in bugs:
        if len(cases) == SIZES["bugsinpy"]:
            break
        project, number = bug.split("/")[1], bug.split("/")[3]
        info = _info(_raw(f"{bug}/bug.info"))
        repo = _info(_raw(f"projects/{project}/project.info"))["github_url"].removeprefix("https://github.com/").strip("/")
        try:  # full SHAs (git fetch needs them); some buggy commits were rewritten away upstream
            base, fixed = (gh("api", f"repos/{repo}/commits/{c}", "--jq", ".sha").strip()
                           for c in (info["buggy_commit_id"], info["fixed_commit_id"]))
        except subprocess.CalledProcessError:
            print(f"{project}-{number}: commit gone upstream, skipped", file=sys.stderr)
            continue
        diff = gh("api", "-H", "Accept: application/vnd.github.diff", f"repos/{repo}/compare/{base}...{fixed}")
        test_patch, _, _ = split_diff(diff)
        wanted = [f for f in info.get("test_file", "").split(";") if f]
        cases.append({"id": f"{project}-{number}", "repo": repo, "url": f"https://github.com/{repo}/commit/{fixed}",
                      "base_sha": base, "test_patch": test_patch, "fix_patch": _raw(f"{bug}/bug_patch.txt"),
                      # BugsInPy names the test files to run; the sandbox takes pytest-named ones only
                      "test_files": [f for f in wanted if is_test_file(f) and f in files_in(test_patch)],
                      "pins": bugsinpy_pins(f"{project}-{number}")})
    return [c for c in cases if c["id"] not in UNFAIR]


def add_pins() -> None:
    for path in sorted((BENCH / "cases" / "bugsinpy").glob("*.json")):
        case = json.loads(path.read_text())
        case["pins"] = bugsinpy_pins(case["id"])
        path.write_text(json.dumps(case, indent=2) + "\n")
        print(f"{case['id']}: python {case['pins']['python']}, {len(case['pins']['requirements'])} packages")


def side_split(diff: str) -> tuple[str, str]:
    """(test_patch, fix_patch) by the oracle's own rule: everything under a tests directory
    (test data included) or pytest-named goes with the test. BugsInPy's bug_patch.txt leaves
    out test data the new tests read (black-12) and its test split overlaps the fix (scrapy-23)."""
    test, fix = [], []
    for section in ("\n" + diff).split("\ndiff --git ")[1:]:
        path = section.split("\n", 1)[0].split(" b/", 1)[-1]
        (test if is_test_code(path) else fix).append("diff --git " + section.rstrip("\n") + "\n")
    return "".join(test), "".join(fix)


def git_diff(repo: str, base: str, fixed: str) -> str:
    """The buggy..fixed diff, fetched with git: the GitHub API only reaches attached repos."""
    with tempfile.TemporaryDirectory() as d:
        run = lambda *a: subprocess.run(["git", "-C", d, *a], capture_output=True, check=True).stdout
        run("init", "-q")
        run("remote", "add", "origin", f"https://github.com/{repo}.git")
        run("fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", base, fixed)
        return run("diff", "--binary", base, fixed).decode()


def repatch() -> None:
    for path in sorted((BENCH / "cases" / "bugsinpy").glob("*.json")):
        case = json.loads(path.read_text())
        fixed = case["url"].rsplit("/", 1)[1]
        test_patch, fix_patch = side_split(git_diff(case["repo"], case["base_sha"], fixed))
        case.update(test_patch=test_patch, fix_patch=fix_patch,
                    test_files=[f for f in case["test_files"] if f in files_in(test_patch)])
        path.write_text(json.dumps(case, indent=2) + "\n")
        print(f"{case['id']}: test {files_in(test_patch)}, fix {files_in(fix_patch)}")


def main(name: str) -> None:
    if name == "pins":
        return add_pins()
    if name == "repatch":
        return repatch()
    out = BENCH / "cases" / name
    out.mkdir(parents=True, exist_ok=True)
    for case in {"swt_lite": swt_lite, "bugsinpy": bugsinpy}[name]():
        (out / f"{case['id']}.json").write_text(json.dumps(case, indent=2) + "\n")
        print(f"{case['id']}: {len(case['test_files'])} test file(s)")


if __name__ == "__main__":
    main(sys.argv[1])
