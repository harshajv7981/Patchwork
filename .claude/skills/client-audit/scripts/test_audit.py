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

deny = audit.home() / "denylist.txt"
assert audit.main(["intake", "c-090", bundle, "--python", "3.14", "--answers", answers]) == 1  # no denylist yet
assert not audit.workspace("c-090").exists()
deny.write_text("# real client names, one per line\nAcme Corp\n")
def ran(cid):  # delivery needs a finished run; the run itself is covered further down
    d = audit.load(cid); d["stage"] = "ran"; audit.save(cid, d)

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
assert audit.main(["delivered", "c-001", "--paid", "2"]) == 1  # nothing was run yet
ran("c-001")
for bad in ("-1", "nan", "inf"):
    assert audit.main(["delivered", "c-001", "--paid", bad]) == 1, bad
assert audit.main(["delivered", "c-001", "--paid", "2"]) == 0
assert audit.main(["mark", "c-001", "baseline-ok"]) == 1  # no moving a delivered audit backwards
assert audit.main(["delivered", "c-001", "--paid", "2"]) == 1  # no duplicate delivery event
assert audit.main(["wipe", "c-001"]) == 1 and ws.exists()  # no --yes
assert audit.main(["wipe", "acme", "--yes"]) == 1
assert audit.main(["wipe", "c-001", "--yes"]) == 0 and not ws.exists()
events = [json.loads(l)["event"] for l in (audit.home() / "ledger.jsonl").read_text().splitlines()]
assert events == ["delivered", "wiped"]
# a deletion that fails must fail the wipe and leave no "wiped" event
assert audit.main(["intake", "c-005", bundle, "--python", "3.14", "--answers", answers]) == 0
ran("c-005")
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

# --- hardening ---
assert "--safe-mode" in argv  # no user CLAUDE.md, hooks, plugins or a client repo's nested CLAUDE.md
assert env["GIT_SSH_COMMAND"] == "false" and env["GIT_TERMINAL_PROMPT"] == "0"
# re-runs list existing findings in numeric order; odd dir names never crash {NEXT}
for n in ("2", "10"):
    (ws / "out" / "findings" / n).mkdir(exist_ok=True)
with fake(stdout=json.dumps({"total_cost_usd": 1}), rc=0) as m:
    assert audit.main(["run", "c-005"]) == 0
assert "1, 2, 10" in m.call_args.args[0][2]
assert "start numbering at 2." in audit.render_prompt(ws, audit.load("c-005"), ["²", "1"])
# a symlinked ws/tmp is refused, so nothing outside the workspace is written or emptied
outside = fx / "outside"; outside.mkdir(); (outside / "keep.txt").write_text("k")
shutil_rm = __import__("shutil").rmtree
shutil_rm(ws / "tmp"); (ws / "tmp").symlink_to(outside, target_is_directory=True)
with fake(stdout="{}", rc=0):
    assert audit.main(["run", "c-005"]) == 1
assert sorted(p.name for p in outside.iterdir()) == ["keep.txt"]
(ws / "tmp").unlink(); (ws / "tmp").mkdir()
# home is private: dir 0700, ledger 0600
assert oct(audit.home().stat().st_mode & 0o777) == "0o700"
assert oct((audit.home() / "ledger.jsonl").stat().st_mode & 0o777) == "0o600"
# answers must be a JSON object
Path(answers + ".list").write_text(json.dumps(list(audit.ANSWER_KEYS)))
assert audit.main(["intake", "c-091", bundle, "--python", "3.14", "--answers", answers + ".list"]) == 1
# status survives one unreadable intake.json
(audit.home() / "c-099").mkdir(); (audit.home() / "c-099" / "intake.json").write_text("{")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert audit.main(["status"]) == 0
assert {"id": "c-099", "stage": "unreadable"}.items() <= next(r for r in json.loads(buf.getvalue()) if r["id"] == "c-099").items()
# wipe removes a symlink planted at a CLI dir, never its target
ran("c-005"); assert audit.main(["delivered", "c-005", "--paid", "0"]) == 0
victim = fx / "victim"; victim.mkdir(); (victim / "v.txt").write_text("v")
link = audit.cli_dirs(ws)[1]; link.parent.mkdir(parents=True, exist_ok=True)
if link.exists() or link.is_symlink():
    shutil_rm(link) if link.is_dir() and not link.is_symlink() else link.unlink()
