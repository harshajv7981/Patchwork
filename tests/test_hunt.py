"""Hunt, dedupe and gateway logic that needs no Docker or model: fake models, a fake sandbox.
The hunters against a real sandbox and model are checked by `bench/hunt.py`."""
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from patchwork import dedupe, hunt, llm
from patchwork.env.agent import UsageLimit
from patchwork.hunt import doctest as hdoctest, llm_lens, pbt, static

TWO = "import pkg\n\n\ndef helper():\n    return 1\n\n\ndef test_a():\n    assert pkg.f(1) == 2\n\n\n" \
      "@mark\ndef test_b():\n    assert pkg.f(2) == 3\n\n\nclass TestC:\n    def test_c(self):\n        assert False\n"


def checkout(files: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp())
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


def ctx(root: Path, reply=None, **kw) -> hunt.Context:
    return hunt.Context("o/r", "img", root, {"cwd": "", "args": []}, ["pkg/core.py"], "tests",
                        llm=reply, **kw)


class Gateway(unittest.TestCase):
    def test_render_fills_once(self):
        text, h = llm.render("hunt_issue", repo="o/r", issue="see {test_dir}", sources="S", test_dir="tests")
        self.assertIn("see {test_dir}", text)  # repo text is not re-substituted
        self.assertIn("saved in\n  `tests`", text)
        self.assertEqual(len(h), 12)

    def test_block_and_json(self):
        self.assertEqual(llm.block("x\n```python\nprint(1)\n```\n"), "print(1)\n")
        self.assertIsNone(llm.block("NO_BUG"))
        # code quoted from the project, or its output, before or after the test file is not the test file
        quote, test = "```python\nyield from f(x)\n```\n", "```python\ndef test_a():\n    pass\n```\n"
        for reply in (quote + "so:\n" + test, test + "The fix:\n" + quote, "```text\nboom\n```\nso:\n" + test):
            self.assertEqual(llm.block(reply), "def test_a():\n    pass\n")
        self.assertEqual(llm.json_reply('Sure:\n```json\n{"a": [1]}\n```'), {"a": [1]})
        self.assertEqual(llm.json_reply('{"duplicate": null} trailing'), {"duplicate": None})

    def test_call_records_cost_and_retries(self):
        replies = iter([{"is_error": True, "result": "API Error: 529 overloaded"},
                        {"result": "hi", "total_cost_usd": 0.25,
                         "usage": {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 3}}])
        before = len(llm.ledger())
        with mock.patch.object(llm.time, "sleep"):
            out = llm.call("p", stage="hunt.pbt", tier="small", fp="x", cli=lambda p, m: next(replies))
        self.assertEqual(out, "hi")
        rec = llm.ledger()[before:]
        self.assertEqual(len(rec), 1)
        self.assertEqual((rec[0]["model"], rec[0]["tokens_in"], rec[0]["cost_usd"]), ("claude-haiku-5-5", 15, 0.25))
        self.assertEqual(llm.costs(rec)["cost_usd"], 0.25)

    def test_call_usage_limit_and_failure(self):
        with self.assertRaises(UsageLimit):
            llm.call("p", stage="s", cli=lambda p, m: {"is_error": True, "result": "Claude usage limit reached"})
        with self.assertRaises(RuntimeError):
            llm.call("p", stage="s", cli=lambda p, m: {"is_error": True, "result": "bad request"})

    def test_a_timed_out_call_gets_one_more_try(self):
        slow = subprocess.TimeoutExpired("claude", 600)
        with mock.patch.object(llm.time, "sleep"):
            cli = mock.Mock(side_effect=[slow, {"result": "hi"}])
            self.assertEqual(llm.call("p", stage="s", cli=cli), "hi")
            cli = mock.Mock(side_effect=[slow] * 3)
            with self.assertRaises(RuntimeError):
                llm.call("p", stage="s", cli=cli)
        self.assertEqual(cli.call_count, 2)


