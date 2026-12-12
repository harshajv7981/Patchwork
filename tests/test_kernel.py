import importlib.util
import json
import random
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from patchwork import events, outbox, policy

STATE_PY = Path(__file__).resolve().parents[1] / ".claude/skills/patchwork-bot/scripts/state.py"
spec = importlib.util.spec_from_file_location("bot_state_ref", STATE_PY)
ref = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ref)

NOW = datetime(2031, 3, 4, 3, 0, tzinfo=timezone.utc)  # not today, so wall-clock leaks show
STATUSES = ["issue_open", "pr_open", "invited", "merged", "rejected", "closed"]


def random_state(rng: random.Random) -> dict:
    repos = [f"o/r{n}" for n in range(rng.randint(1, 6))]
    iso = lambda: (NOW - timedelta(hours=rng.randint(-2, 24 * 20))).isoformat(timespec="seconds")
    state = {"repos": {}, "items": [], "seen": {}, "deferred": {}}
    for r in repos:
        if rng.random() < 0.6:
            info = state["repos"][r] = {"status": rng.choice(["new", "trusted", "dnc"]), "reason": "x"}
            if rng.random() < 0.5:
                info["audited_at"] = iso()
    for n in range(rng.randint(0, 8)):
        state["items"].append({"id": f"pb-{n + 1:04d}", "repo": rng.choice(repos), "status": rng.choice(STATUSES),
                               "url": f"https://github.com/x/{n}", "created_at": iso()})
    return state


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


class PolicyTests(unittest.TestCase):
    def test_matches_state_py_on_random_histories(self):
        rng = random.Random(1)
        with mock.patch.object(ref, "datetime", FrozenDatetime):
            for _ in range(3000):
                state = random_state(rng)
                repo, audit = f"o/r{rng.randint(0, 6)}", rng.random() < 0.5
                self.assertEqual(policy.may_submit(state, repo, NOW, audit=audit),
                                 ref.check(state, repo, audit=audit), state)


class LogTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "events.jsonl"

    def tearDown(self):
        self.dir.cleanup()

    def test_any_edit_breaks_the_chain(self):
        log = []
        for n in range(30):
            events.append(self.path, log, "WriteIntent", f"k{n}", {"n": n})
        good = self.path.read_text().splitlines()
        self.assertEqual(events.load(self.path), log)
        rng = random.Random(2)
        for _ in range(300):
            lines, i = list(good), rng.randrange(len(good))
            kind = rng.choice(["edit", "delete", "swap", "truncate"])
            if kind == "edit":
                e = json.loads(lines[i])
                e["data"]["n"] += 1
                lines[i] = json.dumps(e)
            elif kind == "delete" and i < len(lines) - 1:  # dropping the last line leaves a valid prefix
                del lines[i]
            elif kind == "swap" and i:
                lines[i - 1], lines[i] = lines[i], lines[i - 1]
            else:
                lines[i] = lines[i][: len(lines[i]) // 2]
            self.path.write_text("\n".join(lines) + "\n")
            with self.assertRaises(events.ChainError, msg=kind):
                events.load(self.path)

    def test_layout_changes_are_refused_too(self):
        log = []
        for n in range(5):
            events.append(self.path, log, "WriteIntent", f"k{n}", {"n": n})
        good = self.path.read_text().splitlines()
        for lines in (good[:1] + [good[1] + "," + good[2]] + good[3:],  # two events on one line
                      good[:2] + [""] + good[2:],                        # a blank line
                      good[:2] + [good[2][:-1], "}"] + good[3:]):        # one event split over two lines
            self.path.write_text("\n".join(lines) + "\n")
            with self.assertRaises(events.ChainError):
                events.load(self.path)

    def test_imported_snapshot_projects_back_to_itself(self):
        state = random_state(random.Random(3))
        events.append(self.path, [], "Imported", "state.json", state)
        self.assertEqual(events.project(events.load(self.path)), state)

    def test_replays_10k_events_quickly(self):
        log = []
        for n in range(10_000):
            events.append(self.path, log, "WriteConfirmed", f"m{n}", {
                "op": "pr", "repo": f"o/r{n % 50}", "fp": f"f{n}", "title": "t", "url": f"u{n}", "number": n})
        start = time.perf_counter()
        state = events.project(events.load(self.path))
        took = time.perf_counter() - start
        self.assertEqual(len(state["items"]), 10_000)
        print(f"\nreplay of 10k events: {took * 1000:.0f} ms")
        self.assertLess(took, 0.5)  # the gate is 100 ms; slack for a slow CI box


class Crash(Exception):
    pass


class FakeGitHub:
    def __init__(self):
        self.objects = []  # (repo, body, url)

    def find(self, repo, marker):
        hit = next(((url, n) for n, (r, body, url) in enumerate(self.objects) if r == repo and marker in body), None)
        return hit

    def create(self, op, repo, title, body):
        self.objects.append((repo, body, f"https://github.com/{repo}/{op}/{len(self.objects)}"))
        return self.objects[-1][2], len(self.objects) - 1


def crashing(fn, rng, p):
    """Crash before the call (no effect) or after it (effect done, caller never hears back)."""
    def wrapper(*a, **k):
        if rng.random() < p:
            raise Crash
        result = fn(*a, **k)
        if rng.random() < p:
            raise Crash
        return result
    return wrapper


class OutboxTests(unittest.TestCase):
    def test_no_duplicate_writes_under_random_crashes(self):
        rng = random.Random(4)
        real_append = events.append
        for run in range(1000):
            with tempfile.TemporaryDirectory() as d:
                path, gh = Path(d) / "events.jsonl", FakeGitHub()
                gh.create, gh.find = crashing(gh.create, rng, 0.15), crashing(gh.find, rng, 0.1)
                jobs = [(f"fp{rng.randint(0, 5)}", f"o/r{rng.randint(0, 5)}", rng.choice(outbox.OPS)) for _ in range(8)]
                now = NOW
                with mock.patch.object(events, "append", crashing(real_append, rng, 0.1)):
                    for fp, repo, op in jobs:
                        for _ in range(20):  # a crash = the process dies; the retry starts from disk
                            try:
                                outbox.submit(path, events.load(path), gh, op=op, repo=repo, fp=fp,
                                              title="t", body="b", now=now)
                                break
                            except Crash:
                                pass
                        now += timedelta(days=rng.choice([0, 1, 4]))
                log = events.load(path)
                outbox.reconcile(path, log, _plain(gh))  # the next run starts by reconciling
                markers = [body.rsplit("\n\n", 1)[1].strip() for _, body, _ in gh.objects]
                self.assertEqual(len(markers), len(set(markers)), f"run {run}: duplicate write")
                intents = {e["key"]: e["ts"] for e in log if e["type"] == "WriteIntent"}
                for e in log:  # an item is dated by the decision, even when a later run confirms it
                    if e["type"] == "WriteConfirmed":
                        self.assertEqual(e["ts"], intents[e["key"]], f"run {run}")
                items = events.project(log)["items"]
                self.assertEqual({i["url"] for i in items}, {url for *_, url in gh.objects}, f"run {run}: unconfirmed")
                days = [i["created_at"][:10] for i in items]
                self.assertLessEqual(max(map(days.count, days), default=0), policy.DAILY_NEW_SUBMISSIONS)
                repos = [i["repo"] for i in items]  # nothing closes here, so one item per repo ever
                self.assertEqual(len(repos), len(set(repos)), f"run {run}: two open items in a repo")
    def test_rolled_back_log_never_writes_twice(self):
        # The runner's state commit can fail to push, so the next run starts from an older log.
        rng = random.Random(5)
        for run in range(500):
            with tempfile.TemporaryDirectory() as d:
                path, gh, now = Path(d) / "events.jsonl", FakeGitHub(), NOW
                for _ in range(10):
                    fp = f"fp{rng.randint(0, 3)}"
                    outbox.submit(path, events.load(path), gh, op=rng.choice(outbox.OPS), repo=f"o/{fp}",
                                  fp=fp, title="t", body="b", now=now)
                    if rng.random() < 0.4:
                        lines = path.read_text().splitlines(keepends=True)
                        path.write_text("".join(lines[: rng.randint(0, len(lines))]))
                    now += timedelta(days=4)
                markers = [body.rsplit("\n\n", 1)[1].strip() for _, body, _ in gh.objects]
                self.assertEqual(len(markers), len(set(markers)), f"run {run}: duplicate write after rollback")


def _plain(gh):
    plain = FakeGitHub()
    plain.objects = gh.objects
    return plain


if __name__ == "__main__":
    unittest.main()