link.symlink_to(victim, target_is_directory=True)
assert audit.main(["wipe", "c-005", "--yes"]) == 0
assert (victim / "v.txt").is_file() and not link.is_symlink() and not link.exists()
# intake git never runs the operator's global hooks or template hooks on client content
hooks, tmpl = fx / "hooks", fx / "tmpl" / "hooks"
hooks.mkdir(); tmpl.mkdir(parents=True)
hook_marker = fx / "hook-ran"
for d in (hooks, tmpl):
    for h in ("post-checkout", "pre-commit", "post-commit"):
        (d / h).write_text(f"#!/bin/sh\ntouch {hook_marker}\n"); (d / h).chmod(0o755)
gcfg = fx / "gitconfig"
gcfg.write_text(f"[core]\n\thooksPath = {hooks}\n[init]\n\ttemplateDir = {tmpl.parent}\n")
with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(gcfg)}):
    assert audit.main(["intake", "c-092", bundle, "--python", "3.14", "--answers", answers]) == 0
    assert audit.main(["intake", "c-093", good_zip, "--python", "3.14", "--answers", answers]) == 0
assert not hook_marker.exists()
assert not any(any((audit.workspace(c) / "repo" / ".git" / "hooks").glob("post-*")) for c in ("c-092", "c-093"))

# --- identifier guard: real client names never reach this public repo ---
g = fx / "guarded"
subprocess.run(["git", "init", "-q", str(g)], check=True)
gg = ["git", "-C", str(g), "-c", "user.name=t", "-c", "user.email=t@example.com"]
(g / "ok.py").write_text("print('acmeville')\n")  # a longer word containing the name is fine
subprocess.run(gg + ["add", "ok.py"], check=True)
assert audit.main(["guard", "--repo", str(g), "--staged"]) == 0
(g / "notes.md").write_text("Invoice sent to ACME  corp today\n")  # case and spacing differ
subprocess.run(gg + ["add", "notes.md"], check=True)
assert audit.main(["guard", "--repo", str(g), "--staged"]) == 1
msg = fx / "COMMIT_EDITMSG"
msg.write_text("Fix for acme-corp\n")
assert audit.main(["guard", "--message", str(msg)]) == 1
msg.write_text("Fix for c-007\n")
assert audit.main(["guard", "--message", str(msg)]) == 0
msg.write_text("Fix for c-007\n# acme corp in a comment line\n")  # '#' lines survive `commit -m`, and the
assert audit.main(["guard", "--message", str(msg)]) == 1         # editor's comment block names public branches/paths
msg.write_text("#12 Acme Corp fix\n")  # `git commit -m` keeps '#' lines
assert audit.main(["guard", "--message", str(msg)]) == 1
msg.write_text("Remove leaked name\n# ------------------------ >8 ------------------------\n-Acme Corp leaked\n")
assert audit.main(["guard", "--message", str(msg)]) == 0  # `commit -v` diff below the scissors is not committed
subprocess.run(gg + ["reset", "-q"], check=True); (g / "notes.md").unlink()
for name, body in (("email.md", "mail jane@acmecorp.com\n"), ("camel.py", "class AcmeCorpClient: pass\n"),
                   ("acme-corp-notes.md", "clean\n"), ("plus.md", "++ Acme Corp\n"),
                   ("blob.bin", "\x00\x01Acme Corp\x00\n")):
    (g / name).write_text(body)
    subprocess.run(gg + ["add", name], check=True)
    assert audit.main(["guard", "--repo", str(g), "--staged"]) == 1, name
    subprocess.run(gg + ["reset", "-q"], check=True); (g / name).unlink()
