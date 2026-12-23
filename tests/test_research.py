import json
import tempfile
import unittest
from unittest.mock import Mock, patch

from lmconfig import jobs, research, sdk_support, server


class ResearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = server.App(tmp.name)
        self.rel = "vendor/test/model.gguf.json"
        self.variant = {"format": "gguf", "weights_bytes": 123, "current_text": '{"preset":"keep"}',
                        "concrete": "vendor/test/model.gguf"}
        self.app.plan = {self.rel: ("model", "model", self.variant)}
        self.app._start = lambda kind, title, rel, count, fn: fn(Mock())
        self.body = {"targets": [{"rel": self.rel, "repo": "vendor/test"}]}
        self.fetch = patch.object(research, "fetch").start()
        self.addCleanup(patch.stopall)
        self.fetch.side_effect = self.source

    @staticmethod
    def source(url, *args):
        if url.endswith("/api/v1/models"):
            return '{"models":[{"key":"model","capabilities":{"reasoning":{"allowed_options":["low","high"]}}}]}'
        if url.endswith(".json"):
            return '{"temperature":0.6,"top_k":20,"top_p":0.95,"min_p":0.1,"unknown":3}'
        if url.endswith(".md"):
            return "---\nbase_model: base/original\n---\ntemperature=1.0 top_k=50\nReasoning effort is adjustable."
        return '{"choices":[{"message":{"content":"advice"}}]}'

    def report(self):
        return research.history(self.app, {"rel": self.rel})["reports"][0]

    def test_research_and_offline(self):
        self.assertEqual(research.run(self.app, self.body)["completed"], 1)
        self.assertEqual(self.fetch.call_count, 5)
        self.assertIn("Reasoning effort", self.report()["docs"][1]["summary"])
        self.assertEqual(self.report()["reasoning"], ["low", "high"])
        self.assertEqual(self.report()["docs"][1]["values"]["temperature"], [1.0])
        self.assertNotIn("unknown", self.report()["docs"][0]["values"])
        self.fetch.side_effect = ValueError("Offline")
        self.assertEqual(research.run(self.app, self.body)["failed"], ["vendor/test"])
        self.assertEqual(research.history(self.app, {})["library"], [self.rel])
        self.assertEqual(self.report()["repo"], "vendor/test")

    def test_hybrid_fallback_and_budget(self):
        b = dict(self.body, mode="Hybrid", local="local", localUrl="http://127.0.0.1:1234",
                 provider="OpenAI", model="cloud", key="private", budget=0)
        with self.assertRaises(ValueError):
            research.run(self.app, b)
        self.fetch.assert_not_called()
        b["budget"] = 1
        research.run(self.app, b)
        r = self.report()
        self.assertEqual(r["notes"][0]["provider"], "LM Studio")
        self.assertIn("OpenAI unavailable", r["warnings"][0])
        self.assertNotIn("private", json.dumps(r))
        self.assertNotIn("Authorization", self.fetch.call_args_list[-2].args[2])

    def test_providers(self):
        self.fetch.side_effect = None
        for provider, answer in [
            ("Anthropic", {"content": [{"type": "text", "text": "ok"}]}),
            ("OpenAI", {"output": [{"type": "message", "content": [{"type": "output_text", "text": "ok"}]}]}),
            ("Gemini", {"choices": [{"message": {"content": "ok"}}]}),
            ("OpenRouter", {"choices": [{"message": {"content": "ok"}}]}),
            ("Custom", {"choices": [{"message": {"content": "ok"}}]})]:
            self.fetch.return_value = json.dumps(answer)
            result = research.analyze(provider, "https://example.com", "model", "key", "prompt", True)
            self.assertEqual(result["text"], "ok")
            if provider == "OpenAI":
                self.assertEqual(self.fetch.call_args.args[1]["max_tool_calls"], 1)

    @patch.object(server.sdk_support, "benchmark")
    def test_trial_compares_saved_and_selected_without_writing(self, benchmark):
        self.variant["current_text"] = json.dumps({"operation": {"fields": [
            {"key": "llm.prediction.temperature", "value": 0},
            {"key": "llm.prediction.topPSampling", "value": {"checked": True, "value": 0.8}}
        ]}})
        research.run(self.app, self.body)
        b = {"id": self.report()["id"], "rel": self.rel, "fields": ["temperature", "top_k"]}
        with self.assertRaises(ValueError):
            self.app.research_trial(dict(b, preview="stale"))
        benchmark.assert_not_called()
        benchmark.side_effect = [{"tokens_per_second": 10, "sample": "First", "config": {"omit": 1}},
                                 {"tokens_per_second": 12, "sample": "Second"}]
        self.app.transport = Mock()
        self.app.transport.return_value.name = "this computer"
        self.app.transport.return_value.call.return_value = {self.rel: self.variant["current_text"]}
        result = self.app.research_trial(dict(b, preview=research.preview(self.app, b)["text"]))
        self.assertEqual(result["before"]["tokens_per_second"], 10)
        self.assertEqual(result["after"]["tokens_per_second"], 12)
        self.assertEqual([c.kwargs["prediction"] for c in benchmark.call_args_list], [
            {"temperature": 0, "topPSampling": 0.8},
            {"temperature": 0.6, "topPSampling": 0.8, "topKSampling": 20}
        ])
        self.assertEqual([c.args for c in self.app.transport.return_value.call.call_args_list],
                         [("configs",), ("configs",)])
        self.assertEqual(result["inputs"]["samplers"]["temperature"], 0)
        self.assertEqual(self.report()["trial"], result)
        self.assertEqual(result["before"]["sample"], "First")
        self.assertNotIn("config", result["before"])
        self.assertEqual(set(result["changes"]), {"temperature", "top_k"})
        self.assertEqual(result["target"], "this computer")
        summary = research.history(self.app, {"comparison_target": "this computer"})["trials"][self.rel]
        self.assertEqual(summary["id"], b["id"])
        self.assertEqual(summary["after"], {"tokens_per_second": 12})
        self.assertEqual(research.history(self.app, {"comparison_target": "other"})["trials"], {})
        self.app.transport.return_value.call.return_value = {}
        with self.assertRaisesRegex(ValueError, "Scan the library"):
            self.app.research_trial(dict(b, preview=research.preview(self.app, b)["text"]))
        self.assertEqual(self.report()["trial"], result)
        self.assertEqual(benchmark.call_count, 2)

    def test_review_and_write(self):
        research.run(self.app, self.body)
        b = {"id": self.report()["id"], "rel": self.rel, "fields": ["temperature", "top_p"]}
        preview = research.preview(self.app, b)
        self.assertEqual(preview["prediction"], {"temperature": 0.6, "topPSampling": 0.95})
        self.assertEqual(json.loads(preview["text"])["preset"], "keep")
        with self.assertRaises(ValueError):
            self.app.research_apply(dict(b, preview="tampered"))
        with self.assertRaises(ValueError):
            research.preview(self.app, dict(b, fields=["min_p"]))
        fake = Mock()
        fake.name = self.app.scan_target = "local"
        self.app.transport = lambda: fake
        fake.call.side_effect = [{self.rel: self.variant["current_text"]}, {"configs": {self.rel: preview["text"]}}]
        result = self.app.research_apply(dict(b, preview=preview["text"]))
        self.assertEqual(result["verify_failed"], [])
        self.assertEqual(self.app.history.snapshot(result["snapshot_id"])["files"][0]["before"], self.variant["current_text"])
        self.variant["weights_bytes"] = 456
        with self.assertRaises(ValueError):
            research.preview(self.app, b)

    def test_research_samples_are_bounded_and_cancel_always_unloads(self):
        with patch.object(sdk_support, "status", return_value={"installed": True}), \
                patch.object(sdk_support.importlib, "import_module") as sdk:
            client = sdk.return_value.Client.return_value.__enter__.return_value
            model = client.llm.load_new_instance.return_value
            model.respond.return_value.content = "sample" * 1000
            variant = dict(self.variant, proposed_text="{}", weights_bytes=0)
            args = (Mock(), "http://localhost:1234", "model", variant)
            result = sdk_support.benchmark(*args, prediction={})
            self.assertEqual(len(result["sample"]), 2400)
            self.assertNotIn("sample", sdk_support.benchmark(*args))
            job = Mock()
            job.advance.side_effect = [None, None, jobs.Cancelled()]
            with self.assertRaises(jobs.Cancelled):
                sdk_support.benchmark(*args, job=job, prediction={"temperature": 1})
            self.assertEqual(model.unload.call_count, 3)

    def test_validation(self):
        for repo in ("../private", "owner/../../file", "https://example.com", "owner/test?foo"):
            with self.assertRaises(ValueError):
                research.run(self.app, {"targets": [{"rel": self.rel, "repo": repo}]})
        self.assertEqual(research.extract('{"top_p":1.5,"temperature":true,"top_k":0.5}', True), {})
        self.assertEqual(research.extract("top_p=0.8 top_p=0.9 min_p=-1", False), {"top_p": [0.8, 0.9]})
        self.fetch.assert_not_called()
