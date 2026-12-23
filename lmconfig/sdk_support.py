"""Optional LM Studio Python SDK: detect, install on request, and benchmark with it."""
import importlib
import secrets
import importlib.metadata
import importlib.util
import subprocess
import sys
import time
from urllib.parse import urlparse

from . import optimizer
from .jobs import InsufficientMemory
from .transport import TransportError

SDK_REQUIREMENT = "lmstudio>=1.5,<2"
BENCH_ID = "lmconfig-benchmark"
# About 3,000 tokens of varied text, so prompt processing speed is measured too.
_PARAGRAPH = ("Distributed systems fail in partial, surprising ways: a network partition isolates one "
              "replica, a clock drifts, a disk fills, a retry storm amplifies a small outage into a large "
              "one. Engineers respond with timeouts, idempotent operations, backpressure and careful "
              "observability, measuring tail latency rather than averages. ")
BENCH_PROMPT = (_PARAGRAPH * 45 + "\n\nSummarise the main ideas above as five numbered points, "
                "then explain which one matters most for a small team and why.")


CODE_PROMPT = ("Write a Python module that reads a CSV file of orders (columns: order_id, customer, "
               "amount, date), returns the total amount per customer and the busiest day, and includes "
               "type hints, docstrings and three pytest unit tests. Reply with the code only.")
MTP_PROMPTS = (("summary", BENCH_PROMPT), ("code", CODE_PROMPT))
CONFIG_SETTLE_S = 3  # measured: loads within ~1 s of rewriting a model's config file sometimes used the old one
MTP_MIN_SPEEDUP = 0.05  # below this, run-to-run noise could explain the difference


class _NoJob:
    """Stand-in when a task runs outside the job runner: progress is ignored."""
    def progress(self, *a, **k):
        pass

    advance = progress

    def check(self):
        pass


NOJOB = _NoJob()

# Steps each task reports, so the caller can set the job's total before it starts.
def speed_steps():
    return 3


def runs_steps():
    return len(MTP_PROMPTS)


def compare_steps(n_sides):
    return n_sides * (3 + runs_steps())


def mtp_steps():
    return 2 * (2 + runs_steps())


def draft_steps(n_drafts):
    return (1 + n_drafts) * (2 + runs_steps())


def status():
    if importlib.util.find_spec("lmstudio") is None:
        return {"installed": False, "requirement": SDK_REQUIREMENT, "python": sys.executable}
    try:
        version = importlib.metadata.version("lmstudio")
    except importlib.metadata.PackageNotFoundError:
        version = "unknown"
    return {"installed": True, "version": version, "python": sys.executable}


def install():
    """pip-install the SDK into the Python running this app. Call only after the user confirms."""
    res = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", SDK_REQUIREMENT],
                         capture_output=True, text=True, timeout=600)
    importlib.invalidate_caches()
    tail = "\n".join((res.stdout + res.stderr).strip().splitlines()[-6:])
    return {"ok": res.returncode == 0, "log": tail, **status()}


def _load_config(variant):
    """Translate a proposed per-model config into the SDK's load config."""
    import json
    cfg = json.loads(variant["proposed_text"] or "{}")
    fields = {f["key"]: f["value"] for f in cfg.get("load", {}).get("fields", [])}
    out = {}
    if "llm.load.contextLength" in fields:
        out["contextLength"] = int(fields["llm.load.contextLength"])
    for key, name in (("llm.load.llama.kCacheQuantizationType", "llamaKCacheQuantizationType"),
                      ("llm.load.llama.vCacheQuantizationType", "llamaVCacheQuantizationType")):
        v = fields.get(key)
        if isinstance(v, dict) and v.get("checked"):
            out[name] = v.get("value")
    return out


def check_memory(transport, variant, context, text, *, mtp=None, draft=None):
    """Check the target at load time. LM Studio still decides if the allocation fits."""
    if not variant or not variant.get("weights_bytes"):
        return
    needed = optimizer.config_facts(text, variant, context=context, mtp_override=mtp)["memory_bytes"]
    if not needed:
        # Without a known context or cache profile, check the weights alone.
        needed = variant["weights_bytes"]
    if draft:
        needed += next((c["weights_bytes"] for c in variant.get("draft_candidates", [])
                        if c["model_key"] == draft), 0)
    try:
        stats = transport.call("memstat", available=True)
    except TransportError:
        return  # Keep LM Studio's own guardrails when the host can't report memory.
    ram = stats.get("available_bytes")
    if ram is None:
        return
    vram = stats.get("free_vram_bytes", 0)
    available = ram + vram
    if needed > available:
        size = " at %s tokens" % format(context, ",") if context else ""
        pool = "RAM and GPU memory" if vram else "RAM"
        raise InsufficientMemory(
            "Benchmark stopped before loading%s. Estimated need is %.2f GiB, with %.2f GiB of %s available. "
            "Unload other models, close unused apps, or try a smaller model or context." %
            (size, needed / optimizer.GIB, available / optimizer.GIB, pool))


