import json
import re
import os
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from lmconfig import agent, discovery, jobs, optimizer, sdk_support, server, suite, transport
from lmconfig.db import History

GIB = 1024 ** 3
MEM_64 = {"total_bytes": 64 * GIB, "unified": True}


def wait_job(app, response, timeout=10):
    """Wait for a background job started by an App method; return its result or raise its error."""
    import time
    job = app.jobs.get(response["job"]["id"])
    end = time.time() + timeout
    while job.status in ("queued", "running") and time.time() < end:
        time.sleep(0.01)
    if job.status != "done":
        raise RuntimeError("job %s: %s" % (job.status, job.error))
    return job.result


def mlx_model(rel, size, **arch):
    return {"rel": rel, "format": "safetensors", "size_bytes": size, "arch": arch}


class KvProfileTests(unittest.TestCase):
    def test_full_attention_model(self):
        p = optimizer.kv_profile_mlx({"num_hidden_layers": 32, "num_attention_heads": 32,
                                      "num_key_value_heads": 8, "head_dim": 128})
        self.assertEqual(p["per_token"], 32 * 8 * 128 * 4)
        self.assertEqual(p["fixed"], 0)

    def test_hybrid_sliding_window_only_counts_full_layers(self):
        types = ["sliding_attention"] * 39 + ["full_attention"] * 13
        p = optimizer.kv_profile_mlx({"num_hidden_layers": 52, "num_attention_heads": 32,
                                      "num_key_value_heads": 2, "head_dim": 128,
                                      "sliding_window": 2048, "layer_types": types})
        self.assertEqual(p["per_token"], 13 * 2 * 128 * 4)          # 13 KiB/token
        self.assertEqual(p["fixed"], 39 * 2048 * 2 * 128 * 4)

    def test_linear_attention_layers_do_not_grow(self):
        types = ["linear_attention"] * 48 + ["full_attention"] * 16
        p = optimizer.kv_profile_mlx({"num_hidden_layers": 64, "num_attention_heads": 24,
                                      "num_key_value_heads": 4, "head_dim": 256, "layer_types": types})
        self.assertEqual(p["per_token"], 16 * 4 * 256 * 4)

    def test_gguf_recurrent_layers_and_mtp_layer(self):
        rec = ([True, True, True, False] * 10) + [False]
        meta = {"general.architecture": "x", "x.block_count": 41, "x.attention.head_count": 16,
                "x.attention.head_count_kv": 2, "x.attention.key_length": 256,
                "x.attention.value_length": 256, "x.nextn_predict_layers": 1,
                "x.attention.recurrent_layers": rec}
        p = optimizer.kv_profile_gguf(meta)
        # Matches LM Studio's own estimator for this layout (~20.9 KB/token measured).
        self.assertEqual(p["per_token"], 10 * 2 * 512 * 2)


class ProposalTests(unittest.TestCase):
    def setUp(self):
        self.model = mlx_model("pub/Big-MLX-8bit", int(27.5 * GIB), num_hidden_layers=64,
                               num_attention_heads=24, num_key_value_heads=4, head_dim=256,
                               layer_types=["linear_attention"] * 48 + ["full_attention"] * 16,
                               max_position_embeddings=262144)
        self.entry = {"maxContextLength": 262144}

    def test_context_fits_budget_and_lands_on_ladder(self):
        p = optimizer.propose(self.model, self.entry, None, MEM_64, {})
        budget = 0.70 * 64 * GIB
        used = p["weights_bytes"] + p["overhead_bytes"] + p["proposed_context"] * p["kv_per_token"]
        self.assertLessEqual(used, budget)
        self.assertIn(p["proposed_context"], optimizer.CONTEXT_LADDER)
        self.assertEqual(p["proposed_context"], 196608)

    def test_small_model_gets_model_maximum(self):
        m = dict(self.model, size_bytes=6 * GIB)
        p = optimizer.propose(m, self.entry, None, MEM_64, {})
        self.assertEqual(p["proposed_context"], 262144)

    def test_context_cap_setting(self):
        m = dict(self.model, size_bytes=6 * GIB)
        p = optimizer.propose(m, self.entry, None, MEM_64, {"context_cap": 65536})
        self.assertEqual(p["proposed_context"], 65536)

    def test_existing_user_fields_are_preserved(self):
        current = {"preset": "", "operation": {"fields": [{"key": "llm.prediction.systemPrompt", "value": "hi"}]},
                   "load": {"fields": [{"key": "llm.load.contextLength", "value": 4096},
                                       {"key": "llm.load.seed", "value": {"checked": True, "value": 7}}]}}
        p = optimizer.propose(self.model, self.entry, json.dumps(current), MEM_64, {})
        new = json.loads(p["proposed_text"])
        load = {f["key"]: f["value"] for f in new["load"]["fields"]}
        self.assertEqual(load["llm.load.seed"], {"checked": True, "value": 7})
        self.assertEqual(new["operation"]["fields"][0]["value"], "hi")
        self.assertEqual([c["key"] for c in p["changes"]], ["llm.load.contextLength"])

    def test_already_optimal_means_no_changes(self):
        first = optimizer.propose(self.model, self.entry, None, MEM_64, {})
        again = optimizer.propose(self.model, self.entry, first["proposed_text"], MEM_64, {})
        self.assertEqual(again["changes"], [])

    def test_gguf_quantizes_kv_only_when_it_buys_context(self):
        meta = {"general.architecture": "x", "x.block_count": 40, "x.attention.head_count": 32,
                "x.attention.head_count_kv": 8, "x.attention.key_length": 128, "x.context_length": 1048576}
        gg = {"rel": "p/r/m.gguf", "format": "gguf", "size_bytes": 20 * GIB, "gguf": meta}
        p = optimizer.propose(gg, {"maxContextLength": 1048576}, None, MEM_64, {})
        self.assertTrue(p["kv_quantized"])
        keys = {c["key"]: c["new"] for c in p["changes"]}
        self.assertEqual(keys["llm.load.llama.kCacheQuantizationType"], {"checked": True, "value": "q8_0"})
        never = optimizer.propose(gg, {"maxContextLength": 1048576}, None, MEM_64, {"kv_quant_gguf": "never"})
        self.assertFalse(never["kv_quantized"])
        self.assertLess(never["proposed_context"], p["proposed_context"])

    def test_gguf_vendor_sampling_added_only_when_missing(self):
        meta = {"general.architecture": "x", "x.block_count": 4, "x.attention.head_count": 4,
                "x.attention.head_count_kv": 1, "x.attention.key_length": 64, "x.context_length": 8192,
                "general.sampling.temp": 0.7}
        gg = {"rel": "p/r/m.gguf", "format": "gguf", "size_bytes": GIB, "gguf": meta}
        p = optimizer.propose(gg, {}, None, MEM_64, {})
        self.assertIn("llm.prediction.temperature", [c["key"] for c in p["changes"]])
        hub = optimizer.propose(gg, {}, None, MEM_64, {}, is_hub=True)
        self.assertNotIn("llm.prediction.temperature", [c["key"] for c in hub["changes"]])

    def test_lm_studio_estimate_is_preferred(self):
        est = {"base": 22 * GIB, "per_token": 20480}
        gg = {"rel": "p/r/m.gguf", "format": "gguf", "size_bytes": 36 * GIB,
              "gguf": {"general.architecture": "x", "x.block_count": 1}}
        p = optimizer.propose(gg, {"maxContextLength": 1048576}, None, MEM_64, {}, estimate=est)
        self.assertEqual(p["kv_source"], "LM Studio estimate")
        self.assertEqual(p["proposed_context"], 1048576)