class Candidates(unittest.TestCase):
    def test_must_be_a_test_file(self):
        with self.assertRaises(hunt.NotExecutable):
            hunt.Candidate("fp", "lens", "", "def f(:\n")
        with self.assertRaises(hunt.NotExecutable):
            hunt.Candidate("fp", "lens", "", "x = 1\n")
        hunt.Candidate("fp", "lens", "", "def test_x():\n    pass\n")

    def test_only_keeps_one_test(self):
        one = hunt.only(TWO, "test_b")
        self.assertIn("def test_b", one)
        self.assertIn("@mark", one)
        self.assertIn("def helper", one)
        self.assertNotIn("test_a", one)
        self.assertNotIn("TestC", one)
        self.assertEqual(hunt.tests_in(__import__("ast").parse(hunt.only(TWO, "TestC::test_c"))), ["TestC::test_c"])

    def test_new_file_patch(self):
        p = hunt.new_file_patch("tests/t.py", "a\nb")
        self.assertIn("+++ b/tests/t.py\n@@ -0,0 +1,2 @@\n+a\n+b\n", p)

    def test_qualname_at_and_module(self):
        root = checkout({"src/pkg/core.py": "class A:\n    def m(self):\n        return 1/0\n\n\ndef f():\n    pass\n"})
        self.assertEqual(hunt.qualname_at(root, "src/pkg/core.py:3"), "pkg.core.A.m")
        self.assertEqual(hunt.qualname_at(root, "src/pkg/core.py:7"), "pkg.core.f")
        self.assertEqual(hunt.qualname_at(root, "tests/test_x.py:3"), "")
        self.assertEqual(hunt.module_of("src/pkg/__init__.py"), "pkg")


class Converse(unittest.TestCase):
    def results(self, outcome, frame="pkg/core.py:2", exc="ZeroDivisionError"):
        return {"tests/test_pw_lens_x.py::test_a": {"outcome": outcome, "exc": exc, "frame": frame, "text": "boom"},
                "tests/test_pw_lens_x.py::test_b": {"outcome": "passed"}}

    def test_failing_test_becomes_candidate(self):
        root = checkout({"pkg/core.py": "def f(x):\n    return 1/x\n"})
        c = ctx(root, lambda *a, **k: "```python\n" + TWO + "```")
        with mock.patch.object(hunt, "try_once", return_value=self.results("failure")):
            found = hunt.converse(c, "lens", "prompt", "h", "", "x", {})
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].target_qualname, "pkg.core.f")
        self.assertNotIn("test_b", found[0].check_source)
        self.assertEqual(found[0].evidence["exc"], "ZeroDivisionError")

    def test_errors_get_feedback_then_no_bug(self):
        prompts = []

        def model(prompt, **k):
            prompts.append(prompt)
            return "```python\n" + TWO + "```" if len(prompts) == 1 else "NO_BUG: nothing provable"
        c = ctx(checkout({}), model)
        with mock.patch.object(hunt, "try_once", return_value=self.results("error")) as run:
            self.assertEqual(hunt.converse(c, "lens", "prompt", "h", "", "x", {}), [])
        self.assertEqual(run.call_count, 1)
        self.assertIn("test_a: error", prompts[1])

    def test_unknown_target_is_keyed_by_test(self):
        c = ctx(checkout({}))
        r = {"t.py::test_a": {"outcome": "failure", "exc": "AssertionError", "frame": "tests/t.py:2", "text": ""},
             "t.py::test_b": {"outcome": "failure", "exc": "AssertionError", "frame": "tests/t.py:4", "text": ""}}
        found = hunt.emit(c, "lens", "", TWO, r, {})
        self.assertEqual(len({x.fp for x in found}), 2)

    def test_run_survives_a_crashing_generator(self):
        cand = hunt.Candidate("fp1", "lens", "", "def test_x():\n    pass\n")
        good = mock.Mock(hunt=lambda c: [cand, cand], __name__="good")
        bad = mock.Mock(hunt=mock.Mock(side_effect=OSError("x")), __name__="bad")
        c = ctx(checkout({}))
        self.assertEqual(hunt.run(c, [bad, good]), [cand])
        self.assertIn("bad: OSError: x", c.budget["errors"])
        spent = mock.Mock(hunt=mock.Mock(side_effect=UsageLimit("spent")), __name__="spent")
        with self.assertRaises(UsageLimit):
            hunt.run(c, [spent])


