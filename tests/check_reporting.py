"""Read-only reporting tests using a temporary local record and no processes."""
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import api


class SavedStatusTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        root = resources.enter_context(tempfile.TemporaryDirectory())
        task = Path(root) / "sample"
        task.mkdir()
        (task / "task.json").write_text("{}")
        resources.enter_context(patch.multiple(api, TASKS=Path(root), ENGINES={}, GRAPHS={}))
        self.graph = api.graph("sample")
        self.addCleanup(self.graph._db.close)
        self.request = SimpleNamespace(server=SimpleNamespace(server_address=("127.0.0.1", 0)))

    def record(self, **query):
        return api.person(self.request, "/api/graph", dict(task="sample", **query), {})

    def test_saved_open_runs(self):
        self.assertIsNone(self.record()["interruption"])
        for name in ("one", "two", "closed"):
            self.graph.start_run(name, "worker", "test", "test")
        self.graph.end_run("closed", 0)
        latest = max(row["started"] for row in self.graph.summary()["runs"])
        self.graph.set_meta("beat", latest + 5)
        version = self.graph.changes()
        row, = api.tasks_list()
        data = self.record()
        self.assertEqual(row["state"], "idle")
        self.assertEqual(row["runs"], [])
        self.assertEqual(row["interruption"], {"count": 2, "last_seen": latest + 5})
        self.assertEqual(data["interruption"], row["interruption"])
        self.assertEqual(self.record(have=data["tag"]), {"unchanged": True})
        self.assertEqual(self.graph.changes(), version)

    def test_old_heartbeat_and_finished_history(self):
        self.graph.start_run("one", "worker", "test", "test")
        self.graph.set_meta("beat", 1)
        data = self.record()
        self.assertEqual(data["interruption"]["last_seen"], data["runs"][0]["started"])
        self.graph.end_run("one", 0)
        self.assertIsNone(self.record(have=data["tag"])["interruption"])
        self.assertIsNone(api.tasks_list()[0]["interruption"])

    def test_attached_and_detached_pause(self):
        self.graph.set_meta("paused", "1")
        self.graph.start_run("sample", "worker", "test", "test")
        api.ENGINES["sample"] = SimpleNamespace(state="paused")
        present = self.record()
        self.assertIsNone(present["interruption"])
        self.assertIsNone(api.tasks_list()[0]["interruption"])
        del api.ENGINES["sample"]
        saved = self.record(have=present["tag"])
        self.assertEqual(saved["state"], "paused")
        self.assertEqual(saved["interruption"]["count"], 1)


if __name__ == "__main__":
    unittest.main()
