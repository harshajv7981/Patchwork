"""Is this candidate already known? Architecture §4.2 `dedupe.py`.

Three checks, cheapest first:
1. the fingerprint (hunt.fingerprint: repo, module, qualname, exception type, input shape) is in
   the set this pipeline has already seen;
2. a GitHub search, open and closed, for `repo:X is:issue|is:pr <function> <exception>`, plus
   the repo's published security advisories for a security candidate;
3. the small model judges the top 5 hits against the candidate.

`check` returns {"verdict": "new" | "seen" | "duplicate", "match": url or fp, "hits": n}.
Pass search=False for benchmarks: their bugs are historic and every one has an issue.
"""
from __future__ import annotations

import json
import subprocess

from patchwork.hunt import Candidate

TOP = 5


def gh(path: str, **params) -> list | dict:
    args = ["gh", "api", "-X", "GET", path] + [a for k, v in params.items() for a in ("-f", f"{k}={v}")]
    r = subprocess.run(args, capture_output=True, text=True, timeout=60)
    if r.returncode:
        raise RuntimeError(f"gh api {path}: {r.stderr.strip()[:300]}")
    return json.loads(r.stdout or "null")


def hits(repo: str, cand: Candidate) -> list[dict]:
    """Up to TOP issues, PRs and advisories that might be this bug."""
    func = cand.target_qualname.rsplit(".", 1)[-1]
    exc = (cand.evidence.get("exc") or "").rsplit(".", 1)[-1]
    terms = " ".join(t for t in (func, exc if exc not in ("", "AssertionError") else "") if t)
    if not terms:
        return []  # nothing specific to search on; the judge would see noise
    found = []
    for kind in ("issue", "pr"):
        items = gh("search/issues", q=f"repo:{repo} is:{kind} {terms}", per_page=TOP).get("items", [])
        found += [{"url": i["html_url"], "title": i["title"], "body": (i.get("body") or "")[:1500],
                   "state": i["state"]} for i in items]
    if cand.evidence.get("security"):
        # ponytail: the repo's own published advisories only; the global database needs the
        # package name, which the env layer knows but the candidate doesn't.
        for a in gh(f"repos/{repo}/security-advisories", state="published", per_page=TOP) or []:
            found.append({"url": a["html_url"], "title": a["summary"],
                          "body": (a.get("description") or "")[:1500], "state": "advisory"})
    return found[:TOP * 2]


def judge(cand: Candidate, found: list[dict], llm=None) -> str | None:
    from patchwork import llm as gateway
    listing = "\n\n".join(f"[{i}] {h['state']}: {h['title']}\n{h['url']}\n{h['body']}" for i, h in enumerate(found))
    prompt, h = gateway.render("dedupe_judge", target=cand.target_qualname or "(unknown)",
                               exc=cand.evidence.get("exc", ""), test=cand.check_source[-4000:],
                               output=cand.evidence.get("output", "")[-2000:], hits=listing)
    reply = gateway.json_reply((llm or gateway.call)(prompt, stage="dedupe", tier="small", fp=cand.fp,
                                                     prompt_name="dedupe_judge", prompt_hash=h)) or {}
    i = reply.get("duplicate") if isinstance(reply, dict) else None
    return found[i]["url"] if isinstance(i, int) and 0 <= i < len(found) else None


def check(repo: str, cand: Candidate, seen: set[str], *, search: bool = True, llm=None) -> dict:
    if cand.fp in seen:
        return {"verdict": "seen", "match": cand.fp, "hits": 0}
    found = hits(repo, cand) if search else []
    url = judge(cand, found, llm) if found else None
    return {"verdict": "duplicate" if url else "new", "match": url, "hits": len(found)}
