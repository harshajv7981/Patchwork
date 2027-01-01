"""The bot's bug-hunter lens, kept as one generator of four. It now has to return a failing test,
not a narrative: the model reads the scope's source and replies with a pytest file, the sandbox
runs it once, and only tests that fail become candidates. Each piece is then read again, told the
bugs already found in it: left alone, every read stops at the same easy ones. A small scope that gave
few bugs is read on after that: one read misses a bug that the next may find, and it costs little.

With ctx.issue set (a bug report, as in SWT-bench) the same lens writes a reproduction test for
that report instead, reading the files most similar to the report (BM25 over the repo's .py files,
up to the 27k-token budget SWT-bench Lite's own retrieval setting uses).
"""
from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path
from typing import Iterator

from patchwork.hunt import Candidate, Context, converse
from patchwork.prove import oracle

BATCH = 20_000  # characters of source per model call
READS = 3  # of one piece
LOOKS, ENOUGH = 12, 6  # a scope read fewer times than LOOKS, with fewer bugs than ENOUGH, is read on
RETRIEVE = 100_000  # ~27k tokens
RUNNER_NOTE = {"django": (
    "This project's tests run with Django's own runner (tests/runtests.py), not pytest: write the test "
    "as a class whose name starts with `Test`, subclassing `django.test.SimpleTestCase` (or `TestCase` "
    "when it needs the database), with `self.assert...` checks, and use `tempfile` in place of `tmp_path`.\n\n")}
# where a file may be cut: a top-level or class-level definition, its decorators included
UNIT = re.compile(r"(?m)^(?: {4}|\t)?(?:@.*\n[ \t]*)*(?:async def|def|class)\b")
WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


def place(text: str, a: int) -> str:
    """The comment that opens a piece of `text` cut at `a`: its first line and the class it continues."""
    tops = re.findall(r"(?m)^(?:async def|def|class)\b.*", text[:a])
    inside = f", in `{tops[-1]}`" if text[a:a + 1].isspace() and tops and tops[-1].startswith("class") else ""
    return f"# ... continued from line {text.count(chr(10), 0, a) + 1}{inside}\n"


def chunks(text: str, limit: int) -> list[str]:
    """`text` in pieces of about `limit` characters, cut between definitions where there is one. A later
    piece opens with a comment naming its first line and the class it continues."""
    starts, out, a, head = [m.start() for m in UNIT.finditer(text)], [], 0, ""
    while len(text) - a > limit:
        b = max((s for s in starts if a < s <= a + limit), default=0) or text.rfind("\n", a, a + limit) + 1 or a + limit
        out.append(head + text[a:b])
        a = b
        head = place(text, a)
    return out + [head + text[a:]]


def batches(checkout: Path, files: list[str], limit: int = BATCH, most: int = 24) -> list[str]:
    out, cur = [], ""
    for rel in files:
        try:
            text = (checkout / rel).read_text(errors="replace")
        except OSError:
            continue
        for part in chunks(text, limit):
            piece = f'<file path="{rel}">\n{part}\n</file>\n'
            if cur and len(cur) + len(piece) > limit:
                out.append(cur)
                cur = ""
            cur += piece
    # shortcut: source past `most` batches is not read, raise it when a scope holds over ~480k characters
    return (out + [cur] if cur else out)[:most]


def bm25(checkout: Path, query: str) -> list[str]:
    """Repo .py files (tests excluded) ranked against `query`."""
    root = Path(checkout)
    docs = {}
    for p in root.rglob("*.py"):
        rel = str(p.relative_to(root))
        if ".git" in p.parts or oracle.is_test_code(rel):
            continue
        docs[rel] = p.read_text(errors="replace") + " " + rel
    return rank(docs, query)


def rank(texts: dict, query: str, k1: float = 1.2, b: float = 0.75) -> list:
    """The keys of `texts`, ranked by BM25 against `query`."""
    docs = {key: Counter(w.lower() for w in WORD.findall(text)) for key, text in texts.items()}
    if not docs:
        return []
    avg = sum(sum(c.values()) for c in docs.values()) / len(docs)
    df = Counter(w for c in docs.values() for w in c)
    q = set(w.lower() for w in WORD.findall(query))

    def score(c: Counter) -> float:
        n = sum(c.values())
        return sum(math.log(1 + (len(docs) - df[w] + 0.5) / (df[w] + 0.5)) * c[w] * (k1 + 1)
                   / (c[w] + k1 * (1 - b + b * n / avg)) for w in q if c[w])
    return sorted(docs, key=lambda d: -score(docs[d]))


def hunt(ctx: Context) -> Iterator[Candidate]:
    from patchwork import llm
    if ctx.issue:
        files, size = [], 0
        for rel in bm25(ctx.checkout, ctx.issue):
            n = (ctx.checkout / rel).stat().st_size
            if size + n > RETRIEVE:
                continue
            files.append(rel)
            size += n
            if size > RETRIEVE * 0.9:
                break
        sources = batches(ctx.checkout, files, RETRIEVE, 1)
        prompt, h = llm.render("hunt_issue", repo=ctx.repo, issue=ctx.issue[:20000], sources=sources[0] if sources else "",
                               test_dir=ctx.test_dir or ".", runner_note=RUNNER_NOTE.get(ctx.variant.get("runner", ""), ""))
        yield from converse(ctx, "issue", prompt, h, "", "issue", {"files": files})
        return
    pieces = []
    files = [f for f in ctx.scope if f.endswith(".py") and not oracle.is_test_code(f)]
    for i, src in enumerate(batches(ctx.checkout, files)):
        prompt, h = llm.render("hunt_lens", repo=ctx.repo, sources=src, test_dir=ctx.test_dir or ".")
        evidence = {"files": re.findall(r'<file path="(.*?)">', src)}
        pieces.append((i, prompt, h, evidence, []))
    going, n, reads = pieces, 0, 0
    while going:  # every piece's first read before any second
        n += 1
        on = []
        for piece in going:
            i, prompt, h, evidence, known = piece
            again = ""
            if known:
                again, h = llm.render("hunt_lens_again", found="\n\n".join(c.check_source for c in known))
            found = converse(ctx, "lens", prompt + again, h, "", f"lens{i}_{n}" if n > 1 else f"lens{i}", evidence)
            yield from found
            new = [c for c in found if c.fp not in {k.fp for k in known}]
            known += new
            if n < READS and (new or n == 1):  # a first read that finds nothing gets one more
                on.append(piece)
        reads += len(going)
        if not on and reads < LOOKS and len({c.fp for p in pieces for c in p[-1]}) < ENOUGH:
            on = pieces
        going = on