subprocess.run(gg + ["add", "ok.py"], check=True)
subprocess.run(gg + ["commit", "-qm", "base"], check=True)  # ok.py only
subprocess.run(gg + ["mv", "ok.py", "acme_corp.py"], check=True)  # a pure rename shows no content lines
assert audit.main(["guard", "--repo", str(g), "--staged"]) == 1
subprocess.run(gg + ["mv", "acme_corp.py", "ok.py"], check=True)
with mock.patch("sys.stdin", io.StringIO("refs/heads/acme-corp-fix 1 refs/heads/acme-corp-fix 0\n")):
    assert audit.main(["guard", "--stdin"]) == 1  # pre-push: branch names go public too
with mock.patch("sys.stdin", io.StringIO("refs/heads/c-007-fix 1 refs/heads/c-007-fix 0\n")):
    assert audit.main(["guard", "--stdin"]) == 0
for name, body in (("ff.bin", b"k\x0cAcme Corp\n"), ("cr.txt", b"k\rAcme Corp\n")):  # control bytes before a name
    (g / name).write_bytes(body)
    subprocess.run(gg + ["add", name], check=True)
    assert audit.main(["guard", "--repo", str(g), "--staged"]) == 1, name
    subprocess.run(gg + ["reset", "-q"], check=True); (g / name).unlink()
deny.write_text("Acme Corp\nZoë\n")  # NFC entry
(g / "nfd.md").write_text("Zoë says hi\n"); subprocess.run(gg + ["add", "nfd.md"], check=True)  # NFD text
assert audit.main(["guard", "--repo", str(g), "--staged"]) == 1
subprocess.run(gg + ["reset", "-q"], check=True); (g / "nfd.md").unlink()
deny.write_text("Acme Corp\n東京商事\n")  # non-ASCII names are real tokens, not dropped
(g / "東京商事.md").write_text("clean\n"); subprocess.run(gg + ["add", "東京商事.md"], check=True)  # git quotes such paths
assert audit.main(["guard", "--repo", str(g), "--staged"]) == 1
subprocess.run(gg + ["reset", "-q"], check=True); (g / "東京商事.md").unlink()
(g / "jp.md").write_text("取引先: 東京商事\n"); subprocess.run(gg + ["add", "jp.md"], check=True)
assert audit.main(["guard", "--repo", str(g), "--staged"]) == 1
subprocess.run(gg + ["reset", "-q"], check=True); (g / "jp.md").unlink()
deny.write_text("Acme Corp\n")
deny.rename(deny.with_suffix(".bak"))
assert audit.main(["guard", "--repo", str(g), "--staged"]) == 0  # no clients yet: nothing to guard
deny.with_suffix(".bak").rename(deny)
# a client who declines after a run can still be refused (then wiped)
assert audit.main(["intake", "c-094", bundle, "--python", "3.14", "--answers", answers]) == 0
ran("c-094")
assert audit.main(["mark", "c-094", "baseline-ok"]) == 1  # never back past a run
assert audit.main(["mark", "c-094", "refused"]) == 0 and audit.load("c-094")["stage"] == "refused"
# the agent may swap ws/tmp for a symlink mid-run: cleanup must not follow it
assert audit.main(["intake", "c-095", bundle, "--python", "3.14", "--answers", answers]) == 0
assert audit.main(["mark", "c-095", "baseline-ok"]) == 0
w95 = audit.workspace("c-095"); swap = fx / "swap"; swap.mkdir(); (swap / "keep.txt").write_text("k")
def swap_tmp(*a, **k):
    shutil_rm(w95 / "tmp"); (w95 / "tmp").symlink_to(swap, target_is_directory=True)
    return subprocess.CompletedProcess([], 0, "{}", "")
with mock.patch.object(audit.subprocess, "run", side_effect=swap_tmp):
    audit.main(["run", "c-095"])
assert (swap / "keep.txt").is_file() and not (w95 / "tmp").is_symlink()
# a home owned by someone else is refused, never chmod-ed
err = io.StringIO()
with mock.patch.dict(os.environ, {"CLIENT_AUDITS_HOME": "/usr/share"}), contextlib.redirect_stderr(err):
    assert audit.main(["intake", "c-096", bundle, "--python", "3.14", "--answers", answers]) == 1
assert "not owned by you" in err.getvalue(), err.getvalue()
print("ok")