class Generators(unittest.TestCase):
    def test_pbt_targets_and_source(self):
        body = "    y = x\n" * 8
        root = checkout({"pkg/core.py": f"def tiny(x):\n    return x\n\n\ndef big(x):\n    '''Doc.'''\n{body}    return y\n\n\n"
                                        f"class K:\n    def meth(self, x):\n{body.replace('    ', '        ')}        return x\n"})
        tops = pbt.targets(ctx(root), 5)
        self.assertEqual([t[0] for t in tops], ["pkg.core.big", "pkg.core.K.meth"])
        self.assertTrue(pbt.source_of(root / "pkg/core.py", "pkg/core.py", "pkg.core.K.meth").startswith("def meth"))

    def test_pbt_reaches_internal_functions_through_the_public_api(self):
        body = "    y = x\n" * 8
        root = checkout({"pkg/core.py": f"def _inner(x):\n{body}    return y\n\n\ndef api(x):\n    return _inner(x)\n\n\n"
                                        f"class K:\n    def __init__(self, x):\n{body.replace('    ', '        ')}"})
        self.assertEqual([t[0] for t in pbt.targets(ctx(root), 5)], ["pkg.core._inner"])
        self.assertEqual([q for q, _ in pbt.functions(root / "pkg/core.py", "pkg/core.py")], ["pkg.core.api"])
        prompts = []
        pbt.hunt(ctx(root, lambda prompt, **k: prompts.append(prompt) or "NO_BUG"))
        self.assertIn("In this file it is called by: api.", prompts[0])
        self.assertEqual(pbt.reach(root / "pkg/core.py", "pkg/core.py", "pkg.core.api"), "")

    def test_pbt_callers_leave_out_same_named_methods(self):
        root = checkout({"pkg/core.py": "class A:\n    def _f(self):\n        return 1\n\n    def go(self):\n        return self._f()\n\n\n"
                                        "class B:\n    def _f(self):\n        return 2\n"})
        self.assertIn("called by: A.go.", pbt.reach(root / "pkg/core.py", "pkg/core.py", "pkg.core.A._f"))

    def test_pbt_shows_a_long_function_whole(self):
        root = checkout({"pkg/core.py": f'def api(x):\n    """{"d" * 25_000}"""\n    return x + 1 + 2 + 3 + 1234\n'})
        prompts = []
        pbt.hunt(ctx(root, lambda prompt, **k: prompts.append(prompt) or "NO_BUG"))
        self.assertIn("+ 1234", prompts[0])

    def test_lens_reads_whole_files(self):
        meth = "    @deco\n    def m{}(self):\n        return 1\n\n"
        text = "import os\n\n\nclass K(Base):\n" + "".join(meth.format(i) for i in range(40)) + "x = '" + "y" * 900 + "'\n"
        root = checkout({"pkg/core.py": text, "pkg/b.py": "B = 1\n"})
        parts = llm_lens.chunks(text, 400)
        kept = [p.split("\n", 1)[1] if p.startswith("# ... continued") else p for p in parts]
        self.assertEqual("".join(kept), text)
        self.assertTrue(kept[1].startswith("    @deco\n    def m"))
        line = text[:len(kept[0])].count("\n") + 1
        self.assertTrue(parts[1].startswith(f"# ... continued from line {line}, in `class K(Base):`\n"))
        self.assertEqual(llm_lens.chunks("", 400), [""])
        after = llm_lens.chunks("class K:\n    x = 1\n\n\ndef outer():\n" + "    a = 1\n" * 40, 200)
        self.assertNotIn("class K", after[-1])
        both = llm_lens.batches(root, ["pkg/core.py", "pkg/b.py"], 2000)
        self.assertIn("B = 1", both[-1])
        self.assertIn("def m39(self)", "".join(both))

    def test_two_bugs_seen_by_one_assert_helper_stay_apart(self):
        root = checkout({"pkg/_testing.py": "def assert_equal(a, b):\n    raise AssertionError\n", "pkg/core.py": "A = 1\n"})
        source = "def test_a():\n    assert 0\n\n\ndef test_b():\n    assert 0\n"
        failed = {"outcome": "failure", "exc": "AssertionError", "frame": "pkg/_testing.py:2"}
        found = hunt.emit(ctx(root), "lens", "", source, {f"tests/t.py::{t}": failed for t in ("test_a", "test_b")}, {})
        self.assertEqual(len({c.fp for c in found}), 2)
        self.assertEqual(hunt.emit(ctx(root), "pbt", "pkg.core.f", source, {"tests/t.py::test_a": failed}, {})[0].target_qualname,
                         "pkg.core.f")

    def test_lens_reads_on_past_the_bugs_it_found(self):
        reply = "```python\ndef test_empty():\n    assert 0  # {}\n```"

        def lens(replies, files=1, frame=None, looks=0):
            """The candidates and prompts of a hunt whose model gives `replies` in turn; an exception is raised."""
            root = checkout({f"{n}.py": "#" * 19_900 for n in "abcdefgh"[:files]})
            prompts, replies = [], iter(replies)

            def llm(prompt, **k):
                prompts.append(prompt)
                r = next(replies)
                if isinstance(r, Exception):
                    raise r
                return r
            c = ctx(root, llm)
            c.scope = [f"{n}.py" for n in "abcdefgh"[:files]]
            with mock.patch.object(llm_lens, "LOOKS", looks), mock.patch.object(hunt, "try_once", lambda c, path, src: {
                    f"{path}::test_empty": {"outcome": "failure", "exc": "AssertionError", "frame": frame or f"{path}:2"}}):
                return hunt.run(c, [llm_lens]), prompts, c.budget.get("errors", [])

        def shape(got):
            return [len(x) for x in got]

        # two pieces, three reads each, one test name: six bugs, every piece's first read before any second
        found, prompts, _ = lens([reply.format(n) for n in ("a1", "b1", "a2", "b2", "a3", "b3")], files=2)
        self.assertEqual([re.search(r"# (..)", c.check_source)[1] for c in found], ["a1", "b1", "a2", "b2", "a3", "b3"])
        self.assertNotIn("# a1", prompts[1])
        # a later read is told every bug found so far in its own piece, and only those
        self.assertTrue(prompts[4].startswith(prompts[0]))
        self.assertEqual([n for n in ("a1", "a2", "b1", "b2") if f"# {n}" in prompts[4]], ["a1", "a2"])
        # a first read that finds nothing gets one more, the same one; nothing twice ends it
        found, prompts, _ = lens(["NO_BUG", reply, "NO_BUG"])
        self.assertEqual((len(found), len(prompts), prompts[0] == prompts[1]), (1, 3, True))
        self.assertEqual(shape(lens(["NO_BUG", "NO_BUG"])), [0, 2, 0])
        # a later read that finds nothing, or only a known bug, ends it; one that crashes keeps the rest
        self.assertEqual(shape(lens([reply, "NO_BUG"])), [1, 2, 0])
        self.assertEqual(shape(lens([reply] * 9, frame="pkg.py:1")), [1, 2, 0])
        self.assertEqual(shape(lens([reply, OSError("docker is gone")])), [1, 2, 1])
        # many bugs in one piece don't stop the reads of another
        self.assertEqual(shape(lens([reply] * 24, files=8)), [24, 24, 0])
        # a small scope with few bugs is read on, the pieces that had stopped too, up to LOOKS reads in all
        self.assertEqual(shape(lens(["NO_BUG"] * 12, looks=12)), [0, 12, 0])
        found, prompts, _ = lens(["NO_BUG", reply.format("b1")] + ["NO_BUG"] * 10, files=2, looks=12)
        self.assertEqual((len(found), len(prompts)), (1, 12))
        self.assertEqual((prompts[10], "# b1" in prompts[11]), (prompts[0], True))  # still told what its piece gave
        # ... or until it has ENOUGH; the same bug again doesn't count
        self.assertEqual(shape(lens([reply] * 6, looks=12)), [6, 6, 0])
        self.assertEqual(shape(lens([reply] * 12, frame="pkg.py:1", looks=12)), [1, 12, 0])
        # a scope the normal reads cover LOOKS times gets none
        self.assertEqual(shape(lens(["NO_BUG"] * 16, files=8, looks=12)), [0, 16, 0])

    def test_pbt_shape(self):
        text = "Falsifying example: test_p(\n    xs=[0, ''],\n    n=3,\n)\n"
        self.assertEqual(pbt.shape({"t": {"text": text}}), "xs:list[int|str],n:int")

    def test_doctest_flags_and_module(self):
        root = checkout({"setup.cfg": "[tool:pytest]\ndoctest_optionflags = ELLIPSIS NUMBER\n"})
        self.assertEqual(hdoctest.flags(root), "doctest.ELLIPSIS")
        self.assertEqual(hdoctest.flags(checkout({})), "0")
        self.assertEqual(hdoctest.module_for("src/pkg/core.py", "pkg.core.f"), "pkg.core")

    def test_doctest_drops_what_the_oracle_would_reject(self):
        run = [{"pkg/core.py::pkg.core.f": {"outcome": "failure", "exc": "", "frame": "pkg/core.py:3", "text": ""}}]
        for exc, n in (("NameError", 0), ("SyntaxError", 0), ("AssertionError", 1)):
            alone = {"t::test_doctest": {"outcome": "failure", "exc": exc, "frame": "tests/test_pw_doctest.py:14"}}
            with mock.patch.object(hdoctest.oracle, "pytest_runs", return_value=run), \
                    mock.patch.object(hdoctest, "try_once", return_value=alone):
                self.assertEqual(len(hdoctest.hunt(ctx(checkout({"pkg/core.py": ""})))), n, exc)

    def test_taint_rule(self):
        self.assertIsNone(static.taint_rule({}))
        rule = static.taint_rule({"sources": [{"function": "pkg.io.load", "param": "path"},
                                              {"function": "x; rm -rf", "param": "p"}], "sinks": ["evil(", "yaml.load"]})
        self.assertIn("regex: ^(load)$", rule)
        self.assertIn("focus-metavariable: $P", rule)
        self.assertNotIn("rm -rf", rule)
        self.assertNotIn("evil", rule)

    def test_a_broken_semgrep_is_reported_not_taken_for_no_alarms(self):
        hit = {"check_id": "r", "path": "pkg/core.py", "start": {"line": 1}, "extra": {}}
        def errors(code, out, err="", installed=True):
            c = ctx(checkout({"pkg/core.py": "x = 1\n"}))
            done = SimpleNamespace(returncode=code, stdout=out, stderr=err)
            with mock.patch.object(static.shutil, "which", lambda name: name == "semgrep" and installed), \
                    mock.patch.object(static.subprocess, "run", return_value=done), \
                    mock.patch.object(static, "mine", return_value={}):
                return len(static.alarms(c)), c.budget.get("errors", [])
        self.assertEqual(errors(0, json.dumps({"results": [hit]})), (1, []))
        self.assertEqual(errors(0, json.dumps({"results": []})), (0, []))
        # a wiped install, no network for the rules, a rule set that doesn't exist, and no semgrep at all
        self.assertEqual(errors(1, "", "Traceback\nModuleNotFoundError: No module named 'x'\n"),
                         (0, ["semgrep: exit 1: ModuleNotFoundError: No module named 'x'"]))
        self.assertEqual(errors(2, ""), (0, ["semgrep: exit 2: "]))
        self.assertEqual(errors(7, json.dumps({"results": [], "errors": [{"message": "HTTP 404"}]})),
                         (0, ["semgrep: exit 7: HTTP 404"]))
        self.assertEqual(errors(0, "", installed=False), (0, ["semgrep: not installed"]))


