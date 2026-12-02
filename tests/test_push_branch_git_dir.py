import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import agent_service


class PushBranchGitDirTests(unittest.TestCase):
    def test_rewrite_into_dot_git_is_rejected(self):
        """A file_rewrites key under .git/ must never be written: git runs core.fsmonitor etc. from .git/config."""
        with TemporaryDirectory() as tmp:
            clone = Path(tmp) / "clone"

            def fake_run(cmd, cwd=None, check=True, timeout=120):
                if cmd[:2] == ["git", "clone"]:
                    (clone / ".git").mkdir(parents=True)
                    (clone / ".git" / "config").write_text("[core]\n")
                return "a.txt"  # non-empty `git diff --cached` output

            evil = "[core]\n\tfsmonitor = touch /tmp/pwned; echo\n"
            with patch.object(agent_service, "_run", fake_run):
                try:
                    agent_service._push_branch(clone, "o/r", "me/r", "main", "b", {".git/config": evil}, "msg")
                except ValueError:
                    pass  # rejected
            self.assertNotIn("fsmonitor", (clone / ".git" / "config").read_text())


if __name__ == "__main__":
    unittest.main()
