"""Harness tests: every incident cold (team A) then warm (different team B)."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.agents import (COLD_TEAM, WARM_TEAM, InMemorySharedMemory,
                        OpenAICompatibleGateway, SupportHarness,
                        load_incidents, run_tests)

ROOT = Path(__file__).resolve().parent.parent


class TestColdWarmPairs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.incidents = load_incidents(ROOT / "scenarios")
        cls.memory = InMemorySharedMemory()
        cls.harness = SupportHarness(cls.memory)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.pairs = {inc.id: cls.harness.run_pair(inc, Path(cls.tmp.name))
                     for inc in cls.incidents}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_six_incidents(self):
        self.assertEqual(len(self.incidents), 6)

    def test_scenario_tests_fail_before_fix(self):
        # The buggy sample repos must actually be broken, or the demo is fake.
        for inc in self.incidents:
            with self.subTest(incident=inc.id):
                self.assertFalse(run_tests(inc.scenario_dir).passed)

    def test_cold_and_warm_both_pass(self):
        for inc_id, (cold, warm) in self.pairs.items():
            with self.subTest(incident=inc_id):
                self.assertTrue(cold.passed, cold.actions)
                self.assertTrue(warm.passed, warm.actions)
                self.assertGreater(cold.tests_run, 0)
                self.assertEqual(cold.tests_run, warm.tests_run)

    def test_warm_uses_different_agents_and_memory(self):
        self.assertFalse(set(COLD_TEAM) & set(WARM_TEAM))
        for inc_id, (cold, warm) in self.pairs.items():
            with self.subTest(incident=inc_id):
                self.assertEqual(cold.agents, COLD_TEAM)
                self.assertEqual(warm.agents, WARM_TEAM)
                self.assertFalse(cold.memory_hit)
                self.assertTrue(warm.memory_hit)

    def test_warm_investigates_less_than_cold(self):
        for inc_id, (cold, warm) in self.pairs.items():
            with self.subTest(incident=inc_id):
                self.assertLess(warm.investigation_steps,
                                cold.investigation_steps)
                self.assertLess(warm.estimated_tokens, cold.estimated_tokens)

    def test_deterministic_no_llm_calls(self):
        for cold, warm in self.pairs.values():
            self.assertEqual((cold.llm_calls, warm.llm_calls), (0, 0))


class TestGatewayAdapter(unittest.TestCase):
    def test_unconfigured_gateway_refuses(self):
        gw = OpenAICompatibleGateway()
        gw.base_url = gw.model = ""  # isolate from ambient env
        with self.assertRaises(RuntimeError):
            gw.explain("hello")

    def test_injected_transport(self):
        gw = OpenAICompatibleGateway(
            transport=lambda payload: {
                "choices": [{"message": {"content": "ok"}}]})
        self.assertEqual(gw.explain("hello"), "ok")


if __name__ == "__main__":
    unittest.main()
