"""Documented examples that don't hold: the cheapest proof there is, because the docs are the spec.

pytest --doctest-modules (and --doctest-glob for .md/.rst files in scope) runs once in the test
sandbox; each failing example becomes a candidate whose test runs that one doctest with
doctest.DebugRunner. An unexpected exception is re-raised from the package's own frame, and a
wrong output is an AssertionError in the test, which is what the oracle's reason check wants.
No model is called.
"""
from __future__ import annotations

import configparser
import doctest as std_doctest
import re
from pathlib import Path

from patchwork.hunt import Candidate, Context, NotExecutable, fingerprint, try_once
from patchwork.prove import oracle

MODULE_TEST = '''import doctest
import importlib


def test_doctest():
    mod = importlib.import_module({module!r})
    found = [t for t in doctest.DocTestFinder().find(mod) if t.name == {name!r}]
    assert found, "doctest {name} not found"
    runner = doctest.DebugRunner(optionflags={flags})
    for t in found:
        try:
            runner.run(t, clear_globs=False)
        except doctest.UnexpectedException as e:
            raise e.exc_info[1].with_traceback(e.exc_info[2])
        except doctest.DocTestFailure as e:
            assert e.got == e.example.want, (
                f"{{e.example.source.strip()}}: documented {{e.example.want!r}}, got {{e.got!r}}")
'''

FILE_TEST = '''import doctest
from pathlib import Path


def test_doctest():
    path = Path(__file__).resolve().parents[{up}] / {rel!r}
    try:
        doctest.testfile(str(path), module_relative=False, optionflags={flags}, raise_on_error=True)
    except doctest.UnexpectedException as e:
        raise e.exc_info[1].with_traceback(e.exc_info[2])
    except doctest.DocTestFailure as e:
        assert e.got == e.example.want, (
            f"{{e.example.source.strip()}}: documented {{e.example.want!r}}, got {{e.got!r}}")
'''


def flags(checkout: Path) -> str:
    """The repo's doctest_optionflags as a doctest expression ("0" when none are set)."""
    names: list[str] = []
    for f in ("pytest.ini", "setup.cfg", "tox.ini", "pyproject.toml"):
        try:
            text = (checkout / f).read_text(errors="replace")
        except OSError:
            continue
        m = re.search(r"^\s*doctest_optionflags\s*=\s*(.+?)$", text, re.M)
        if m:
            names = re.findall(r"[A-Z_]+", m.group(1))
            break
    names = [n for n in names if isinstance(getattr(std_doctest, n, None), int)]  # pytest's own NUMBER etc. aren't
    return " | ".join(f"doctest.{n}" for n in names) or "0"


def module_for(path: str, name: str) -> str | None:
    """The import name of `path` that the doctest `name` starts with."""
    parts = list(Path(path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    for i in range(len(parts)):
        mod = ".".join(parts[i:])
        if name == mod or name.startswith(mod + "."):
            return mod
    return None


def hunt(ctx: Context) -> list[Candidate]:
    files = [f for f in ctx.scope if f.endswith((".py", ".md", ".rst")) and not oracle.is_test_code(f)]
    if not files:
        return []
    v = {"cwd": ctx.variant["cwd"], "args": [*ctx.variant["args"], "--doctest-modules",
                                            "--doctest-glob=*.md", "--doctest-glob=*.rst"]}
    runs = oracle.pytest_runs(ctx.image, {}, [oracle.relpath(f, v["cwd"]) for f in files], 1, v)
    fl = flags(ctx.checkout)
    up = len(Path(ctx.test_dir).parts) if ctx.test_dir not in ("", ".") else 0
    out = []
    for node, r in (runs[0] if runs else {}).items():
        if r["outcome"] != "failure":
            continue
        path, _, name = node.partition("::")
        path = str(Path(v["cwd"]) / path) if v["cwd"] else path
        if path.endswith(".py"):
            mod = module_for(path, name)
            if not mod:
                continue
            source = MODULE_TEST.format(module=mod, name=name, flags=fl)
        else:
            source = FILE_TEST.format(up=up, rel=path, flags=fl)
            name = path
        test = f"{ctx.test_dir}/test_pw_doctest.py" if ctx.test_dir else "test_pw_doctest.py"
        results = try_once(ctx, test, source)
        bad = [x for x in results.values() if x["outcome"] == "failure" and not oracle.wrong_reason(x, ())]
        # ponytail: an example that needs names from the repo's doctest_namespace fixture (pandas' np and
        # pd) fails here with a NameError and is dropped; keeping it means running that fixture too
        if not bad:
            continue
        try:
            out.append(Candidate(fingerprint(ctx.repo, name.rsplit(".", 1)[0], name, bad[0].get("exc") or ""),
                                 "doctest", name, source,
                                 {"doctest": name, "file": path, "exc": bad[0].get("exc"), "frame": bad[0].get("frame"),
                                  "output": r.get("text", "")[-1200:]}))
        except NotExecutable:
            continue
    return out
