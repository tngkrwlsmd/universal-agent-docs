from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "benchmark.py"
spec = importlib.util.spec_from_file_location("uad_benchmark", SCRIPT)
benchmark = importlib.util.module_from_spec(spec)
assert spec and spec.loader
sys.modules[spec.name] = benchmark
spec.loader.exec_module(benchmark)


class PolicyCostBenchmarkTests(unittest.TestCase):
    def test_compact_context_defers_only_marked_reference_and_preserves_selected_scenario(self):
        contract = benchmark.policy.load_json(ROOT / "POLICY_CONTRACT.json")
        ordinary = benchmark.policy.compile_policy_view(contract, operations=["test.execute"], routing_mode="enforcement")
        scenario = benchmark.policy.compile_policy_view(contract, operations=["test.scenario.toctou"], routing_mode="enforcement")
        full = benchmark.policy.extract_policy_sections(contract, ["testing"])["testing"]
        selected = ordinary["policy_sections"]["testing"]
        self.assertLess(len(selected), len(full))
        self.assertIn("Core rules", selected)
        self.assertIn("Result status and claims", selected)
        self.assertIn("--policy", selected)
        self.assertIn("version A를 preview/read", scenario["policy_sections"]["testing"])
        self.assertNotIn("동일 request 또는 timeout 후 retry를 반복", scenario["policy_sections"]["testing"])

    def test_static_metrics_are_deterministic_and_complete(self):
        first = benchmark.collect_static_metrics()
        second = benchmark.collect_static_metrics()
        self.assertEqual(first, second)
        for key in (
            "full_policy_bundle_bytes", "agents", "compiled_policy", "compiled_policy_cases", "operation_count",
            "schema_count", "conformance_vector_count", "consumer_artifact_bytes",
        ):
            self.assertIn(key, first)
        self.assertGreater(first["consumer_artifact_bytes"], 0)
        self.assertEqual(6, len(first["compiled_policy_cases"]))
        self.assertLess(first["compiled_policy"]["characters"], (ROOT / "POLICIES.md").stat().st_size)


if __name__ == "__main__":
    unittest.main()
