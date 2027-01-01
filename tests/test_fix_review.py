"""Fix and review logic with fake models and a fake oracle (no Docker)."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from patchwork import fix, hunt, review
from patchwork.env.agent import UsageLimit

SRC = "def mean(xs):\n    return sum(xs) / (len(xs) - 1)\n"
GOOD = "<<<<<<< SEARCH calc/stats.py\n    return sum(xs) / (len(xs) - 1)\n=======\n    return sum(xs) / len(xs)\n>>>>>>> REPLACE\n"


def setup():
    root = Path(tempfile.mkdtemp())
    (root / "calc").mkdir()
    (root / "calc/stats.py").write_text(SRC)
    cand = hunt.Candidate("fp", "pbt", "calc.stats.mean", "def test_m():\n    assert 1\n",
                          {"frame": "calc/stats.py:2", "output": "boom"})
    ctx = hunt.Context("o/r", "img", root, {"cwd": "", "args": []}, ["calc/stats.py"], "tests")
    return root, cand, ctx


class Patches(unittest.TestCase):
    def test_edit_becomes_a_git_diff(self):
        root, _, _ = setup()
        p = fix.to_patch(root, "Here:\n" + GOOD)
        self.assertTrue(p.startswith("diff --git a/calc/stats.py b/calc/stats.py\n--- a/calc/stats.py\n+++ b/calc/stats.py"))
        self.assertIn("+    return sum(xs) / len(xs)", p)

    def test_bad_edits_are_refused(self):
        root, _, _ = setup()
        self.assertIsNone(fix.to_patch(root, "no edits"))
        self.assertIsNone(fix.to_patch(root, GOOD.replace("(len(xs) - 1)", "(len(xs) - 2)", 1)))  # not in file
        self.assertIsNone(fix.to_patch(root, GOOD.replace("calc/stats.py", "tests/test_x.py")))  # test code
        self.assertIsNone(fix.to_patch(root, GOOD.replace("calc/stats.py", "../etc/passwd")))

    def test_localize(self):
        root, cand, ctx = setup()
        self.assertEqual(fix.localize(ctx, cand), ["calc/stats.py"])

    def test_localize_adds_the_files_the_lens_was_reading(self):
        root, cand, ctx = setup()
        (root / "calc/shapes.py").write_text("def shape(x):\n    return x\n")
        cand.evidence["files"] = ["calc/shapes.py", "calc/stats.py"]
        self.assertEqual(fix.localize(ctx, cand), ["calc/stats.py"])  # an issue's files are a search's best guesses
        cand.kind = "lens"  # it failed in stats.py, but the bug was seen in what the lens read
        self.assertEqual(fix.localize(ctx, cand), ["calc/stats.py", "calc/shapes.py"])
        cand.target_qualname, cand.evidence["frame"] = "", "tests/test_x.py:3"
        ctx.scope = ["calc/other.py"]
        self.assertEqual(fix.localize(ctx, cand), ["calc/shapes.py", "calc/stats.py"])


class LongFiles(unittest.TestCase):
    """A file over MAX_SHOWN is shown in part: the code the test is about, wherever it is in the file."""
    CELL = "class {0}Cell:\n    def mask(self):\n        return drop(self.rate)\n\n"

    def long(self, test):
        root, cand, ctx = setup()
        filler = "".join(f"def filler{i}(a):\n    return a + {i}\n\n\n" for i in range(1500))
        text = self.CELL.format("Gru") + filler + self.CELL.format("Lstm") + filler + "def last():\n    return None + 1\n"
        (root / "calc/stats.py").write_text(text)
        cand.target_qualname, cand.check_source, cand.evidence = "", test, {"frame": "tests/test_x.py:3"}
        return root, cand, ctx, text

    def test_the_code_the_test_names_is_shown(self):
        root, cand, ctx, text = self.long("def test_m():\n    assert LstmCell().mask() == 1\n")
        src = fix.sources(ctx, fix.shown(ctx, cand))
        self.assertIn(self.CELL.format("Lstm"), src)
        self.assertNotIn(text, src)
        self.assertLess(len(src), fix.MAX_SHOWN * 1.2)

    def test_the_failing_line_is_shown(self):
        root, cand, ctx, text = self.long("def test_m():\n    assert filler7(1)\n")
        line = text.count("\n")
        cand.evidence["output"] = f"E   TypeError\ncalc/stats.py:{line}: TypeError"
        self.assertIn("def last():\n    return None + 1\n", fix.sources(ctx, fix.shown(ctx, cand)))

    def test_files_share_the_limit(self):
        root, cand, ctx, text = self.long("def test_m():\n    assert LstmCell().mask() == 1\n")
        (root / "calc/other.py").write_text(text)
        (root / "calc/stats.py").write_text(SRC)
        (root / "calc/third.py").write_text(text)
        cand.kind, cand.evidence = "lens", {"files": ["calc/other.py", "calc/stats.py", "calc/third.py"]}
        spans = fix.shown(ctx, cand)
        self.assertEqual(list(spans), cand.evidence["files"])
        size = {f: sum(b - a for a, b in cut) for f, cut in spans.items()}
        self.assertEqual(size["calc/stats.py"], len(SRC))  # whole, and what it leaves goes to the others
        self.assertGreater(size["calc/other.py"], fix.MAX_SHOWN * 0.45)
        self.assertLessEqual(sum(size.values()), fix.MAX_SHOWN)
        self.assertEqual(fix.sources(ctx, spans).count(self.CELL.format("Lstm")), 2)

    def test_a_method_shown_alone_names_its_class(self):
        root, cand, ctx, text = self.long("")
        a = text.index("    def mask", text.index("class LstmCell"))
        src = fix.sources(ctx, {"calc/stats.py": [(a, a + 60)]})
        self.assertIn("in `class LstmCell:`", src)

    def test_a_short_file_is_shown_whole(self):
        root, cand, ctx = setup()
        self.assertEqual(fix.sources(ctx, fix.shown(ctx, cand)), f'<file path="calc/stats.py">\n{SRC}\n</file>')

    def test_lines_repeated_out_of_sight_are_edited_where_they_were_shown(self):
        root, cand, ctx, text = self.long("")
        edit = "<<<<<<< SEARCH calc/stats.py\n        return drop(self.rate)\n=======\n        return drop(self.rate2)\n>>>>>>> REPLACE\n"
        first = "<<<<<<< SEARCH calc/stats.py\nclass GruCell:\n=======\n# longer, so that everything below moves\nclass GruCell:\n>>>>>>> REPLACE\n"
        a = text.index("class LstmCell")
        shown = {"calc/stats.py": [(a, a + len(self.CELL.format("Lstm")))]}
        self.assertIsNone(fix.to_patch(root, edit))  # nothing says which one
        self.assertIsNone(fix.to_patch(root, edit, {"calc/stats.py": [(0, len(text))]}))  # both were shown
        patch = fix.to_patch(root, first + edit, shown)
        after = fix.oracle.overlay(root, [patch])["calc/stats.py"].decode()
        self.assertEqual(after.count("self.rate2"), 1)
        self.assertGreater(after.index("self.rate2"), after.index("class LstmCell"))


class Fixing(unittest.TestCase):
    def test_smallest_proven_fix_wins(self):
        root, cand, ctx = setup()
        replies = iter(["nothing", GOOD, GOOD])
        ctx.llm = lambda *a, **k: next(replies)
        proven = {"verdict": "proven", "fix": fix.to_patch(root, GOOD)}
        with mock.patch.object(fix, "green", return_value=True), \
                mock.patch.object(fix.oracle, "prove", return_value=proven) as prove:
            out = fix.fix(ctx, cand, "TP", "tests/test_pw.py")
        self.assertEqual(out["verdict"], "fixed")
        self.assertEqual(out["rounds"], 1)
        self.assertEqual(prove.call_count, 1)
        self.assertEqual([t["verdict"] for t in out["tried"]], ["unusable", "proven", "same"])

    def test_rounds_carry_the_reason(self):
        root, cand, ctx = setup()
        prompts = []
        ctx.llm = lambda p, **k: prompts.append(p) or GOOD
        with mock.patch.object(fix, "green", return_value=False):
            out = fix.fix(ctx, cand, "TP", "tests/test_pw.py")
        self.assertEqual(out["verdict"], "unfixed")
        self.assertEqual(len(prompts), fix.PATCHES * fix.ROUNDS)
        self.assertIn("the test still fails", prompts[-1])


    def test_a_failed_call_costs_one_reply(self):
        root, cand, ctx = setup()
        replies = iter([RuntimeError("timed out after 600s"), GOOD, GOOD])

        def reply(*a, **k):
            r = next(replies)
            if isinstance(r, Exception):
                raise r
            return r
        ctx.llm = reply
        with mock.patch.object(fix, "green", return_value=True), \
                mock.patch.object(fix.oracle, "prove", return_value={"verdict": "proven", "fix": fix.to_patch(root, GOOD)}):
            self.assertEqual(fix.fix(ctx, cand, "TP", "tests/test_pw.py")["verdict"], "fixed")
        ctx.llm = mock.Mock(side_effect=UsageLimit("resets 5pm"))
        with self.assertRaises(UsageLimit):  # the spent window still stops the run
            fix.fix(ctx, cand, "TP", "tests/test_pw.py")

    def test_a_wrong_doc_is_not_a_bug(self):
        root, cand, ctx = setup()
        (root / "calc/stats.py").write_text(SRC.replace("\n", '\n    """>>> mean([1])\n    2"""\n', 1))
        doc = "<<<<<<< SEARCH calc/stats.py\n    2\"\"\"\n=======\n    1\"\"\"  # so\n>>>>>>> REPLACE\n"
        proven = {"verdict": "proven", "fix": fix.to_patch(root, GOOD)}
        for kind, replies, verdict in (("doctest", [doc] * 3, "docs_only"), ("doctest", [doc, GOOD, doc], "fixed"),
                                       ("lens", [doc] * 3, "fixed")):  # a docstring the code reads is code
            cand.kind, left = kind, iter(replies)
            ctx.llm = lambda *a, **k: next(left)
            with mock.patch.object(fix, "green", return_value=True), \
                    mock.patch.object(fix.oracle, "prove", return_value=proven):
                self.assertEqual(fix.fix(ctx, cand, "TP", "tests/test_pw.py")["verdict"], verdict, (kind, replies))

    def test_a_slow_property_test_is_screened_on_fewer_examples(self):
        from patchwork.hunt import new_file_patch, pbt
        ran = []

        def runs(image, files, targets, n, variant=None):
            ran.append(files["tests/test_pw_x.py"])
            return [{"t": {"outcome": "passed"}}] if b"max_examples=50," in ran[-1] else []
        _, _, ctx = setup()
        with mock.patch.object(fix.oracle, "pytest_runs", runs):
            self.assertTrue(fix.green(ctx, new_file_patch("tests/test_pw_x.py", pbt.PROFILE), "", "tests/test_pw_x.py"))
            self.assertFalse(fix.green(ctx, new_file_patch("tests/test_pw_x.py", "x = 1\n"), "", "tests/test_pw_x.py"))
        self.assertEqual(len(ran), 3)  # a test with nothing to shorten isn't run twice

    def test_same_bug(self):
        _, _, ctx = setup()
        with mock.patch.object(fix, "green", side_effect=lambda c, t, patch, p: patch == "B"):
            self.assertEqual(fix.same_bug(ctx, "TP", "t.py", {"fp1": "A", "fp2": "B"}), "fp2")
            self.assertIsNone(fix.same_bug(ctx, "TP", "t.py", {"fp1": "A"}))


class Nearby(unittest.TestCase):
    """The same mistake near a proven fix: it counts only with a test that fails with the first fix in place."""
    SRC = "def mean(xs):\n    return sum(xs) / (len(xs) - 1)\n\n\ndef rate(xs):\n    return max(xs) / (len(xs) - 1)\n"
    WIDE = GOOD + GOOD.replace("sum(", "max(")
    TEST = "```python\ndef test_rate():\n    assert rate([2]) == 2\n\n\ndef test_fine():\n    assert 1\n```\n"

    def ask(self, replies, failing=("test_rate",), proven=("proven",), near=True):
        root, cand, ctx = setup()
        (root / "calc/stats.py").write_text(self.SRC)
        first = {"verdict": "fixed", "fix_patch": fix.to_patch(root, GOOD)}
        self.prompts, self.proofs, self.runs = [], [], []
        left, verdicts = iter(replies), iter(proven)
        ctx.llm = lambda p, **k: self.prompts.append(p) or next(left)

        def runs(image, files, targets, n, variant=None):
            self.runs.append(files)
            return [{f"{targets[0]}::{t}": {"outcome": "failure" if t in failing else "passed", "text": "E  boom"}
                     for t in ("test_rate", "test_fine")}]

        def prove(image, checkout, test_patch, patch, **k):
            self.proofs.append((test_patch, patch))
            return {"verdict": next(verdicts), "fix": patch,
                    "candidates": ["tests/test_pw_fp.py::test_m"] + ["tests/test_pw_fp_near.py::test_rate"] * near}
        with mock.patch.object(fix.oracle, "pytest_runs", runs), mock.patch.object(fix.oracle, "prove", prove):
            return fix.nearby(ctx, cand, hunt.new_file_patch("tests/test_pw_fp.py", cand.check_source), first)

    def test_a_second_place_with_its_own_failing_test_widens_the_fix(self):
        out = self.ask([self.TEST + self.WIDE])
        self.assertEqual(out["verdict"], "fixed")
        self.assertIn("+    return max(xs) / len(xs)", out["fix_patch"])
        self.assertIn("+    return sum(xs) / len(xs)", out["fix_patch"])
        ran = self.runs[0]  # the new test ran with the first fix in place, not the wider one
        self.assertIn(b"return sum(xs) / len(xs)", ran["calc/stats.py"])
        self.assertIn(b"return max(xs) / (len(xs) - 1)", ran["calc/stats.py"])
        self.assertIn("def test_rate", out["test"])
        self.assertNotIn("test_fine", out["test"])  # only what the first fix leaves failing
        both, _ = self.proofs[0]  # proven on both tests, or the part only the second needs is dropped
        self.assertIn("+def test_m", both)
        self.assertIn("+def test_rate", both)

    def test_nothing_nearby_costs_one_call(self):
        self.assertEqual(self.ask(["NONE: `rate` divides by a count that is never zero."])["verdict"], "none")
        self.assertEqual((len(self.prompts), self.runs, self.proofs), (1, [], []))
        self.assertIn("+    return sum(xs) / len(xs)", self.prompts[0])  # the model sees the first fix

    def test_a_test_the_first_fix_already_passes_shows_nothing_new(self):
        out = self.ask([self.TEST + self.WIDE, "NONE"], failing=())
        self.assertEqual((out["verdict"], self.proofs), ("none", []))
        self.assertIn("did not fail", self.prompts[1])

    def test_a_wider_fix_that_is_not_proven_is_dropped(self):
        out = self.ask([self.TEST + self.WIDE] * fix.NEARBY, proven=["breaks_tests"] * fix.NEARBY)
        self.assertEqual(out["verdict"], "unfixed")
        self.assertIn("breaks_tests", self.prompts[-1])
        out = self.ask([self.TEST + self.WIDE] * fix.NEARBY, proven=["proven"] * fix.NEARBY, near=False)
        self.assertEqual(out["verdict"], "unfixed")  # the new test passes on the original code: not this bug

    def test_unusable_edits_or_no_test_get_another_try(self):
        self.assertEqual(self.ask([self.TEST + self.WIDE.replace("max(", "min("), self.TEST + self.WIDE])["verdict"], "fixed")
        self.assertEqual(self.ask([self.WIDE, self.TEST + self.WIDE])["verdict"], "fixed")


class Review(unittest.TestCase):
    def run_panel(self, verdicts, security=False, refix=None, near={"verdict": "none"}):
        root, cand, ctx = setup()
        cand.evidence["security"] = security
        replies = iter(verdicts)
        self.prompts = []
        ctx.llm = lambda p, **k: self.prompts.append(p) or '{"verdict": "%s", "notes": "n"}' % next(replies)
        fixed = {"verdict": "fixed", "fix_patch": "P"}
        with mock.patch.object(review.fixer, "fix", return_value=refix or fixed) as again, \
                mock.patch.object(review.fixer, "nearby", return_value=near) as self.nearby:
            return review.review(ctx, cand, "TP", "t.py", fixed), again

    def test_both_must_pass(self):
        self.assertEqual(self.run_panel(["PASS", "PASS"])[0]["verdict"], "PASS")
        self.assertEqual(self.run_panel(["PASS", "FAIL"])[0]["verdict"], "FAIL")
        self.assertEqual(self.run_panel(["PASS", "PASS", "FAIL"], security=True)[0]["verdict"], "FAIL")

    def test_one_revise_cycle(self):
        out, again = self.run_panel(["REVISE", "PASS", "PASS", "PASS"])
        self.assertEqual((out["verdict"], out["rounds"]), ("PASS", 2))
        self.assertIn("- n", again.call_args.kwargs["notes"])
        out, _ = self.run_panel(["REVISE", "PASS", "REVISE", "PASS"])
        self.assertEqual(out["verdict"], "FAIL")
        out, _ = self.run_panel(["REVISE", "PASS"], refix={"verdict": "unfixed"})
        self.assertEqual(out["verdict"], "FAIL")

    WIDE = {"verdict": "fixed", "tried": [], "fix_patch": "WIDER", "test": "def test_second():\n    assert 0\n", "output": "boom2"}

    def test_a_wider_fix_needs_both_judges_too(self):
        out, _ = self.run_panel(["PASS"] * 4, near=self.WIDE)
        self.assertEqual((out["verdict"], out["fixed"]["fix_patch"], out["nearby"]["verdict"]), ("PASS", "WIDER", "PASS"))
        for text in ("def test_m", "def test_second", "boom2", "WIDER"):
            self.assertIn(text, self.prompts[-1])

    def test_a_rejected_wider_fix_leaves_the_first_one_passed(self):
        for last in ("FAIL", "REVISE"):
            out, _ = self.run_panel(["PASS", "PASS", "PASS", last], near=self.WIDE)
            self.assertEqual((out["verdict"], out["fixed"]["fix_patch"], out["nearby"]["verdict"]), ("PASS", "P", "FAIL"))
            self.assertEqual(len(out["judges"]), 2)  # the first fix's own

    def test_only_a_passed_fix_is_widened(self):
        self.run_panel(["PASS", "FAIL"])
        self.nearby.assert_not_called()
        out, _ = self.run_panel(["PASS", "PASS"])
        self.assertEqual((out["fixed"]["fix_patch"], out["nearby"]["verdict"], len(self.prompts)), ("P", "none", 2))

    def test_judges_see_how_the_project_is_used(self):
        root, cand, ctx = setup()
        for name, text in {"README.md": "Run `calc FILE`.", "README.docker.md": "docker",
                           "pyproject.toml": '[project.scripts]\ncalc = "calc.cli:main"\n',
                           "calc/cli.py": "from calc.stats import mean\n\n\ndef main():\n    print(mean([1.0]))\n",
                           "tests/test_stats.py": "mean([2])\n"}.items():
            (root / name).parent.mkdir(exist_ok=True)
            (root / name).write_text(text)
        prompts = []
        ctx.llm = lambda p, **k: prompts.append(p) or '{"verdict": "PASS"}'
        with mock.patch.object(review.fixer, "nearby", return_value={"verdict": "none"}):
            review.review(ctx, cand, "TP", "t.py", {"fix_patch": fix.to_patch(root, GOOD)})
        self.assertEqual(len(prompts), 2)
        for p in prompts:
            self.assertIn("Run `calc FILE`.", p)
            self.assertIn("def main():", p)
            self.assertIn("calc/cli.py:5\n", p)      # the call to the function the fix changes
            self.assertNotIn("calc/stats.py:1\n", p)  # not its definition, nor the tests' calls
            self.assertNotIn("tests/test_stats.py", p)

    def test_usage_reads_nothing_outside_the_checkout(self):
        root, _, ctx = setup()
        secret = Path(tempfile.mkdtemp()) / "secret.py"
        secret.write_text("TOKEN = mean(1)\n")
        (root / "README.md").symlink_to(secret)
        (root / "calc/link.py").symlink_to(secret)
        (root / "pyproject.toml").write_text(f'[project.scripts]\nx = "{secret.with_suffix("")}:main"\n')
        self.assertNotIn("TOKEN", review.usage(ctx, fix.to_patch(root, GOOD)))

    def test_unreadable_reply_fails(self):
        root, cand, ctx = setup()
        ctx.llm = lambda *a, **k: "I think it's fine"
        self.assertEqual(review.review(ctx, cand, "TP", "t.py", {"fix_patch": "P"})["verdict"], "FAIL")


if __name__ == "__main__":
    unittest.main()
