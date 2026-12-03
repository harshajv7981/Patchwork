# Patchwork

Patchwork finds real bugs in open-source Python projects, proves each one with a failing
regression test in a Docker sandbox, and submits a minimal fix. It runs as three Claude Code
skills:

| Skill | What it does |
|---|---|
| [`patchwork-bot`](.claude/skills/patchwork-bot/SKILL.md) | Daily cycle: watch open items, discover receptive repos, audit, prove, review, and file an issue and/or PR from the operator's GitHub account under hard volume limits. |
| [`client-audit`](.claude/skills/client-audit/SKILL.md) | The same audit, prove and fix pipeline run privately on a client's own repo. Nothing is posted anywhere. |
| [`bug-bounty`](.claude/skills/bug-bounty/SKILL.md) | Security findings go into a private queue for responsible disclosure. They never become public issues or PRs. |

## How a finding gets submitted

1. **Discover** (`scripts/discover.py`): popular Python repos that merge outside PRs, in English.
2. **Read the room**: skip repos that ban AI or automated contributions, run PR guards, or refuse
   outside contributions. Repos with a CLA or a conditional AI policy only get draft PRs.
3. **Audit**: parallel bug and security lens subagents.
4. **Prove**: a regression test that fails on the untouched code, run in the sandbox
   (`scripts/sandbox.py`), then the smallest fix that makes it pass with no new failures.
5. **Cold review** by a fresh subagent. Only `PASS` proceeds.
6. **Submit** through `scripts/state.py`, which enforces the limits: 2 new submissions a day,
   one open item per repo, at most 2 new repos a week, and permanent do-not-contact after a
   rejection.

## Layout

```
.claude/skills/
  patchwork-bot/   SKILL.md, scripts/{discover,sandbox,state,scheduled_run.sh}, ci/patchwork-bot.yml
  client-audit/    SKILL.md, scripts/audit.py, templates/
  bug-bounty/      SKILL.md, scripts/log.py, templates/
backend/app/sandbox_service.py   # Docker sandbox checks used by scripts/sandbox.py
Dockerfile.sandbox               # sandbox image (pytest, flake8, mypy, git)
.githooks/                       # client-name guard (see client-audit SKILL.md)
tests/                           # pytest suite
```

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
for v in 3.12 3.13 3.14 3.15; do docker build --build-arg PYTHON_VERSION=$v -f Dockerfile.sandbox -t patchwork-sandbox:py$v .; done
git config core.hooksPath .githooks
```

Then, in Claude Code: `/patchwork-bot run --dry-run`. The scheduled run lives in a private
runner repo on GitHub Actions; see the header of `.claude/skills/patchwork-bot/ci/patchwork-bot.yml`.

## Tests

```bash
.venv/bin/python -m pytest
for f in .claude/skills/*/scripts/test_*.py; do .venv/bin/python "$f"; done
```

## License

MIT
