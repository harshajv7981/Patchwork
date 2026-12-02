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
assert audit.main(["intake", "c-003", bundle, "--python", "3.11", "--answers", answers]) == 1
assert audit.main(["intake", "c-004", good_zip, "--python", "3.13", "--answers", answers]) == 0
assert len(audit.load("c-004")["zip_sha256"]) == 64
assert audit.main(["mark", "c-004", "baseline-ok", "--note", "n"]) == 0 and audit.load("c-004")["stage"] == "baseline-ok"
assert audit.main(["status"]) == 0
# Review Focus 3: wipe safety
assert audit.main(["wipe", "c-001", "--yes"]) == 1   # stage is intake, not delivered
assert audit.main(["delivered", "c-001", "--paid", "2"]) == 0
assert audit.main(["wipe", "c-001"]) == 1 and ws.exists()  # no --yes
assert audit.main(["wipe", "acme", "--yes"]) == 1
assert audit.main(["wipe", "c-001", "--yes"]) == 0 and not ws.exists()
events = [json.loads(l)["event"] for l in (audit.home() / "ledger.jsonl").read_text().splitlines()]
assert events == ["delivered", "wiped"]
print("ok")
