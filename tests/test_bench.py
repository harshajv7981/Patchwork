import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
from build_history import negatives, split_diff  # noqa: E402
from build_external import UNFAIR, _info, files_in  # noqa: E402
from check import regressions, results_file, summarize, verdict  # noqa: E402
import bot  # noqa: E402
import env  # noqa: E402
import prove  # noqa: E402

DIFF = """diff --git a/docs/changelog.md b/docs/changelog.md
--- a/docs/changelog.md
+++ b/docs/changelog.md
@@ -1 +1,2 @@
+- fix
diff --git a/pkg/mod.py b/pkg/mod.py
--- a/pkg/mod.py
+++ b/pkg/mod.py
@@ -1 +1 @@
-x = 1
+x = 2
diff --git a/tests/test_mod.py b/tests/test_mod.py
--- a/tests/test_mod.py
+++ b/tests/test_mod.py
@@ -1 +1,2 @@
+def test_x(): assert True
"""


def report(passed, tests_run=1, setup_error=False, failed=None):
    failed = (0 if passed else 1) if failed is None else failed
    return {"passed": passed, "setup_error": setup_error, "tests": {"tests_run": tests_run, "failed_count": failed}}


class BenchTests(unittest.TestCase):
    def test_split_puts_pytest_files_in_the_test_patch(self):
        test, fix, files = split_diff(DIFF)
        self.assertEqual(files, ["tests/test_mod.py"])
        self.assertIn("+def test_x", test)
        self.assertNotIn("pkg/mod.py", test)
        self.assertIn("pkg/mod.py", fix)
        self.assertIn("docs/changelog.md", fix)
        self.assertTrue(fix.startswith("diff --git ") and test.startswith("diff --git "))

    def test_only_fail_then_pass_counts_as_reproduced(self):
        self.assertEqual(verdict(report(False), report(True)), "reproduced")
        self.assertEqual(verdict(report(True), None), "test_passes_before")
        self.assertEqual(verdict(report(False), report(False)), "fails_after_fix")
        self.assertEqual(verdict(report(False, setup_error=True), None), "setup_error")
        self.assertEqual(verdict(report(False, tests_run=0), None), "no_tests")
        self.assertEqual(verdict(report(False), report(False, setup_error=True)), "setup_error")
        self.assertEqual(verdict(report(False, failed=0), None), "errors_before")

    def test_bugsinpy_info_and_patch_files(self):
        info = _info('python_version="3.8.3"\nbuggy_commit_id="26c9"\ntest_file="a/test_x.py;b/test_y.py"')
        self.assertEqual(info["test_file"].split(";"), ["a/test_x.py", "b/test_y.py"])
        self.assertEqual(files_in(DIFF), ["docs/changelog.md", "pkg/mod.py", "tests/test_mod.py"])

    def test_negatives_have_no_bug_or_no_fix(self):
        pre, nofix = negatives([{"id": "c", "test_patch": "T", "fix_patch": "F", "test_files": ["t.py"]}])
        self.assertEqual((pre["id"], pre["test_patch"], pre["fix_patch"]), ("c-prefixed", "TF", ""))
        self.assertEqual((nofix["id"], nofix["test_patch"], nofix["fix_patch"]), ("c-nofix", "T", ""))

    def test_gate_flags_lost_cases_and_false_proofs(self):
        runs = [{"id": "a", "verdict": "reproduced", "seconds": 60}, {"id": "b", "verdict": "setup_error", "seconds": 60}]
        base = [{"id": "a", "verdict": "reproduced"}, {"id": "b", "verdict": "reproduced"}]
        self.assertEqual(regressions(runs, base, "history"), ["b: setup_error (was reproduced)"])
        self.assertEqual(regressions(runs, [], "negative"), ["a: false proof"])
        self.assertEqual(summarize(runs)["env_ok"], 1)
        self.assertEqual(summarize(runs)["minutes_per_reproduced"], 2.0)

    def test_bot_negative_set_scores_false_proofs(self):
        f = lambda *vs: [{"verdict": v} for v in vs]
        self.assertEqual(bot.score([], False, True), "rejected")
        self.assertEqual(bot.score(f("test_passes_before"), False, True), "false_proof")
        self.assertEqual(bot.score(f("reproduced", "fails_after_fix"), False, True), "false_proof")
        self.assertEqual(bot.score(f("reproduced"), False, True), "other_bug")
        self.assertEqual(bot.score(f("setup_error"), False, True), "replay_failed")
        self.assertEqual(bot.score([], True, True), "bot_failed")
        self.assertEqual(bot.score(f("reproduced"), False, False), "found")

    def test_env_pool_and_rates(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d, "a.json"), Path(d, "b.json")
            a.write_text(json.dumps({"eligible": [{"repo": "o/x"}, {"repo": "o/y"}], "skipped": []}))
            b.write_text(json.dumps({"eligible": [{"repo": "o/y"}, {"repo": "o/z"}]}))
            self.assertEqual(env.pool([a, b]), ["o/x", "o/y", "o/z"])
        runs = [{"verdict": v, "seconds": 30} for v in ("ok", "tests_fail", "setup_error", "ok")]
        s = env.summarize(runs, 38)
        self.assertEqual((s["env_success"], s["env_success_rate"], s["collected_rate"]), (2, 0.5, 0.75))
        # a registry cache hit is a pull: it has no cold_seconds and stays out of the cold medians
        runs = [{"verdict": "ok", "seconds": 9, "cache": "registry", "pull_seconds": 8.0, "warm_seconds": 4.0},
                {"verdict": "ok", "seconds": 60, "cold_seconds": 60.0, "warm_seconds": 5.0, "pushed": True}]
        s = env.summarize(runs, None)
        self.assertEqual((s["cold_median_seconds_ok"], s["pull_median_seconds"], s["cache_hits"], s["pushed"]),
                         (60.0, 8.0, 1, 1))