QWEN4_LIKE = {"general.architecture": "x", "x.block_count": 41, "x.attention.head_count": 16,
              "x.attention.head_count_kv": 2, "x.attention.key_length": 256, "x.attention.value_length": 256,
              "x.nextn_predict_layers": 1, "x.context_length": 1048576,
              "x.attention.recurrent_layers": ([True, True, True, False] * 10) + [False]}


class MtpSizingTests(unittest.TestCase):
    def setUp(self):
        self.model = {"rel": "p/r/m.gguf", "format": "gguf", "size_bytes": 36 * GIB, "gguf": QWEN4_LIKE}
        self.est = {"base": int(23.5 * GIB), "per_token": 20884}
        self.entry = {"maxContextLength": 1048576}

    def test_mtp_untouched_without_a_choice(self):
        p = optimizer.propose(self.model, self.entry, None, MEM_64, {}, estimate=self.est)
        self.assertTrue(p["mtp_supported"])
        self.assertNotIn(optimizer.K_MTP, [c["key"] for c in p["changes"]])
        self.assertEqual(p["proposed_context"], 1048576)

    def test_mtp_on_writes_key_and_shrinks_context_for_extra_layer(self):
        p = optimizer.propose(self.model, self.entry, None, MEM_64, {}, estimate=self.est,
                              mtp={"enabled": True, "reason": "measured +6%"})
        changes = {c["key"]: c for c in p["changes"]}
        self.assertIs(changes[optimizer.K_MTP]["new"], True)
        self.assertEqual(changes[optimizer.K_MTP]["reason"], "measured +6%")
        self.assertAlmostEqual(p["kv_per_token"], 20884 * 11 / 10)
        # 1M no longer fits a 70% budget at 16-bit with MTP's extra KV, so Auto keeps 1M with an 8-bit cache...
        self.assertEqual(p["proposed_context"], 1048576)
        self.assertTrue(p["kv_quantized"])
        used = p["weights_bytes"] + p["overhead_bytes"] + p["proposed_context"] * p["kv_per_token"] * optimizer.Q8_0_FACTOR
        self.assertLessEqual(used, 0.70 * 64 * GIB)
        # ...and with KV quantization off, the context shrinks instead.
        p16 = optimizer.propose(self.model, self.entry, None, MEM_64, {"kv_quant_gguf": "never"}, estimate=self.est,
                                mtp={"enabled": True})
        self.assertEqual(p16["proposed_context"], 786432)
        self.assertFalse(p16["kv_quantized"])

    def test_mtp_off_is_written_explicitly(self):
        p = optimizer.propose(self.model, self.entry, None, MEM_64, {}, estimate=self.est, mtp={"enabled": False})
        self.assertIs({c["key"]: c["new"] for c in p["changes"]}[optimizer.K_MTP], False)

    def _file(self, mtp=None, q8=False, ctx=1048576):
        fields = [{"key": optimizer.K_CTX, "value": ctx}]
        if q8:
            fields += [{"key": k, "value": {"checked": True, "value": "q8_0"}} for k in (optimizer.K_KQ, optimizer.K_VQ)]
        if mtp is not None:
            fields.append({"key": optimizer.K_MTP, "value": mtp})
        return json.dumps({"preset": "", "operation": {"fields": []}, "load": {"fields": fields}})

    def test_mtp_already_on_in_the_file_is_costed_without_a_saved_choice(self):
        p = optimizer.propose(self.model, self.entry, self._file(mtp=True, q8=True), MEM_64, {}, estimate=self.est)
        self.assertAlmostEqual(p["kv_per_token"], 20884 * 11 / 10)
        self.assertTrue(p["kv_quantized"])
        self.assertEqual(p["changes"], [])  # the file already matches

    def test_never_removes_an_existing_8bit_cache_and_shrinks_context(self):
        p = optimizer.propose(self.model, self.entry, self._file(mtp=True, q8=True), MEM_64, {"kv_quant_gguf": "never"}, estimate=self.est)
        changes = {c["key"]: c for c in p["changes"]}
        for k in (optimizer.K_KQ, optimizer.K_VQ):
            self.assertIsNone(changes[k]["new"])
            self.assertIn("Never", changes[k]["reason"])
        self.assertEqual(p["proposed_context"], 786432)
        self.assertNotIn(optimizer.K_KQ, p["proposed_text"])
        self.assertIn(optimizer.K_MTP, p["proposed_text"])  # MTP stays on

    def test_auto_drops_8bit_cache_when_16bit_already_fits(self):
        p = optimizer.propose(self.model, self.entry, self._file(q8=True), MEM_64, {}, estimate=self.est)
        self.assertFalse(p["kv_quantized"])
        self.assertIn("fits without quantizing", {c["key"]: c for c in p["changes"]}[optimizer.K_KQ]["reason"])

    def test_models_without_mtp_layers_ignore_the_choice(self):
        meta = dict(QWEN4_LIKE)
        del meta["x.nextn_predict_layers"]
        m = dict(self.model, gguf=meta)
        p = optimizer.propose(m, self.entry, None, MEM_64, {}, mtp={"enabled": True})
        self.assertFalse(p["mtp_supported"])
        self.assertNotIn(optimizer.K_MTP, [c["key"] for c in p["changes"]])

    def test_mlx_mtp_layers_count_only_global_ones(self):
        arch = {"num_hidden_layers": 24, "num_attention_heads": 24, "num_key_value_heads": 8, "head_dim": 128,
                "local_layer_ids": list(range(20)), "mtp": {"num_hidden_layers": 3, "local_layer_ids": [0, 2]}}
        p = optimizer.kv_profile_mlx(arch)
        self.assertEqual(p["mtp_layers"], 1)


class SSHRetryTests(unittest.TestCase):
    def test_retries_once_when_the_host_name_does_not_resolve(self):
        miss = mock.Mock(stdout="", stderr="ssh: Could not resolve hostname mac.local: Name or service not known")
        hit = mock.Mock(stdout=agent.BEGIN + json.dumps({"ok": True, "result": {"x": 1}}) + agent.END, stderr="")
        t = transport.SSHTransport("u@mac.local")
        with mock.patch.object(transport.subprocess, "run", side_effect=[miss, hit]) as run, \
                mock.patch.object(transport.time, "sleep"):
            self.assertEqual(t.call("configs"), {"x": 1})
        self.assertEqual(run.call_count, 2)


