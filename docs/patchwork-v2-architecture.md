# Patchwork v2: architecture blueprint

Date: 2026-12-04. Scope: a ground-up rebuild of `harshajv7981/Patchwork`. The mission stays the same: find real bugs in other people's Python code, prove each one with an executable test, fix it, and deliver the fix through the right channel (a public issue/PR, a private client report, or a private bounty queue). Every internal subsystem is open for replacement.

**Strict requirement (operator, 2027-01-01): AI projects first.** In any 10 new public submissions in a row, at least 7 go to AI projects. `policy.py` enforces this and nothing overrides it: when no AI repo has a proven finding and the other-repo allowance is used up, the run submits nothing. An *AI project* is one whose main purpose is building, training, serving, evaluating or applying AI models: model libraries, inference servers, agent frameworks, RAG, LLM apps and tools. A general project with one optional AI feature does not count. The rule covers the `oss` adapter only, not client audits or bounty work.

---

## 1. Repository audit and bottleneck diagnosis

### 1.1 What actually runs today

The repo contains **two systems**, and only one of them is live.

| System | Size | Status |
|---|---|---|
| FastAPI + SQLAlchemy/asyncpg + Postgres backend (`backend/app/`, 22 modules), React 19/TanStack dashboard (`frontend-lovable/`), APScheduler | ~6.5k LOC backend; `sandbox_service.py` alone is 1,556 LOC | Not on the production path. ROADMAP/TODO items are all `[~]` partial. |
| `patchwork-bot` Claude Code skill (`.claude/skills/patchwork-bot/`): `SKILL.md` (549 lines of prose), `state.py` (281), `discover.py` (253), `sandbox.py` (147) | ~700 LOC of Python plus prose | **Live.** It runs daily at 04:30 UTC on GitHub Actions from the private `patchwork-bot-runner` repo as `claude -p "/patchwork-bot run"`, with up to 150 minutes per job. |
| `client-audit` and `bug-bounty` skills | ~600 LOC | Live. They are variants of the same pipeline that deliver to other places. |

Execution flow of the live system:

```
Actions cron ─► checkout runner(state) + Patchwork ─► pip install requirements.txt (FastAPI, SQLAlchemy, asyncpg… )
  ─► build 4 sandbox images (py3.12–3.15) ─► install Claude Code ─► claude -p "/patchwork-bot run"
       LLM reads SKILL.md and decides, step by step:
       watch (gh pr/issue view per open item) → discover.py → per repo: clone, grep policy,
       baseline tests, parallel "lens" subagents, dedupe via gh search, write test,
       sandbox.py, fix, cold-review subagent, gh issue/pr create, state.py add
  ─► rsync ~/.patchwork-bot → runner/state, git commit + push
```

