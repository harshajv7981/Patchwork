"""Proof oracle logic that needs no Docker: diff splitting, ddmin, linter detection, JUnit and
traceback parsing, the wrong-reason rule and patch overlays. The oracle itself, in its sandbox,
is checked by `bench/prove.py` (the oracle set holds a real bug, a flake and error cases)."""
import json
import tempfile
import unittest
from pathlib import Path

from patchwork.prove import minimize, oracle

BENCH = Path(__file__).resolve().parent.parent / "bench" / "cases" / "oracle"


def checkout(files: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp())
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


REAL = json.loads((BENCH / "real-bug.json").read_text())


class Hunks(unittest.TestCase):
    def test_split_and_join_roundtrip(self):
        pairs = minimize.hunks(REAL["fix_patch"])
        self.assertEqual(len(pairs), 2)
        self.assertEqual(minimize.join(pairs), REAL["fix_patch"])
        self.assertEqual(minimize.files(REAL["fix_patch"]), ["calc/core.py"])

    def test_dropped_hunk_still_applies(self):
        repo = checkout(REAL["files"])
        for pair in minimize.hunks(REAL["fix_patch"]):
            self.assertIn("calc/core.py", oracle.overlay(repo, [minimize.join([pair])]))

    def test_changed_lines(self):
        patch = ("diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n"
                 "@@ -3,3 +3,4 @@ def f():\n     a = 1\n-    b = 2\n+    b = 3\n+    c = 4\n     return a\n")
        self.assertEqual(minimize.changed_lines(patch, "old"), {"m.py": {3, 4, 5}})
        self.assertEqual(minimize.changed_lines(patch, "new"), {"m.py": {4, 5}})


class Ddmin(unittest.TestCase):
    def test_finds_the_needed_items(self):
        calls = []

        def keeps(xs):
            calls.append(xs)
            return {2, 5} <= set(xs)
        self.assertEqual(minimize.ddmin(list(range(8)), keeps), [2, 5])
        self.assertEqual(len(calls), len({tuple(c) for c in calls}))  # memoized

    def test_single_and_all_needed(self):
        self.assertEqual(minimize.ddmin(["a"], lambda xs: True), ["a"])
        self.assertEqual(minimize.ddmin([1, 2, 3], lambda xs: len(xs) == 3), [1, 2, 3])


class Linter(unittest.TestCase):
    def test_detection(self):
        self.assertEqual(minimize.linter(checkout({"pyproject.toml": "[tool.ruff]\nline-length=100\n"})), "ruff")
        self.assertEqual(minimize.linter(checkout({"setup.cfg": "[flake8]\nmax-line-length=100\n"})), "flake8")
        self.assertEqual(minimize.linter(checkout({".pre-commit-config.yaml": "- id: ruff\n"})), "ruff")
        self.assertIsNone(minimize.linter(checkout({"pyproject.toml": "[project]\nname='x'\n"})))


JUNIT = """<?xml version="1.0" encoding="utf-8"?><testsuites><testsuite name="pytest">
<testcase classname="tests.test_core" name="test_mean" file="tests/test_core.py" line="7">
<failure message="assert 3.0 == 2.0">Traceback (most recent call last):
  File "/work/tests/test_core.py", line 10, in test_mean
    assert mean([1, 2, 3]) == 2.0
AssertionError: assert 3.0 == 2.0</failure></testcase>
<testcase classname="tests.test_core.TestClamp" name="test_low" file="tests/test_core.py" line="20"/>
<testcase classname="" name="tests.test_median" file="tests/test_median.py">
<error message="collection failure">Traceback (most recent call last):
  File "/work/tests/test_median.py", line 1, in &lt;module&gt;
    from calc.core import median
ImportError: cannot import name 'median' from 'calc.core'</error></testcase>
<testcase classname="pkg.tests.test_x" name="test_y" file="pkg/tests/test_x.py">
<error message="fixture">Traceback (most recent call last):
  File "/venv/lib/python3.13/site-packages/_pytest/fixtures.py", line 900, in call_fixture_func
    fixture_result = next(generator)
  File "/work/pkg/tests/conftest.py", line 5, in data
    raise RuntimeError("no db")
RuntimeError: no db</error></testcase>
</testsuite></testsuites>"""


class Junit(unittest.TestCase):
    def test_parse(self):
        r = oracle.parse_junit(JUNIT)
        self.assertEqual(r["tests/test_core.py::test_mean"],
                         r["tests/test_core.py::test_mean"] | {"outcome": "failure", "exc": "AssertionError",
                                                                "frame": "tests/test_core.py:10"})
        self.assertEqual(r["tests/test_core.py::TestClamp::test_low"], {"outcome": "passed"})
        self.assertEqual(r["tests/test_median.py"]["outcome"], "error")
        self.assertEqual(r["tests/test_median.py"]["exc"], "ImportError")
        self.assertEqual(r["pkg/tests/test_x.py::test_y"]["frame"], "pkg/tests/conftest.py:5")

    def test_cwd_prefix_stripped(self):
        self.assertIn("tests/test_x.py::test_y", oracle.parse_junit(JUNIT, cwd="pkg"))

    def test_garbage(self):
        self.assertEqual(oracle.parse_junit("not xml"), {})

    def test_chained_traceback_uses_last(self):
        text = ('Traceback (most recent call last):\n  File "/work/a.py", line 1, in f\n    x\nKeyError: 1\n\n'
                'During handling of the above exception, another exception occurred:\n\n'
                'Traceback (most recent call last):\n  File "/work/b.py", line 2, in g\n    y\n'
                'pkg.errors.BadThing: nope\n')
        self.assertEqual(oracle.parse_traceback(text), ("BadThing", "b.py:2"))