class ProveTestSide(unittest.TestCase):
    def test_test_data_in_the_fix_moves_to_the_test_patch(self):
        fix = ("diff --git a/pkg/mod.py b/pkg/mod.py\n--- a/pkg/mod.py\n+++ b/pkg/mod.py\n@@ -1 +1 @@\n-a\n+b\n"
               "diff --git a/pkg/tests/static/x.ics b/pkg/tests/static/x.ics\nnew file mode 100644\n")
        test, rest = prove.test_side({"test_patch": "diff --git a/pkg/tests/test_m.py b/pkg/tests/test_m.py\n",
                                      "fix_patch": fix})
        self.assertEqual(rest.count("diff --git"), 1)
        self.assertIn("pkg/tests/static/x.ics", test)
        self.assertNotIn("pkg/tests", rest)


if __name__ == "__main__":
    unittest.main()


class Pins(unittest.TestCase):
    def test_bugsinpy(self):
        import pins
        case = {"set": "bugsinpy", "repo": "x/proj", "pins": {"python": "3.7", "requirements": ["a==1", "b==2"],
                                                              "setup": ["pip3 install cython", "python3 setup.py build_ext",
                                                                        "python setup.py install"]}}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "setup.py").write_text("")
            py, steps, runner = pins.bugsinpy_steps(case, Path(d))
        self.assertEqual((py, runner), ("3.7", "pytest"))
        self.assertIn("a==1\nb==2", steps[0]["cmd"])
        self.assertEqual([s["cmd"] for s in steps[1:]], ["python -m pip install cython", "python setup.py build_ext",
                                                         "python setup.py develop"])  # linked to /work, not copied

    def install(self, *lines):
        """(output, installed) of requirements() with a pip that has wheels only for the versions in WHEELS."""
        import os
        import subprocess
        import pins
        with tempfile.TemporaryDirectory() as d:
            stub = Path(d) / "python"
            stub.write_text(f"""#!/bin/sh
case "$*" in
  "-c "*) exec {sys.executable} "$@";;
  *"index versions crypto"*) echo "crypto (3.10)"; echo "Available versions: 3.10, 3.2, 3.1, 3.0, 2.9.2, 2.9";;
  *"index versions numpy"*) echo "Available versions: 1.20.0, 1.19.0, 1.18.5";;
  *"index versions gone"*) echo "Available versions: 1.1, 1.0, 0.9";;
  *"index versions"*) exit 1;;
  *six==1.15.0|*:all:*crypto==3.1|*:all:*crypto==3.2|*:all:*crypto==3.10|*:all:*numpy==1.19.0|*:all:*numpy==1.20.0|*:all:*gone==1.0|*:all:*gone==0.9)
    echo "$@" >> "$(dirname "$0")/log";;
  *) exit 1;;
esac
""")
            stub.chmod(0o755)
            (Path(d) / "req.txt").write_text("\n".join(lines) + "\n")
            out = subprocess.run(["bash", "-c", pins.requirements(f"{d}/req.txt", "--no-deps")], capture_output=True,
                                 text=True, env={**os.environ, "PATH": f"{d}:{os.environ['PATH']}"}).stdout
            return out.splitlines(), [l.split()[-1] for l in (Path(d) / "log").read_text().splitlines()]

    def test_a_pin_that_cannot_be_installed_takes_the_nearest_version_that_can(self):
        out, installed = self.install("crypto==2.9.2", "numpy==1.19.0rc2", "gone==1.2", "six==1.15.0")
        self.assertEqual(installed, ["crypto==3.1", "numpy==1.19.0", "gone==1.0", "six==1.15.0"])
        self.assertEqual(out, ["PW_PIN crypto==2.9.2 -> 3.1", "PW_PIN numpy==1.19.0rc2 -> 1.19.0",
                               "PW_PIN gone==1.2 -> 1.0"])

    def test_a_line_with_no_version_to_fall_back_to_is_skipped(self):
        out, installed = self.install("bad==1.0", "crypto>=2", "six==1.15.0")
        self.assertEqual(installed, ["six==1.15.0"])
        self.assertEqual(out, ["PW_PIN bad==1.0 -> skipped", "PW_PIN crypto>=2 -> skipped"])

    def test_changed_pins_reach_the_build_result(self):
        import pins
        case = {"set": "bugsinpy", "repo": "x/proj", "pins": {"python": "3.8", "requirements": ["a==1"], "setup": ["make"]}}

        def step(image, cmd, *_, **__):
            return cmd != "make", "noise\nPW_PIN a==1 -> 1.1\nPW_PIN b==1 -> skipped\n" if "a==1" in cmd else "", image + "+"
        with tempfile.TemporaryDirectory() as d, mock.patch.object(pins, "sandbox") as sb, \
                mock.patch.object(pins, "base_image"), \
                mock.patch.object(pins, "verify", return_value={"ok": True, "variant": {}}):
            sb.checkout_image.return_value = "img"
            sb.build_step.side_effect = step
            r = pins.build(case, Path(d), "t.py")
        self.assertTrue(r["ok"])
        self.assertEqual(r["changed_pins"], ["a==1 -> 1.1", "b==1 -> skipped", "setup: make -> failed"])

    def test_changed_pins_reach_the_case_result(self):
        spec = importlib.util.spec_from_file_location("bench_hunt", Path(prove.BENCH) / "hunt.py")
        bench_hunt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bench_hunt)
        case = {"id": "x-1", "set": "bugsinpy", "repo": "x/proj", "test_files": ["t.py"]}
        built = {"ok": False, "reason": "no tests collected", "changed_pins": ["a==1 -> skipped"]}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "t.py").write_text("")
            with mock.patch.object(prove, "checkout_for", return_value=Path(d)), \
                    mock.patch.object(prove.pins, "build", return_value=built):
                r = bench_hunt.run_case(case, {}, "")
                group = prove.run_group([case], None, None)
        self.assertEqual((r["verdict"], r["changed_pins"]), ("env_failed", ["a==1 -> skipped"]))
        self.assertEqual(group[0]["changed_pins"], ["a==1 -> skipped"])

    def test_bugsinpy_installs_the_project_when_setup_does_not(self):
        import pins
        case = {"set": "bugsinpy", "repo": "x/proj", "pins": {"python": "3.8", "requirements": [], "setup": []}}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "setup.py").write_text("")
            _, steps, _ = pins.bugsinpy_steps(case, Path(d))
        self.assertEqual([s["name"] for s in steps], ["project"])

    def test_swt(self):
        import pins
        case = {"set": "swt_lite", "id": "django__django-1", "repo": "django/django"}
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "tests" / "requirements").mkdir(parents=True)
            (Path(d) / "tests" / "requirements" / "py3.txt").write_text("asgiref\n")
            old = pins.swe_version
            pins.swe_version = lambda _: "3.0"
            try:
                py, steps, runner = pins.swt_steps(case, Path(d))
            finally:
                pins.swe_version = old
        self.assertEqual((py, runner), ("3.6", "django"))
        self.assertEqual([s["name"] for s in steps], ["requirements tests/requirements/py3.txt", "install"])
        self.assertIn("SETUPTOOLS_SCM_PRETEND_VERSION=3.0.0", steps[-1]["cmd"])

    def test_matplotlib_builds_on_system_libs(self):
        import pins
        case = json.loads((Path(prove.BENCH) / "cases" / "bugsinpy" / "matplotlib-12.json").read_text())
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "setup.py").write_text("")
            _, steps, _ = pins.bugsinpy_steps(case, Path(d))
        self.assertEqual([s["name"] for s in steps], ["system libs", "mplsetup.cfg", "build deps", "project"])
        self.assertTrue(steps[0]["root"])

    def test_runs_started_together_get_their_own_file(self):
        with mock.patch("os.getpid", side_effect=[11, 12]):
            a, b = results_file("hunt"), results_file("hunt", "-0of3")
        self.assertRegex(a.name, r"^hunt-\d{8}T\d{6}Z-11\.json$")
        self.assertRegex(b.name, r"Z-12-0of3\.json$")

    def test_hunt_scoring_and_turns(self):
        spec = importlib.util.spec_from_file_location("bench_hunt", Path(prove.BENCH) / "hunt.py")
        bench_hunt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bench_hunt)
        self.assertEqual([v for v in ("proven", "example_still_fails", "breaks_tests", "lint", "fails_after_fix", "flaky_after_fix", "error", None)
                          if bench_hunt.hit({"gold": v})], ["proven", "example_still_fails", "breaks_tests", "lint"])
        cands = [SimpleNamespace(kind=k) for k in ["doctest"] * 2 + ["pbt"] * 3 + ["lens"] * 2]
        self.assertEqual([c.kind for c in bench_hunt.in_turn(cands)],
                         ["pbt", "lens", "pbt", "lens", "pbt", "doctest", "doctest"])

    def test_match_stage_fixes_only_the_benchmarks_bug(self):
        spec = importlib.util.spec_from_file_location("bench_hunt", Path(prove.BENCH) / "hunt.py")
        b = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(b)

        def run(golds, stage="match", reviews=("PASS",), half=(), same=None):
            """One case whose n-th finding has the n-th gold verdict. Returns it and the findings that were fixed.
            The fixes of the findings in `half` fail the project's own test."""
            cands = [b.hunt.Candidate(str(n), "lens", "", "def test_a(): pass") for n in range(1, len(golds) + 1)]
            fixed, reviews = [], iter(reviews)
            env = {"env_seconds": 0, "images": [], "repo": Path("."), "tools": "", "variant": {}}
            with mock.patch.multiple(b, environment=lambda *a: env, test_side=lambda c: ("", ""), test_dir=lambda *a: "",
                                     own_test=lambda case, repo, image, variant, patch: ["t"] * (int(patch) in half)), \
                 mock.patch.multiple(b.hunt, run=lambda *a: cands, reproduce=lambda ctx, c: {
                     "verdict": "reproduced", "test_patch": c.fp, "test_path": ""}), \
                 mock.patch.object(b.oracle, "prove", lambda i, r, test, *a, **k: {"verdict": golds[int(test) - 1]}), \
                 mock.patch.multiple(b.fix, same_bug=lambda ctx, test, path, fixes: same if same in fixes else None, fix=lambda ctx, c, *a: fixed.append(int(c.fp)) or {
                     "verdict": "fixed", "tried": []}), \
                 mock.patch.object(b.review, "review", lambda ctx, c, *a: {
                     "verdict": next(reviews), "judges": [], "fixed": {"fix_patch": c.fp}, "nearby": {"verdict": "none"}}):
                r = b.run_case({"id": "x", "set": "bugsinpy", "repo": "o/r"}, {}, "", stage)
            self.assertEqual(r["verdict"], "hunted", r.get("detail"))
            return r, fixed

        no, yes = "fails_after_fix", "proven"
        # other bugs are not fixed; the next match is tried when one fails review, none after a pass
        r, fixed = run([no, yes, no, yes, yes], reviews=("FAIL", "PASS"))
        self.assertEqual((fixed, r["e2e"], r["e2e_late"]), ([2, 4], True, False))
        self.assertEqual([s["place"] for s in r["samples"]], [1, 2, 3, 4, 5])
        self.assertEqual([s.get("nearby") for s in r["samples"]], [None, {"verdict": "none"}, None, {"verdict": "none"}, None])
        # a full run fixes the first 12, so a pass after them is listed apart and doesn't count
        late, fixed = run([no] * 12 + [yes])
        self.assertEqual((fixed, late["e2e"], late["e2e_late"]), ([13], False, True))
        full, fixed = run([no] * 12 + [yes], stage="fix", reviews=["PASS"] * 12)
        self.assertEqual((fixed, full["e2e"], full["e2e_late"]), (list(range(1, 13)), False, False))
        # a fix that fails the project's own test covers part of the bug: a true finding, but no pass, so the next is tried
        part, fixed = run([yes, no, yes], reviews=("PASS", "PASS"), half=[1])
        self.assertEqual((fixed, part["proven_pass"], part["e2e"]), ([1, 3], 2, True))
        self.assertEqual([s.get("own_test") for s in part["samples"]], [["t"], None, []])
        self.assertFalse(run([yes], half=[1])[0]["e2e"])
        # a finding an earlier fix covers counts only when that fix passes the project's own test
        for half, e2e in (([], True), ([1], False)):
            r1, fixed = run([no, yes], stage="fix", half=half, same="1")
            self.assertEqual((fixed, r1["samples"][1]["same_as"], r1["e2e"]), ([1], "1", e2e))
        # its costs and findings stay out of the full runs' figures
        r["cost"], late["cost"], full["cost"] = {"cost_usd": 5}, {"cost_usd": 5}, {"cost_usd": 12}
        s = b.summarize([r, late, full])["bugsinpy"]
        self.assertEqual((s["e2e"], s["e2e_late_ids"], s["proven_pass"], s["cost_per_proven_pass"]), (1, ["x"], 12, 1))
        self.assertIsNone(b.summarize([r])["bugsinpy"]["cost_per_proven_pass"])
        self.assertIn("0 of 0", b.labels([r]))
        # the sheet shows the second test when the fix was widened for it
        found = {"case": "x", "fp": "1", "target": "", "kind": "lens", "security": False, "test": "def test_a(): pass",
                 "proven_pass": True, "nearby": {"verdict": "PASS", "test": "def test_b(): pass"}}
        self.assertIn("def test_b", b.labels([{"samples": [found]}]))
        found["nearby"]["verdict"] = "FAIL"
        self.assertNotIn("def test_b", b.labels([{"samples": [found]}]))

    def test_own_test_lists_what_only_the_real_fix_passes(self):
        spec = importlib.util.spec_from_file_location("bench_hunt", Path(prove.BENCH) / "hunt.py")
        b = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(b)
        diff = "diff --git a/{0} b/{0}\n--- a/{0}\n+++ b/{0}\n@@ -1 +1 @@\n-a\n+b\n".format
        case = {"test_patch": diff("tests/test_a.py") + diff("tests/data.txt"), "fix_patch": diff("a.py")}

        def own(real, ours):
            """Each run is {test: outcome}, or None when pytest wrote no report."""
            runs = {diff("a.py"): real, "ours": ours}
            with mock.patch.multiple(b.oracle, overlay=lambda repo, patches: patches[-1],
                                     pytest_runs=lambda image, files, targets, n, v: self.assertEqual(targets, ["test_a.py"]) or [
                                         {k: {"outcome": o} for k, o in r.items()} for r in [runs[files]] if r is not None]):
                return b.own_test(case, Path("."), "", {"cwd": "tests"}, "ours")

        real = {"new": "passed", "old": "passed", "broken": "failure", "skip": "skipped"}
        self.assertEqual(own(real, real), [])
        self.assertEqual(own(real, real | {"new": "failure"}), ["new"])
        self.assertEqual(own(real, {"old": "passed"}), ["new"])
        self.assertEqual(own(real, None), ["new", "old"])
        # nothing to compare with is not a pass
        self.assertTrue(own(None, real))
        self.assertTrue(own({"new": "failure"}, real))

    def test_every_bugsinpy_case_is_fair_and_has_pins(self):
        for path in (Path(prove.BENCH) / "cases" / "bugsinpy").glob("*.json"):
            pins = json.loads(path.read_text())["pins"]
            self.assertRegex(pins["python"], r"^3\.\d+$", path.name)
            self.assertNotIn(path.stem, UNFAIR)
