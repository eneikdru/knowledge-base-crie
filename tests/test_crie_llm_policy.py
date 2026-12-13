#!/usr/bin/env python3
"""Tests for CRIE LLM routing: Gemini subscription primary -> DeepSeek reserve."""
from __future__ import annotations

import sys
import unittest
from unittest import mock

sys.path.insert(0, "/opt/client-runtimes/knowledge-base-crie")
sys.path.insert(0, "/opt/sovereign-ops")

import crie_thought_agent as cta  # noqa: E402
import llm_router  # noqa: E402


class CrieLLMPolicyTests(unittest.TestCase):
    def test_select_crie_model_defaults_to_gemini_not_deepseek(self):
        std = cta.select_crie_model("Какой срок сдачи отчёта ординатора?")
        strong = cta.select_crie_model("Проанализируй правовую коллизию и обоснуй пунктом приказа")
        self.assertIn("Gemini", std)
        self.assertIn("Gemini", strong)
        self.assertNotIn("deepseek", std.lower())
        self.assertNotIn("claude", std.lower())

    def test_call_llm_routes_through_sovereign_router_gemini_primary(self):
        agent = cta.CrieThoughtAgent()
        fake_res = llm_router.LLMResult(
            text="Ответ по нормативной базе ЦНИИЭ.",
            provider="gemini_subscription",
            model="Gemini 4 Hydrogen (Medium)",
            account="account_secondary",
        )
        saved_pytest = sys.modules.pop("pytest", None)
        try:
            with mock.patch.object(llm_router, "complete", return_value=fake_res) as m_complete:
                ans = agent._call_llm("SYS", "Вопрос", model=cta.GEMINI_MODEL_STANDARD)
        finally:
            if saved_pytest is not None:
                sys.modules["pytest"] = saved_pytest
        self.assertEqual(ans, "Ответ по нормативной базе ЦНИИЭ.")
        self.assertEqual(agent.last_model_used, "gemini_subscription:Gemini 4 Hydrogen (Medium)")
        self.assertEqual(m_complete.call_args.kwargs["source"], "crie_assistant")
        self.assertEqual(m_complete.call_args.kwargs["tier"], "standard")


if __name__ == "__main__":
    unittest.main()