def benchmark(transport, lmstudio_url, model_key, variant, max_tokens=256, sdk_id=None, job=NOJOB, prediction=None):
    """Load one model with the proposed settings, time a fixed prompt, unload it.

    sdk_id: load this variant by its file/folder name instead of the model key.
    """
    if not status()["installed"]:
        raise RuntimeError("The LM Studio SDK isn't installed.")
    lms = importlib.import_module("lmstudio")
    host = _api_host(lmstudio_url)
    config = _load_config(variant)
    concrete = variant.get("concrete")
    load_key = sdk_id or model_key
    job.progress("Checking available memory")
    check_memory(transport, variant, config.get("contextLength"), variant.get("proposed_text"))
    t0 = time.time()
    with lms.Client(host) as client:
        job.advance("Loading %s with the proposed settings (context %s)" % (
            sdk_id or model_key, format(config["contextLength"], ",") if config.get("contextLength") else "LM Studio default"))
        model = client.llm.load_new_instance(load_key, BENCH_ID, ttl=600, config=config)
        load_s = time.time() - t0
        try:
            job.advance("Running a ~3,000-token test prompt")
            sampling = {"temperature": 0.7} if prediction is None else prediction
            result = model.respond(BENCH_PROMPT, config={"maxTokens": max_tokens, **sampling})
            st = result.stats
            info = model.get_info()
            run = {
                "model_key": model_key, "concrete": concrete, "config": config,
                "load_seconds": round(load_s, 1),
                "time_to_first_token_s": st.time_to_first_token_sec,
                "tokens_per_second": st.tokens_per_second,
                "prompt_tokens": st.prompt_tokens_count, "predicted_tokens": st.predicted_tokens_count,
                "stop_reason": st.stop_reason,
                "loaded_context": getattr(info, "context_length", None),
            }
            if prediction is not None:
                # Research compares the replies to the same built-in prompt. No chat history is read.
                run["sample"] = result.content[:2400]
            return run
        finally:
            try:
                job.advance("Unloading the test copy")
            finally:
                # advance() can raise Cancelled even when the model is still loaded.
                model.unload()


def _api_host(lmstudio_url):
    u = urlparse(lmstudio_url)
    return "%s:%d" % (u.hostname, u.port or 1234)


def _runs(lms, host, max_tokens, sdk_id=None, context=8192, job=NOJOB):
    """Run the benchmark prompts on the BENCH_ID instance.

    sdk_id: load that variant by its file/folder name first (LM Studio's CLI can only load
    a model's selected variant); otherwise the helper has already loaded the instance.
    """
    out = []
    with lms.Client(host) as client:
        if sdk_id:
            client.llm.load_new_instance(sdk_id, BENCH_ID, ttl=900, config={"contextLength": context})
        model = client.llm.model(BENCH_ID)
        n = 0
        for name, prompt in MTP_PROMPTS:
            n += 1
            job.advance("Running test prompt %d of %d (%s)" % (n, len(MTP_PROMPTS), name))
            # A unique first line stops LM Studio reusing a cached prompt from an earlier run.
            prompt = "Benchmark run %s.\n\n%s" % (secrets.token_hex(4), prompt)
            st = model.respond(prompt, config={"maxTokens": max_tokens, "temperature": 0.7}).stats
            out.append({"prompt": name, "tokens_per_second": st.tokens_per_second,
                        "time_to_first_token_s": st.time_to_first_token_sec,
                        "predicted_tokens": st.predicted_tokens_count,
                        "prompt_tokens": st.prompt_tokens_count,
                        "draft_tokens": st.total_draft_tokens_count,
                        "accepted_draft_tokens": st.accepted_draft_tokens_count})
    return out


