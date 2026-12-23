"""Quick Setup uses the same verified snapshots as manual changes."""
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from lmconfig import jobs, sdk_support, server


class SetupTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(root.cleanup)
        home = patch.dict(os.environ, {"LMSTUDIO_HOME": root.name})
        home.start()
        self.addCleanup(home.stop)
        self.app = server.App(root.name)
        self.app._start = lambda kind, title, rel, count, fn: fn(Mock())
        self.t = self.app.transport()
        self.rel = "example/setup.json"
        self.after = json.dumps({"load": {"fields": [{"key": "llm.load.contextLength", "value": 32768}]}})
        self.v = dict(rel=self.rel, current_text=None, proposed_text=self.after, concrete="example/setup")
        self.app.plan = {self.rel: ("key", "key", self.v)}
        self.app.scan_target = self.t.name
        self.body = dict(target=self.t.name, setup=True, scan_id=self.app.scan_id, rels=[self.rel])

    def test_rescan_invalidates_setup(self):
        self.app.scan_id += 1
        with self.assertRaisesRegex(ValueError, "scanned again"):
            self.app.apply(self.body)
        self.assertNotIn(self.rel, self.t.call("configs"))

    def apply(self):
        result = self.app.apply(self.body)
        self.v["current_text"] = self.after
        self.assertEqual(result["verify_failed"], [])
        return result["snapshot_id"]

    def test_target_and_undo_guard(self):
        with self.assertRaises(ValueError):
            self.app.apply(dict(self.body, target="other"))
        sid = self.apply()
        self.assertEqual(self.app.history.snapshot(sid)["note"], "Quick Setup")
        self.t.call("write", files={self.rel: "{}"})
        with self.assertRaises(ValueError):
            self.app.restore(dict(setup=True, snapshot_id=sid))
        with self.assertRaises(ValueError):
            self.app.compare(dict(rel=self.rel, setup_snapshot=sid))
        self.assertEqual(self.t.call("configs")[self.rel], "{}")
        self.t.call("write", files={self.rel: self.after})
        self.app.restore(dict(setup=True, snapshot_id=sid))
        self.assertNotIn(self.rel, self.t.call("configs"))

    @patch.object(sdk_support, "CONFIG_SETTLE_S", 0)
    @patch.object(sdk_support, "status", return_value={"installed": True})
    @patch.object(sdk_support, "benchmark")
    def test_compare_reads_original_and_new_then_restores(self, benchmark, status):
        sid = self.apply()
        observed = []

        def measure(t, url, load_key, v, **kwargs):
            observed.append(t.call("configs").get(self.rel))
            self.assertEqual(observed[-1], v["proposed_text"])
            return {"config": sdk_support._load_config(v), "tokens_per_second": len(observed)*10}

        benchmark.side_effect = measure
        result = self.app.compare(dict(rel=self.rel, setup_snapshot=sid))
        self.assertEqual(observed, [None, self.after])
        self.assertEqual(result["before"]["tokens_per_second"], 10)
        self.assertEqual(result["after"]["config"]["contextLength"], 32768)
        self.assertEqual(self.t.call("configs")[self.rel], self.after)
        self.assertFalse(self.app.history.pending(self.t.name))
        self.assertTrue(result["restored"])
        saved = self.app.history.latest_benchmarks(self.t.name, "setup")[self.rel]
        self.assertEqual(saved["apply_snapshot_id"], sid)

    @patch.object(sdk_support, "CONFIG_SETTLE_S", 0)
    @patch.object(sdk_support, "status", return_value={"installed": True})
    @patch.object(sdk_support, "benchmark", side_effect=jobs.Cancelled)
    def test_cancel_restores_the_verified_save(self, benchmark, status):
        sid = self.apply()
        with self.assertRaises(jobs.Cancelled):
            self.app.compare(dict(rel=self.rel, setup_snapshot=sid))
        self.assertEqual(self.t.call("configs")[self.rel], self.after)
        self.assertFalse(self.app.history.pending(self.t.name))
