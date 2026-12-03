---
name: client-audit
description: Paid audits of a client's own Python repo, run locally and privately. Intake into a mode-700 workspace, a baseline check before any agreement is signed, a headless audit run (Bug and Security lenses, one fix branch per finding), status, delivery and wipe. Run as `/client-audit intake <id> <bundle-or-zip> --python X.Y --answers <file>`, `/client-audit mark <id> baseline-ok|refused`, `/client-audit run <id> [--budget USD]`, `/client-audit status [<id>]`, `/client-audit delivered <id> --paid USD`, `/client-audit wipe <id> --yes`, or `/client-audit guard --staged`.
disable-model-invocation: true
---

# Client audit

`PW` is the Patchwork repo root. Everything goes through `$PW/.venv/bin/python $PW/.claude/skills/client-audit/scripts/audit.py` (call it `AUDIT`).
Workspaces live in `~/.client-audits/<id>/`, never in this repo.

## Name guard (set up once, before the first client)

Patchwork is public, so a real client name must never be committed to it.

1. **Turn on the hooks:** `git -C $PW config core.hooksPath .githooks`. It's local config, never pushed. This applies the `pre-commit`, `commit-msg` and `pre-push` hooks in `.githooks/` to every worktree whose branch contains `.githooks/`.
2. **Add each client's real name(s)** to `~/.client-audits/denylist.txt`, one per line (company, product, people), before their intake. The file is private, and `intake` refuses until it has at least one name.

The hooks then refuse a commit or push whose added lines, file paths, message or pushed branch and tag names contain a listed name. Matching ignores case and punctuation, and also catches the name written as one word (`AcmeCorp`, `acmecorp.com`) or inside a CamelCase identifier. Use the client id (`c-007`) instead. To check by hand, run `AUDIT guard --staged` or `AUDIT guard --message <file>`.

The guard does **not** see:
- PR titles and bodies;
- commits made with hooks off, such as `--no-verify`, or a rebase or cherry-pick;
- a branch that predates `.githooks/`, until it merges `main`;
- a name wrapped across two lines;
- text placed after a hand-typed scissors line (`# --- >8 ---`) in a `-m` message.

Check those by hand.

| Command | What it does |
|---|---|
| `AUDIT intake <id> <bundle-or-zip> --python X.Y --answers <file>` | Unpacks the code into the workspace; records commit (or zip SHA-256), Python version and intake answers. |
| `AUDIT mark <id> baseline-ok\|refused` | Records the baseline result (below). |
| `AUDIT run <id> [--budget USD]` | Runs the audit headless (default cap $25, 10 proven findings). Writes `out/report.md`, `out/security.md`, `out/findings/`, `out/cost.json`. Allowed from `baseline-ok` or `ran`; a re-run skips proven findings. |
| `AUDIT status [<id>]` | Stage, last run's cost and time, proven count. |
| `AUDIT delivered <id> --paid USD` | Marks delivery and logs the payment in the ledger. Only after a run. |
| `AUDIT wipe <id> --yes` | Deletes the workspace and the CLI's transcripts for it. Only after `delivered` or `refused`. |
| `AUDIT guard --staged` / `--message <file>` | The name guard the git hooks run (above). |

## Intake questions

Ask the operator these five, and save the answers as JSON (outside the Patchwork repo, which is public: e.g. `~/.client-audits/<id>-answers.json`) with keys `deployment`, `entry_points`,
`python_in_production`, `private_index`, `sensitive` (the security lens uses the first two). After intake, delete the received bundle/zip and the answers file.

1. How is it deployed: public internet, internal only, or a library others import?
2. Which entry points take outside input (routes, CLI arguments, files, queues), and which need a login?
3. Which Python version does it run on in production?
4. Any private package index, or `git+`/URL dependencies?
5. Anything especially sensitive in the code or its data?

## Baseline (before any agreement is signed)

After `intake`, run
`TMPDIR=~/.client-audits/<id>/tmp $PW/.venv/bin/python $PW/.claude/skills/patchwork-bot/scripts/sandbox.py ~/.client-audits/<id>/repo --python X.Y --allow-source-builds --tests <one or two small test files>`.
Exit 2, or zero tests collected: `AUDIT mark <id> refused`, tell the operator the repo can't be
audited, then `wipe` (with their confirmation). Otherwise `AUDIT mark <id> baseline-ok`.

## Hard rules

- Client ids only (`c-NNN` pseudonyms). A real client name goes only in the private `~/.client-audits/denylist.txt`, never in the Patchwork repo or any command.
- Nothing client-specific in the Patchwork repo: no code, paths, findings or names.
- `out/security.md` is delivered privately, never posted or committed anywhere.
- `wipe` only after delivery or refusal, with the operator's confirmation. A client who declines after a run is marked `AUDIT mark <id> refused` (not delivered at $0), then wiped.
- Never run `gh` or `git push` against client code; the run itself has no GitHub access.
