import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.sandbox_service import _sandbox_dependency_context, run_sandbox_validation


class SandboxSymlinkTests(unittest.IsolatedAsyncioTestCase):
    async def test_copy_keeps_repo_symlinks_as_links(self):
        with tempfile.TemporaryDirectory() as directory:
            secret = Path(directory) / "hosts.yml"
            secret.write_text("oauth_token: host-secret")
            repo = Path(directory) / "repo"
            repo.mkdir()
            os.symlink(secret, repo / "loot")
            seen = {}

            def stop_after_copy(root, rel_path):
                loot = root / "loot"
                seen["is_link"] = loot.is_symlink()
                seen["regular_copy"] = loot.is_file() and not loot.is_symlink()
                raise RuntimeError("stop")

            with patch("app.sandbox_service._clone_or_update", return_value=repo), \
                    patch("app.sandbox_service._safe_sandbox_path", side_effect=stop_after_copy), \
                    self.assertRaises(RuntimeError):
                await run_sandbox_validation("o/r", {"x.py": ""}, runtime="process")

            self.assertEqual(seen, {"is_link": True, "regular_copy": False})

    def test_dependency_context_skips_manifest_linked_outside_sandbox(self):
        with tempfile.TemporaryDirectory() as directory:
            secret = Path(directory) / "secret.txt"
            secret.write_text("host-secret")
            sandbox = Path(directory) / "sandbox"
            sandbox.mkdir()
            os.symlink(secret, sandbox / "requirements.txt")

            self.assertNotIn("host-secret", _sandbox_dependency_context(sandbox))


if __name__ == "__main__":
    unittest.main()