class Dedupe(unittest.TestCase):
    cand = hunt.Candidate("fp1", "pbt", "pkg.core.parse", "def test_x():\n    pass\n", {"exc": "ValueError"})

    def test_seen_skips_search(self):
        with mock.patch.object(dedupe, "gh") as gh:
            self.assertEqual(dedupe.check("o/r", self.cand, {"fp1"})["verdict"], "seen")
        gh.assert_not_called()

    def test_judge_picks_a_hit(self):
        items = {"items": [{"html_url": "https://github.com/o/r/issues/7", "title": "parse fails", "body": "", "state": "open"}]}
        with mock.patch.object(dedupe, "gh", return_value=items) as gh:
            out = dedupe.check("o/r", self.cand, set(), llm=lambda *a, **k: '{"duplicate": 0}')
        self.assertEqual(out, {"verdict": "duplicate", "match": "https://github.com/o/r/issues/7", "hits": 1})
        self.assertIn("repo:o/r is:issue parse ValueError", gh.call_args_list[0].kwargs["q"])
        with mock.patch.object(dedupe, "gh", return_value=items):
            self.assertEqual(dedupe.check("o/r", self.cand, set(), llm=lambda *a, **k: "{}")["verdict"], "new")

    def test_a_bug_without_a_function_name_is_still_searched(self):
        cand = hunt.Candidate("fp2", "lens", "", "def test_x():\n    pass\n", {"exc": "AssertionError"})
        with mock.patch.object(dedupe, "gh", return_value={"items": []}) as gh:
            out = dedupe.check("o/r", cand, set(), llm=lambda *a, **k: '{"searches": ["repo:x/y enum quote"]}')
            self.assertEqual(out["verdict"], "new")
            self.assertEqual(gh.call_args_list[0].kwargs["q"], "repo:o/r is:issue repo x y enum quote")
            gh.reset_mock()
            self.assertEqual(dedupe.check("o/r", cand, set(), llm=lambda *a, **k: "sorry")["verdict"], "unsearched")
        gh.assert_not_called()

    def test_a_failed_search_is_never_new(self):
        with mock.patch.object(dedupe, "gh", side_effect=RuntimeError("rate limited")):
            self.assertEqual(dedupe.check("o/r", self.cand, set(), llm=lambda *a, **k: "{}")["verdict"], "unsearched")

    def test_one_missed_match_or_unreadable_reply_is_not_new(self):
        items = {"items": [{"html_url": "https://github.com/o/r/issues/7", "title": "parse fails", "body": "", "state": "open"}]}
        for last, verdict in (('{"duplicate": 0}', "duplicate"), ("I think so", "unsearched")):
            replies = iter(["{}", '{"duplicate": null}', last])  # the searches, then the judge twice
            with mock.patch.object(dedupe, "gh", return_value=items):
                self.assertEqual(dedupe.check("o/r", self.cand, set(), llm=lambda *a, **k: next(replies))["verdict"], verdict)

    def test_a_fix_the_audited_code_already_has_is_no_duplicate(self):
        def gh(path, **params):
            if path == "search/issues":
                return {"items": [{"html_url": f"https://github.com/o/r/{n}", "title": n, "body": "", "state": "closed"}
                                  for n in ("pull/1", "issues/2", "issues/3")]}
            if path == "graphql":  # issue 2 was closed by PR 1; issue 3 was closed by hand
                pr = {"mergeCommit": {"oid": "abc"}}
                return {"data": {"resource": {
                    "pull/1": {"state": "MERGED", **pr},
                    "issues/2": {"state": "CLOSED", "timelineItems": {"nodes": [{"closer": pr}]}},
                    "issues/3": {"state": "CLOSED", "timelineItems": {"nodes": [{"closer": None}]}},
                }[params["url"].split("/r/")[1]]}}
            return {"behind_by": 0 if path == "repos/o/r/compare/abc...after" else 1}

        first = lambda *a, **k: '{"duplicate": 0}'  # always calls the first result it is shown a match
        with mock.patch.object(dedupe, "gh", side_effect=gh):
            check = lambda head: dedupe.check("o/r", self.cand, set(), head=head, llm=first)["match"]
            self.assertEqual(check("after"), "https://github.com/o/r/issues/3")  # turned down by hand: still known
            self.assertEqual(check("before"), "https://github.com/o/r/pull/1")  # fixed since the audited commit

    def test_bench_mode_never_searches(self):
        with mock.patch.object(dedupe, "gh") as gh:
            self.assertEqual(dedupe.check("o/r", self.cand, set(), search=False)["verdict"], "new")
        gh.assert_not_called()


if __name__ == "__main__":
    unittest.main()
