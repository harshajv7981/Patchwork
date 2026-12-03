"""Client-audit workspace: intake, status, delivery, wipe, ledger. Standard library only.

Client code lives only in ~/.client-audits/<id>/ (mode 700). The ledger sits beside it and
survives `wipe`. Ids are pseudonyms (c-NNN), never real names.
"""
import argparse
import datetime
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import zipfile
from pathlib import Path

SUPPORTED_PYTHONS = ("3.12", "3.13", "3.14", "3.15")
ANSWER_KEYS = ("deployment", "entry_points", "python_in_production", "private_index", "sensitive")
FINDING_CAP, DEFAULT_BUDGET_USD = 10, 25.0
PW = Path(__file__).resolve().parents[4]  # Patchwork repo root
GIT_NAME, GIT_EMAIL = "harshajv7981", "87539405+harshajv7981@users.noreply.github.com"


def home() -> Path:
    return Path(os.environ.get("CLIENT_AUDITS_HOME") or Path.home() / ".client-audits")


def private_home() -> Path:
    """The audit home, created if needed and kept owner-only (it holds the ledger and denylist)."""
    h = home()
    h.mkdir(parents=True, exist_ok=True)
    if h.stat().st_uid != os.getuid():  # never tighten or touch a directory that isn't ours
        raise ValueError(f"{h} is not owned by you; point CLIENT_AUDITS_HOME at your own directory")
    h.chmod(0o700)
    return h


def denylist() -> list[list[str]]:
    """Real client names (one per line in home()/denylist.txt), each as lowercase word tokens."""
    try:
        lines = (home() / "denylist.txt").read_text().splitlines()
    except FileNotFoundError:
        return []
    return [t for t in (words(l) for l in lines if not l.lstrip().startswith("#")) if t]


def words(text: str) -> list[str]:
    text = unicodedata.normalize("NFKC", text)  # NFD "Zoë" (macOS paths, pasted text) == NFC "Zoë"
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)  # CamelCase -> separate words (AcmeCorpClient)
    return re.findall(r"[^\W_]+", text.casefold())  # Unicode letters/digits; '_' and punctuation split words


def numeric(name: str) -> bool:
    return name.isascii() and name.isdigit()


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
    fd = os.open(private_home() / "ledger.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a") as f:
        f.write(json.dumps({**event, "date": now()}) + "\n")


def git(*args, cwd=None):
    # Client content: never run the operator's global hooks (core.hooksPath) on it.
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def intake(a) -> None:
    ws = workspace(a.id)
    if ws.exists():
        raise ValueError(f"{ws} already exists; never overwritten")
    private_home()
    if a.python not in SUPPORTED_PYTHONS:
        raise ValueError(f"python {a.python} not in {SUPPORTED_PYTHONS}")
    if not denylist():
        raise ValueError(f"add the client's real name(s) to {home() / 'denylist.txt'} first, one per line: "
                         "the commit guard keeps them out of the public Patchwork repo")
    answers = json.loads(Path(a.answers).read_text())
    if not isinstance(answers, dict):
        raise ValueError("answers must be a JSON object")
    if missing := [k for k in ANSWER_KEYS if k not in answers]:
        raise ValueError(f"answers missing {missing}")
    src = Path(a.source)
    if src.suffix not in (".bundle", ".zip"):
        raise ValueError("source must be a .bundle or .zip")
    ws.mkdir(mode=0o700)
    try:
        ws.chmod(0o700)  # mkdir mode is masked by umask
        (ws / "out" / "findings").mkdir(parents=True)
        (ws / "tmp").mkdir()
        repo, zip_sha = ws / "repo", None
        if src.suffix == ".bundle":
            git("clone", "--quiet", "--template=", str(src), str(repo))  # no template hooks either
            if subprocess.run(["git", "-C", str(repo), "rev-parse", "-q", "--verify", "HEAD"],
                              capture_output=True).returncode:  # bundle made from branch names has no HEAD
                heads = [h for h in git("-C", str(repo), "for-each-ref", "--format=%(refname:short)",
                                        "refs/remotes/origin").split() if h != "origin/HEAD"]
                if len(heads) != 1:
                    raise ValueError("bundle has no HEAD and not exactly one branch; recreate it with --all or a single branch")
                git("-C", str(repo), "checkout", "--quiet", "--detach", heads[0])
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
            git("init", "--quiet", "--template=", str(repo))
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
    allowed = ("intake", "baseline-ok", "refused") + (("ran",) if a.stage == "refused" else ())
    if d["stage"] not in allowed:  # a client may still decline after a run; nothing moves back past a run
        raise ValueError(f"stage is {d['stage']!r}; can't mark it {a.stage}")
    d["stage"] = a.stage
    if a.note:
        d["note"] = a.note
    save(a.id, d)


