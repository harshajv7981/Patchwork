"""Self-check for audit.py: python test_audit.py (uses a throwaway CLIENT_AUDITS_HOME)."""
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

os.environ["CLIENT_AUDITS_HOME"] = tempfile.mkdtemp()  # before import: never touch the real home
sys.path.insert(0, str(Path(__file__).parent))
import audit  # noqa: E402

fx = Path(tempfile.mkdtemp())  # fixtures live outside CLIENT_AUDITS_HOME
src = fx / "src"
src.mkdir()
(src / "a.py").write_text("x = 1\n")
git = ["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@example.com"]
subprocess.run(["git", "init", "-q", str(src)], check=True)
subprocess.run(git + ["add", "."], check=True)
subprocess.run(git + ["commit", "-qm", "init"], check=True)
bundle = str(fx / "r.bundle")
subprocess.run(git + ["bundle", "create", "-q", bundle, "--all"], check=True)
bundle_head = subprocess.run(git + ["rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
answers = str(fx / "answers.json")
Path(answers).write_text(json.dumps({k: "x" for k in audit.ANSWER_KEYS}))
good_zip = str(fx / "good.zip")
with zipfile.ZipFile(good_zip, "w") as z:
    z.writestr("a.py", "x = 1\n")
slip_zip = str(fx / "slip.zip")
with zipfile.ZipFile(slip_zip, "w") as z:
    z.writestr("a.py", "x = 1\n")
    z.writestr("../../evil.txt", "pwned")

assert audit.cli_slug(Path("/Users/chintugoddanti/.client-audits/pilot-01")) == "-Users-chintugoddanti--client-audits-pilot-01"
for bad in ("acme", "c-7", "c-007/../x", "../c-001"):
    try: audit.workspace(bad); raise AssertionError(bad)
    except ValueError: pass
assert audit.main(["intake", "c-001", bundle, "--python", "3.14", "--answers", answers]) == 0
ws = audit.workspace("c-001")
assert oct(ws.stat().st_mode & 0o777) == "0o700" and (ws / "repo" / "a.py").is_file()
assert audit.load("c-001")["commit"] == bundle_head
# Review Focus 2: a second intake never overwrites
(ws / "out" / "findings" / "1").mkdir()
assert audit.main(["intake", "c-001", bundle, "--python", "3.14", "--answers", answers]) == 1
assert (ws / "out" / "findings" / "1").is_dir()
# Review Focus 1: zip slip refused, nothing outside the workspace
assert audit.main(["intake", "c-002", slip_zip, "--python", "3.14", "--answers", answers]) == 1
assert not audit.workspace("c-002").exists() and not (audit.home() / "evil.txt").exists()
# .git in a zip would run client config/filters on this host: refused, case-insensitively
marker = fx / "pwned-filter"
for name, members in (("gitdir", {".gitattributes": "* filter=x\n", ".GIT/config": f'[filter "x"]\n\tclean = touch {marker}; cat\n'}),
                      ("gitfile", {"a.py": "x", ".git": "gitdir: /elsewhere\n"})):
    zp = str(fx / f"{name}.zip")
    with zipfile.ZipFile(zp, "w") as z:
        for n, c in members.items():
            z.writestr(n, c)
    assert audit.main(["intake", "c-006", zp, "--python", "3.14", "--answers", answers]) == 1, name
    assert not audit.workspace("c-006").exists() and not marker.exists(), name
# bundles made from branch names carry no HEAD
subprocess.run(git + ["branch", "br1"], check=True); subprocess.run(git + ["branch", "br2"], check=True)
nohead, two = str(fx / "nohead.bundle"), str(fx / "two.bundle")
subprocess.run(git + ["bundle", "create", "-q", nohead, "br1"], check=True)
subprocess.run(git + ["bundle", "create", "-q", two, "br1", "br2"], check=True)
assert audit.main(["intake", "c-007", nohead, "--python", "3.14", "--answers", answers]) == 0
assert audit.load("c-007")["commit"] == bundle_head and (audit.workspace("c-007") / "repo" / "a.py").is_file()
assert audit.main(["intake", "c-008", two, "--python", "3.14", "--answers", answers]) == 1
assert not audit.workspace("c-008").exists()
assert audit.main(["intake", "c-003", bundle, "--python", "3.11", "--answers", answers]) == 1
assert audit.main(["intake", "c-004", good_zip, "--python", "3.13", "--answers", answers]) == 0
assert len(audit.load("c-004")["zip_sha256"]) == 64
assert audit.main(["mark", "c-004", "baseline-ok", "--note", "n"]) == 0 and audit.load("c-004")["stage"] == "baseline-ok"
import contextlib, io  # noqa: E402
def status(cid):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert audit.main(["status", cid]) == 0
    return json.loads(buf.getvalue())[0]
assert status("c-004")["last_cost_usd"] is None and status("c-004")["proven"] == 0  # no run yet
w4 = audit.workspace("c-004") / "out"
(w4 / "cost.json").write_text(json.dumps({"total_cost_usd": 3.5, "seconds": 960, "turns": 3, "subagents": 8, "exit_code": 0}))
(w4 / "findings" / "1").mkdir(); (w4 / "findings" / "2").mkdir()
s = status("c-004")
assert (s["last_cost_usd"], s["last_seconds"], s["proven"]) == (3.5, 960, 2), s
(w4 / "summary.json").write_text(json.dumps({"proven": 1, "dropped": 1}))
assert status("c-004")["proven"] == 1
(w4 / "summary.json").write_text("not json")
(w4 / "cost.json").write_text("{")
s = status("c-004")
assert (s["last_cost_usd"], s["last_seconds"], s["proven"]) == (None, None, 2), s  # unparsable: null, no crash
# Review Focus 3: wipe safety
assert audit.main(["wipe", "c-001", "--yes"]) == 1   # stage is intake, not delivered
assert audit.main(["delivered", "c-001", "--paid", "2"]) == 0
assert audit.main(["wipe", "c-001"]) == 1 and ws.exists()  # no --yes
assert audit.main(["wipe", "acme", "--yes"]) == 1
assert audit.main(["wipe", "c-001", "--yes"]) == 0 and not ws.exists()
events = [json.loads(l)["event"] for l in (audit.home() / "ledger.jsonl").read_text().splitlines()]
assert events == ["delivered", "wiped"]
# a deletion that fails must fail the wipe and leave no "wiped" event
assert audit.main(["intake", "c-005", bundle, "--python", "3.14", "--answers", answers]) == 0
assert audit.main(["delivered", "c-005", "--paid", "1"]) == 0
stuck = audit.workspace("c-005") / "tmp" / "stuck"
stuck.mkdir(); (stuck / "f").write_text("x"); stuck.chmod(0o500)
try:
    if os.getuid() != 0:  # root ignores the mode, so the deletion cannot be made to fail
        assert audit.main(["wipe", "c-005", "--yes"]) == 1
        assert [json.loads(l)["event"] for l in (audit.home() / "ledger.jsonl").read_text().splitlines()].count("wiped") == 1
finally:
    stuck.chmod(0o700)
assert audit.main(["wipe", "c-005", "--yes"]) == 0 and not audit.workspace("c-005").exists()
# Task 5: run
assert (audit.PW / ".claude/skills/patchwork-bot/SKILL.md").is_file()
assert audit.main(["intake", "c-005", bundle, "--python", "3.14", "--answers", answers]) == 0
ws = audit.workspace("c-005")
assert audit.main(["run", "c-005"]) == 1  # stage is intake, not baseline-ok
assert audit.main(["mark", "c-005", "baseline-ok"]) == 0
from unittest import mock  # noqa: E402
def fake(stdout, rc):
    return mock.patch.object(audit.subprocess, "run", return_value=subprocess.CompletedProcess([], rc, stdout, ""))
def ledger_lines():
    return (audit.home() / "ledger.jsonl").read_text().splitlines()
env = audit.run_env(ws, {"GH_TOKEN": "x", "GITHUB_TOKEN": "y", "PATH": "/bin"})
assert "GH_TOKEN" not in env and "GITHUB_TOKEN" not in env and env["TMPDIR"] == str(ws / "tmp")
assert env["GIT_CONFIG_NOSYSTEM"] == "1" and Path(env["GIT_CONFIG_GLOBAL"]).read_text() == ""
argv = audit.run_argv(ws, "P", 25.0)
assert argv[:3] == ["claude", "-p", "P"] and "Bash(gh:*)" in argv and "WebFetch" in argv
assert argv[argv.index("--max-budget-usd") + 1] == "25.0"
assert "--strict-mcp-config" in argv and argv[argv.index("--permission-mode") + 1] == "dontAsk"
for tool in ("Edit", "Write"):
    assert f"{tool}(/{audit.PW}/**)" in argv, tool  # //abs/path = absolute-path permission rule
p = audit.render_prompt(ws, audit.load("c-005"), ["1"])
for k in ("{WS}", "{PW}", "{PYTHON}", "{ANSWERS}", "{EXISTING}", "{CAP}", "{NEXT}", "{COMMIT}"):
    assert k not in p, k                         # every placeholder filled
assert str(ws) in p and "--python 3.14" in p and "10" in p
assert audit.load("c-005")["commit"] in p
for phrase in ("Never run, import or install anything from `{WS}/repo` on the host".replace("{WS}", str(ws)),
               "Copy the Untrusted input and Hard rules sections word for word into every subagent prompt",
               "a candidate matching an earlier finding is a duplicate"):
    assert phrase in p, phrase
assert "one baseline commit" not in p
p2 = audit.render_prompt(ws, audit.load("c-005"), ["2", "10"])
for phrase in ("Leave existing `findings/<n>/` dirs untouched", "start numbering at 11",
               "keep every earlier entry in `out/report.md` and `out/security.md` and append"):
    assert phrase in p2, phrase
assert "start numbering at 1." in audit.render_prompt(ws, audit.load("c-005"), [])
task_out = audit.cli_dirs(ws)[1]
task_out.mkdir(parents=True, exist_ok=True)
(ws / "tmp" / "junk").write_text("x")
with fake(stdout=json.dumps({"total_cost_usd": 3.5, "num_turns": 3, "subagent_stats": {"spawned": 8}}), rc=0):
    assert audit.main(["run", "c-005"]) == 0
assert json.loads((ws / "out" / "cost.json").read_text())["total_cost_usd"] == 3.5
assert audit.load("c-005")["stage"] == "ran" and not task_out.exists() and not (ws / "tmp" / "junk").exists()
# Review Focus 5: a crash still records cost and keeps findings
(ws / "out" / "findings" / "1").mkdir(parents=True)
(ws / "out" / "summary.json").write_text(json.dumps({"proven": 7, "dropped": 0}))  # left by an earlier run
with fake(stdout="Error: budget exceeded", rc=1):
    assert audit.main(["run", "c-005"]) == 1
cost = json.loads((ws / "out" / "cost.json").read_text())
assert cost["total_cost_usd"] is None and cost["exit_code"] == 1
assert (ws / "out" / "findings" / "1").is_dir()
assert [json.loads(l)["event"] for l in ledger_lines()][-2:] == ["run", "run"]
assert json.loads(ledger_lines()[-1])["proven"] == 1 and not (ws / "out" / "summary.json").exists()
print("ok")