Outcomes from the local seed state (snapshot of 2026-11-10, before the move to Actions): 23 submissions. 14 merged, 3 closed, 5 PRs open, 1 issue open. 8 repos are now trusted and 7 are do-not-contact. That is **14/17 merged among decided items (82%)**. For comparison, the AIDev dataset reports 82.6% acceptance for human PRs and 71.3% for Claude Code PRs ([Watanabe et al. 2025](https://arxiv.org/html/2509.14745v3)). The precision is good. The bottlenecks are throughput, determinism and cost.

### 1.2 Structural bottlenecks

1. **The control plane is prose that an LLM interprets.** Ordering, branching, retry budgets, the choice of submission channel, and the "fails for the reason claimed" judgement all live in `SKILL.md`. Each run is a fresh, non-deterministic interpretation of it. None of that control flow can be unit-tested, replayed or diffed. Only `state.py` is enforced in code.
2. **The live path depends on the dead app.** `sandbox.py` puts `backend/` on `sys.path`, imports `app.sandbox_service`, and switches images by mutating module globals (`sb.SANDBOX_DOCKER_IMAGE = …`) on each attempt. `discover.py` imports `app.contribution_service.is_english_text`. As a result, every CI run installs FastAPI, SQLAlchemy and asyncpg just to reach two functions.
3. **Dedupe identity is free text written by an LLM.** `fingerprint()` hashes `repo|kind|file|title`, and `title` is whatever the model wrote. The same bug with a reworded title gets a new fingerprint, so `seen` and `drop` miss it and the bot can find it again.
4. **The proof oracle is judged by an LLM, not checked mechanically.** "Must fail for the reason claimed, not an import error" is an instruction to the model. Nothing parses the pytest outcome, checks where the failure was raised, or reruns the test to catch flakes.
5. **Environment setup is where yield is lost.** The skill accepts that many repos get skipped at baseline ("test suite won't run in the sandbox"). The causes are a fixed image matrix, `pip --only-binary=:all:`, no reading of the repo's own CI recipe, and no reuse between runs. Every audit rebuilds from zero.
6. **Watch latency is 24 hours.** Maintainer replies are only read at the next daily run. The skill itself records the cost: a fast maintainer fixed an invited follow-up (#989) themselves before the bot acted.
7. **Finding generation is a single strategy.** Cold LLM "lens" subagents read code with no execution signal, no static taint analysis, no property testing and no doctest execution. Precision comes from the later proof step, which spends the most expensive work on the weakest candidates.
8. **State is one mutable JSON blob.** It is rewritten in place and rsynced into git. It has no history of transitions, no integrity check, and nothing to reconcile it against GitHub if a run dies between `gh pr create` and `state.py add`. In that case the PR exists but the cap and the one-open-item-per-repo rule never learn about it.
9. **There is a latent clock bug in the cap.** `check()` compares `date.today()` (local time) with `created_at[:10]` (UTC). On the Mac in IST, between 00:00 and 05:30 the daily cap counts the wrong day.
10. **There is no evaluation harness for the live path.** `benchmarks/run.py` exercises the dead API's sandbox. Changing a prompt or model has no regression gate.
11. **Everything runs in one 150-minute LLM session.** Context accumulates across repos, and work that needs no model (cloning, environment setup, test runs, GitHub reads) runs inside it.

---

## 2. Prior art and literature

### 2.1 Open-source landscape

| Project | What it gets right | Where it breaks for Patchwork's problem |
|---|---|---|
| **SWE-agent** (Yang et al., 2024, [arXiv 2405.15793](https://arxiv.org/abs/2405.15793)) | Agent-computer interface: purpose-built, bounded tools (windowed file viewer, linted edit) beat raw shell. | Issue-in, patch-out. No discovery, no proof oracle, no delivery etiquette. |
| **OpenHands** ([ICLR'25, 2407.16741](https://arxiv.org/html/2407.16741v2); SDK [2511.03690](https://arxiv.org/html/2511.03690v2)) | V1 rebuilt a monolithic, sandbox-centric design into an **event-sourced state model with deterministic replay**, immutable agent config and typed tools. Workspaces (Docker, remote) are pluggable. | General-purpose. Its agent loop is the policy, which is the same weakness as `SKILL.md`. |
| **Agentless** ([2407.01489](https://arxiv.org/html/2407.01489v2)) | A **fixed pipeline** (localize → repair → validate with generated reproduction tests → rerank). The LLM never picks the next action. It was cheaper than the agentic systems of its time and scored higher. | Needs an issue as input. Its reproduction tests are not checked for why they fail. |
| **AutoCodeRover** ([2404.05427](https://arxiv.org/html/2404.05427v3)) | AST-structured code search plus **spectrum-based fault localization**. About $0.43 per issue. | Validation is optional and limited to the existing tests. |
| **Buttercup** (Trail of Bits, AIxCC 2nd place, [open source](https://blog.trailofbits.com/2025/08/08/buttercup-is-now-open-source/)) | Discovery is driven by fuzzers and static analysis, and **only crashing inputs become findings**. A multi-agent patcher separates concerns. Runs on a laptop. | Built around C/Java and OSS-Fuzz harnesses. Python support is thin. |
| **Hypothesis** + **agentic PBT** ([Maaz, DeVoe, Hatfield-Dodds, Carlini 2025](https://arxiv.org/pdf/2510.09907)) | An LLM infers properties of a module's public API and writes Hypothesis tests. Shrinking produces a minimal counterexample. Found real bugs in NumPy, SciPy and pandas across 100 packages with few false alarms. | It finds bugs but does not fix or deliver them. |
| **Repo2Run** ([2502.13681](https://arxiv.org/html/2502.13681)) / **RepoLaunch** ([2603.05026](https://arxiv.org/html/2603.05026v1)) | Agents that build an executable environment, run tests, **roll back failed commands**, and iterate on the Dockerfile. Repo2Run reports 86% success on 420 Python repos. RepoLaunch powers SWE-bench-Live. | Environment only. |

Adjacent production systems: **Google CodeMender** ([DeepMind, Oct 2025](https://deepmind.google/discover/blog/introducing-codemender-an-ai-agent-for-code-security/)) upstreamed 72 fixes in six months. It uses an LLM critique of original against modified code for regression checks, and humans review every patch before upstream submission. **AIxCC** ([SoK, 2602.07666](https://arxiv.org/html/2602.07666v1)): the top three systems (Atlantis, Buttercup, RoboDuck) all treat finding a bug as producing an input that demonstrably crashes the code, and patching as a step validated by execution.

### 2.2 Foundational literature

- **Delta debugging**: Zeller & Hildebrandt, *Simplifying and Isolating Failure-Inducing Input*, IEEE TSE 2002. `ddmin` minimizes both the failing input and the fix.
- **QuickCheck**: Claessen & Hughes, ICFP 2000. The property-based testing foundation that Hypothesis implements.
- **Spectrum-based fault localization**: Jones & Harrold (Tarantula, ASE 2005); Abreu et al. (Ochiai, 2007).
- **Patch overfitting**: Smith et al., *Is the Cure Worse Than the Disease?*, FSE 2015. Tests alone accept overfitting patches, so you need held-out regression tests and independent review.
- **Flaky tests**: Luo et al., *An Empirical Analysis of Flaky Tests*, FSE 2014. Rerun and isolate before trusting a fail→pass result.
- **Benchmarks of real bugs**: Defects4J (Just et al., ISSTA 2014); **BugsInPy** (Widyasari et al., FSE 2020; 493 real bugs across 17 Python projects).
- **Isolation**: gVisor (Young et al., *The True Cost of Containing*, HotCloud 2019); Firecracker (Agache et al., NSDI 2020).
- **Event sourcing and the transactional outbox**: exactly-once effects on top of at-least-once execution.

### 2.3 Research from 2024 to 2026 that shapes the design

- **IRIS** ([ICLR 2025, 2405.17238](https://arxiv.org/html/2405.17238v3)): an LLM mines CWE-specific taint specifications for CodeQL, then an LLM filters the alarms in context. It detected 55 vulnerabilities against CodeQL's 27 on CWE-Bench-Java. This is the template for the security lane.
- **Otter / e-Otter++** ([2502.05368](https://arxiv.org/html/2502.05368v2), [2508.06365](https://arxiv.org/html/2508.06365v1)): generating reproduction tests from a bug description. e-Otter++ uses execution feedback from imperfect candidate patches to pick the one final test. It reaches 52.5% fail→pass on SWT-bench Lite and 63.0% on TDD-Bench Verified.
- **Agentic PR acceptance**: Watanabe et al. found 83.8% accepted, most rejections due to project context. The [failed-PR study (2601.15195)](https://arxiv.org/html/2601.15195v1) found bug-fix and performance PRs merge least often. [Why agentic PRs get rejected (2602.04226)](https://arxiv.org/html/2602.04226v1).
- **Maintainer saturation**: curl ended its bug bounty in January 2026 after AI-generated reports flooded it ([Stenberg, Jul 2025](https://daniel.haxx.se/blog/2025/07/14/); [The Register, Jan 2026](https://www.theregister.com/2026/01/21/curl_ends_bug_bounty/)). Strict volume limits, executable proof and a private channel for security findings are therefore **functional requirements of the mission**, not legacy habits. v2 enforces them in typed code instead of prose.

---

## 3. Architectural shift: what changes and why

| Layer | Discarded | Replacement | Justification |
|---|---|---|---|
| Control plane | LLM interprets `SKILL.md` each run | A **deterministic stage machine in Python**. LLMs are only called inside bounded stages with typed input and output. | Agentless (fixed pipeline beats a free agent loop); OpenHands V1 (immutable config, replay) |
| State | Mutable `state.json`, rsynced into git | **Append-only, hash-chained JSONL event log**, projected into in-memory SQLite at startup. GitHub is the reconciliation source of truth. | Event sourcing with deterministic replay (OpenHands SDK); git-diffable and mergeable |
| Side effects | `gh` calls issued by the model | A **transactional outbox**: an intent event, then an idempotent write carrying a hidden marker, then a confirm event. This is the only module that holds the GitHub write token. | Exactly-once effects. Prompt injection from untrusted repo text cannot reach a write tool. |
| Ingestion / discovery | Trending HTML scrape, GraphQL per repo, fixed receptiveness thresholds | Batched GraphQL (aliased, about 20 repos per call, ETag cache) and **Thompson sampling** over Beta posteriors of each repo's acceptance | The thresholds become a principled explore/exploit allocation that learns from our own outcomes |
| Policy gate | The model greps for "AI", "CLA" and "bot" | A deterministic extractor (files, YAML workflow parse for guards, CLA-bot detection) plus a structured LLM classifier, cached by blob SHA | Repeatable, and costs nothing when re-checked |
| Environment | 4 pre-built images, wheel-only pip, step-down retry loop | A **uv-native environment builder**: deterministic recipe from the lockfile, `pyproject` groups, tox/nox and the CI workflow, then a rollback-capable env agent. Environments are snapshotted to GHCR, keyed by hash. | Repo2Run/RepoLaunch (86%); uv resolves and installs in seconds |
| Isolation | Docker with runc, cap-drop and a read-only root | The same flags with **gVisor `runsc`**. Two phases: the build has network behind an allowlisted proxy; the tests run with `--network=none`. | User-space kernel boundary for running untrusted code |
| Finding engine | Cold LLM lenses only | A **portfolio of candidate generators**: agentic PBT (Hypothesis), doctest/README example execution, IRIS-style CodeQL+Semgrep taint for security, and the LLM bug lens. **A candidate exists only once it is an executable failing check.** | AIxCC (crash = finding), agentic PBT, IRIS |
| Verification | LLM judges "fails for the right reason"; one cold reviewer | A **mechanical oracle**: JUnit XML and traceback analysis, a failure frame inside the package source, 3/3 deterministic reruns, coverage-based test impact analysis before and after, `ddmin` patch minimization, the repo's own linters. Then a **two-judge LLM panel** only for "would a maintainer want this". | Smith 2015 (overfitting), Luo 2014 (flakes), Zeller 2002, CodeMender critique |
| Dedupe | sha1 of an LLM-written title | A **semantic fingerprint**: `(repo, module qualname, function qualname, exception type, normalized failing-input shape)`, plus a GitHub search on the qualname and exception, plus an LLM duplicate judge | The identity comes from the code, not from prose |
| Watch | Once a day, a model call per open item | A **notifications poller** every 15 minutes (`GET /notifications?participating=true`, `If-Modified-Since`). The model is called only on a new maintainer event. | Latency drops from 24 h to 15 min, and quiet periods cost nothing |
| Delivery | Three skills that duplicate the pipeline | One pipeline with **delivery adapters**: `oss` (issue/PR), `client` (private report bundle), `bounty` (private queue) | One proven core, several sinks |
| Operator UI | FastAPI, Postgres and a React dashboard | **Deleted.** `$GITHUB_STEP_SUMMARY` run reports, `patchwork status`, and GitHub itself (draft PRs) | The dashboard has not been on the critical path since October |
| Evaluation | `benchmarks/run.py` against the dead API | A **bench harness that gates CI**: re-proving historical submissions, BugsInPy, SWT-bench Lite, and a negative set | Prompt or model changes become measurable regressions |

---

## 4. Target architecture

### 4.1 Topology

```mermaid
flowchart LR
  subgraph Triggers
    C1[cron 04:30 UTC: run]:::t
    C2[cron */15: watch]:::t
    C3[workflow_dispatch: audit repo / client / bench]:::t
  end
  subgraph Kernel["patchwork kernel (deterministic Python)"]
    EL[(events/*.jsonl<br/>hash-chained)]
    PJ[[SQLite projection<br/>in-memory]]
    POL{{policy.py<br/>caps · DNC · cool-downs}}
    ORC[orchestrator<br/>stage machine]
    OUT[outbox<br/>sole GH write token]
  end
  subgraph Stages
    D[discover<br/>GraphQL batch + Thompson]
    G[gate<br/>policy extractor + classifier]
    E[envbuild<br/>uv recipe → env agent → GHCR snapshot]
    H[hunt portfolio<br/>PBT · doctest · CodeQL/Semgrep+LLM · LLM lens]
    P[prove oracle<br/>junit · reruns · TIA · ddmin]
    F[fix agent<br/>≤3 attempts]
    R[review panel<br/>2 independent judges]
    W[watch<br/>notifications → triage]
  end
  subgraph Sandbox["gVisor runsc"]
    SB1[build phase<br/>egress proxy: PyPI only]
    SB2[test phase<br/>network=none]
  end
  C1 & C3 --> ORC
  C2 --> W
  EL --> PJ --> POL --> ORC
  ORC --> D --> G --> E --> H --> P --> F --> P
  P --> R --> OUT
  E --> SB1
  H & P --> SB2
  W --> ORC
  OUT -->|intent/confirm| EL
  ORC -->|stage events| EL
  OUT -->|oss| GH[(GitHub)]
  OUT -->|client| CR[(private report bundle)]
  OUT -->|bounty| BQ[(private bounty queue)]
  GH -.reconcile by marker.-> OUT
  classDef t fill:#eee,stroke:#999
```

Control rule: **stages never call each other and never write outside their sandbox.** A stage reads a typed input, writes a typed output event, and the orchestrator chooses the next stage from the projection. Only `outbox` reaches GitHub writes, and only from typed records.

### 4.2 Module specifications

**Runtime.** Python 3.14, managed with `uv` (single `pyproject.toml` and `uv.lock`). Concurrency uses `anyio` task groups with bounded `CapacityLimiter`s: `llm=4`, `sandbox=os.cpu_count()//2`, `gh_read=8`, `gh_write=1`. Dependencies: `githubkit` (async, typed REST and GraphQL, built-in rate-limit handling), `pydantic` v2 for every record, `claude-agent-sdk` for agentic stages (same Claude Code runtime and OAuth token the runner already uses), `anthropic` for single-shot structured judgments, `hypothesis`, `coverage`, `junitparser`, `semgrep`, the CodeQL CLI. Nothing else.

**`events.py`: the event log.**
- Format: one JSON object per line in `state/events/YYYY-MM.jsonl`: `{seq, ts (UTC, RFC 3339), type, key, data, prev, hash}`. `hash = sha256(prev || canonical_json(body))`.
- Event types: `RepoDiscovered{is_ai}`, `RepoGated{verdict, cla_url, ai_policy, guard}`, `EnvBuilt{image_digest, recipe_hash}|EnvFailed{reason, ttl}`, `CandidateFound{fp, generator}`, `Proven{fp, oracle_report}`, `Dropped{fp, reason}`, `Deferred{fp}`, `Reviewed{fp, verdicts}`, `WriteIntent{op, marker}`, `WriteConfirmed{op, url, number}`, `ItemStatus{id, status}`, `MaintainerEvent{id, kind}`.
- At load time, verify the chain. Rebuild an in-memory SQLite (`repos`, `items`, `findings`, `writes`) by folding the events. A full replay of ten thousand events takes under 100 ms.
- Writes go through `fsync` on append. The runner commits `state/` after every stage boundary as well as at job end, so a killed job loses at most one stage.

**`policy.py`: pure functions over the projection.**
`may_submit(proj, repo, now_utc) -> Allow | Refuse(reason)`. It enforces the daily cap (UTC day), one open item per repo, at most 2 new repos per rolling 7 days, the AI share (a repo that is not an AI project is refused if 3 of the last 9 new submissions already went to such repos, and a repo with no `is_ai` label counts as not AI; trusted repos are not exempt, while work on items already open is not a new submission), do-not-contact, a 14-day audit cool-down, review and CI round limits, and a pacing minimum of 1 s between content-creating writes. GitHub's secondary limits cap these at about 80 per minute and 500 per hour. No I/O. These functions are property-tested.

**`discover.py`.** GraphQL searches with the base query `language:Python stars:>N pushed:>now-30d archived:false fork:false`: one per AI topic (`llm`, `ai-agents`, `rag`, `machine-learning`, `deep-learning`, `generative-ai`, `mcp`), merged, plus one without a topic for the other-repo allowance. Then aliased batches of about 20 repos fetching languages, topics, README blob, open PR count, and the last 100 closed PRs with `authorAssociation`. Results are cached with an ETag for 7 days. Per repo:
- prior `Beta(α₀, β₀)` from the outsider merge rate, sample-size weighted with α₀+β₀ = 10
- posterior adds our own merged / rejected counts
- score = Thompson sample × Python-share × English flag × (1 − backlog penalty)

Topics are set by the repo itself, so they only find candidates: the small model reads the description and README and sets `is_ai` by the definition at the top of this document. AI repos are ranked first and the rest only fill slots they leave empty. The run takes the top K that pass `policy.may_submit`. Language detection drops `langdetect` for a CJK-ratio check plus a `fasttext` lid.176 model check, so the backend import disappears.

**`gate.py`.** A deterministic pass first: CONTRIBUTING, AI_POLICY, CODE_OF_CONDUCT, `.github/` templates, and a YAML parse of `.github/workflows/*` for known guard actions and close-PR jobs. CLA detection uses `cla-assistant`, `CLA` check names and `easycla`. Then one structured-output call to the small model returns `{ai_stance: ban|conditional|silent, disclosure_rules, issue_first: bool, outside_contribs: bool}`. Cached by the tree SHA of the policy files. Verdicts are `dnc`, `draft_gated` or `open`.

**`env/`: builder, sandbox, cache.**
- *Recipe resolution, deterministic, in order.* If there is a `uv.lock`, `uv sync --all-extras --group test`. Otherwise PEP 735 `[dependency-groups]`, then `[project.optional-dependencies]` keys matching `test|tests|dev|testing`, then `requirements*test*.txt`, tox `deps`, or nox sessions. Next, parse the CI workflow's `run:` steps for the pytest invocation and `apt-get install` packages. Python version comes from `uv python install` against `requires-python`, so the base image is a single `debian:slim` image with uv.
- *Env agent fallback* (Repo2Run pattern), at most 12 steps. The model proposes one shell command at a time inside the build container. Each successful command is committed as a layer (`docker commit`); a failure rolls back to the last good layer. Success criterion: `pytest --collect-only -q` collects at least 1 test from the repo and a sampled test file passes.
- *Isolation.* `docker run --runtime=runsc --read-only --cap-drop=ALL --security-opt no-new-privileges --pids-limit 256 --memory 4g --cpus 2 --user uid:gid`, with tmpfs `/tmp`. Build phase: a user-defined network whose only egress is a `squid` sidecar allowlisting `pypi.org`, `files.pythonhosted.org`, `github.com` (for VCS deps) and `deb.debian.org`. Test phase: `--network=none`, `PYTHONHASHSEED=0`, `-p no:randomly -p no:cacheprovider`. No secrets are ever in the container environment.
- *Cache.* The image is pushed to `ghcr.io/<operator>/pw-env:<sha256(repo, recipe_hash, python)>` in a private package. A re-audit of the same repo with an unchanged lockfile starts warm. Failures are recorded as `EnvFailed` with a 14-day TTL keyed on the recipe hash, so a broken repo is retried only after its dependencies change.

**`hunt/`: candidate generators.** Each one emits a `Candidate{fp, kind, target_qualname, check_source, evidence}` whose `check_source` is an executable pytest file. Prose-only candidates are rejected at the schema level.
1. `doctest.py`: run `pytest --doctest-modules --doctest-glob="*.md" --doctest-glob="*.rst"` over the package and docs. A failing documented example is the cheapest proof there is: the docs are the spec.
2. `pbt.py`: agentic property-based testing following Maaz et al. Rank functions by size, internal ones included (tested through the public API that reaches them), then have the agent write Hypothesis properties: round-trip, idempotence, invariants stated in docstrings, and comparison against a reference oracle (stdlib, NumPy, an older version). Runs use `max_examples=500` and `deadline=None` inside the test sandbox. Shrinking yields the minimal input.
3. `static.py`, security lane: Semgrep `p/python` rules plus CodeQL `python-security-extended`, with **IRIS-style LLM-mined source and sink specifications** for the repo's own public entry points. The LLM triages each alarm in context, and survivors become PoC test tasks (write outside the root, marker command, pickle load, monkeypatched SSRF URL), guided by `references/security-sinks.md`.
4. `llm_lens.py`: the existing bug-hunter lens, kept as one generator among four. It must emit a failing test, not a narrative. Each piece of source is read up to three times; a small scope that gave fewer than 6 bugs is read on, to about 12 reads in all.

**`prove/oracle.py`: the mechanical proof.** A candidate becomes `Proven` only when every check passes:
- On the base commit, the test fails in **3 of 3** runs with identical outcomes.
- The outcome parsed from JUnit XML is `failure`, never `error`, so collection, import and fixture errors are rejected.
- The innermost non-test traceback frame lies inside the package source tree (the module set from `coverage` of the package), and the exception type is `AssertionError` or the type declared in the candidate.
- **Test impact analysis.** Run the full suite once per environment build under `coverage run --context=test` (cached with the image). Map changed lines to the tests that cover them. Run that set before and after the fix and require `failures_after ⊆ failures_before`.
- With the fix applied, the new test passes 3/3, and so does the exact input a Hypothesis test reported, replayed on its own.
- **`ddmin` over the fix hunks.** Drop any hunk whose removal keeps the test green, so the minimal fix is what ships.
- The repo's own `pre-commit run --files <changed>` (or ruff/flake8 with the repo's config) is clean on changed lines, because a PR that fails CI on lint is a self-inflicted rejection.

**`fix.py`.** An Agentless-style fix stage. Localize from the failing frame and SBFL over the impacted tests, then generate N=3 candidate patches in parallel. Each candidate goes through the oracle, and the smallest passing diff wins. If none pass after 3 rounds, the candidate is `Dropped`. A fix that passes review is then widened to nearby code with the same mistake, if the model can write a second test that still fails with that fix in place. The wider fix goes through the oracle with both tests and through both judges again, and the first fix stands if it fails either.

**`review.py`.** Two independent judges with different prompts: one framed as the maintainer ("would you merge this, and does it fit the project's conventions?"), one as an adversarial critic in the CodeMender style that reads the original against the modified code ("what behaviour changed beyond the bug?"). Both get the diff, the test, the oracle report and the repo's CONTRIBUTING. Both must return `PASS`. A single `REVISE` gets one revision cycle. Security findings add an exploitability judge (is the input attacker-controlled, and is it in the program's exclusions).

**`dedupe.py`.** Fingerprint = `sha256(repo, module, qualname, exc_type, input_shape)`, where `input_shape` is the type skeleton of the shrunk input. Then a GitHub search (`repo:X is:issue,pr <qualname> <exc_type>`, open and closed) and advisory search for security findings, then an LLM duplicate judge on the top 5 hits.

**`outbox.py`.** The only holder of `PATCHWORK_GH_TOKEN`. Each operation goes through this sequence:
1. `policy.may_submit`.
2. Append `WriteIntent{marker}`, where `marker = "<!-- pw:{fp}:{op} -->"` is embedded in the body.
3. Search for the marker (`author:@me` plus the marker). If it already exists, adopt it; otherwise perform the write.
4. Append `WriteConfirmed`.
On resume, any intent without a confirm is reconciled the same way, which gives exactly-once writes. Bodies are rendered from Jinja templates (issue, PR, disclosure line, the repo's stricter disclosure rules) with LLM-authored fields length-capped and stripped of HTML and mentions.

**`watch.py`.** `GET /notifications?participating=true` with `If-Modified-Since` every 15 minutes, in its own cheap workflow. For each thread tied to an open item, fetch the timeline and keep only events from `OWNER`, `MEMBER` or `COLLABORATOR` humans. Classify them with the small model into `invitation | rejection | question | changes_requested | follow_up_invite(#N) | noise`. CI state comes from `check_suite` results. Events drive the orchestrator directly: an invitation re-runs the oracle on the current HEAD and pushes the PR; a rejection marks the repo do-not-contact.

**`deliver/`.** `oss.py` (draft-gated → draft PR; untrusted and small → issue + PR; untrusted and large or issue-first → issue; trusted → PR), `client.py` (a signed tarball with report.md, tests, patches and oracle reports; wipe on retention), `bounty.py` (the private queue, never GitHub).

**`llm.py`.** One gateway. Model routing: the large model for hunt and fix agents, the mid model for review judges, the small model for gate, watch triage and dedupe. A token bucket per model honours `retry-after` and backs off exponentially with full jitter on 429 and 529. Every call is recorded as an event (`model, tokens_in/out, cost, stage, fp`) for the cost ledger. Prompts live in `prompts/*.md`, are versioned, and their hash is stored on each event.

### 4.3 Failure modes and deterministic mitigations

| Failure | Detection | Mitigation |
|---|---|---|
| Job killed mid-run (timeout, runner loss) | Open stage with no terminal event | Stages are idempotent and keyed by `(fp, stage)`. The next run replays the log and resumes. `state/` is committed at every stage boundary. |
| Write succeeded but confirm was lost | `WriteIntent` without `WriteConfirmed` | Outbox reconcile by marker search before any new write |
| Event log corruption or hand edit | Hash-chain mismatch at load | Refuse all writes, truncate to the last valid prefix, rebuild `items` from GitHub (`author:@me` plus markers) as the source of truth, append a `Reconciled` event |
| Two schedulers or overlapping jobs | — | Actions `concurrency: patchwork` plus a lease event with TTL in the log. A second writer sees an unexpired lease and exits. |
| LLM 429/529, overload or outage | HTTP status | Token bucket plus jittered backoff (base 2 s, cap 120 s, 6 tries). After that the stage parks as `Deferred(reason=llm)` and resumes next run. |
| GitHub secondary rate limit | 403 with `retry-after` or a secondary-limit message | `gh_write` limiter = 1, at least 1 s between writes, honour `retry-after`. githubkit handles retry. |
| Malformed LLM output | pydantic validation | Structured outputs with JSON schema, one repair retry with the validation error, then drop the candidate with `reason=schema` |
| Prompt injection in repo text (README, issues, comments) | — | Stages that read repo text have no network and no write tools, and their outputs are typed records. The outbox renders from templates. Maintainer text goes only to a classifier with an enum output. |
| Sandbox escape attempt or resource abuse | runsc, pids, memory and timeouts | gVisor, no secrets in the container, `network=none` in the test phase, 2 CPU / 4 GB / 256 pids, wall-clock kill. The temp root is deleted in a `finally` block and stale roots older than 6 h are swept. |
| Flaky test passes as proof | Outcome differs across 3 reruns | Reject. Record `Dropped(reason=flaky)` with the fingerprint so it is not regenerated. |
| Overfitting patch | TIA before/after diff; critic judge | `failures_after ⊆ failures_before` over impacted tests, plus `ddmin`, plus the adversarial reviewer |
| Upstream moved between proof and submit | Base SHA differs from HEAD | Rebase the patch onto the new HEAD and re-run the full oracle. On conflict, return to `fix`. |
| Environment cannot be built | Env agent exhausts its steps | `EnvFailed` with a 14-day TTL keyed on the recipe hash. The repo is not marked do-not-contact. |
| Model or prompt drift | Bench regression in CI | Changes to `prompts/` or the model config must pass the bench gate (§5) before they merge. |
| Clock skew or day boundaries | — | All timestamps UTC. Caps are computed on UTC days from the event `ts`, never from local time. |
| Maintainer rejects, or a bot or guard closes the PR | `watch` classification | Rejection marks the repo do-not-contact permanently. A stale-bot close sets `closed` but not do-not-contact. A guard close marks do-not-contact without any appeal. |

---

## 5. Phased rebuild plan

Target repository layout (it replaces `backend/`, `frontend-lovable/`, `benchmarks/`, `requirements.txt`, `setup.sh`, `Dockerfile.sandbox` and the three skills' `scripts/`):

```
Patchwork/
├── pyproject.toml  uv.lock
├── src/patchwork/
│   ├── cli.py                 # patchwork run|watch|audit|client|bench|status|reconcile
│   ├── events.py  projection.py  policy.py  orchestrator.py  outbox.py  llm.py
│   ├── discover.py  gate.py  dedupe.py  fix.py  review.py  watch.py
│   ├── env/      recipe.py  agent.py  sandbox.py  cache.py  proxy/squid.conf
│   ├── hunt/     doctest.py  pbt.py  static.py  llm_lens.py
│   ├── prove/    oracle.py  impact.py  minimize.py
│   ├── deliver/  oss.py  client.py  bounty.py
│   └── templates/  issue.md.j2  pr.md.j2  feature.md.j2  client_report.md.j2
├── prompts/                    # versioned; hash recorded per LLM event
├── images/base.Dockerfile      # debian-slim + uv, one image
├── bench/  cases/{history,bugsinpy,swt_lite,negative}/  run.py
├── tests/                      # unit + property tests (hypothesis) for kernel
├── .claude/skills/patchwork/SKILL.md   # thin: "run `patchwork <cmd>` and summarise"
└── ci/  run.yml  watch.yml  bench.yml  # copied into the private runner repo
```

### Phase 0: bench first (measure before replacing)
- Build `bench/`:
  - `history`: the 14 merged submissions, each with its parent SHA and the bug's test. Expected: re-proven.
  - `negative`: the 8 dropped findings and 3 closed items. Expected: not proven.
  - `bugsinpy`: 30 bugs sampled from BugsInPy, less 5 no finder could fairly pass (`UNFAIR` in `bench/build_external.py`).
  - `swt_lite`: 50 SWT-bench Lite instances for reproduction-test generation.
- Metrics: env build success, F→P rate, proof precision on the negative set, recall on BugsInPy and history, cost and wall time per proven finding.
- **Gate:** bench runs headless on Actions in under 90 minutes. A baseline number is recorded for the current skill on `history` and `negative`.

### Phase 1: kernel (events, policy, outbox, CLI)
- One-time migration `state.json → events` (synthetic `Imported` events), with the 23 items reconciled against GitHub by URL and their repos labelled `is_ai`, so the AI share counts past submissions.
- Property tests: for any generated event history, `policy.may_submit` equals the reference implementation ported from `state.py` (except the UTC-day fix and the AI share, which v1 does not have and which gets its own property test). Hash-chain tampering is always detected.
- Fault-injection test: kill the outbox at each of the 4 steps, 1,000 random runs; zero duplicate writes against a fake GitHub.
- **Gate:** 100% policy equivalence on the replayed history; 0 duplicate writes; log replay of 10k events in under 100 ms.

### Phase 2: environment
- Recipe resolver, runsc sandbox, egress proxy, env agent with rollback, GHCR cache.
- **Gate:**
  - At least 80% env success (tests collected and a sampled file passing) on 50 repos drawn from `discover` output. The current skill's rate is measured on the same 50 in Phase 0.
  - Cold build median under 4 minutes; warm start under 30 seconds.
  - Zero network egress observed in the test phase, verified by a canary test that attempts DNS and HTTP.

### Phase 3: proof oracle
- `oracle.py`, `impact.py` and `minimize.py`.
- **Gate:**
  - All 14 `history` bugs re-prove.
  - 0 of 11 `negative` items reach `Proven`.
  - A synthetic flake (random failure 1 in 3) is rejected 100% of the time.
  - An injected import-error test and a fixture-error test are always classified `error`, never `Proven`.

### Phase 4: hunt portfolio, fix and review
- doctest → PBT → static/IRIS → LLM lens, then the fix agent and the two-judge panel.
- **Gate (bench):**
  - BugsInPy-25 recall of at least 40% end to end (proven, fixed, and the fix passes the project's own test for the bug): 10 of 25.
  - At least 90% of `Proven ∧ PASS` outputs are true bugs, by manual label on 30 samples.
  - Median cost per proven finding at or below the Phase 0 baseline.
  - SWT-Lite F→P of at least 45%.

### Phase 5: watch and delivery
- `discover.py` and `gate.py`, including the `is_ai` label and the AI share in `policy.py`.
- Notifications poller workflow; the `oss`, `client` and `bounty` adapters.
- Shadow mode for 14 days: v2 runs `--dry-run` alongside the live skill on the same discovered repos.
- **Gate:**
  - `is_ai` matches a manual label on at least 45 of 50 discovered repos.
  - At least 80% env success on 50 discovered AI repos. They pull in heavy packages (torch, CUDA wheels) and some need a GPU, so the Phase 2 result does not carry over.
  - v2 proves at least as many findings as v1 on the same repos.
  - Watch latency p95 under 20 minutes.
  - Every v2 draft passes operator spot review.
  - Client mode reproduces the pilot run (3+ proven findings on the pilot commit) with no client code leaving the private bundle.

### Phase 6: cutover and deletion
- Switch the runner repo's workflows to `patchwork run` / `patchwork watch`, then delete `backend/`, `frontend-lovable/`, `benchmarks/`, `requirements.txt`, `setup.sh`, `Dockerfile.sandbox`, the old skills' `scripts/`, `ROADMAP.md` and `TODO.md`.
- **Gate (30 days live):**
  - Merge rate among decided items of at least 82%, the v1 baseline.
  - Zero policy violations (cap, AI share, do-not-contact, security-public), checked by a nightly audit query over the event log.
  - Zero duplicate GitHub writes.
  - Bench green on every prompt or model change.

---

### Sources

Repos and systems: [SWE-agent](https://arxiv.org/abs/2405.15793) · [OpenHands](https://arxiv.org/html/2407.16741v2) · [OpenHands SDK](https://arxiv.org/html/2511.03690v2) · [Agentless](https://arxiv.org/html/2407.01489v2) · [AutoCodeRover](https://arxiv.org/html/2404.05427v3) · [Buttercup](https://blog.trailofbits.com/2025/08/08/buttercup-is-now-open-source/) · [AIxCC SoK](https://arxiv.org/html/2602.07666v1) · [DARPA AIxCC results](https://darpa.mil/news/2025/aixcc-results) · [CodeMender](https://deepmind.google/discover/blog/introducing-codemender-an-ai-agent-for-code-security/) · [Repo2Run](https://arxiv.org/html/2502.13681) · [RepoLaunch](https://arxiv.org/html/2603.05026v1)

Research: [IRIS](https://arxiv.org/html/2405.17238v3) · [Agentic PBT](https://arxiv.org/pdf/2510.09907) · [Otter](https://arxiv.org/html/2502.05368v2) · [e-Otter++](https://arxiv.org/html/2508.06365v1) · [Agentic PRs on GitHub](https://arxiv.org/html/2509.14745v3) · [Failed agentic PRs](https://arxiv.org/html/2601.15195v1) · [Why agentic PRs get rejected](https://arxiv.org/html/2602.04226v1) · [curl: Death by a thousand slops](https://daniel.haxx.se/blog/2025/07/14/) · [curl ends bug bounty](https://www.theregister.com/2026/01/21/curl_ends_bug_bounty/)

Classic: Zeller & Hildebrandt 2002 (delta debugging) · Claessen & Hughes 2000 (QuickCheck) · Jones & Harrold 2005 (Tarantula) · Smith et al. 2015 (patch overfitting) · Luo et al. 2014 (flaky tests) · Just et al. 2014 (Defects4J) · Widyasari et al. 2020 (BugsInPy) · Young et al. 2019 (gVisor) · Agache et al. 2020 (Firecracker)
