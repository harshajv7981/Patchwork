import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.sandbox_service import auto_heal_code


class CiRepairPromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_ci_failure_logs_reach_the_heal_prompt(self):
        prompts = []

        async def generate(**kwargs):
            prompts.append(kwargs["prompt"])
            return SimpleNamespace(response="=== FILE: a.py ===\nx = 1\n=== END FILE ===\nANALYSIS:\nfixed")

        client = SimpleNamespace(generate=generate)
        # same shape ci_agent.propose_ci_repair builds: whole checks dict + workflow_failures
        diagnostics = {
            "checks": {"commit_sha": "abc", "checks": [{"name": "ci", "conclusion": "failure"}]},
            "workflow_failures": [{"name": "ci", "logs": "FAILED tests/test_x.py::test_y - UNIQUE_CI_TRACEBACK"}],
        }
        with patch("app.sandbox_service.get_llm_client", return_value=client), \
                patch("app.sandbox_service.run_sandbox_validation", new=AsyncMock(return_value={"overall_status": "passed"})):
            await auto_heal_code("o/r", "CI repair", {"a.py": "x = 0"}, diagnostics, max_attempts=1)

        self.assertIn("UNIQUE_CI_TRACEBACK", prompts[0])


if __name__ == "__main__":
    unittest.main()
