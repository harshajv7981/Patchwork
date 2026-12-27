"""The security lane: static alarms, triaged by the model into proof-of-concept tests.

1. Alarms. Semgrep's p/python rules and CodeQL's python-security-extended suite (each when its
   CLI is installed), run on the host over the checkout: they read files and execute nothing.
2. IRIS-style specs (Li et al. 2025). The model reads the scope's public entry points and names
   which of their parameters carry attacker-controlled input (sources) and which calls are
   dangerous sinks. Those become a Semgrep taint rule, so a flow from a real entry point to a
   sink is an alarm even where the stock rules see nothing.
3. Triage. Each alarm in scope (taint flows first, then CodeQL, then Semgrep errors and warnings,
   at most ctx.budget["alarms"]) goes to the model with its code and references/security-sinks.md.
   The model replies NO_BUG, or a PoC test that fails while the flaw is there: a marker file
   written outside the temp root, a pickle payload that runs, a monkeypatched fetch of a URL that
   should have been refused. The test sandbox has no network, so a PoC can't reach anything.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from patchwork.hunt import Candidate, Context, converse, qualname_at
from patchwork.hunt.pbt import functions
from patchwork.prove import oracle

SINKS_DOC = Path(__file__).resolve().parents[3] / ".claude/skills/patchwork-bot/references/security-sinks.md"
DEFAULT_SINKS = ["os.system", "os.popen", "subprocess.call", "subprocess.run", "subprocess.Popen",
                 "subprocess.check_output", "subprocess.check_call", "eval", "exec", "pickle.load",
                 "pickle.loads", "yaml.load", "marshal.loads", "shelve.open", "torch.load", "numpy.load",
                 "tarfile.open", "zipfile.ZipFile", "shutil.unpack_archive", "open", "os.remove",
                 "shutil.copy", "shutil.rmtree", "requests.get", "requests.post", "urllib.request.urlopen",
                 "httpx.get", "xml.etree.ElementTree.parse", "xml.etree.ElementTree.fromstring", "jinja2.Template"]
NAME = re.compile(r"^[A-Za-z_][\w.]*$")
TIMEOUT = 1800


def semgrep(checkout: Path, files: list[str], configs: list[str], errors: list[str]) -> list[dict]:
    """The alarms. A scan that didn't run adds its reason to `errors`, so it can't pass for a clean one."""
    if not files:
        return []
    if not shutil.which("semgrep"):
        errors.append("semgrep: not installed")
        return []
    r = subprocess.run(["semgrep", "scan", "--json", "--metrics=off", "--quiet", "--timeout", "30",
                        *[a for c in configs for a in ("--config", c)], *files],
                       cwd=checkout, capture_output=True, text=True, timeout=TIMEOUT)
    try:
        data = json.loads(r.stdout)
    except ValueError:
        data = {}
    if r.returncode or not data:  # findings alone leave the exit code at 0
        why = [e.get("message", "") for e in data.get("errors", [])] or r.stderr.strip().splitlines()[-1:] or [""]
        errors.append(f"semgrep: exit {r.returncode}: {why[0]}"[:300])
    return [{"tool": "iris" if x["check_id"].endswith("pw-iris-taint") else "semgrep", "rule": x["check_id"],
             "file": x["path"], "line": x["start"]["line"], "severity": x["extra"].get("severity", ""),
             "message": x["extra"].get("message", "")[:500]} for x in data.get("results", [])]


def codeql(checkout: Path) -> list[dict]:
    if not shutil.which("codeql"):
        return []
    work = Path(tempfile.mkdtemp(prefix="pw-codeql-"))
    try:
        db, sarif = work / "db", work / "out.sarif"
        if subprocess.run(["codeql", "database", "create", str(db), "--language=python", "--build-mode=none",
                           f"--source-root={checkout}", "--overwrite"], capture_output=True, timeout=TIMEOUT).returncode:
            return []
        subprocess.run(["codeql", "database", "analyze", str(db), "--download",
                        "codeql/python-queries:codeql-suites/python-security-extended.qls",
                        "--format=sarif-latest", f"--output={sarif}"], capture_output=True, timeout=TIMEOUT)
        if not sarif.exists():
            return []
        out = []
        for run in json.loads(sarif.read_text()).get("runs", []):
            for x in run.get("results", []):
                loc = x["locations"][0]["physicalLocation"]
                out.append({"tool": "codeql", "rule": x.get("ruleId", ""), "file": loc["artifactLocation"]["uri"],
                            "line": loc.get("region", {}).get("startLine", 0), "severity": x.get("level", ""),
                            "message": x.get("message", {}).get("text", "")[:500]})
        return out
    except (subprocess.TimeoutExpired, OSError, ValueError, KeyError):
        return []
    finally:
        shutil.rmtree(work, ignore_errors=True)


def taint_rule(spec: dict) -> str | None:
    """A Semgrep taint rule from a mined spec: {"sources": [{"function", "param"}], "sinks": [names]}."""
    funcs = sorted({s["function"].rsplit(".", 1)[-1] for s in spec.get("sources", [])
                    if NAME.match(str(s.get("function", ""))) and NAME.match(str(s.get("param", "")))})
    params = sorted({s["param"] for s in spec.get("sources", []) if NAME.match(str(s.get("param", "")))})
    sinks = sorted({s for s in [*spec.get("sinks", []), *DEFAULT_SINKS] if isinstance(s, str) and NAME.match(s)})
    if not funcs or not params:
        return None
    # ponytail: function and parameter regexes are matched independently, so f(a) and g(b) as sources
    # also make g(a) one; the triage step reads the code and drops what isn't real.
    either = "\n".join(f"        - pattern: {s}(...)" for s in sinks)
    return f"""rules:
  - id: pw-iris-taint
    mode: taint
    languages: [python]
    severity: WARNING
    message: input to a public entry point reaches a dangerous call
    pattern-sources:
      - patterns:
          - pattern-inside: |
              def $FUNC(..., $P, ...):
                ...
          - metavariable-regex:
              metavariable: $FUNC
              regex: ^({'|'.join(funcs)})$
          - metavariable-regex:
              metavariable: $P
              regex: ^({'|'.join(params)})$
          - focus-metavariable: $P
    pattern-sinks:
      - pattern-either:
{either}
"""


def entry_points(ctx: Context) -> str:
    lines = []
    for rel in ctx.scope:
        if rel.endswith(".py") and not oracle.is_test_code(rel) and (ctx.checkout / rel).is_file():
            for qual, node in functions(ctx.checkout / rel, rel):
                args = [a.arg for a in node.args.args + node.args.kwonlyargs if a.arg not in ("self", "cls")]
                lines.append(f"{qual}({', '.join(args)})  # {rel}:{node.lineno}")
    return "\n".join(lines[:300])


def mine(ctx: Context) -> dict:
    from patchwork import llm
    eps = entry_points(ctx)
    if not eps:
        return {}
    prompt, h = llm.render("hunt_iris", repo=ctx.repo, entry_points=eps)
    spec = llm.json_reply(llm.ask(ctx.llm, prompt, stage="hunt.static.spec", tier="large", fp=ctx.repo,
                                  prompt_name="hunt_iris", prompt_hash=h)) or {}
    return spec if isinstance(spec, dict) else {}


def context(checkout: Path, alarm: dict, around: int = 40) -> str:
    try:
        lines = (checkout / alarm["file"]).read_text(errors="replace").splitlines()
    except OSError:
        return ""
    a, b = max(alarm["line"] - around, 0), min(alarm["line"] + around, len(lines))
    return "\n".join(f"{i + 1:5d}  {lines[i]}" for i in range(a, b))


def alarms(ctx: Context) -> list[dict]:
    files = [f for f in ctx.scope if f.endswith(".py") and not oracle.is_test_code(f) and (ctx.checkout / f).is_file()]
    errors = ctx.budget.setdefault("errors", [])
    found = codeql(ctx.checkout) + semgrep(ctx.checkout, files, ["p/python"], errors)
    spec = mine(ctx)
    rule = taint_rule(spec)
    if rule:
        tmp = Path(tempfile.mkdtemp(prefix="pw-iris-")) / "iris.yml"
        tmp.write_text(rule)
        found = semgrep(ctx.checkout, files, [str(tmp)], errors) + found
        shutil.rmtree(tmp.parent, ignore_errors=True)
    rank = {"iris": 0, "codeql": 1, "semgrep": 2}
    sev = {"ERROR": 0, "error": 0, "WARNING": 1, "warning": 1}
    seen, out = set(), []
    for a in sorted(found, key=lambda a: (rank[a["tool"]], sev.get(a["severity"], 2))):
        key = (a["file"], a["line"])
        if a["file"] in files and key not in seen:
            seen.add(key)
            out.append(a)
    ctx.budget.setdefault("static", {}).update(alarms=len(out), spec=spec)
    return out


def hunt(ctx: Context) -> list[Candidate]:
    from patchwork import llm
    sinks = SINKS_DOC.read_text() if SINKS_DOC.exists() else ""
    out = []
    for i, a in enumerate(alarms(ctx)[:ctx.budget["alarms"]]):
        prompt, h = llm.render("hunt_static", repo=ctx.repo, alarm=json.dumps(a), code=context(ctx.checkout, a),
                               sinks=sinks, test_dir=ctx.test_dir or ".")
        where = qualname_at(ctx.checkout, f"{a['file']}:{a['line']}")
        out += converse(ctx, "static", prompt, h, where, f"alarm{i}", {"alarm": a})
    for c in out:
        c.evidence["security"] = True
    return out