class ThemeTests(unittest.TestCase):
    def test_only_known_themes_are_saved(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            app = server.App(d)
            app.save_settings({"theme": "charcoal"})
            self.assertEqual(app.settings()["theme"], "charcoal")
            for bad in ("neon", '"><script>alert(1)</script>'):
                with self.assertRaises(ValueError):
                    app.save_settings({"theme": bad})
            self.assertEqual(app.settings()["theme"], "charcoal")


class StableNameTests(unittest.TestCase):
    def test_prefers_current_ssh_host_then_mdns_name_then_ip(self):
        table = {"mac.local": "10.0.0.5", "known-alias": "10.0.0.5", "Mac": "10.0.0.9"}

        def fake(name):
            if name in table:
                return table[name]
            raise OSError("no such host")
        with mock.patch.object(discovery.socket, "gethostbyname", side_effect=fake):
            self.assertEqual(discovery.stable_name("10.0.0.5", "Mac", "known-alias"), "known-alias")
            self.assertEqual(discovery.stable_name("10.0.0.5", "Mac", "elsewhere"), "mac.local")
            self.assertEqual(discovery.stable_name("10.0.0.7", "Mac"), "10.0.0.7")  # nothing resolves back


class MtpDetectionTests(unittest.TestCase):
    QWEN = {"text_config": {"num_hidden_layers": 4, "num_attention_heads": 8, "num_key_value_heads": 2, "head_dim": 64,
                            "mtp_num_hidden_layers": 1}}
    BASE = ["language_model.model.layers.%d.self_attn.q_proj.weight" % i for i in range(4)]

    def test_qwen_style_mtp_with_weights_is_offered(self):
        arch = agent._mlx_arch(self.QWEN, self.BASE + ["mtp.layers.0.self_attn.q_proj.weight"])
        self.assertTrue(arch["mtp_weights"])
        p = optimizer.kv_profile_mlx(arch)
        self.assertEqual(p["mtp_layers"], 1)
        self.assertIsNone(p["mtp_note"])

    def test_extra_layer_past_the_count_counts_as_mtp(self):  # DeepSeek stores MTP as layer N
        cfg = {"num_hidden_layers": 4, "num_attention_heads": 8, "num_key_value_heads": 8, "head_dim": 64,
               "num_nextn_predict_layers": 1}
        self.assertTrue(agent._mlx_arch(cfg, self.BASE + ["model.layers.4.eh_proj.weight"])["mtp_weights"])

    def test_declared_but_stripped_mtp_is_explained_not_offered(self):
        cfg = dict(self.QWEN)
        names = self.BASE + ["vision_tower.layers.9.attn.weight"]  # vision layers don't count
        arch = agent._mlx_arch(cfg, names)
        self.assertFalse(arch["mtp_weights"])
        p = optimizer.kv_profile_mlx(arch)
        self.assertIsNone(p["mtp_layers"])
        self.assertIn("doesn't include its weights", p["mtp_note"])

    def test_unknown_weights_still_offer_mtp(self):
        self.assertEqual(optimizer.kv_profile_mlx(agent._mlx_arch(self.QWEN, None))["mtp_layers"], 1)

    def test_safetensor_names_from_index_and_headers(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            d = Path(d)
            header = json.dumps({"__metadata__": {}, "a.weight": {}, "mtp.b": {}}).encode()
            (d / "x.safetensors").write_bytes(struct.pack("<Q", len(header)) + header)
            self.assertEqual(sorted(agent._safetensor_names(d)), ["a.weight", "mtp.b"])
            (d / "model.safetensors.index.json").write_text(json.dumps({"weight_map": {"c": "x.safetensors"}}))
            self.assertEqual(agent._safetensor_names(d), ["c"])


def runs(tps, drafts=None):
    return [{"prompt": n, "tokens_per_second": t, "draft_tokens": d, "accepted_draft_tokens": (d or 0) // 2}
            for n, t, d in zip(("summary", "code"), tps, drafts or (None, None))]


class MtpVerdictTests(unittest.TestCase):
    def test_clear_gain_is_recommended(self):
        v = sdk_support.mtp_verdict(runs((66.0, 60.0)), runs((70.0, 72.0), (300, 320)))
        self.assertTrue(v["recommend"])
        self.assertAlmostEqual(v["acceptance_rate"], 0.5)
        self.assertAlmostEqual(v["per_prompt_speedup"]["code"], 0.2)

    def test_small_gain_is_not_recommended(self):
        v = sdk_support.mtp_verdict(runs((66.0, 66.0)), runs((67.0, 67.5), (300, 300)))
        self.assertFalse(v["recommend"])
        self.assertIn("below", v["explanation"])

    def test_no_draft_tokens_means_mtp_did_not_engage(self):
        v = sdk_support.mtp_verdict(runs((31.8, 31.5)), runs((40.0, 40.0)))  # faster by chance, but no drafts
        self.assertFalse(v["engaged"])
        self.assertFalse(v["recommend"])


def gguf_row(key, size, vocab="v1", selected=True, kind="llm"):
    return {"model_key": key, "type": kind, "variants": [
        {"concrete": key + ".gguf", "format": "gguf", "weights_bytes": size,
         "vocab": {"size": 10, "sha256": vocab} if vocab else None, "selected_variant": selected}]}


class DraftCandidateTests(unittest.TestCase):
    def test_pairs_smaller_models_with_the_same_vocabulary(self):
        rows = [gguf_row("big", 30 * GIB), gguf_row("tiny", 1 * GIB), gguf_row("small", 5 * GIB),
                gguf_row("other-vocab", 1 * GIB, vocab="v2"), gguf_row("half-plus", 16 * GIB),
                gguf_row("unselected", 1 * GIB, selected=False),
                {"model_key": "mlx", "type": "llm", "variants": [{"concrete": "m", "format": "safetensors", "weights_bytes": GIB}]}]
        optimizer.attach_draft_candidates(rows)
        big = rows[0]["variants"][0]
        self.assertEqual([c["model_key"] for c in big["draft_candidates"]], ["tiny", "small"])  # smallest first
        self.assertIsNone(big["draft_note"])
        tiny = rows[1]["variants"][0]
        self.assertEqual(tiny["draft_candidates"], [])  # nothing is small enough to draft for it
        self.assertEqual(tiny["draft_note"], optimizer.DRAFT_NOTE_NONE)
        self.assertEqual(rows[-1]["variants"][0]["draft_note"], optimizer.DRAFT_NOTE_MLX)

    def test_unknown_vocabulary_gets_no_candidates(self):
        rows = [gguf_row("big", 30 * GIB, vocab=None), gguf_row("tiny", GIB, vocab=None)]
        optimizer.attach_draft_candidates(rows)
        self.assertEqual(rows[0]["variants"][0]["draft_candidates"], [])


class DraftVerdictTests(unittest.TestCase):
    def test_slower_draft_is_not_recommended(self):
        v = sdk_support.draft_verdict(runs((67.0, 68.0)), {"small": runs((48.0, 40.0), (230, 280))})
        self.assertFalse(v["recommend"])
        self.assertEqual(v["best"], "small")
        self.assertIn("Leave speculative decoding off", v["explanation"])

    def test_best_of_several_drafts_is_recommended(self):
        v = sdk_support.draft_verdict(runs((40.0, 40.0)), {"a": runs((42.0, 41.0), (100, 100)),
                                                          "b": runs((52.0, 50.0), (100, 100))})
        self.assertTrue(v["recommend"])
        self.assertEqual(v["best"], "b")
        self.assertIn("Speculative Decoding", v["explanation"])

    def test_server_benchmarks_only_its_own_candidates(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            app = server.App(d)
            variant = {"rel": "a.json", "concrete": "a", "selected_variant": True, "draft_candidates": [{"model_key": "tiny"}]}
            app.plan = {"a.json": ("big", "big", variant)}
            with mock.patch.object(sdk_support, "draft_benchmark", return_value={"explanation": "x"}) as bench:
                wait_job(app, app.benchmark_draft({"rel": "a.json", "draft": "--evil"}))
                self.assertEqual(bench.call_args[0][3], ["tiny"])
            self.assertIn("a.json", app.history.latest_benchmarks("this computer", "draft"))
            app.plan["a.json"] = ("big", "big", dict(variant, draft_candidates=[], draft_note="none fit"))
            with self.assertRaisesRegex(ValueError, "none fit"):
                app.benchmark_draft({"rel": "a.json"})


class LibraryTests(unittest.TestCase):
    def test_hub_model_resolves_to_variant_folders(self):
        probe = {"models": [mlx_model("lmstudio-community/Foo-MLX-4bit", 1), mlx_model("lmstudio-community/Foo-MLX-8bit", 1),
                            mlx_model("other/Unrelated", 1)],
                 "hub": {"pub/foo": ["lmstudio-community/foo-mlx-4bit", "lmstudio-community/foo-mlx-8bit"]},
                 "lms_ls": [{"modelKey": "pub/foo", "path": "pub/foo", "type": "llm"}]}
        res = optimizer.resolve_library(probe)
        self.assertEqual([m["rel"] for m in res[0]["concretes"]],
                         ["lmstudio-community/Foo-MLX-4bit", "lmstudio-community/Foo-MLX-8bit"])


    def test_hub_model_includes_gguf_files_in_a_listed_folder(self):
        gguf = {"rel": "pub/Foo-GGUF/Foo-Q4_K_M.gguf", "format": "gguf", "size_bytes": 1}
        probe = {"models": [mlx_model("pub/Foo-MLX-4bit", 1), gguf],
                 "hub": {"q/foo": ["pub/foo-mlx-4bit", "pub/foo-gguf"]},
                 "lms_ls": [{"modelKey": "q/foo", "path": "q/foo", "type": "llm"}]}
        res = optimizer.resolve_library(probe)
        self.assertEqual([m["rel"] for m in res[0]["concretes"]], ["pub/Foo-MLX-4bit", "pub/Foo-GGUF/Foo-Q4_K_M.gguf"])


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.env = mock.patch.dict(os.environ, {"LMSTUDIO_HOME": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_write_and_delete_inside_config_dir(self):
        r = agent.handle({"op": "write", "files": {"pub/m.json": "{}"}})
        self.assertTrue(r["ok"])
        self.assertEqual(r["result"]["configs"], {"pub/m.json": "{}"})
        r = agent.handle({"op": "write", "files": {"pub/m.json": None}})
        self.assertEqual(r["result"]["configs"], {})

    def test_deleting_a_file_removes_folders_left_empty(self):
        agent.handle({"op": "write", "files": {"pub/repo/m.gguf.json": "{}", "pub/other.json": "{}"}})
        agent.handle({"op": "write", "files": {"pub/repo/m.gguf.json": None}})
        self.assertFalse((agent.config_dir() / "pub" / "repo").exists())
        self.assertTrue((agent.config_dir() / "pub").is_dir())  # still holds other.json
        agent.handle({"op": "write", "files": {"pub/other.json": None}})
        self.assertFalse((agent.config_dir() / "pub").exists())
        self.assertTrue(agent.config_dir().is_dir())

    def test_refuses_path_traversal_and_non_json(self):
        for rel in ("../../escape.json", "/etc/passwd.json", "pub/m.txt"):
            r = agent.handle({"op": "write", "files": {rel: "{}"}})
            self.assertFalse(r["ok"], rel)
        self.assertFalse(Path(self.tmp.name, "escape.json").exists())

    def test_refuses_invalid_json_and_writes_nothing(self):
        r = agent.handle({"op": "write", "files": {"a.json": "{}", "b.json": "{not json"}})
        self.assertFalse(r["ok"])
        self.assertFalse((agent.config_dir() / "a.json").exists())

    def test_load_rejects_bad_identifier_and_option_like_key(self):
        with mock.patch.object(agent, "lms_exe", return_value=Path("lms")):
            for req in ({"model_key": "m", "identifier": "a b"}, {"model_key": "m", "identifier": "-x"},
                        {"model_key": "--yes", "identifier": "ok"}):
                self.assertFalse(agent.handle(dict(req, op="load"))["ok"], req)

    def test_gguf_header_parser(self):
        path = Path(self.tmp.name, "t.gguf")

        def s(x):
            b = x.encode()
            return struct.pack("<Q", len(b)) + b
        kv = [s("general.architecture") + struct.pack("<I", 8) + s("llama"),
              s("llama.block_count") + struct.pack("<I", 4) + struct.pack("<I", 32),
              s("tokenizer.ggml.tokens") + struct.pack("<I", 9) + struct.pack("<I", 8) + struct.pack("<Q", 2) + s("a") + s("b"),
              s("llama.attention.head_count_kv") + struct.pack("<I", 9) + struct.pack("<I", 4) + struct.pack("<Q", 2) + struct.pack("<II", 8, 8)]
        path.write_bytes(b"GGUF" + struct.pack("<I", 3) + struct.pack("<Q", 0) + struct.pack("<Q", len(kv)) + b"".join(kv))
        meta = agent.read_gguf_metadata(path)
        vocab = meta.pop("_vocab")
        self.assertEqual(meta, {"general.architecture": "llama", "llama.block_count": 32,
                                "llama.attention.head_count_kv": [8, 8]})
        self.assertEqual(vocab["size"], 2)
        self.assertEqual(len(vocab["sha256"]), 16)

    def test_load_adds_draft_model_flags(self):
        ok = (0, ["Model loaded successfully in 1.0s."])
        with mock.patch.object(agent, "_lms_run", return_value=ok) as run:
            agent.load({"model_key": "big", "identifier": "bench", "mtp": False, "draft": "small"})
            args = run.call_args[0][0]
            self.assertIn("--no-speculative-draft-mtp", args)
            self.assertEqual(args[-3:], ["--speculative-draft-simple", "--speculative-draft-model", "small"])
            agent.load({"model_key": "big", "identifier": "bench"})
            self.assertNotIn("--speculative-draft-simple", run.call_args[0][0])
            self.assertFalse(agent.handle({"op": "load", "model_key": "big", "identifier": "bench", "draft": "--yes"})["ok"])


class TransportTests(unittest.TestCase):
    def test_rejects_option_injection_in_target(self):
        for bad in ("-oProxyCommand=calc", "user@host;rm -rf /", "a b", ""):
            with self.assertRaises(transport.TransportError, msg=bad):
                transport.SSHTransport(bad)

    def test_rejects_option_like_identity_path(self):
        with self.assertRaises(transport.TransportError):
            transport.SSHTransport("user@host", identity="-oProxyCommand=calc")

    def test_rejects_shell_in_remote_python(self):
        with self.assertRaises(transport.TransportError):
            transport.SSHTransport("user@host", python="python3; rm -rf ~")

    def test_ssh_command_uses_batch_mode_and_end_of_options(self):
        cmd = transport.SSHTransport("user@host", port=2222)._cmd()
        self.assertIn("BatchMode=yes", cmd)
        self.assertEqual(cmd[cmd.index("--") + 1], "user@host")


class HistoryTests(unittest.TestCase):
    def test_record_and_read(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            h = History(Path(d) / "x.db")
            sid = h.record("t", "apply", [{"rel": "a.json", "before": None, "after": "{}"}])
            snap = h.snapshot(sid)
            self.assertEqual(snap["files"][0]["before"], None)
            self.assertEqual(h.snapshots()[0]["file_count"], 1)


class CompareTests(unittest.TestCase):
    VARIANT = {"rel": "a.json", "format": "gguf", "weights_bytes": 10 * GIB, "overhead_bytes": GIB,
               "kv_fixed": 0, "kv_per_token_base": 1000, "kv_mtp_extra": 100}

    def test_config_facts_costs_mtp_and_8bit_kv(self):
        text = json.dumps({"load": {"fields": [{"key": optimizer.K_CTX, "value": 1000},
                                               {"key": optimizer.K_MTP, "value": True},
                                               {"key": optimizer.K_KQ, "value": {"checked": True, "value": "q8_0"}}]}})
        f = optimizer.config_facts(text, self.VARIANT)
        self.assertEqual((f["context"], f["mtp"], f["kv_8bit"]), (1000, True, True))
        self.assertAlmostEqual(f["memory_bytes"], 11 * GIB + 1000 * 1100 * optimizer.Q8_0_FACTOR)
        self.assertEqual(optimizer.config_facts(None, self.VARIANT)["context"], None)

    def test_sides_use_the_last_apply_when_the_file_is_unchanged(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as data, \
                mock.patch.dict(os.environ, {"LMSTUDIO_HOME": home}):
            app = server.App(data)
            t = app.transport()
            sid = app.history.record(t.name, "apply", [{"rel": "a.json", "model_key": "k", "before": "OLD", "after": "NEW"}], "")
            before, after, _, _, apply_id = app._compare_sides(t, dict(self.VARIANT, proposed_text="NEW"), "NEW")
            self.assertEqual((before, after, apply_id), ("OLD", "NEW", sid))
            # Edited by hand since: compare the live file with the proposal instead.
            before, after, _, _, apply_id = app._compare_sides(t, dict(self.VARIANT, proposed_text="NEW"), "HAND")
            self.assertEqual((before, after, apply_id), ("HAND", "NEW", None))
            with self.assertRaises(ValueError):
                app._compare_sides(t, dict(self.VARIANT, proposed_text="HAND"), "HAND")


class CompareSettleTests(unittest.TestCase):
    def test_waits_after_each_write_before_loading(self):
        events = []
        t = mock.Mock()
        t.call.side_effect = lambda op, **kw: events.append(op) or {}
        with mock.patch.object(sdk_support, "status", return_value={"installed": True}), \
                mock.patch.object(sdk_support.importlib, "import_module"), \
                mock.patch.object(sdk_support, "_runs", return_value=[]), \
                mock.patch.object(sdk_support.time, "sleep", side_effect=lambda s: events.append("sleep %g" % s)):
            sdk_support.compare_configs(t, "http://h:1234", "k", "a.json", {"before": "A", "after": "B"})
        for i, e in enumerate(events):
            if e == "load":
                self.assertEqual(events[i - 2:i], ["write", "sleep %g" % sdk_support.CONFIG_SETTLE_S])
        self.assertEqual(events.count("load"), 2)


class UnselectedVariantTests(unittest.TestCase):
    VARIANT = {"rel": "pub/m.gguf.json", "concrete": "pub/m.gguf", "selected_variant": False,
               "mtp_supported": True, "format": "gguf"}

    def test_with_load_field_sets_one_field_and_keeps_the_rest(self):
        text = json.dumps({"load": {"fields": [{"key": optimizer.K_CTX, "value": 4096}]}})
        cfg = json.loads(optimizer.with_load_field(text, optimizer.K_MTP, True))
        self.assertEqual(optimizer._fields(cfg, "load"), {optimizer.K_CTX: 4096, optimizer.K_MTP: True})
        cfg = json.loads(optimizer.with_load_field(None, optimizer.K_MTP, False))
        self.assertEqual(optimizer._fields(cfg, "load"), {optimizer.K_MTP: False})

    def test_sdk_id_only_for_unselected_variants(self):
        self.assertEqual(server._sdk_id(self.VARIANT), "pub/m.gguf")
        self.assertIsNone(server._sdk_id(dict(self.VARIANT, selected_variant=True)))

    def test_compare_loads_by_name_without_the_cli(self):
        t = mock.Mock()
        t.call.return_value = {}
        with mock.patch.object(sdk_support, "status", return_value={"installed": True}), \
                mock.patch.object(sdk_support.importlib, "import_module"), \
                mock.patch.object(sdk_support.time, "sleep"), \
                mock.patch.object(sdk_support, "_runs", return_value=[]) as runs:
            sdk_support.compare_configs(t, "http://h:1234", "key", "pub/m.gguf.json", {"a": "A"}, sdk_id="pub/m.gguf")
        self.assertNotIn("load", [c.args[0] for c in t.call.call_args_list])
        self.assertEqual(runs.call_args.args[3], "pub/m.gguf")

    def test_mtp_benchmark_of_unselected_variant_switches_the_file_and_restores_it(self):
        live = json.dumps({"load": {"fields": [{"key": optimizer.K_CTX, "value": 4096}]}})
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            app = server.App(d)
            app.plan = {self.VARIANT["rel"]: ("q/m", "q/m", self.VARIANT)}
            t = mock.Mock()
            written = []
            t.call.side_effect = lambda op, **kw: ({self.VARIANT["rel"]: live} if op == "configs" else
                                                   written.append(kw["files"]) or {"configs": kw["files"]})
            fake = {k: {"runs": [{"prompt": "code", "tokens_per_second": tps, "draft_tokens": dr, "accepted_draft_tokens": dr}]}
                    for k, tps, dr in (("off", 16.0, None), ("on", 26.0, 100))}
            with mock.patch.object(app, "transport", return_value=t), mock.patch.object(app, "_machine", return_value="m"), \
                    mock.patch.object(sdk_support, "compare_configs", return_value=fake) as cmp:
                r = wait_job(app, app.benchmark_mtp({"rel": self.VARIANT["rel"]}))
            sides = cmp.call_args.args[4]
            self.assertEqual(json.loads(sides["off"])["load"]["fields"][-1], {"key": optimizer.K_MTP, "value": False})
            self.assertEqual(json.loads(sides["on"])["load"]["fields"][-1], {"key": optimizer.K_MTP, "value": True})
            self.assertEqual(cmp.call_args.kwargs["sdk_id"], "pub/m.gguf")
            self.assertEqual(written[-1], {self.VARIANT["rel"]: live})  # live file put back
            self.assertTrue(r["recommend"])

    def test_draft_benchmark_still_needs_the_selected_variant(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            app = server.App(d)
            app.plan = {"a.json": ("k", "k", {"rel": "a.json", "selected_variant": False, "draft_candidates": [{"model_key": "t"}]})}
            with self.assertRaisesRegex(ValueError, "selected variant"):
                app.benchmark_draft({"rel": "a.json"})


class JobRunnerTests(unittest.TestCase):
    def wait(self, job, timeout=5):
        import time
        end = time.time() + timeout
        while job.status in ("queued", "running") and time.time() < end:
            time.sleep(0.01)
        return job

    def test_runs_in_order_reports_progress_and_result(self):
        r, seen = jobs.Runner(), []

        def task(n):
            def fn(job):
                job.progress("one", step=0, total=2)
                job.advance("two")
                seen.append(n)
                snap = job.snapshot()
                self.assertEqual((snap["step"], snap["total"], snap["status"]), (1, 2, "running"))
                self.assertIsNotNone(snap["eta_s"])
                return n * 10
            return fn
        a, b = r.submit("t", "A", task(1)), r.submit("t", "B", task(2))
        self.assertEqual((self.wait(a).result, self.wait(b).result), (10, 20))
        self.assertEqual(seen, [1, 2])
        self.assertEqual([x[1] for x in a.snapshot()["log"]], ["one", "two"])

    def test_stop_a_running_and_a_queued_job(self):
        import threading
        r, started = jobs.Runner(), threading.Event()

        def slow(job):
            started.set()
            while True:
                job.progress("working")  # raises Cancelled once stop is requested
        a = r.submit("t", "A", slow)
        b = r.submit("t", "B", lambda job: "never")
        started.wait(2)
        r.cancel(b.id)
        self.assertEqual(b.status, "cancelled")
        r.cancel(a.id)
        self.assertEqual(self.wait(a).status, "cancelled")
        self.assertIsNone(b.result)

    def test_failure_is_reported_on_the_job(self):
        r = jobs.Runner()
        job = self.wait(r.submit("t", "A", lambda job: (_ for _ in ()).throw(RuntimeError("LM Studio refused"))))
        self.assertEqual((job.status, job.error), ("failed", "LM Studio refused"))

    def test_apply_is_refused_while_a_job_runs(self):
        import threading
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            app, gate = server.App(d), threading.Event()
            job = app.jobs.submit("t", "Long test", lambda job: gate.wait(5))
            with self.assertRaisesRegex(RuntimeError, "Long test"):
                app.apply({"rels": ["a.json"]})
            gate.set()
            self.wait(job)

    def test_swapped_out_file_is_put_back_at_the_next_scan(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, \
                mock.patch.dict(os.environ, {"LMSTUDIO_HOME": home}):
            app = server.App(d)
            t = app.transport()
            t.call("write", files={"pub/m.json": "{\"swapped\": true}"})
            app.history.set_pending(t.name, "pub/m.json", "{\"live\": true}")  # the app closed mid-test
            self.assertEqual(app._restore_pending(t, t.name), ["pub/m.json"])
            self.assertEqual(t.call("configs")["pub/m.json"], "{\"live\": true}")
            self.assertEqual(app.history.pending(t.name), {})
            self.assertEqual(app.history.snapshots()[0]["kind"], "restore")


def tool_reply(*calls, final=""):
    return {"final": final, "reasoning": "", "calls": [{"name": n, "args": a} for n, a in calls], "seconds": 1}


# For every question: an answer that must pass and one that must fail.
GRADER_CASES = {
    "instructions": {
        "one_word": ("Paris", "The capital is Paris."),
        "three_bullets": ("- Red\n- Blue\n- Yellow", "- Red\n- Blue"),
        "lowercase": ("the ocean is wide and deep.", "The ocean is wide."),
        "word_limit": ("A small, curious animal that purrs.", "A cat is a small domesticated carnivorous mammal with soft fur, sharp claws and a short snout."),
        "end_word": ("Apple, banana. DONE", "Apple, banana. Done"),
        "two_sentences": ("The moon orbits Earth. However, it has no light of its own.", "The moon orbits Earth. It has no light of its own."),
        "sorted_list": ("cat, dog, horse, zebra", "zebra, cat, dog, horse"),
    },
    "json": {
        "person": ('{"name": "Ana", "age": 31}', '{"name": "Ana", "age": "31"}'),
        "primes": ("```json\n[2, 3, 5, 7, 11]\n```", "[1, 2, 3, 5, 7]"),
        "nested": ('{"city": "Oslo", "coords": {"lat": 59.91, "lon": 10.75}, "tags": ["fjord", "capital", "museums"]}',
                   '{"city": "Oslo", "coords": {"lat": "59.91", "lon": 10.75}, "tags": ["fjord", "capital"]}'),
        "escaping": ('{"quote": "She said \\"hi\\" \\\\ then left"}', '{"quote": "She said hi then left"}'),
    },
    "tools": {
        "weather": (tool_reply(("get_weather", {"city": "Tokyo", "unit": "celsius"})), tool_reply(("get_weather", {"city": "Kyoto"}))),
        "currency": (tool_reply(("convert_currency", {"amount": 250, "from_currency": "USD", "to_currency": "EUR"})),
                     tool_reply(("convert_currency", {"amount": "250", "from_currency": "USD", "to_currency": "EUR"}))),
        "calendar": (tool_reply(("create_event", {"title": "Dentist", "date": "2027-03-14", "time": "15:30"})),
                     tool_reply(("create_event", {"title": "Dentist", "date": "2027-03-14", "time": "3:30"}))),
        "two_calls": (tool_reply(("get_weather", {"city": "Paris"}), ("get_weather", {"city": "Berlin, Germany"})),
                      tool_reply(("get_weather", {"city": "Paris"}))),
        "no_tool": (tool_reply(final="The capital of Italy is Rome."), tool_reply(("get_weather", {"city": "Rome"}), final="Rome")),
        "two_tools": (tool_reply(("convert_currency", {"amount": 1500, "from_currency": "JPY", "to_currency": "GBP"}), ("get_weather", {"city": "London"})),
                      tool_reply(("convert_currency", {"amount": 1500, "from_currency": "JPY", "to_currency": "GBP"}))),
        "missing_details": (tool_reply(final="Sure: what's the meeting called, and what date and time?"),
                            tool_reply(("create_event", {"title": "Meeting", "date": "2027-01-01", "time": "09:00"}))),
    },
    "reasoning": {
        "pens": ("18 pens is 6 groups of 3.\n12", "18 pens cost\n$18"),
        "train": ("Arrives at\n17:35", "Arrives at\n16:35"),
        "multiply": ("17 x 24 = 408\n408", "17 x 24\n418"),
        "youngest": ("Carol is youngest.\nCarol", "Alice and Bob and Carol\nBob"),
        "letters": ("s-t-r-a-w-b-e-r-r-y\n3", "two r's\n2"),
        "rectangle": ("w=5, l=10\n50", "w=5\n15"),
        "weekday": ("100 = 14*7 + 2\nFriday", "It is Wednesday plus 2\nThursday"),
        "divisible": ("33 + 19 - 2*6\n40", "33 + 19 - 6\n46"),
        "median": ("(15 + 17) / 2\n16", "middle value\n17"),
        "tenth_prime": ("2,3,5,7,11,13,17,19,23,29\n29", "\n31"),
    },
    "coding": {
        "trace_list": ("4", "3"),
        "trace_sum": ("```\n14\n```", "30"),
        "trace_js_sort": ("[ 1, 10, 9 ]", "[1, 9, 10]"),
        "trace_default_arg": ("[1, 2, 3]", "[3]"),
        "trace_round": ("2 4 0", "3 4 -1"),
        "trace_fib": ("[0, 1, 1, 2, 3, 5, 8, 13]", "[1, 1, 2, 3, 5, 8, 13, 21]"),
        "write_python": ("```python\ndef is_palindrome(s):\n    s = s.lower()\n    return s == s[::-1]\n```", "def palindrome(s):\n    return s == s[::-1]"),
        "write_sql": ("SELECT name FROM customers WHERE country = 'Norway';", "SELECT * FROM customers;"),
    },
}


class GraderTests(unittest.TestCase):
    def test_every_question_has_cases_and_they_grade_correctly(self):
        for test, items in suite.QUESTION_SETS.items():
            self.assertEqual(sorted(i[0] for i in items), sorted(GRADER_CASES[test]), test)
            for item_id, _prompt, _check in items:
                good, bad = GRADER_CASES[test][item_id]
                for answer, expected in ((good, 1), (bad, 0)):
                    reply = answer if isinstance(answer, dict) else {"final": answer, "reasoning": "", "calls": [], "seconds": 1}
                    with self.subTest(test=test, item=item_id, expected=expected):
                        single = [x for x in items if x[0] == item_id]
                        with mock.patch.dict(suite.QUESTION_SETS, {test: single}):
                            self.assertEqual(suite.grade_set(test, lambda p, tools=None: reply)["passed"], expected)

    def test_thinking_is_split_from_the_answer(self):
        self.assertEqual(suite.split_answer({"content": "<think>hmm 12?</think>\n12"}), ("12", "hmm 12?"))
        self.assertEqual(suite.split_answer({"content": "<think>still going"}), ("", "still going"))
        self.assertEqual(suite.split_answer({"content": "12", "reasoning_content": "hmm"}), ("12", "hmm"))

    def test_answer_lost_to_thinking_is_reported(self):
        with mock.patch.dict(suite.QUESTION_SETS, {"reasoning": suite.REASONING[:1]}):
            r = suite.grade_set("reasoning", lambda p, tools=None: {"final": "", "reasoning": "long", "calls": [], "seconds": 1})
        self.assertEqual(r["passed"], 0)
        self.assertIn("thinking", r["items"][0]["note"])

    def test_recall_codes_sit_at_their_depths_and_grade(self):
        text = suite.filler(40000, 1)
        self.assertFalse(re.search(r"\d", text))  # no stray numbers to confuse the search
        prompt, codes = suite.recall_prompt(text, 7)
        doc = prompt.split("<document>")[1]
        for color, depth in zip(suite.COLORS, suite.DEPTHS):
            at = doc.index("for the %s locker is %s" % (color, codes[color])) / len(doc)
            self.assertAlmostEqual(at, depth, delta=0.02)
        self.assertEqual(suite.grade_recall("red=%s, green=%s, blue=0000" % (codes["red"], codes["green"]), codes)["found"], 2)

    def test_presets_grow_and_skips_explain_themselves(self):
        self.assertTrue(set(suite.PRESETS["quick"]) < set(suite.PRESETS["standard"]) < set(suite.PRESETS["full"]))
        self.assertEqual(suite.PRESETS["full"], suite.TEST_IDS)
        v = {"rel": "a", "model_max_context": 32768, "mtp_supported": False}
        self.assertIn("multi-token", suite.applicable("mtp", v))
        self.assertIn("too short", suite.applicable("recall_long", v))
        self.assertIsNone(suite.applicable("recall", v))  # 8K still fits
        self.assertIn("selected", suite.applicable("draft", dict(v, draft_candidates=[{}], selected_variant=False)))

    def test_estimates_use_measured_speed(self):
        v = {"rel": "a", "model_max_context": 10 ** 6}
        slow = suite.plan_estimate([{"variant": v}], ["speed", "reasoning"], {"a": {"tps": 10}})["a"]
        fast = suite.plan_estimate([{"variant": v}], ["speed", "reasoning"], {"a": {"tps": 100}})["a"]
        self.assertGreater(slow["reasoning"], 5 * fast["reasoning"])
        self.assertIn("_load", slow)


class FakeStats:
    def __init__(self, prompt_tokens):
        self.tokens_per_second, self.time_to_first_token_sec = 50.0, prompt_tokens / 2000.0
        self.predicted_tokens_count, self.prompt_tokens_count = 100, prompt_tokens


class FakeModel:
    def count_tokens(self, text):
        return len(text) // 4

    def respond(self, prompt, config=None):
        return mock.Mock(stats=FakeStats(len(prompt) // 4))

    def unload(self):
        pass


class FakeLms:
    """Stands in for the lmstudio module: loads succeed up to max_ctx tokens."""
    def __init__(self, max_ctx, loaded=()):
        self.loads, self.max_ctx, self.loaded = [], max_ctx, loaded

    def Client(self, host):
        lms = self

        class C:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            class llm:
                @staticmethod
                def load_new_instance(key, ident, ttl=None, config=None):
                    lms.loads.append(config["contextLength"])
                    if config["contextLength"] > lms.max_ctx:
                        raise RuntimeError("not enough memory")
                    return FakeModel()

                @staticmethod
                def list_loaded():
                    return [mock.Mock(get_info=lambda k=k: mock.Mock(model_key=k, identifier=k)) for k in lms.loaded]
        return C()


class SuiteRunTests(unittest.TestCase):
    def run_suite(self, tests, variant, fake, chat):
        job, records = jobs.Job(1, "tests", "t"), []
        job._t0 = 0
        transport_ = mock.Mock()
        transport_.call.side_effect = lambda op, **kw: {"used_bytes": 10 * 2 ** 30} if op == "memstat" else {}
        m = {"model_key": "pub/m", "load_key": "pub/m", "sdk_id": None, "variant": variant}
        ctx = suite.Context("http://x:1234", transport_, memory_estimate=lambda v, c: 123)
        est = suite.plan_estimate([m], tests, {})
        with mock.patch.object(suite.importlib, "import_module", return_value=fake), mock.patch.object(suite, "chat", side_effect=chat):
            suite.run(job, ctx, [m], tests, est, lambda *a: records.append(a))
        return job, {(r[2], r[3]): r[4] for r in records}

    def test_runs_skips_and_records_failures(self):
        variant = {"rel": "pub/m.json", "concrete": "pub/m", "model_max_context": 65536, "weights_bytes": 2 ** 30}

        def chat(url, messages, tools=None, **kw):
            prompt = messages[-1]["content"]
            if "locker" in prompt:  # recall: answer with every code in the prompt
                return {"final": " ".join(re.findall(r"locker is (\d{4})", prompt)), "reasoning": "", "calls": [], "seconds": 1}
            if "17 multiplied" in prompt:
                raise RuntimeError("model crashed")
            return {"final": "12", "reasoning": "", "calls": [], "seconds": 1}
        job, rec = self.run_suite(["speed", "memory", "reasoning", "recall", "recall_long", "mtp"], variant, FakeLms(65536), chat)
        self.assertIn(("speed", "ok"), rec)
        self.assertEqual(rec[("memory", "ok")]["estimate_bytes"], 123)
        self.assertIn("crashed", rec[("reasoning", "failed")]["error"])  # recorded, and the run went on
        self.assertEqual({k: v["found"] for k, v in rec[("recall", "ok")]["sizes"].items()}, {8192: 3, 32768: 3})
        self.assertIn("too short", rec[("recall_long", "skipped")]["reason"])
        self.assertIn("multi-token", rec[("mtp", "skipped")]["reason"])
        self.assertEqual(job.step, job.total)  # the bar ends full

    def test_refused_load_skips_with_the_reason_and_memory_is_not_faked(self):
        variant = {"rel": "pub/m.json", "concrete": "pub/m", "model_max_context": 300000, "weights_bytes": 2 ** 30}
        chat = lambda url, messages, tools=None, **kw: {"final": "x", "reasoning": "", "calls": [], "seconds": 1}
        _job, rec = self.run_suite(["memory", "recall_long"], variant, FakeLms(65536, loaded=["pub/m"]), chat)
        self.assertIn("already loaded", rec[("memory", "skipped")]["reason"])
        sizes = rec[("recall_long", "ok")]["sizes"]
        self.assertTrue(all("not enough memory" in sizes[s]["skipped"] for s in (131072, 262144)))


class SinglePortTests(unittest.TestCase):
    def test_a_second_copy_cannot_share_the_port(self):
        first = server.ExclusiveServer(("127.0.0.1", 0), None)
        try:
            port = first.server_address[1]
            with self.assertRaises(OSError):
                server.ExclusiveServer(("127.0.0.1", port), None)
        finally:
            first.server_close()

    def test_second_launch_opens_the_running_app_instead(self):
        first = server.ExclusiveServer(("127.0.0.1", 0), None)
        try:
            with mock.patch.object(server.webbrowser, "open") as opened, mock.patch.object(server, "App") as app:
                server.serve(first.server_address[1], open_browser=True)
            opened.assert_called_once()
            app.assert_not_called()  # no second app, no second database connection
        finally:
            first.server_close()


class BenchmarkStoreTests(unittest.TestCase):
    def test_latest_benchmark_and_mtp_pref(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            h = History(Path(d) / "x.db")
            h.add_benchmark("t", "a.json", "mtp", {"speedup": 0.01})
            h.add_benchmark("t", "a.json", "mtp", {"speedup": 0.08})
            h.add_benchmark("other", "a.json", "mtp", {"speedup": 0.5})
            self.assertEqual(h.latest_benchmarks("t", "mtp")["a.json"]["speedup"], 0.08)
            h.set_mtp("t", "a.json", True, "why")
            h.set_mtp("t", "a.json", False, "changed mind")
            self.assertEqual(h.mtp_prefs("t"), {"a.json": {"enabled": False, "reason": "changed mind"}})


class MachineIdentityTests(unittest.TestCase):
    def test_records_from_any_address_end_up_under_the_machine(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            app = server.App(d)
            h = app.history
            h.record("user@mac.local", "apply", [{"rel": "a.json", "model_key": "k", "before": "1", "after": "2"}])
            h.add_benchmark("user@mac.local", "a.json", "compare", {"x": 1})
            h.set_mtp("user@mac.local", "a.json", True, "by name")
            h.set_mtp("user@10.0.0.5", "a.json", False, "by ip")
            seen = []
            for target in ("user@10.0.0.5", "user@mac.local"):
                t = transport.SSHTransport(target)
                with mock.patch.object(transport.SSHTransport, "call", return_value={"hostname": "Mac.local", "user": "user"}) as call:
                    seen.append(app._machine(t))
                    app._machine(t)  # cached: asked once per address
                    self.assertEqual(call.call_count, 1)
            self.assertEqual(seen, ["user@mac", "user@mac"])
            self.assertEqual({s["target"] for s in h.snapshots()}, {"user@mac"})
            self.assertIn("a.json", h.latest_benchmarks("user@mac", "compare"))
            self.assertEqual(len(h.mtp_prefs("user@mac")), 1)  # one choice kept, no duplicates
            self.assertEqual(h.mtp_prefs("user@10.0.0.5"), {})

    def test_local_connection_keeps_its_name(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            app = server.App(d)
            self.assertEqual(app._machine(app.transport()), "this computer")


class AppRoundTripTests(unittest.TestCase):
    """Apply then restore against a fake LM Studio home, through the App layer."""

    def test_apply_then_restore_restores_exact_bytes(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as data, \
                mock.patch.dict(os.environ, {"LMSTUDIO_HOME": home}):
            cdir = agent.config_dir()
            (cdir / "pub").mkdir(parents=True)
            original = '{\n  "preset": "",\n  "operation": {"fields": []},\n  "load": {"fields": [{"key": "llm.load.contextLength", "value": 4096}]}\n}'
            (cdir / "pub" / "M-MLX.json").write_text(original, "utf-8")
            app = server.App(data)
            v = {"rel": "pub/M-MLX.json", "current_text": original, "proposed_text": '{"load": {"fields": []}}'}
            app.plan = {v["rel"]: ("pub/m", "pub/m", v)}
            r = app.apply({"rels": [v["rel"]]})
            self.assertEqual(r["written"], ["pub/M-MLX.json"])
            self.assertEqual((cdir / "pub" / "M-MLX.json").read_text("utf-8"), v["proposed_text"])
            app.restore({"snapshot_id": r["snapshot_id"]})
            self.assertEqual((cdir / "pub" / "M-MLX.json").read_text("utf-8"), original)
            kinds = [s["kind"] for s in app.history.snapshots()]
            self.assertEqual(kinds, ["restore", "apply"])

    def test_set_mtp_only_for_models_with_mtp_layers(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as data, \
                mock.patch.dict(os.environ, {"LMSTUDIO_HOME": home}):
            app = server.App(data)
            app.plan = {"a.json": ("k", "k", {"rel": "a.json", "mtp_supported": False}),
                        "b.json": ("k", "k", {"rel": "b.json", "mtp_supported": True})}
            with self.assertRaises(ValueError):
                app.set_mtp({"rel": "a.json", "enabled": True})
            r = app.set_mtp({"rel": "b.json", "enabled": True})
            self.assertIn("without a benchmark", r["reason"])
            self.assertTrue(app.history.mtp_prefs("this computer")["b.json"]["enabled"])

    def test_apply_refuses_when_file_changed_since_scan(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as data, \
                mock.patch.dict(os.environ, {"LMSTUDIO_HOME": home}):
            app = server.App(data)
            v = {"rel": "pub/M.json", "current_text": "{}", "proposed_text": '{"a": 1}'}
            app.plan = {v["rel"]: ("k", "k", v)}
            with self.assertRaises(RuntimeError):
                app.apply({"rels": [v["rel"]]})  # file doesn't exist, so it no longer matches the scan


class ServerSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.app = server.App(cls.data.name)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), None)
        cls.port = cls.httpd.server_address[1]
        cls.httpd.RequestHandlerClass = server.make_handler(cls.app, cls.port)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.data.cleanup()

    def req(self, path, headers=None, data=None):
        r = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), headers=headers or {}, data=data)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_page_embeds_token_and_security_headers(self):
        r = urllib.request.urlopen("http://127.0.0.1:%d/" % self.port, timeout=5)
        body = r.read().decode()
        self.assertIn(self.app.token, body)
        self.assertIn("frame-ancestors 'none'", r.headers["Content-Security-Policy"])

    def test_api_requires_token(self):
        self.assertEqual(self.req("/api/settings")[0], 403)
        self.assertEqual(self.req("/api/settings", {"X-LMConfig-Token": "wrong"})[0], 403)
        self.assertEqual(self.req("/api/settings", {"X-LMConfig-Token": self.app.token})[0], 200)

    def test_dns_rebinding_host_is_rejected(self):
        h = {"X-LMConfig-Token": self.app.token, "Host": "evil.example:%d" % self.port}
        self.assertEqual(self.req("/api/settings", h)[0], 403)
        self.assertEqual(self.req("/", {"Host": "evil.example"})[0], 403)

    def test_cross_origin_post_is_rejected(self):
        h = {"X-LMConfig-Token": self.app.token, "Origin": "http://evil.example", "Content-Type": "application/json"}
        self.assertEqual(self.req("/api/settings", h, b"{}")[0], 403)

    def test_post_requires_json_content_type(self):
        h = {"X-LMConfig-Token": self.app.token, "Content-Type": "text/plain"}
        self.assertEqual(self.req("/api/backup", h, b"{}")[0], 415)

    def test_bad_content_length_is_rejected(self):
        import http.client
        for bad in ("-1", "abc", str(server.MAX_BODY + 1)):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            c.putrequest("POST", "/api/backup", skip_accept_encoding=True)
            c.putheader("X-LMConfig-Token", self.app.token)
            c.putheader("Content-Type", "application/json")
            c.putheader("Content-Length", bad)
            c.endheaders()
            self.assertIn(c.getresponse().status, (400, 413), bad)
            c.close()

    def test_static_files_are_whitelisted(self):
        for p in ("/../server.py", "/static/../server.py", "/server.py", "/%2e%2e/server.py"):
            self.assertEqual(self.req(p)[0], 404, p)

    def test_sdk_install_needs_explicit_confirmation(self):
        h = {"X-LMConfig-Token": self.app.token, "Content-Type": "application/json"}
        with mock.patch("lmconfig.sdk_support.install") as inst:
            code, _ = self.req("/api/sdk/install", h, b"{}")
            self.assertEqual(code, 400)
            inst.assert_not_called()


if __name__ == "__main__":
    unittest.main()