class WrongReason(unittest.TestCase):
    def test_rule(self):
        wr = oracle.wrong_reason
        self.assertIsNone(wr({"exc": "AssertionError", "frame": "tests/test_a.py:3"}, ()))
        self.assertIsNone(wr({"exc": "Failed", "frame": "tests/test_a.py:3"}, ()))  # DID NOT RAISE
        self.assertIsNone(wr({"exc": "ZeroDivisionError", "frame": "calc/core.py:3"}, ()))
        self.assertIsNotNone(wr({"exc": "TypeError", "frame": "tests/test_a.py:3"}, ()))
        self.assertIsNotNone(wr({"exc": "ImportError", "frame": "calc/core.py:1"}, ()))
        self.assertIsNotNone(wr({"exc": "AssertionError", "frame": None}, ()))
        self.assertIsNone(wr({"exc": "ValueError", "frame": "calc/core.py:3"}, ("ValueError",)))
        self.assertIsNotNone(wr({"exc": "KeyError", "frame": "calc/core.py:3"}, ("ValueError",)))

    def test_is_test_code(self):
        self.assertTrue(oracle.is_test_code("src/pkg/tests/helpers.py"))
        self.assertTrue(oracle.is_test_code("conftest.py"))
        self.assertTrue(oracle.is_test_code("foo_test.py"))
        self.assertFalse(oracle.is_test_code("src/pkg/testutils.py"))

    def test_is_test_module(self):
        self.assertTrue(oracle.is_test_module("tests/test_black.py"))
        self.assertTrue(oracle.is_test_module("tests/queries/tests.py"))
        self.assertFalse(oracle.is_test_module("tests/data/bracketmatch.py"))
        self.assertFalse(oracle.is_test_module("tests/conftest.py"))
        self.assertFalse(oracle.is_test_module("tests/test-generate-context/non_ascii.json"))


class Batches(unittest.TestCase):
    def test_same_file_name_in_separate_runs(self):
        self.assertEqual(oracle.batches(["a/tests/test_x.py", "b/tests/test_x.py::T::t", "a/test_y.py"]),
                         [["a/tests/test_x.py", "a/test_y.py"], ["b/tests/test_x.py::T::t"]])


class Overlay(unittest.TestCase):
    def test_applies_in_order_and_refuses_bad_patches(self):
        repo = checkout(REAL["files"])
        files = oracle.overlay(repo, [REAL["test_patch"], REAL["fix_patch"]])
        self.assertIn(b"len(xs)\n", files["calc/core.py"])
        self.assertIn("tests/test_core.py", files)
        with self.assertRaises(oracle.PatchError):
            oracle.overlay(repo, [REAL["fix_patch"], REAL["fix_patch"]])
        self.assertEqual(oracle.overlay(repo, ["", "  "]), {})


if __name__ == "__main__":
    unittest.main()


DJANGO_OUT = """Testing against Django installed in '/work/django'
Creating test database for alias 'default'...
test_ok (forms_tests.tests.test_forms.TestForms) ... ok
test_bad (forms_tests.tests.test_forms.TestForms)
Docstring first line. ... FAIL
test_raises (forms_tests.tests.test_forms.TestForms.test_raises) ... ERROR
test_skip (forms_tests.tests.test_forms.TestForms) ... skipped 'no PIL'
setUpClass (forms_tests.tests.test_other.OtherTests) ... ERROR

======================================================================
FAIL: test_bad (forms_tests.tests.test_forms.TestForms)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "/work/tests/forms_tests/tests/test_forms.py", line 12, in test_bad
    self.assertEqual(f(), 2)
AssertionError: 1 != 2

======================================================================
ERROR: test_raises (forms_tests.tests.test_forms.TestForms.test_raises)
----------------------------------------------------------------------
Traceback (most recent call last):
  File "/work/tests/forms_tests/tests/test_forms.py", line 15, in test_raises
    f(None)
  File "/work/django/forms/forms.py", line 40, in f
    return x.y
AttributeError: 'NoneType' object has no attribute 'y'

----------------------------------------------------------------------
Ran 5 tests in 0.010s

FAILED (failures=1, errors=2, skipped=1)
"""


class Unittest(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(oracle.django_label("tests/forms_tests/tests/test_forms.py"), "forms_tests.tests.test_forms")
        self.assertEqual(oracle.django_label("tests/a/tests.py::TestX::test_y"), "a.tests.TestX.test_y")

    def test_parse(self):
        got = oracle.parse_unittest(DJANGO_OUT)
        f = "tests/forms_tests/tests/test_forms.py"
        self.assertEqual(got[f"{f}::TestForms::test_ok"], {"outcome": "passed"})
        self.assertEqual(got[f"{f}::TestForms::test_skip"]["outcome"], "skipped")
        bad = got[f"{f}::TestForms::test_bad"]
        self.assertEqual((bad["outcome"], bad["exc"], bad["frame"]), ("failure", "AssertionError", f"{f}:12"))
        raised = got[f"{f}::TestForms::test_raises"]  # an exception in a test is pytest's failure
        self.assertEqual((raised["outcome"], raised["exc"], raised["frame"]),
                         ("failure", "AttributeError", "django/forms/forms.py:40"))
        self.assertEqual(got["tests/forms_tests/tests/test_other.py"]["outcome"], "error")
        self.assertEqual(len(got), 5)

    def test_no_run_is_no_report(self):
        self.assertEqual(oracle.parse_unittest("ImportError: no module named django\n"), {})

    def test_import_failure_is_an_error(self):
        out = "foo.tests (unittest.loader._FailedTest) ... ERROR\n\nRan 1 test in 0.0s\n"
        self.assertEqual(oracle.parse_unittest(out), {"tests/foo/tests.py": {"outcome": "error"}})