def mtp_verdict(off, on):
    """Compare runs without and with Draft MTP; recommend MTP only for a clear, real gain."""
    return speculative_verdict(off, on, "MTP")


def speculative_verdict(off, on, name):
    """Compare runs without and with a drafting method; recommend it only for a clear, real gain."""
    def mean_tps(runs):
        vals = [r["tokens_per_second"] for r in runs if r.get("tokens_per_second")]
        return sum(vals) / len(vals) if vals else None
    off_tps, on_tps = mean_tps(off), mean_tps(on)
    drafted = sum(r.get("draft_tokens") or 0 for r in on)
    accepted = sum(r.get("accepted_draft_tokens") or 0 for r in on)
    engaged = drafted > 0
    speedup = (on_tps / off_tps - 1) if off_tps and on_tps else None
    per_prompt = {a["prompt"]: (b["tokens_per_second"] / a["tokens_per_second"] - 1)
                  for a, b in zip(off, on) if a.get("tokens_per_second") and b.get("tokens_per_second")}
    recommend = bool(engaged and speedup is not None and speedup >= MTP_MIN_SPEEDUP)
    if not engaged:
        why = "%s did not engage: LM Studio produced no draft tokens for this model and runtime." % name
    elif speedup is None:
        why = "Couldn't measure speed."
    elif recommend:
        why = "%s made generation %.0f%% faster (%.1f to %.1f tokens/s), with %.0f%% of drafted tokens accepted." % (
            name, speedup * 100, off_tps, on_tps, 100.0 * accepted / drafted)
    elif speedup < 0:
        why = "%s made generation %.0f%% slower (%.1f to %.1f tokens/s)." % (name, -speedup * 100, off_tps, on_tps)
    else:
        why = "%s changed speed by %+.1f%% (%.1f to %.1f tokens/s), below the %d%% needed to be worth it." % (
            name, speedup * 100, off_tps, on_tps, MTP_MIN_SPEEDUP * 100)
    return {"off_tokens_per_second": off_tps, "on_tokens_per_second": on_tps, "speedup": speedup,
            "per_prompt_speedup": per_prompt, "engaged": engaged, "acceptance_rate": (accepted / drafted) if drafted else None,
            "recommend": recommend, "explanation": why}


def mtp_benchmark(transport, lmstudio_url, load_key, context=8192, max_tokens=256, job=NOJOB, variant=None):
    """Load the model twice on the LM Studio machine (Draft MTP off, then on), time the same prompts."""
    if not status()["installed"]:
        raise RuntimeError("The LM Studio SDK isn't installed.")
    lms = importlib.import_module("lmstudio")
    host = _api_host(lmstudio_url)
    results = {}
    for label, mtp in (("off", False), ("on", True)):
        transport.call("unload", identifier=BENCH_ID)  # clear any leftover benchmark instance
        if variant:
            check_memory(transport, variant, context, variant.get("current_text"), mtp=mtp)
        job.advance("Loading the model with Draft MTP %s" % label)
        transport.call("load", model_key=load_key, identifier=BENCH_ID, context=context, mtp=mtp)
        try:
            results[label] = _runs(lms, host, max_tokens, job=job)
        finally:
            job.progress("Unloading the test copy")
            transport.call("unload", identifier=BENCH_ID)
            job.advance("Unloaded")
    return dict(mtp_verdict(results["off"], results["on"]), runs=results, model_key=load_key, context=context)


def draft_benchmark(transport, lmstudio_url, load_key, drafts, context=8192, max_tokens=256, job=NOJOB, variant=None):
    """Time the model alone, then with each draft model, all with Draft MTP off."""
    if not status()["installed"]:
        raise RuntimeError("The LM Studio SDK isn't installed.")
    lms = importlib.import_module("lmstudio")
    host = _api_host(lmstudio_url)
    runs = {}
    for draft in [None] + list(drafts):
        transport.call("unload", identifier=BENCH_ID)
        if variant:
            check_memory(transport, variant, context, variant.get("current_text"), mtp=False, draft=draft)
        job.advance("Loading the model %s" % ("with draft model " + draft if draft else "alone"))
        transport.call("load", model_key=load_key, identifier=BENCH_ID, context=context, mtp=False, draft=draft)
        try:
            runs[draft or ""] = _runs(lms, host, max_tokens, job=job)
        finally:
            job.progress("Unloading the test copy")
            transport.call("unload", identifier=BENCH_ID)
            job.advance("Unloaded")
    return dict(draft_verdict(runs[""], {d: runs[d] for d in drafts}), model_key=load_key, context=context)


