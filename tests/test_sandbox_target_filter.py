import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import sandbox_service


class TargetedTestSelectionTests(unittest.TestCase):
    def test_non_test_file_with_test_in_name_does_not_replace_the_suite(self):
        """Rewriting src/latest.py must still run tests/, not pytest on latest.py (0 collected = green)."""
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "latest.py").write_text("X = 1\n")
            (root / "tests").mkdir()
            (root / "tests" / "test_a.py").write_text("def test_a():\n    assert False\n")
            captured = {}

            def fake_run_cmd(cmd, **kwargs):
                captured["cmd"] = cmd
                return 5, "no tests ran", "", 0.1

            with patch.object(sandbox_service, "_prepare_test_environment", return_value=("python", "pip", None)), \
                    patch.object(sandbox_service, "_run_cmd", fake_run_cmd):
                sandbox_service._run_pytest_suite(root, ["src/latest.py"])

            self.assertIn("tests", captured["cmd"])
            self.assertNotIn("src/latest.py", captured["cmd"])


if __name__ == "__main__":
    unittest.main()
