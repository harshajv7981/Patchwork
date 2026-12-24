"""Env layer logic that needs no Docker: recipe resolution, output parsing, fixups, the agent's
reply parsing and the EnvFailed TTL. The sandbox itself is checked by `bench/env.py --v2`."""
import tempfile
import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from patchwork import env
from patchwork.env import agent, cache, recipe


def checkout(files: dict[str, str]) -> Path:
    root = Path(tempfile.mkdtemp())
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


class Recipe(unittest.TestCase):
    def test_extras_groups_and_python(self):
        r = recipe.resolve(checkout({
            "pyproject.toml": '[project]\nname="x"\nrequires-python=">=3.13"\n'
                              '[project.optional-dependencies]\ntest=["pytest"]\ndocs=["sphinx"]\n'
                              '[dependency-groups]\ndev=["ruff"]\n[tool.pytest.ini_options]\nasyncio_mode="auto"\n',
            "requirements-dev.txt": "hypothesis\n", "requirements-docs.txt": "sphinx\n",
            ".github/workflows/ci.yml": "run: |\n  sudo apt-get install -y libgeos-dev\n  pip install -e .[test] ${{ x }}\n  pip install flag-gems-cpp-__VENDOR__\n"
                                         "  python -m pip install --upgrade tox\n"}))
        self.assertEqual(r.python, "3.13")
        names = [s.name for s in r.steps]
        self.assertEqual(names, ["apt", "project", "group dev", "requirements requirements-dev.txt", "ci pip", "pytest"])
        self.assertIn("libgeos-dev", r.steps[0].alternatives[0])
        self.assertTrue(r.steps[0].root)
        self.assertEqual(r.steps[1].alternatives[0], "uv pip install -e '.[test]'")
        self.assertEqual(r.steps[4].alternatives, ["uv pip install tox"])  # ${{ }} line skipped
        self.assertIn("pytest-asyncio", r.steps[-1].alternatives[0])

    def test_extras_the_tests_import_are_installed(self):
        r = recipe.resolve(checkout({
            "pyproject.toml": '[project]\nname="x"\n[project.optional-dependencies]\ntest=["pytest"]\n'
                              'geo=["GeoAlchemy2 >= 0.17"]\nmodels=["sqlmodel[x]>=0.0.22"]\ndocs=["sphinx"]\n',
            "tests/test_a.py": "from geoalchemy2 import Geometry\n",
            "tests/gen/test_b.py": 'WANT = """\n    from sqlmodel import Field\n"""\n'}))  # exec'd by the test
        self.assertEqual(r.steps[0].alternatives[:3], ["uv pip install -e '.[test,geo,models]'",
                                                       "uv pip install -e '.[test]'", "uv pip install -e ."])

    def test_uv_lock_and_pin(self):
        r = recipe.resolve(checkout({"pyproject.toml": '[project]\nname="x"\n', "uv.lock": "", ".python-version": "3.11.4\n"}))
        self.assertEqual(r.python, "3.11")
        self.assertEqual(r.steps[0].name, "uv sync")
        self.assertFalse(r.steps[0].optional)

    def test_hash_follows_dependency_files(self):
        a = recipe.resolve(checkout({"requirements.txt": "requests\n"}))
        b = recipe.resolve(checkout({"requirements.txt": "requests==2.0\n"}))
        self.assertNotEqual(a.hash, b.hash)
        self.assertEqual(a.python, "3.12")

    def test_setup_py_python_requires(self):
        r = recipe.resolve(checkout({"setup.py": "setup(python_requires='<3.12')\n"}))
        self.assertEqual(r.python, "3.11")


class Verify(unittest.TestCase):
    JUNIT = '<testsuites><testsuite tests="3" failures="0" errors="0" skipped="1"/></testsuites>'

    def test_ok(self):
        v = env.parse_verify(f"PW_COLLECT_RC=0\ntests/test_a.py: 3\n\nPW_RUN_RC=0\n..s\nPW_JUNIT\n{self.JUNIT}")
        self.assertTrue(v["ok"])
        self.assertEqual((v["collected"], v["passed"], v["skipped"]), (3, 2, 1))

    def test_collection_error(self):
        v = env.parse_verify("PW_COLLECT_RC=2\nERROR tests/test_a.py\n1 error during collection\n"
                             "PW_RUN_RC=2\nE\nPW_JUNIT\n")
        self.assertFalse(v["ok"])
        self.assertEqual(v["collected"], 0)

    def test_all_skipped_is_ok_but_flagged(self):
        junit = '<testsuite tests="2" failures="0" errors="0" skipped="2"/>'
        v = env.parse_verify(f"PW_COLLECT_RC=0\n2 tests collected\nPW_RUN_RC=0\nss\nPW_JUNIT\n{junit}")
        self.assertTrue(v["ok"] and v["all_skipped"])  # Phase 0 counted these, so the gate does too

    def test_fixups(self):
        root = checkout({"src/mypkg/__init__.py": ""})
        out = "E   ModuleNotFoundError: No module named 'mypkg'\nE   ModuleNotFoundError: No module named 'yaml'"
        self.assertEqual(env.fixup(out, root, set()), "pyyaml")
        self.assertEqual(env.fixup(out, root, {"pyyaml"}), None)
        self.assertEqual(env.fixup("fixture 'mocker' not found", root, set()), "pytest-mock")
        self.assertEqual(env.fixup("No module named 'foo_bar.baz'", root, set()), "foo-bar")