def draft_verdict(baseline, by_draft):
    """Verdict for each draft model, and which one (if any) is worth using."""
    results = {d: dict(speculative_verdict(baseline, r, "Draft model %s" % d), runs=r) for d, r in by_draft.items()}
    measured = [d for d in results if results[d]["speedup"] is not None]
    best = max(measured, key=lambda d: results[d]["speedup"], default=None)
    recommend = bool(best and results[best]["recommend"])
    if best is None:
        why = "Couldn't measure speed."
    elif recommend:
        why = results[best]["explanation"] + " Pick it under Speculative Decoding in LM Studio's settings for this model."
    elif len(results) == 1:
        why = results[best]["explanation"] + " Leave speculative decoding off for this model."
    else:
        why = "No draft model sped this model up. The best, %s, changed speed by %+.1f%%." % (
            best, results[best]["speedup"] * 100)
    return {"baseline_runs": baseline, "drafts": results, "best": best, "recommend": recommend, "explanation": why}


def summarize_runs(runs):
    """Headline numbers for one config: generation speed, first-token latency, prompt speed."""
    tps = [r["tokens_per_second"] for r in runs if r.get("tokens_per_second")]
    long_prompt = next((r for r in runs if r["prompt"] == "summary"), runs[0] if runs else {})
    ttft, ptok = long_prompt.get("time_to_first_token_s"), long_prompt.get("prompt_tokens")
    return {"tokens_per_second": sum(tps) / len(tps) if tps else None,
            "time_to_first_token_s": ttft,
            "prompt_tokens_per_second": (ptok / ttft) if ptok and ttft else None,
            "runs": runs}


def compare_setup(transport, lmstudio_url, load_key, rel, sides, *, sdk_id, job, variant):
    """Use each file's own context and cache settings. The caller restores the live file."""
    if not status()["installed"]:
        raise RuntimeError("Install the LM Studio SDK from Models to test speed.")
    out = {}
    for label, text in sides.items():
        job.advance("Preparing the %s settings" % label)
        saved = transport.call("write", files={rel: text})["configs"].get(rel)
        if saved != (text.replace("\r\n", "\n") if text is not None else None):
            raise RuntimeError("Could not verify the test settings.")
        time.sleep(CONFIG_SETTLE_S)
        job.check()
        run = benchmark(transport, lmstudio_url, load_key, dict(variant, proposed_text=text),
                        sdk_id=sdk_id, job=job, prediction={})
        expected = run["config"].get("contextLength")
        if expected and run.get("loaded_context") and run["loaded_context"] != expected:
            raise RuntimeError("LM Studio loaded a different context length. Check the model in LM Studio.")
        out[label] = run
    return out


def compare_configs(transport, lmstudio_url, load_key, rel, sides, context=8192, max_tokens=256, sdk_id=None, job=NOJOB, variant=None):
    """Benchmark the same model under each config text in `sides` ({label: text or None}).

    Each config is written to LM Studio's per-model file in turn and the model is loaded
    exactly as LM Studio would load it (only the context is pinned to a test size). The
    caller must restore the live file afterwards. sdk_id: load that variant by name.
    """
    if not status()["installed"]:
        raise RuntimeError("The LM Studio SDK isn't installed.")
    lms = importlib.import_module("lmstudio")
    host = _api_host(lmstudio_url)
    out = {}
    for label, text in sides.items():
        transport.call("unload", identifier=BENCH_ID)
        check_memory(transport, variant, context, text)
        job.advance("Writing the '%s' settings and waiting %d s for LM Studio to pick them up" % (label, CONFIG_SETTLE_S))
        transport.call("write", files={rel: text})
        time.sleep(CONFIG_SETTLE_S)  # LM Studio can load the previous file if it loads right after a write
        job.advance("Loading the model with the '%s' settings" % label)
        if not sdk_id:
            transport.call("load", model_key=load_key, identifier=BENCH_ID, context=context)
        try:
            out[label] = summarize_runs(_runs(lms, host, max_tokens, sdk_id, context, job=job))
        finally:
            job.progress("Unloading the test copy")
            transport.call("unload", identifier=BENCH_ID)
            job.advance("Unloaded the '%s' test" % label)
    return out
