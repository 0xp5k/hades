"""Offline token reporting checks. Run with python3 tests/check_usage.py."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import api, usage


def record(kind="turn.completed", **values):
    return json.dumps({"type": kind, "usage": values}).encode()


class UsageTests(unittest.TestCase):
    def test_footer(self):
        self.assertEqual(usage.summary(b"sample\r\ntokens used\r\n1,020\r\n"), {"unsplit": 1020})
        self.assertEqual(usage.summary(b"tokens used\n0"), {"unsplit": 0})
        for raw in (b"", b"tokens used\n12,34", b"tokens used\n22\nstill writing", b'{"partial":', b"120 tokens"):
            self.assertIsNone(usage.summary(raw))

    def test_results(self):
        turn = record(input_tokens=20, cached_input_tokens=7, output_tokens=4)
        self.assertEqual(usage.summary(turn + b"\n" + turn), dict(input=26, cache=14, output=8))
        self.assertIsNone(usage.summary(turn, truncated=True))
        result = record("result", input_tokens=10, output_tokens=2, cache_creation_input_tokens=4, cache_read_input_tokens=6)
        self.assertEqual(usage.summary(turn + b"\n" + result), dict(input=14, cache=6, output=2))

    def test_bad_counts(self):
        for raw in (record(input_tokens=100), record(input_tokens=-1, output_tokens=5),
                    record(input_tokens=True, output_tokens=1), record(input_tokens=3, cached_input_tokens=4, output_tokens=0)):
            self.assertIsNone(usage.summary(raw))

    def test_model_shares(self):
        def split(**fields):
            return usage.costs(json.dumps({"type":"result", **fields}).encode())

        models = {"alpha":{"costUSD":.1}, "beta":{"costUSD":.2}}
        self.assertEqual(split(modelUsage=models, total_cost_usd=.3), {"alpha":.1, "beta":.2})
        self.assertEqual(split(modelUsage=models, total_cost_usd=1), {"":1})
        self.assertEqual(split(modelUsage=models), {"alpha":.1, "beta":.2})
        self.assertEqual(split(modelUsage={"alpha":{}}, total_cost_usd=0), {"alpha":0})
        self.assertEqual(split(model="gamma", total_cost_usd=.03), {"gamma":.03})
        self.assertEqual(split(model="not an identifier", total_cost_usd=.03), {"":.03})
        for bad in (-1, 1e30, True, None, float("inf"), "12"):
            self.assertEqual(split(total_cost_usd=bad), {})
        self.assertEqual(usage.costs(b'{"type":"message","total_cost_usd":4}'), {})

    def test_utc_days(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path/"a.log").write_text('{"type":"result","model":"alpha","total_cost_usd":0.25}')
            (path/"b.log").write_text('tokens used\n44')
            (path/"c.log").write_text('{"type":"result","modelUsage":{"alpha":{"costUSD":0},"beta":{"costUSD":0.5}}}')
            runs = [("c", 86405), ("a", 86399.9), ("b", 86400), ("missing", 86403)]
            report = usage.by_task(path, runs, history=True)
            self.assertEqual([r["day"] for r in report["days"]], [0, 1])
            first, second = report["days"]
            self.assertEqual((first["reported"], first["priced"], first["models"]), (0, 1, {"alpha":.25}))
            self.assertEqual(second["models"], {"alpha":0, "beta":.5})
            self.assertEqual((second["finished"], second["priced"], second["reported"], second["unsplit"]), (3,1,1,44))
            self.assertEqual(report["finished"], 4)
            self.assertEqual(report["reported"], 1)

    def test_report(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(api, "TASKS", Path(temp)), patch.object(api, "GRAPHS", {}):
            task = Path(temp) / "demo"
            logs = task / "runs"
            logs.mkdir(parents=True)
            (task / "task.json").write_text("{}")
            graph = api.graph("demo")
            try:
                for i in range(4):
                    name = "w%d" % i
                    graph.start_run(name, "worker", "slot", "test")
                    if i != 3:
                        graph.end_run(name, 0)
                    if i != 2:
                        (logs / (name + ".log")).write_bytes(b"no usage" if i == 1 else b"tokens used\n41")
                report = lambda: api.person(None, "/api/usage", {}, {})
                self.assertEqual(report(), [dict(id="demo", reported=1, finished=3, input=0, cache=0, output=0, unsplit=41)])
                (logs / "w1.log").write_bytes(b"x" * usage.TAIL + b"\ntokens used\n1")
                self.assertEqual(report()[0]["unsplit"], 42)
                detailed = api.person(None, "/api/usage", {"history":"1"}, {})[0]
                self.assertEqual(sum(row["finished"] for row in detailed["days"]), 3)
                self.assertEqual(sum(row["unsplit"] for row in detailed["days"]), 42)
            finally:
                graph._db.close()


if __name__ == "__main__":
    unittest.main()
