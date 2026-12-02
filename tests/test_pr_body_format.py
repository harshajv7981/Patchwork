import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app import agent_service, feature_agent


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)

    async def generate(self, **kwargs):
        return SimpleNamespace(response=self.responses.pop(0))


class PrBodyFormatTests(unittest.IsolatedAsyncioTestCase):
    async def test_multiline_analysis_is_not_indented_into_a_code_block(self):
        fix = (
            "=== FILE: a.py ===\nx = 1\n=== END FILE ===\n"
            "ANALYSIS:\nRoot cause line.\nSecond line.\nPR TITLE: Fix thing"
        )
        client = FakeClient(['{"files": ["a.py"]}', fix])

        async def fake_ac(*args, **kwargs):
            return {"criteria": [], "is_actionable": True}

        with patch.object(agent_service, "get_llm_client", return_value=client), \
                patch.object(agent_service, "_clone_or_update", return_value="/nonexistent"), \
                patch.object(agent_service, "_repo_file_tree", return_value="a.py"), \
                patch.object(agent_service, "_read_file", return_value="x = 0\n"), \
                patch.object(agent_service, "generate_acceptance_criteria", fake_ac):
            result = await agent_service.analyze_issue("o/r", 1, "t", "body")

        body = result["pr_body"]
        self.assertIn("Second line.", body)
        # GitHub renders lines indented by 4+ spaces as a code block
        self.assertFalse([l for l in body.splitlines() if l.startswith("    ")], body)

    async def test_feature_pr_body_is_not_indented_into_a_code_block(self):
        impl = (
            "=== FILE: a.py ===\nx = 1\n=== END FILE ===\n"
            "ANALYSIS:\nAdded x.\nTest it by y.\nPR TITLE: Add x"
        )
        client = FakeClient([impl])
        with patch.object(feature_agent, "get_llm_client", return_value=client), \
                patch.object(feature_agent, "_clone_or_update", return_value="/nonexistent"), \
                patch.object(feature_agent, "_repo_file_tree", return_value="a.py"), \
                patch.object(feature_agent, "_read_file", return_value="x = 0\n"):
            result = await feature_agent.implement_feature(
                "o/r", "Add x", "Users need x.\nIt saves time.", "plan", ["a.py"])

        body = result["pr_body"]
        self.assertIn("It saves time.", body)
        self.assertIn("Test it by y.", body)
        self.assertFalse([l for l in body.splitlines() if l.startswith("    ")], body)


if __name__ == "__main__":
    unittest.main()