def status(a) -> None:
    rows = []
    for p in sorted(home().glob("c-*/intake.json")) if home().exists() else []:
        if a.id and p.parent.name != a.id:
            continue
        try:
            d = json.loads(p.read_text())
            d["id"], d["stage"]
        except (OSError, ValueError, KeyError, TypeError):
            rows.append({"id": p.parent.name, "stage": "unreadable", "last_cost_usd": None,
                         "last_seconds": None, "proven": None})
            continue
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
    if not (math.isfinite(a.paid) and a.paid >= 0):
        raise ValueError(f"--paid must be a non-negative amount, not {a.paid}")
    d = load(a.id)
    if d["stage"] != "ran":
        raise ValueError(f"stage is {d['stage']!r}; deliver only after a run")
    d["stage"] = "delivered"
    d["dates"]["delivered"] = now()
    save(a.id, d)
    ledger_add({"id": a.id, "event": "delivered", "paid": a.paid})


def contained(p: Path) -> bool:
    """True if p sits strictly inside the audit home, the CLI projects dir or /tmp (never a root itself)."""
    roots = [home().resolve(), (Path.home() / ".claude" / "projects").resolve(), Path("/tmp").resolve()]
    r = p.resolve()
    return any(r != root and r.is_relative_to(root) for root in roots)


def run_argv(ws: Path, prompt: str, budget_usd: float) -> list[str]:
    return ["claude", "-p", prompt, "--output-format", "json", "--max-budget-usd", str(budget_usd),
            "--allowedTools", "Bash", "Read", "Write", "Edit", "Glob", "Grep", "Agent",
            "--disallowedTools", "Bash(gh:*)", "Bash(gh *)", "Bash(git push:*)", "Bash(git push *)",
            "WebFetch", "WebSearch", f"Edit(/{PW}/**)", f"Write(/{PW}/**)",  # //abs/path = absolute-path rule
            "--strict-mcp-config", "--permission-mode", "dontAsk",  # no user MCP servers/connectors, no prompts
            "--safe-mode",  # no user CLAUDE.md/hooks/plugins, and no CLAUDE.md planted in the client repo
            "--add-dir", str(PW), "--add-dir", str(ws)]