class Agent(unittest.TestCase):
    def test_command(self):
        self.assertEqual(agent.command("Try this:\n```bash\nuv pip install numpy\n```\n"), "uv pip install numpy")
        self.assertIsNone(agent.command("GIVEUP"))
        self.assertEqual(agent.command("uv pip install x"), "uv pip install x")
        markup = ('<invoke name="bash">\n<parameter name="command">cd /work && ls</parameter>\n</invoke>\n\n'
                  '<invoke name="bash">\n<parameter name="command">git status</parameter>\n</invoke>')
        self.assertEqual(agent.command(markup), "cd /work && ls")

    def test_rollback_and_stop(self):
        """A failing command keeps the old image; the loop stops once the test passes."""
        rec = recipe.Recipe(python="3.12")
        replies = iter(["```bash\nbad\n```", "```bash\ngood\n```", "```bash\nnever\n```"])
        seen = []

        def step(image, cmd, root):
            seen.append((image, cmd))
            return (cmd == "good", "", image + "+" + cmd)

        orig = agent.tracked_changed
        agent.tracked_changed = lambda image: False
        try:
            image, history, v = agent.run("o/r", checkout({"x.py": ""}), rec, "img", {"out": "fail", "test_file": "t.py"},
                                          propose=lambda p: next(replies), step=step,
                                          verify=lambda img: {"ok": img == "img+good", "out": ""})
        finally:
            agent.tracked_changed = orig
        self.assertEqual(seen, [("img", "bad"), ("img", "good")])
        self.assertEqual(image, "img+good")
        self.assertTrue(v["ok"])
        self.assertEqual([h["ok"] for h in history], [False, True])

    def test_model_timeout_keeps_the_build(self):
        """A model call that times out ends the agent with the recipe image, not a crashed build."""
        def slow(prompt):
            raise subprocess.TimeoutExpired("claude", 300)
        image, history, v = agent.run("o/r", checkout({"x.py": ""}), recipe.Recipe(python="3.12"), "img",
                                      {"ok": False, "out": "fail", "test_file": "t.py"}, propose=slow,
                                      step=lambda *a: (True, "", "x"), verify=lambda img: {"ok": True})
        self.assertEqual(image, "img")
        self.assertFalse(v["ok"])
        self.assertEqual(history[-1]["stopped"], "error")


class FailTTL(unittest.TestCase):
    def test_ttl(self):
        now = datetime(2026, 12, 12, tzinfo=timezone.utc)
        e = {"type": "EnvFailed", "ts": (now - timedelta(days=3)).isoformat(),
             "data": {"repo": "o/r", "recipe_hash": "h", "ttl_days": 14}}
        self.assertTrue(cache.failed_recently([e], "o/r", "h", now))
        self.assertFalse(cache.failed_recently([e], "o/r", "other", now))
        self.assertFalse(cache.failed_recently([e], "o/r", "h", now + timedelta(days=12)))
        built = {"type": "EnvBuilt", "ts": now.isoformat(), "data": {"repo": "o/r", "recipe_hash": "h"}}
        self.assertFalse(cache.failed_recently([e, built], "o/r", "h", now))


class RegistryCache(unittest.TestCase):
    """lookup/store against a fake `docker`: a failed or timed-out registry call is a miss, and
    the registry name is untagged again so removing the local tag frees the disk."""
    def fake(self, fail=(), timeout=()):
        calls = []

        def docker(*args, timeout=None, input=None):
            calls.append(args)
            if args[0] in timeouts:
                raise subprocess.TimeoutExpired(args, 1)
            code = 1 if args[0] in fail else 0
            return subprocess.CompletedProcess(args, code, b"", b"denied" if code else b"")
        timeouts = timeout
        return calls, docker

    def test_registry(self):
        import os
        from unittest import mock
        tag, remote = "pw-env:abc", "ghcr.io/o/pw-env:abc"
        with mock.patch.dict(os.environ, {"PW_ENV_REGISTRY": "ghcr.io/o/pw-env"}):
            calls, fake = self.fake(fail={"image"})  # not in the local store
            with mock.patch.object(cache.sandbox, "docker", fake):
                self.assertEqual(cache.lookup(tag), "registry")
                self.assertIn(("rmi", remote), calls)
            for kind in ({"fail": {"push"}}, {"timeout": {"push"}}):
                calls, fake = self.fake(**kind)
                with mock.patch.object(cache.sandbox, "docker", fake):
                    self.assertFalse(cache.store("img", tag, {}))
                    self.assertEqual(calls[-1], ("rmi", remote))
            calls, fake = self.fake(fail={"image"}, timeout={"pull"})
            with mock.patch.object(cache.sandbox, "docker", fake):
                self.assertIsNone(cache.lookup(tag))
        calls, fake = self.fake()
        with mock.patch.dict(os.environ, {"PW_ENV_REGISTRY": ""}), mock.patch.object(cache.sandbox, "docker", fake):
            self.assertIsNone(cache.store("img", tag, {}))
            self.assertFalse(any(c[0] == "push" for c in calls))


class Variants(unittest.TestCase):
    def test_cwds(self):
        cwds = lambda sub, f: list(dict.fromkeys(v["cwd"] for v in env.variants(sub, f)))
        self.assertEqual(cwds("", "datastore/tests/test_x.py"), ["", "datastore"])
        self.assertEqual(cwds("api", "api/tests/unit/x.py"), ["", "api"])
        self.assertEqual(cwds("", "tests/x.py"), [""])


if __name__ == "__main__":
    unittest.main()
