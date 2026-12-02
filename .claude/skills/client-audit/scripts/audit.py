"""Client-audit workspace: intake, status, delivery, wipe, ledger. Standard library only.

Client code lives only in ~/.client-audits/<id>/ (mode 700). The ledger sits beside it and
survives `wipe`. Ids are pseudonyms (c-NNN), never real names.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

SUPPORTED_PYTHONS = ("3.12", "3.13", "3.14", "3.15")
ANSWER_KEYS = ("deployment", "entry_points", "python_in_production", "private_index", "sensitive")
GIT_NAME, GIT_EMAIL = "harshajv7981", "87539405+harshajv7981@users.noreply.github.com"


def home() -> Path:
    return Path(os.environ.get("CLIENT_AUDITS_HOME") or Path.home() / ".client-audits")


def workspace(client_id: str) -> Path:
    if not re.fullmatch(r"c-[0-9]{3,}", client_id):
        raise ValueError(f"bad client id {client_id!r}: use a pseudonym like c-001")
    return home() / client_id


def cli_slug(ws: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(ws))


def cli_dirs(ws: Path) -> tuple[Path, Path]:
    slug = cli_slug(ws)
    return Path.home() / ".claude" / "projects" / slug, Path("/tmp") / f"claude-{os.getuid()}" / slug


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def load(client_id) -> dict:
    return json.loads((workspace(client_id) / "intake.json").read_text())


def save(client_id, data) -> None:
    (workspace(client_id) / "intake.json").write_text(json.dumps(data, indent=2))


def ledger_add(event: dict) -> None:
    home().mkdir(parents=True, exist_ok=True)
    with open(home() / "ledger.jsonl", "a") as f:
        f.write(json.dumps({**event, "date": now()}) + "\n")


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def intake(a) -> None:
    ws = workspace(a.id)
    if ws.exists():
        raise ValueError(f"{ws} already exists; never overwritten")
    if a.python not in SUPPORTED_PYTHONS:
        raise ValueError(f"python {a.python} not in {SUPPORTED_PYTHONS}")
    answers = json.loads(Path(a.answers).read_text())
    if missing := [k for k in ANSWER_KEYS if k not in answers]:
        raise ValueError(f"answers missing {missing}")
    src = Path(a.source)
    if src.suffix not in (".bundle", ".zip"):
        raise ValueError("source must be a .bundle or .zip")
    ws.parent.mkdir(parents=True, exist_ok=True)
    ws.mkdir(mode=0o700)
    try:
        ws.chmod(0o700)  # mkdir mode is masked by umask
        (ws / "out" / "findings").mkdir(parents=True)
        (ws / "tmp").mkdir()
        repo, zip_sha = ws / "repo", None
        if src.suffix == ".bundle":
            git("clone", "--quiet", str(src), str(repo))
            git("-C", str(repo), "remote", "remove", "origin")
            kind = "bundle"
        else:
            zip_sha = hashlib.sha256(src.read_bytes()).hexdigest()
            with zipfile.ZipFile(src) as z:
                for n in z.namelist():
                    if ".git" in (s.lower() for s in re.split(r"[\\/]", n)):
                        raise ValueError(f"zip member {n!r} has a .git component")
                    if not (repo / n).resolve().is_relative_to(repo.resolve()):
                        raise ValueError(f"zip member {n!r} escapes repo/")
                z.extractall(repo)
            git("init", "--quiet", str(repo))
            kind = "zip"
        git("-C", str(repo), "config", "user.name", GIT_NAME)
        git("-C", str(repo), "config", "user.email", GIT_EMAIL)
        if kind == "zip":
            git("-C", str(repo), "add", "-A")
            git("-C", str(repo), "commit", "--quiet", "--allow-empty", "-m", "baseline")
        save(a.id, {"id": a.id, "source_kind": kind, "commit": git("-C", str(repo), "rev-parse", "HEAD"),
                    "zip_sha256": zip_sha, "python": a.python, "answers": answers,
                    "stage": "intake", "dates": {"intake": now()}})
    except BaseException:
        shutil.rmtree(ws, ignore_errors=True)
        raise


def mark(a) -> None:
    d = load(a.id)
    d["stage"] = a.stage
    if a.note:
        d["note"] = a.note
    save(a.id, d)


def status(a) -> None:
    rows = []
    for p in sorted(home().glob("c-*/intake.json")) if home().exists() else []:
        if a.id and p.parent.name != a.id:
            continue
        d = json.loads(p.read_text())
        out = p.parent / "out"

        def read(name):
            try:
                v = json.loads((out / name).read_text())
                return v if isinstance(v, dict) else {}
            except (OSError, ValueError):
                return {}
        cost, summary = read("cost.json"), read("summary.json")
        proven = summary.get("proven")
        if proven is None and (out / "findings").is_dir():
            proven = sum(f.is_dir() for f in (out / "findings").iterdir())
        rows.append({"id": d["id"], "stage": d["stage"], "last_cost_usd": cost.get("total_cost_usd"),
                     "last_seconds": cost.get("seconds"), "proven": proven})
    print(json.dumps(rows, indent=2))


def delivered(a) -> None:
    d = load(a.id)
    d["stage"] = "delivered"
    d["dates"]["delivered"] = now()
    save(a.id, d)
    ledger_add({"id": a.id, "event": "delivered", "paid": a.paid})


def wipe(a) -> None:
    ws = workspace(a.id)
    stage = load(a.id)["stage"]
    if stage not in ("delivered", "refused"):
        raise ValueError(f"stage is {stage!r}; wipe only after delivered or refused")
    if not a.yes:
        raise ValueError("pass --yes to delete the workspace")
    roots = [home().resolve(), (Path.home() / ".claude" / "projects").resolve(), Path("/tmp").resolve()]
    for p in (ws, *cli_dirs(ws)):
        r = p.resolve()
        if any(r != root and r.is_relative_to(root) for root in roots):  # never a root itself
            if r.exists():
                if r == ws.resolve():  # intake.json goes last so a failed wipe can be retried
                    for c in r.iterdir():
                        if c.name != "intake.json":
                            shutil.rmtree(c) if c.is_dir() and not c.is_symlink() else c.unlink()
                shutil.rmtree(r)  # failure propagates: no "wiped" event for a partial wipe
    ledger_add({"id": a.id, "event": "wiped"})


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="audit")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("intake")
    p.add_argument("id"); p.add_argument("source"); p.add_argument("--python", required=True)
    p.add_argument("--answers", required=True); p.set_defaults(fn=intake)
    p = sub.add_parser("mark")
    p.add_argument("id"); p.add_argument("stage", choices=["baseline-ok", "refused"])
    p.add_argument("--note"); p.set_defaults(fn=mark)
    p = sub.add_parser("status")
    p.add_argument("id", nargs="?"); p.set_defaults(fn=status)
    p = sub.add_parser("delivered")
    p.add_argument("id"); p.add_argument("--paid", type=float, required=True); p.set_defaults(fn=delivered)
    p = sub.add_parser("wipe")
    p.add_argument("id"); p.add_argument("--yes", action="store_true"); p.set_defaults(fn=wipe)
    a = ap.parse_args(argv)
    try:
        a.fn(a)
    except (ValueError, OSError, subprocess.CalledProcessError, zipfile.BadZipFile) as e:
        print(f"audit: {getattr(e, 'stderr', None) or e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
