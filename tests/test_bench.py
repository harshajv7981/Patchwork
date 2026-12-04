import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bench"))
from build_history import negatives, split_diff  # noqa: E402
from build_external import _info, files_in  # noqa: E402
from check import regressions, summarize, verdict  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
