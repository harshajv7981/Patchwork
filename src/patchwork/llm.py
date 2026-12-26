"""One gateway for every model call: routing, retries and the cost ledger.

  call(prompt, stage=..., tier="large"|"mid"|"small", fp="", prompt_name="") -> text
  ask(fake or None, prompt, ...) -> text, "" when the call failed (every caller reads "" as a reply
                                    it can't use, so one bad call never ends a run)
  render(name, **fields) -> (prompt text, prompt hash)      prompts live in prompts/<name>.md
  ledger() -> [LlmCall records]; costs(records) -> {calls, cost_usd, tokens_in, tokens_out}

Routing (section 4.2): the large model for hunt and fix, the mid model for the review judges, the
small model for dedupe. Each tier's model is an env setting (PW_MODEL_LARGE, _MID, _SMALL).

Calls go through the Claude Code CLI with no tools (`claude -p --tools ""`), the same runtime and
subscription token the runner already uses. A stage that reads repo text therefore gets text back
and nothing else. The CLI reports an API-equivalent `total_cost_usd` per call; every call becomes
an `LlmCall{model, tier, stage, fp, prompt, prompt_hash, tokens_in, tokens_out, cost_usd, seconds}`
record in the in-memory ledger, and in the hash-chained event log at PW_LEDGER when that is set.

Overload (429, 529, "overloaded") backs off with full jitter, base 2 s, cap 120 s, 6 tries. A call
that runs past TIMEOUT gets one more try. The
subscription's own limit ("hit your limit ... resets") raises UsageLimit at once, so a bench can
stop and resume after the reset. At most LIMIT calls run at once (anyio's llm=4 in the plan).
ponytail: one process-wide semaphore stands in for the per-model token bucket; the CLI exposes no
retry-after to honour.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from patchwork import events
from patchwork.env.agent import CLAUDE, UsageLimit  # one command line and UsageLimit for every call

PROMPTS = Path(__file__).resolve().parents[2] / "prompts"
TIERS = {"large": ("PW_MODEL_LARGE", "claude-sonnet-5-5"), "mid": ("PW_MODEL_MID", "claude-sonnet-5-5"),
         "small": ("PW_MODEL_SMALL", "claude-haiku-5-5")}
LIMIT, TRIES, BASE, CAP, TIMEOUT = 4, 6, 2.0, 120.0, 600
OVERLOAD = re.compile(r"\b(429|529)\b|overloaded|rate.?limit(?!.*resets)", re.I)
SPENT = re.compile(r"usage limit|hit your .*limit|limit.*resets", re.I)

_slots = threading.BoundedSemaphore(LIMIT)
_lock = threading.Lock()
_ledger: list[dict] = []
_log: list[dict] | None = None


def model(tier: str) -> str:
    env, default = TIERS[tier]
    return os.environ.get(env) or default


def render(name: str, **fields) -> tuple[str, str]:
    """prompts/<name>.md with {field}s filled. The hash is of the template, so a prompt edit shows
    in the ledger and a bench comparison can tell runs on different prompts apart."""
    text = (PROMPTS / f"{name}.md").read_text()
    h = hashlib.sha256(text.encode()).hexdigest()[:12]
    # one pass, so a {field} inside quoted repo text is left as it is
    keys = "|".join(map(re.escape, fields)) or "(?!)"
    return re.sub(r"\{(" + keys + r")\}", lambda m: str(fields[m.group(1)]), text), h


def _cli(prompt: str, m: str) -> dict:
    with tempfile.TemporaryDirectory() as cwd:  # no project CLAUDE.md or settings in reach
        r = subprocess.run([*CLAUDE, "--model", m],
                           input=prompt, capture_output=True, text=True, cwd=cwd, timeout=TIMEOUT)
    try:
        data = json.loads(r.stdout)
    except ValueError:
        data = {"is_error": True, "result": (r.stdout + r.stderr)[-500:]}
    return data


def call(prompt: str, *, stage: str, tier: str = "large", fp: str = "", prompt_name: str = "",
         prompt_hash: str = "", cli=None) -> str:
    """The model's text reply. Raises UsageLimit when the subscription window is spent and
    RuntimeError when the call still fails after the retries."""
    m, cli = model(tier), cli or _cli
    t0 = time.monotonic()
    data: dict = {}
    slow = 0
    for attempt in range(TRIES):
        late = False
        with _slots:
            try:
                data = cli(prompt, m)
            except subprocess.TimeoutExpired:
                data = {"is_error": True, "result": f"timed out after {TIMEOUT}s"}
                late, slow = True, slow + 1
        text = str(data.get("result", ""))
        if not data.get("is_error"):
            break
        if SPENT.search(text):
            _record(m, tier, stage, fp, prompt_name, prompt_hash, data, t0, error="usage_limit")
            raise UsageLimit(text[-300:])
        if not (slow < 2 if late else OVERLOAD.search(text)) or attempt == TRIES - 1:
            _record(m, tier, stage, fp, prompt_name, prompt_hash, data, t0, error=text[-200:])
            raise RuntimeError(text[-300:])
        time.sleep(random.uniform(0, min(CAP, BASE * 2 ** attempt)))
    _record(m, tier, stage, fp, prompt_name, prompt_hash, data, t0)
    return str(data.get("result", ""))


def ask(fn, prompt: str, **kw) -> str:
    """call() (or `fn`, a test's fake) for work that can go on without this reply: "" when it fails.
    The ledger has the error. UsageLimit still stops the run."""
    try:
        return (fn or call)(prompt, **kw)
    except UsageLimit:
        raise
    except RuntimeError:
        return ""


def _record(m, tier, stage, fp, prompt_name, prompt_hash, data, t0, error: str = "") -> None:
    u = data.get("usage") or {}
    rec = {"model": m, "tier": tier, "stage": stage, "fp": fp, "prompt": prompt_name, "prompt_hash": prompt_hash,
           "tokens_in": sum(int(u.get(k) or 0) for k in
                            ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")),
           "tokens_out": int(u.get("output_tokens") or 0), "cost_usd": float(data.get("total_cost_usd") or 0),
           "seconds": round(time.monotonic() - t0, 1), **({"error": error} if error else {})}
    global _log
    with _lock:
        _ledger.append(rec)
        path = os.environ.get("PW_LEDGER")
        if path:
            if _log is None:
                _log = events.load(Path(path)) if Path(path).exists() else []
            events.append(Path(path), _log, "LlmCall", fp or stage, rec)


def ledger() -> list[dict]:
    with _lock:
        return list(_ledger)


def costs(records: list[dict]) -> dict:
    return {"calls": len(records), "cost_usd": round(sum(r["cost_usd"] for r in records), 4),
            "tokens_in": sum(r["tokens_in"] for r in records), "tokens_out": sum(r["tokens_out"] for r in records)}


def block(reply: str, lang: str = "python") -> str | None:
    """The fenced code block in a reply (```python ... ```), or None. Of several, the last that defines
    a test, since a reply may also quote the project's code; else the first."""
    blocks = [b for tag, b in re.findall(r"```([\w+-]*)[ \t]*\n(.*?)```", reply, re.S) if tag in (lang, "")]
    return next((b for b in reversed(blocks) if "def test" in b), blocks[0] if blocks else None)


def json_reply(reply: str) -> dict | None:
    """The first JSON object in a reply (fenced or bare), or None."""
    text = block(reply, "json") or reply
    start = text.find("{")
    while start != -1:
        try:
            return json.loads(text[start:text.rfind("}") + 1])
        except ValueError:
            start = text.find("{", start + 1)
    return None
