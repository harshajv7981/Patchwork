"""Judge a proven finding before anyone sees it. Architecture §4.2 `review.py`.

  review(ctx, cand, test_patch, test_path, fixed) -> {verdict: PASS | FAIL, rounds, judges, fixed}

Two judges on the mid tier, each with the test, its output and the proven fix: a maintainer
(would I merge this and thank the reporter?) and an adversarial critic (argue it isn't a real
bug: undocumented behaviour, a misread spec, a test of the test's own helper, a fix that breaks
the API). Both must say PASS. One REVISE cycle: the notes go back to fix.fix() and the new fix
is judged once more. A security candidate also needs the exploitability judge to say an
attacker can reach it through real entry points.
"""
from __future__ import annotations

from patchwork import fix as fixer
from patchwork.hunt import Candidate, Context

VERDICTS = ("PASS", "REVISE", "FAIL")


def judge(ctx: Context, name: str, cand: Candidate, fixed: dict) -> dict:
    from patchwork import llm
    prompt, h = llm.render(name, repo=ctx.repo, target=cand.target_qualname or "(unknown)", test=cand.check_source,
                           output=(cand.evidence.get("output") or "")[-3000:], fix=fixed["fix_patch"],
                           context=fixer.sources(ctx, fixer.localize(ctx, cand)))
    reply = llm.json_reply((ctx.llm or llm.call)(prompt, stage=f"review.{name}", tier="mid", fp=cand.fp,
                                                 prompt_name=name, prompt_hash=h)) or {}
    v = str(reply.get("verdict", "")).upper() if isinstance(reply, dict) else ""
    return {"judge": name, "verdict": v if v in VERDICTS else "FAIL",
            "notes": str(reply.get("notes", ""))[:2000] if isinstance(reply, dict) else "unreadable reply"}


def panel(ctx: Context, cand: Candidate, fixed: dict) -> list[dict]:
    names = ["review_maintainer", "review_critic"] + (["review_exploit"] if cand.evidence.get("security") else [])
    return [judge(ctx, n, cand, fixed) for n in names]


def review(ctx: Context, cand: Candidate, test_patch: str, test_path: str, fixed: dict) -> dict:
    judges = panel(ctx, cand, fixed)
    rounds = 1
    if all(j["verdict"] != "FAIL" for j in judges) and any(j["verdict"] == "REVISE" for j in judges):
        notes = "\n".join(f"- {j['notes']}" for j in judges if j["verdict"] == "REVISE")
        again = fixer.fix(ctx, cand, test_patch, test_path, notes=notes)
        rounds = 2
        if again["verdict"] != "fixed":
            return {"verdict": "FAIL", "rounds": rounds, "judges": judges, "fixed": fixed,
                    "detail": "no proven fix after the reviewers' changes"}
        fixed, judges = again, judges + panel(ctx, cand, again)
    last = judges[-(3 if cand.evidence.get("security") else 2):]
    ok = all(j["verdict"] == "PASS" for j in last)
    return {"verdict": "PASS" if ok else "FAIL", "rounds": rounds, "judges": judges, "fixed": fixed}
