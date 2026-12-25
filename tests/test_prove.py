"""Proof oracle logic that needs no Docker: diff splitting, ddmin, linter detection, JUnit and
traceback parsing, the wrong-reason rule and patch overlays. The oracle itself, in its sandbox,
is checked by `bench/prove.py` (the oracle set holds a real bug, a flake and error cases)."""
import base64
import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from patchwork.prove import impact, minimize, oracle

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


    def test_tests_of_one_file_share_a_run(self):
        ids = ["tests/test_x.py::a", "tests/test_x.py::b", "tests/test_y.py::c"]
        self.assertEqual(oracle.batches(ids), [ids])


class Generated(unittest.TestCase):
    """A package that writes Python which doesn't parse or run: the exception surfaces in the test."""
    TB = 'Traceback (most recent call last):\n  File "/work/tests/test_a.py", line 9, in test_a\n    exec(code, {})\n'

    def reason(self, tail):
        exc, frame = oracle.parse_traceback(self.TB + tail)
        return oracle.wrong_reason({"exc": exc, "frame": frame, "generated": oracle.generated(self.TB + tail)}, ())

    def test_broken_generated_code_is_a_reason(self):
        self.assertIsNone(self.reason('  File "<generated>", line 11\n    class User-accountStatus(str):\n'
                                      "              ^\nSyntaxError: invalid syntax\n"))
        self.assertIsNone(self.reason('  File "<string>", line 30, in <module>\n  File "/venv/lib/sa/orm.py", line 5, in f\n'
                                      "    len(x)\nTypeError: object has no len()\n"))

    def test_the_tests_own_mistakes_still_are_not(self):
        for tail in ("TypeError: bad call\n",
                     '  File "<string>", line 4, in __init__\nTypeError: bad argument\n',  # a dataclass
                     '  File "<string>", line 1, in <module>\nModuleNotFoundError: No module named \'x\'\n',
                     '  File "<string>", line 1, in <module>\nNameError: name \'x\' is not defined\n',
                     '  File "<frozen importlib._bootstrap>", line 1, in <module>\nValueError: x\n'):
            self.assertIsNotNone(self.reason(tail), tail)

    def test_a_broken_test_file_is_not(self):
        text = 'Traceback (most recent call last):\n  File "/work/tests/test_a.py", line 3\n    def (\nSyntaxError: x\n'
        self.assertFalse(oracle.generated(text))


class Impact(unittest.TestCase):
    PATCH = "diff --git a/tests/test_new.py b/tests/test_new.py\nnew file mode 100644\n--- /dev/null\n+++ b/tests/test_new.py\n@@ -0,0 +1,1 @@\n+x = 1\n"

    def check(self, suite_out, results):
        """impact.check twice on one image, with the sandbox faked. Returns (last report, scripts run)."""
        impact._suite.clear()
        scripts, runs = [], iter(results * 2)

        def script(image, s, files, ids=(), args=(), timeout=0):
            scripts.append("suite" if s == impact.SUITE else "query")
            return 0, suite_out if s == impact.SUITE else 'PW_IMPACT ["tests/test_old.py::test_a"]\n'
        with mock.patch.object(oracle, "exec_script", script), \
                mock.patch.object(oracle, "pytest_runs", side_effect=lambda *a, **k: [next(runs)]) as ran:
            for _ in range(2):
                rep = impact.check("img", checkout(REAL["files"]), self.PATCH, REAL["fix_patch"])
        return rep, scripts, ran

    def test_the_suite_runs_once_per_image(self):
        db = base64.b64encode(gzip.compress(b"db")).decode()
        rep, scripts, ran = self.check(f"PW_RC=0\n..\nPW_DB {db}\n", [{f"tests/test_{n}.py::t": {"outcome": "passed"} for n in ("new", "old")}])
        self.assertEqual(scripts, ["suite", "query", "query"])
        self.assertEqual((rep["ok"], rep["mode"], rep["impacted"]), (True, "coverage", 2))
        self.assertEqual(ran.call_count, 2)  # nothing failed with the fix, so no run without it

    def test_only_new_failures_break(self):
        t = "tests/test_new.py::t"
        bad, good = {t: {"outcome": "failure"}}, {t: {"outcome": "passed"}}
        self.assertTrue(self.check("", [bad, bad])[0]["ok"])
        rep, scripts, _ = self.check("", [bad, good])
        self.assertEqual((rep["ok"], rep["broken"], rep["mode"]), (False, [t], "test files (suite not measured)"))
        self.assertEqual(scripts, ["suite"])  # an unmeasurable suite isn't tried again either


    def test_a_test_id_that_is_gone_does_not_hide_its_file(self):
        rep, _, ran = self.check("", [{}, {"tests/test_new.py::t": {"outcome": "failure"}}, {}, {}])
        self.assertFalse(rep["ok"])
        self.assertEqual(ran.call_args_list[1].args[2], ["tests/test_new.py"])  # the whole file, not the ids


class ReportedExample(unittest.TestCase):
    """bench/cases/oracle/example-left.json, with the sandbox faked."""
    CASE = json.loads((BENCH / "example-left.json").read_text())
    TEST = "tests/test_pw_fare.py::TestFare::test_never_negative"
    CALL = "reproduce_failure('6.100.0', b'AXic+/=')"

    def prove(self, replayed: str, printed: str = f"adding @{CALL} as a decorator"):
        """prove() where the test passes after the fix and the reported input ends in `replayed`."""
        ran = []

        def runs(image, files, targets, n, variant=None, timeout=0):
            ran.append((files, targets))
            fixed = b"return km\n" in files.get("calc/fares.py", b"")
            red = {"outcome": "failure", "exc": "KeyError", "frame": "calc/fares.py:4", "text": "KeyError: 12345"}
            replay = red | {"exc": replayed, "text": f"km=12345,\n{replayed}: 12345"}
            return [{t if "::" in t else self.TEST: replay if "replay" in t else {"outcome": "passed"} if fixed else red
                     for t in targets}] * n
        with mock.patch.object(oracle, "pytest_runs", runs), \
                mock.patch.object(oracle, "exec_script", lambda *a, **k: (1, printed)), \
                mock.patch.object(impact, "check", return_value={"ok": True}), \
                mock.patch.object(minimize, "lint", return_value={"new": []}):
            return oracle.prove("img", checkout(self.CASE["files"]), self.CASE["test_patch"], self.CASE["fix_patch"],
                                tools_image="img"), ran

    def test_a_fix_that_leaves_the_reported_input_failing_is_rejected(self):
        rep, ran = self.prove("KeyError")
        self.assertEqual(rep["verdict"], "example_still_fails")
        self.assertIn("km=12345", rep["detail"])  # what the next round's model is told
        files, targets = ran[-1]
        replay = next(t for t in targets if t != self.TEST)
        self.assertTrue(replay.endswith("::TestFare::test_never_negative"))
        self.assertIn(f"TestFare.test_never_negative = _pw_h.{self.CALL}(TestFare.test_never_negative)",
                      files[replay.split("::")[0]].decode())

    def test_a_fix_that_covers_the_reported_input_is_proven(self):
        self.assertEqual(self.prove("DidNotReproduce")[0]["verdict"], "proven")

    def test_without_a_replay_code_the_test_alone_decides(self):
        rep, ran = self.prove("KeyError", printed="")
        self.assertEqual(rep["verdict"], "proven")
        self.assertEqual(ran[-1][1], [self.TEST])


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
