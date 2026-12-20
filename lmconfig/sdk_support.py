"""Optional LM Studio Python SDK: detect, install on request, and benchmark with it."""
import importlib
import importlib.metadata
import importlib.util
import subprocess
import sys
import time
from urllib.parse import urlparse

SDK_REQUIREMENT = "lmstudio>=1.5,<2"
BENCH_ID = "lmconfig-benchmark"
# About 3,000 tokens of varied text, so prompt processing speed is measured too.
_PARAGRAPH = ("Distributed systems fail in partial, surprising ways: a network partition isolates one "
              "replica, a clock drifts, a disk fills, a retry storm amplifies a small outage into a large "
              "one. Engineers respond with timeouts, idempotent operations, backpressure and careful "
              "observability, measuring tail latency rather than averages. ")
BENCH_PROMPT = (_PARAGRAPH * 45 + "\n\nSummarise the main ideas above as five numbered points, "
                "then explain which one matters most for a small team and why.")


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


def benchmark(lmstudio_url, model_key, variant, max_tokens=256):
    """Load one model with the proposed settings, time a fixed prompt, unload it."""
    if not status()["installed"]:
        raise RuntimeError("The LM Studio SDK isn't installed.")
    lms = importlib.import_module("lmstudio")
    u = urlparse(lmstudio_url)
    host = "%s:%d" % (u.hostname, u.port or 1234)
    config = _load_config(variant)
    concrete = variant.get("concrete")
    load_key = model_key
    t0 = time.time()
    with lms.Client(host) as client:
        model = client.llm.load_new_instance(load_key, BENCH_ID, ttl=600, config=config)
        load_s = time.time() - t0
        try:
            result = model.respond(BENCH_PROMPT, config={"maxTokens": max_tokens, "temperature": 0.7})
            st = result.stats
            info = model.get_info()
            return {
                "model_key": model_key, "concrete": concrete, "config": config,
                "load_seconds": round(load_s, 1),
                "time_to_first_token_s": st.time_to_first_token_sec,
                "tokens_per_second": st.tokens_per_second,
                "prompt_tokens": st.prompt_tokens_count, "predicted_tokens": st.predicted_tokens_count,
                "stop_reason": st.stop_reason,
                "loaded_context": getattr(info, "context_length", None),
            }
        finally:
            model.unload()
