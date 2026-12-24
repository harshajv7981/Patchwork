"""Is this candidate already known? Architecture §4.2 `dedupe.py`.

Three checks, cheapest first:
1. the fingerprint (hunt.fingerprint: repo, module, qualname, exception type, input shape) is in
   the set this pipeline has already seen;
2. GitHub searches, open and closed, for `repo:X is:issue|is:pr <function> <exception>` and for
   up to three phrases the small model writes from the test, plus the repo's published security
   advisories for a security candidate;
3. the small model judges the top 5 hits of each search against the candidate. A match whose fix is
   already in the audited code (`head`, its commit) is dropped and the rest judged again: the bug
   still fails there, so that fix isn't its fix.

`check` returns {"verdict": "new" | "seen" | "duplicate" | "unsearched", "match": url or fp, "hits": n}.
"unsearched" means there was nothing to search for, or a search or model call failed, so the
candidate may be known: don't submit it.
Pass search=False for benchmarks: their bugs are historic and every one has an issue.
"""
from __future__ import annotations

import json
import re
import subprocess

from patchwork.env.agent import UsageLimit
from patchwork.hunt import Candidate

TOP = 5
ASKS = 3  # the small model misses a match now and then, and a known bug sent again costs more than a call
CLOSER = """query($url: URI!) { resource(url: $url) {
  ... on PullRequest { state mergeCommit { oid } }
  ... on Issue { state timelineItems(itemTypes: CLOSED_EVENT, last: 1) { nodes { ... on ClosedEvent {
    closer { ... on PullRequest { mergeCommit { oid } } ... on Commit { oid } } } } } } } }"""


def gh(path: str, **params) -> list | dict:
    args = ["gh", "api", *([] if path == "graphql" else ["-X", "GET"]), path] + [a for k, v in params.items() for a in ("-f", f"{k}={v}")]
    r = subprocess.run(args, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError(f"gh api {path}: {r.stderr.strip()[:300]}")
    return json.loads(r.stdout or "null")


def searches(cand: Candidate, llm=None) -> list[str]:
    """The function and exception when the bug has them (a test that fails at its own assert names no
    function), then the model's phrases, as plain words so they can't carry search qualifiers."""
    from patchwork import llm as gateway
    func = cand.target_qualname.rsplit(".", 1)[-1]
    exc = (cand.evidence.get("exc") or "").rsplit(".", 1)[-1]
    named = [f"{func} {exc}" if exc not in ("", "AssertionError") else func] if func else []
    prompt, h = gateway.render("dedupe_search", target=cand.target_qualname or "(unknown)",
                               exc=cand.evidence.get("exc", ""), test=cand.check_source[-4000:],
                               output=cand.evidence.get("output", "")[-2000:])
    reply = gateway.json_reply((llm or gateway.call)(prompt, stage="dedupe", tier="small", fp=cand.fp,
                                                     prompt_name="dedupe_search", prompt_hash=h)) or {}
    phrases = reply.get("searches")
    phrases = [" ".join(re.findall(r"\w+", str(p).lower())) for p in phrases[:3]] if isinstance(phrases, list) else []
    return list(dict.fromkeys(q for q in named + phrases if q))


def hits(repo: str, cand: Candidate, terms: list[str]) -> list[dict]:
    """Issues, PRs and advisories that might be this bug, up to TOP of each kind per search."""
    found = {}
    for q in terms:
        for kind in ("issue", "pr"):
            for i in gh("search/issues", q=f"repo:{repo} is:{kind} {q}", per_page=TOP).get("items", []):
                found.setdefault(i["html_url"], {"url": i["html_url"], "title": i["title"],
                                                 "body": (i.get("body") or "")[:1500], "state": i["state"]})
    if cand.evidence.get("security"):
        # ponytail: the repo's own published advisories only; the global database needs the
        # package name, which the env layer knows but the candidate doesn't.
        for a in gh(f"repos/{repo}/security-advisories", state="published", per_page=TOP) or []:
            found[a["html_url"]] = {"url": a["html_url"], "title": a["summary"],
                                    "body": (a.get("description") or "")[:1500], "state": "advisory"}
    return list(found.values())


def judge(cand: Candidate, found: list[dict], llm=None) -> str | None:
    from patchwork import llm as gateway
    listing = "\n\n".join(f"[{i}] {h['state']}: {h['title']}\n{h['url']}\n{h['body']}" for i, h in enumerate(found))
    prompt, h = gateway.render("dedupe_judge", target=cand.target_qualname or "(unknown)",
                               exc=cand.evidence.get("exc", ""), test=cand.check_source[-4000:],
                               output=cand.evidence.get("output", "")[-2000:], hits=listing)
    reply = gateway.json_reply((llm or gateway.call)(prompt, stage="dedupe", tier="small", fp=cand.fp,
                                                     prompt_name="dedupe_judge", prompt_hash=h))
    if not isinstance(reply, dict):
        raise RuntimeError("unreadable reply from the duplicate judge")
    i = reply.get("duplicate")
    return found[i]["url"] if isinstance(i, int) and 0 <= i < len(found) else None


def fixed_in(repo: str, url: str, head: str) -> bool:
    """Is this merged PR, or the PR or commit that closed this issue, already part of `head`?"""
    item = gh("graphql", query=CLOSER, url=url)["data"]["resource"] or {}
    if item.get("state") not in ("MERGED", "CLOSED"):
        return False
    events = (item.get("timelineItems") or {}).get("nodes") or [{}]
    by = item if "mergeCommit" in item else events[0].get("closer") or {}
    oid = by.get("oid") or (by.get("mergeCommit") or {}).get("oid")
    return bool(oid) and gh(f"repos/{repo}/compare/{oid}...{head}", per_page=1)["behind_by"] == 0


def check(repo: str, cand: Candidate, seen: set[str], *, head: str = "", search: bool = True, llm=None) -> dict:
    if cand.fp in seen:
        return {"verdict": "seen", "match": cand.fp, "hits": 0}
    if not search:
        return {"verdict": "new", "match": None, "hits": 0}
    try:
        terms = searches(cand, llm)
        if not terms:
            return {"verdict": "unsearched", "match": None, "hits": 0}
        found = hits(repo, cand, terms)
        left = found
        while (url := next((u for _ in range(ASKS) if left and (u := judge(cand, left, llm))), None)) \
                and head and fixed_in(repo, url, head):
            left = [h for h in left if h["url"] != url]
    except UsageLimit:
        raise
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        return {"verdict": "unsearched", "match": None, "hits": 0, "detail": str(e)[:300]}
    return {"verdict": "duplicate" if url else "new", "match": url, "hits": len(found)}
