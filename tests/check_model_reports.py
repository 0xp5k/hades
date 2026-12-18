"""Offline metadata checks with synthetic document-review transcripts."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import api, usage


def stream(*rows):
    return b"\n".join(json.dumps(row).encode() for row in rows)


def result(tokens, cost, **fields):
    return {"type": "result", "subtype": "success", "session_id": "demo",
            "usage": {"input_tokens": tokens, "output_tokens": 5},
            "total_cost_usd": cost, **fields}


class ModelReports(unittest.TestCase):
    def test_research_text_is_unassessed_in_every_state(self):
        records = Mock()
        records.snapshot.return_value = {
            "nodes": [dict(kind="finding", id=i, status=state, ts=1, text="The notes agree.")
                      for i, state in enumerate(["checking", "rejected", "confirmed"], 1)],
            "checks": [],
        }
        with patch.object(api, "graph", return_value=records):
            rows = api.research("sample")
        self.assertEqual([r["bucket"] for r in rows], ["checking", "not_passed", "confirmed"])
        self.assertEqual([r["claim_verification"] for r in rows], ["not_assessed"] * 3)
        self.assertTrue(all(r["status"] == "supported" for r in rows))

    def test_turn_tokens_and_cumulative_cost(self):
        raw = stream(result(10, .10), {"type": "assistant", "usage": {"input_tokens": 99}},
                     result(20, .25))
        self.assertEqual(usage.summary(raw), {"input": 30, "output": 10, "cache": 0})
        self.assertEqual(usage.costs(raw), {"": .25})
        self.assertIsNone(usage.summary(raw, truncated=True))

    def test_cumulative_model_fields_include_subagents_once(self):
        models = {
            "main": dict(inputTokens=30, cacheReadInputTokens=4, cacheCreationInputTokens=2,
                         outputTokens=10, costUSD=.25),
            "other": dict(inputTokens=6, outputTokens=3, costUSD=.15),
        }
        for key in ("modelUsage", "model_usage"):
            raw = stream(result(10, .1), result(20, .4, **{key: models}))
            self.assertEqual(usage.summary(raw, truncated=True), dict(input=38, output=13, cache=4))
            self.assertEqual(usage.costs(raw), {"main": .25, "other": .15})

    def test_partial_model_fields_do_not_count_as_a_complete_breakdown(self):
        raw = stream(result(8, .3, modelUsage={"a": dict(inputTokens=4, outputTokens=3), "b": {}}))
        self.assertEqual(usage.summary(raw), dict(input=8, output=5, cache=0))
        self.assertIsNone(usage.summary(raw, truncated=True))

    def test_reset_and_explicit_zero(self):
        raw = stream(result(10, .1), result(20, .2, session_id="new"))
        self.assertIsNone(usage.summary(raw))
        self.assertEqual(usage.costs(raw), {})
        self.assertEqual(usage.costs(stream(result(0, 0))), {"": 0})

    def test_final_error_keeps_prior_cost_without_claiming_completion(self):
        raw = stream(result(10, .1), result(20, .25),
                     {"type": "result", "session_id": "demo", "is_error": True,
                      "subtype": "error_during_execution", "total_cost_usd": 0})
        self.assertEqual(usage._report_tail(raw), (None, {"": .25}, "failed"))

    def test_reported_endings_are_exhaustive_and_private(self):
        examples = [
            {"type": "turn.completed", "result": "private"},
            {"type": "turn.failed", "error": "private"},
            result(1, 0, terminal_reason="max_turns"),
            result(1, 0, subtype="error_max_budget_usd", is_error=True),
            result(1, 0, is_error=True),
            result(1, 0, terminal_reason="hook_stopped"),
            result(1, 0, terminal_reason="completed"),
            {"type": "result", "usage": {}, "is_error": "no"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = [("missing", 10)]
            for i, event in enumerate(examples):
                (root / f"{i}.log").write_bytes(stream(event))
                runs.append((str(i), 10))
            report = usage.by_task(root, runs, history=True)
            self.assertEqual(report["model_endings"],
                             dict(completed=2, failed=2, limited=2, other_stop=1, unknown=2))
            self.assertEqual(sum(report["model_endings"].values()), report["finished"])
            self.assertNotIn("private", json.dumps(report))
            self.assertNotIn("demo", json.dumps(report))
            self.assertNotIn("model_endings", usage.by_task(root, runs))

    def test_incomplete_response_can_have_a_success_envelope(self):
        for reason, ending in [("max_tokens", "limited"), ("refusal", "other_stop"),
                               ("end_turn", "completed"), ("tool_use", "other_stop")]:
            with self.subTest(reason=reason):
                self.assertEqual(usage._ending(result(5, .01, stop_reason=reason)), ending)

    def test_exact_tail_boundary(self):
        footer = b"tokens used\n4"
        with tempfile.TemporaryDirectory() as tmp, patch.object(usage, "TAIL", len(footer)):
            path = Path(tmp) / "sample.log"
            path.write_bytes(b"header\n" + footer)
            report = usage.by_task(path.parent, [("sample", 1)])
            self.assertEqual(report["unsplit"], 4)


if __name__ == "__main__":
    unittest.main()