def run_env(ws: Path, base: dict) -> dict:
    env = {k: v for k, v in base.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")}
    tmp = ws / "tmp"
    for c in (tmp / "gh", tmp / "gitconfig"):  # never write through a planted link
        if c.is_symlink():
            c.unlink()
    (tmp / "gh").mkdir(parents=True, exist_ok=True)
    (tmp / "gitconfig").write_text("")
    return {**env, "TMPDIR": str(tmp), "GH_CONFIG_DIR": str(tmp / "gh"),
            "GIT_CONFIG_GLOBAL": str(tmp / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_SSH_COMMAND": "false", "GIT_TERMINAL_PROMPT": "0"}  # no SSH pushes, no credential prompts


def render_prompt(ws: Path, intake: dict, existing: list) -> str:
    t = (Path(__file__).resolve().parent.parent / "templates" / "run-prompt.md").read_text()
    subs = {"{WS}": str(ws), "{PW}": str(PW), "{PYTHON}": intake["python"],
            "{ANSWERS}": json.dumps(intake["answers"], indent=2), "{EXISTING}": ", ".join(existing) or "none",
            "{CAP}": str(FINDING_CAP), "{COMMIT}": intake["commit"],
            "{NEXT}": f"{max([int(e) for e in existing if numeric(e)], default=0) + 1}."}
    return re.sub("|".join(map(re.escape, subs)), lambda m: subs[m.group()], t)  # one pass: answers may contain braces


def run(a) -> None:
    ws, d = workspace(a.id), load(a.id)
    if d["stage"] not in ("baseline-ok", "ran"):
        raise ValueError(f"stage is {d['stage']!r}; run needs baseline-ok (or ran, to re-run)")
    if (ws / "tmp").is_symlink():
        raise ValueError(f"{ws / 'tmp'} is a symlink; refusing to write or empty it")
    findings = ws / "out" / "findings"
    existing = sorted((f.name for f in findings.iterdir() if f.is_dir()),
                      key=lambda n: (0, int(n), n) if numeric(n) else (1, 0, n)) if findings.is_dir() else []
    (ws / "out" / "summary.json").unlink(missing_ok=True)  # a crashed re-run must not report the old count
    t0 = time.time()
    r = subprocess.run(run_argv(ws, render_prompt(ws, d, existing), a.budget), env=run_env(ws, dict(os.environ)),
                       cwd=ws, capture_output=True, text=True)
    secs = round(time.time() - t0)
    (ws / "out" / "run.json").write_text(r.stdout)
    try:
        j = json.loads(r.stdout)
        if not isinstance(j, dict):
            raise ValueError
    except ValueError:
        j = None
    cost = {"total_cost_usd": (j or {}).get("total_cost_usd"), "seconds": secs, "turns": (j or {}).get("num_turns"),
            "subagents": ((j or {}).get("subagent_stats") or {}).get("spawned"), "exit_code": r.returncode}
    (ws / "out" / "cost.json").write_text(json.dumps(cost, indent=2))
    try:
        summ = json.loads((ws / "out" / "summary.json").read_text())
        proven, dropped = summ.get("proven"), summ.get("dropped")
    except (OSError, ValueError, AttributeError):
        proven = sum(f.is_dir() for f in findings.iterdir()) if findings.is_dir() else 0
        dropped = None
    ledger_add({"id": a.id, "event": "run", "cost_usd": cost["total_cost_usd"], "seconds": secs,
                "proven": proven, "dropped": dropped})
    d["stage"] = "ran"
    save(a.id, d)
    if (ws / "tmp").is_symlink():  # the run can write in {WS}: never empty what a swapped-in link points at
        (ws / "tmp").unlink()
        (ws / "tmp").mkdir()
    for c in (ws / "tmp").iterdir():
        shutil.rmtree(c) if c.is_dir() and not c.is_symlink() else c.unlink()
    out = cli_dirs(ws)[1]
    if contained(out) and out.exists():
        shutil.rmtree(out)
    if r.returncode != 0 or j is None:
        raise ValueError(f"run failed (exit {r.returncode}, json {'ok' if j else 'unparsable'}); see out/run.json")


def wipe(a) -> None:
    ws = workspace(a.id)
    stage = load(a.id)["stage"]
    if stage not in ("delivered", "refused"):
        raise ValueError(f"stage is {stage!r}; wipe only after delivered or refused")
    if not a.yes:
        raise ValueError("pass --yes to delete the workspace")
    for p in (ws, *cli_dirs(ws)):
        if p.is_symlink():  # something planted a link here: remove the link, never what it points at
            print(f"audit: {p} was a link to {os.readlink(p)}; removed the link only, its target was not deleted",
                  file=sys.stderr)
            p.unlink()
            continue
        r = p.resolve()
        if not contained(p):
            print(f"audit: skipped {p}: outside the audit home, ~/.claude/projects and /tmp", file=sys.stderr)
        elif r.exists():
            if r == ws.resolve():  # intake.json goes last so a failed wipe can be retried
                for c in r.iterdir():
                    if c.name != "intake.json":
                        shutil.rmtree(c) if c.is_dir() and not c.is_symlink() else c.unlink()
            shutil.rmtree(r)  # failure propagates: no "wiped" event for a partial wipe
    ledger_add({"id": a.id, "event": "wiped"})


def guard(a) -> None:
    """Refuse a commit that adds a denylisted client name (pre-commit: --staged; commit-msg: --message)."""
    terms = denylist()
    if not terms:
        return  # no clients yet: nothing to guard
    lines: list[tuple[str, str]] = []  # (where, text)
    if a.staged:
        path, prev = "?", ""
        # --text/--no-textconv: binary and -diff files show their bytes; --no-renames: a rename shows its new path
        # quotepath=false: non-ASCII file names appear as themselves, not "\346..." escapes
        diff = subprocess.run(["git", "-c", "core.quotepath=false", "-C", a.repo, "diff", "--cached", "--no-color",
                               "--no-ext-diff", "--no-renames", "--text", "--no-textconv", "-U0"],
                              check=True, capture_output=True).stdout.decode("utf-8", "replace")  # bytes: text
        # mode would turn a bare \r into a line break and drop the text after it
        for l in diff.split("\n"):  # not splitlines(): \x0c, \r etc. inside binary content would drop text
            if l.startswith("+++ ") and prev.startswith("--- "):  # a header, not a content line "++ ..."
                path = l[6:] if l.startswith("+++ b/") else l[4:]
                lines.append((path, path))  # file names go public too
            elif l.startswith("+"):
                lines.append((path, l[1:]))
            prev = l
    if a.message:
        for l in Path(a.message).read_text(errors="replace").splitlines():
            if re.fullmatch(r"\S -{24} >8 -{24}", l):  # `commit -v`: the diff below the scissors isn't committed
                break
            lines.append(("commit message", l))  # '#' lines too: `commit -m "#12 ..."` keeps them
    if a.stdin:
        lines += [("pushed ref", l) for l in sys.stdin.read().splitlines()]  # pre-push: branch/tag names
    # ponytail: per-line scan; a name wrapped across two lines is missed. Upgrade: also scan joined line pairs.
    hits = []
    for where, text in lines:
        toks = words(text)
        for t in terms:
            if (any(toks[i:i + len(t)] == t for i in range(len(toks) - len(t) + 1))
                    or (len(t) > 1 and "".join(t) in toks)):  # AcmeCorp, acmecorp.com
                hits.append(f"{where}: {' '.join(t)}")
    if hits:
        raise ValueError("a denylisted client name would be committed to this public repo:\n  "
                         + "\n  ".join(dict.fromkeys(hits)) + "\nremove it (use the client id, e.g. c-007)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="audit")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("intake")
    p.add_argument("id"); p.add_argument("source"); p.add_argument("--python", required=True)
    p.add_argument("--answers", required=True); p.set_defaults(fn=intake)
    p = sub.add_parser("mark")
    p.add_argument("id"); p.add_argument("stage", choices=["baseline-ok", "refused"])
    p.add_argument("--note"); p.set_defaults(fn=mark)
    p = sub.add_parser("run")
    p.add_argument("id"); p.add_argument("--budget", type=float, default=DEFAULT_BUDGET_USD); p.set_defaults(fn=run)
    p = sub.add_parser("status")
    p.add_argument("id", nargs="?"); p.set_defaults(fn=status)
    p = sub.add_parser("delivered")
    p.add_argument("id"); p.add_argument("--paid", type=float, required=True); p.set_defaults(fn=delivered)
    p = sub.add_parser("wipe")
    p.add_argument("id"); p.add_argument("--yes", action="store_true"); p.set_defaults(fn=wipe)
    p = sub.add_parser("guard")
    p.add_argument("--repo", default="."); p.add_argument("--staged", action="store_true")
    p.add_argument("--message"); p.add_argument("--stdin", action="store_true"); p.set_defaults(fn=guard)
    a = ap.parse_args(argv)
    try:
        a.fn(a)
    except (ValueError, OSError, subprocess.CalledProcessError, zipfile.BadZipFile) as e:
        print(f"audit: {getattr(e, 'stderr', None) or e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
