"""Turn a probe of an LM Studio machine into per-model config proposals.

Sizing rule: pick the longest context whose worst-case KV cache still fits in
the memory budget next to the model weights. The KV cost per token comes from
each model's own architecture (only full-attention layers grow with context;
sliding-window and linear-attention layers cost a fixed amount). For GGUF
models, LM Studio's own estimator (`lms load --estimate-only`) is used when it
is available, because it knows about lazily loaded tensors.
"""
import json
import math

GIB = 1024 ** 3
CONFIG_SKELETON = {"preset": "", "operation": {"fields": []}, "load": {"fields": []}}
CONTEXT_LADDER = [4096, 8192, 16384, 32768, 65536, 98304, 131072, 196608, 262144,
                  393216, 524288, 786432, 1048576]
Q8_0_FACTOR = 34 / 64          # llama.cpp q8_0: 34 bytes per 32 values vs 64 for f16
MLX_Q8_FACTOR = (8 + 32 / 64) / 16  # 8-bit values + fp16 scale and bias per 64-value group

DEFAULT_SETTINGS = {
    "memory_budget_percent": 70,   # share of RAM (unified memory) the model may use
    "memory_budget_gb": 0,         # >0 overrides the percentage
    "context_cap": 0,              # 0 = up to each model's maximum
    "kv_quant_gguf": "auto",       # auto | never
    "kv_quant_mlx": "never",       # auto | never (LM Studio marks MLX KV quantization experimental)
}

K_CTX = "llm.load.contextLength"
K_KQ = "llm.load.llama.kCacheQuantizationType"
K_VQ = "llm.load.llama.vCacheQuantizationType"
K_MLXQ = "llm.load.mlx.kvCacheQuantization"
K_MTP = "llm.load.speculativeDecoding.draftMtp"


# ---------------------------------------------------------------- KV cache model


def kv_profile_mlx(arch):
    """Bytes per context token and fixed bytes for an MLX / safetensors model."""
    notes, conf = [], "high"
    layers = int(arch.get("num_hidden_layers") or 0)
    heads = int(arch.get("num_attention_heads") or 1)
    kvh = int(arch.get("num_key_value_heads") or heads)
    hd = int(arch.get("head_dim") or (int(arch.get("hidden_size") or 0) // heads))
    if not layers or not hd:
        return None
    if arch.get("kv_lora_rank"):  # multi-head latent attention (DeepSeek style)
        per = layers * (int(arch["kv_lora_rank"]) + int(arch.get("qk_rope_head_dim") or 64)) * 2
        return {"per_token": per, "fixed": 0, "conf": "medium", "notes": ["latent (MLA) KV cache"]}
    types = arch.get("layer_types")
    window = int(arch.get("sliding_window") or arch.get("sliding_window_size") or 0)
    if isinstance(types, list) and types:
        full = sum(1 for t in types if t == "full_attention")
        sliding = sum(1 for t in types if t == "sliding_attention")
        linear = sum(1 for t in types if t == "linear_attention")
        other = len(types) - full - sliding - linear
        if other:
            full += other
            conf = "medium"
            notes.append("%d layers of unknown type counted as full attention" % other)
        if linear:
            notes.append("%d linear-attention layers have a fixed-size state" % linear)
    elif arch.get("local_layer_ids") is not None:
        sliding = len(arch["local_layer_ids"])
        full = layers - sliding
    else:
        full, sliding = layers, 0
    full_kvh = int(arch.get("num_global_key_value_heads") or kvh)
    full_hd = int(arch.get("global_head_dim") or hd)
    loop = 1
    if "loop" in str(arch.get("model_type", "")) + str(arch.get("top_model_type", "")):
        targets = (arch.get("mtp") or {}).get("target_layer_ids") or []
        loop = max(1, math.ceil((max(targets) + 1) / layers)) if targets else 2
        conf = "low"
        notes.append("looped architecture: assumed %dx layer reuse (estimate)" % loop)
    per = full * loop * full_kvh * full_hd * 2 * 2  # K and V, 16-bit
    swa_kvh = int(arch.get("swa_num_key_value_heads") or kvh)
    swa_hd = int(arch.get("swa_head_dim") or hd)
    fixed = sliding * loop * window * swa_kvh * swa_hd * 2 * 2
    notes.insert(0, "%d of %d layers grow with context" % (full * loop, layers * loop))
    if arch.get("attention_k_eq_v"):
        notes.append("keys and values may share storage; counted twice to stay safe")
    mtp = arch.get("mtp")
    mtp_layers = mtp_note = None
    if mtp and arch.get("mtp_weights") is False:
        n = int(mtp.get("num_hidden_layers") or 0)
        mtp_note = ("the model declares %d MTP layer%s, but this download doesn't include %s weights, "
                    "so Draft MTP can't run. LM Studio runs Draft MTP through its GGUF (llama.cpp) engine, "
                    "so a GGUF build of this model that keeps the MTP layers is the way to get it." % (n, "" if n == 1 else "s", "its" if n == 1 else "their"))
    elif mtp:  # extra full-attention layers that only run with Draft MTP
        mtp_layers = max(0, int(mtp.get("num_hidden_layers") or 0) - len(mtp.get("local_layer_ids") or []))
    return {"per_token": per, "fixed": fixed, "conf": conf, "notes": notes, "mtp_note": mtp_note,
            "mtp_layers": mtp_layers, "per_layer": full_kvh * full_hd * 2 * 2, "full_layers": full * loop}


def kv_profile_gguf(meta):
    arch = meta.get("general.architecture", "")
    g = lambda k, d=None: meta.get("%s.%s" % (arch, k), d)  # noqa: E731
    layers = int(g("block_count") or 0)
    heads = g("attention.head_count") or 1
    heads = max(heads) if isinstance(heads, list) else int(heads)
    kvh = g("attention.head_count_kv") or heads
    kvh = max(kvh) if isinstance(kvh, list) else int(kvh)
    emb = int(g("embedding_length") or 0)
    k_len = int(g("attention.key_length") or (emb // heads if heads else 0))
    v_len = int(g("attention.value_length") or k_len)
    if not layers or not k_len:
        return None
    notes = []
    nextn = int(g("nextn_predict_layers") or 0)
    recurrent = g("attention.recurrent_layers")
    if isinstance(recurrent, list):
        full = sum(1 for r in recurrent if not r) - nextn
        notes.append("%d recurrent layers have a fixed-size state" % sum(1 for r in recurrent if r))
    elif g("full_attention_interval"):
        full = (layers - nextn) // int(g("full_attention_interval"))
    else:
        full = layers - nextn
    notes.insert(0, "%d of %d layers grow with context" % (full, layers))
    per_layer = kvh * (k_len + v_len) * 2
    return {"per_token": full * per_layer, "fixed": 0, "conf": "medium", "notes": notes,
            "mtp_layers": nextn or None, "per_layer": per_layer, "full_layers": full}


# ---------------------------------------------------------------- library resolution


def config_rel(model):
    return model["rel"] + ".json"


def resolve_library(probe):
    """Pair each LM Studio library entry with the concrete model folders/files on disk."""
    by_rel = {m["rel"].lower(): m for m in probe.get("models", [])}
    hub = {k.lower(): [x.lower() for x in v] for k, v in (probe.get("hub") or {}).items()}
    library = probe.get("lms_ls")
    if library is None:  # no lms CLI: fall back to every model folder found on disk
        library = [{"modelKey": m["rel"], "path": m["rel"], "type": "llm", "displayName": m["rel"]}
                   for m in probe.get("models", [])]
    out = []
    for entry in library:
        path = (entry.get("path") or "").lower()
        concretes = []
        if path in by_rel:
            concretes = [by_rel[path]]
        else:
            for key in hub.get(path, []) + hub.get((entry.get("modelKey") or "").lower(), []):
                # A hub key names a folder: an MLX model folder, or a folder of GGUF files.
                found = [by_rel[key]] if key in by_rel else [m for r, m in sorted(by_rel.items())
                                                            if r.startswith(key + "/") and m["format"] == "gguf"]
                concretes += [m for m in found if m not in concretes]
        out.append({"entry": entry, "concretes": concretes})
    return out


# ---------------------------------------------------------------- sizing


def budget_bytes(memory, settings):
    if settings.get("memory_budget_gb"):
        return int(float(settings["memory_budget_gb"]) * GIB), "set manually in Settings"
    total = memory.get("vram_bytes") or memory.get("total_bytes")
    if not total:
        return None, "memory size unknown: set a budget in Settings"
    pct = float(settings.get("memory_budget_percent") or 70)
    budget = int(total * pct / 100)
    why = "%d%% of %.0f GiB %s" % (pct, total / GIB, "VRAM" if memory.get("vram_bytes") else "RAM")
    lim = memory.get("gpu_wired_limit_bytes")
    if lim and lim < budget:
        budget, why = lim, "GPU wired-memory limit (iogpu.wired_limit_mb)"
    return budget, why


def ladder_floor(value, model_max):
    if value >= model_max:
        return model_max
    steps = [c for c in CONTEXT_LADDER if c <= value]
    return steps[-1] if steps else 0


def max_context(entry, model):
    vals = [entry.get("maxContextLength")]
    a = model.get("arch") or {}
    vals += [a.get("max_position_embeddings"), a.get("model_max_length")]
    meta = model.get("gguf") or {}
    vals.append(meta.get("%s.context_length" % meta.get("general.architecture", "")))
    vals = [int(v) for v in vals if isinstance(v, (int, float)) and v > 0]
    return vals[0] if vals else 8192


def _fields(cfg, section):
    return {f["key"]: f["value"] for f in cfg.get(section, {}).get("fields", [])}


def _set_field(cfg, section, key, value):
    fields = cfg.setdefault(section, {}).setdefault("fields", [])
    for f in fields:
        if f["key"] == key:
            f["value"] = value
            return
    fields.append({"key": key, "value": value})


def _del_field(cfg, section, key):
    fields = cfg.get(section, {}).get("fields", [])
    cfg.get(section, {})["fields"] = [f for f in fields if f["key"] != key] if fields else fields


def with_load_field(text, key, value):
    """A per-model config text with one load field set (the rest kept as is)."""
    cfg = json.loads(text) if text else {"preset": "", "operation": {"fields": []}, "load": {"fields": []}}
    _set_field(cfg, "load", key, value)
    return json.dumps(cfg, indent=2)


def sampling_defaults(model):
    """Vendor sampling defaults for models LM Studio has no hub defaults for."""
    meta = model.get("gguf") or {}
    out = {}
    if "general.sampling.temp" in meta:
        out["llm.prediction.temperature"] = round(float(meta["general.sampling.temp"]), 3)
    if "general.sampling.top_k" in meta:
        out["llm.prediction.topKSampling"] = int(meta["general.sampling.top_k"])
    if "general.sampling.top_p" in meta:
        out["llm.prediction.topPSampling"] = {"checked": True,
                                             "value": round(float(meta["general.sampling.top_p"]), 3)}
    return out


def propose(model, entry, current_text, memory, settings, estimate=None, is_hub=False, mtp=None):
    """Return the proposal for one concrete model: new config text plus an explained diff.

    mtp: None leaves Draft MTP as it is; a dict {"enabled": bool, "reason": str} sets it
    (and, when enabled, sizes the context for the MTP layer's extra KV cache).
    """
    settings = dict(DEFAULT_SETTINGS, **(settings or {}))
    fmt = model["format"]
    try:
        current = json.loads(current_text) if current_text else None
    except ValueError:
        current = None
    new = json.loads(json.dumps(current)) if current else json.loads(json.dumps(CONFIG_SKELETON))
    load_now = _fields(new, "load")
    op_now = _fields(new, "operation")
    reasons, warnings = {}, []

    weights = model["size_bytes"] + sum(model.get("mmproj_bytes", []) or [])
    prof = kv_profile_gguf(model.get("gguf") or {}) if fmt == "gguf" else kv_profile_mlx(model.get("arch") or {})
    budget, budget_why = budget_bytes(memory, settings)
    overhead = int(GIB + 0.08 * weights)
    source = "architecture"
    if estimate and estimate.get("per_token") and estimate.get("base"):
        weights_eff, per_token, fixed, overhead = estimate["base"], estimate["per_token"], 0, int(0.5 * GIB)
        source = "LM Studio estimate"
    elif prof:
        weights_eff, per_token, fixed = weights, prof["per_token"], prof["fixed"]
    else:
        weights_eff, per_token, fixed = weights, None, 0
        warnings.append("Couldn't read this model's architecture; context left unchanged.")
    mtp_supported = bool(prof and prof.get("mtp_layers") is not None)
    # MTP is on if the user chose it here, or (with no choice recorded) if the file already turns it on.
    mtp_wanted = mtp.get("enabled") if mtp is not None else bool(load_now.get(K_MTP))
    mtp_on = bool(mtp_wanted and mtp_supported)
    per_token_base, mtp_extra = per_token, 0
    if per_token and prof and prof.get("mtp_layers"):
        if source == "LM Studio estimate":
            mtp_extra = per_token * prof["mtp_layers"] / prof["full_layers"]
        else:
            mtp_extra = prof["mtp_layers"] * prof["per_layer"]
    if mtp_on and per_token and prof.get("mtp_layers"):
        if source == "LM Studio estimate":  # its estimate leaves the MTP layer out
            per_token = per_token * (prof["full_layers"] + prof["mtp_layers"]) / prof["full_layers"]
        else:
            per_token += prof["mtp_layers"] * prof["per_layer"]

    model_max = max_context(entry, model)
    target = min(model_max, int(settings.get("context_cap") or model_max))
    ctx, quant = None, False
    if per_token and budget:
        avail = budget - weights_eff - overhead - fixed
        fit = avail / per_token if avail > 0 else 0
        quant_ok = (settings["kv_quant_gguf"] == "auto") if fmt == "gguf" else (settings["kv_quant_mlx"] == "auto")
        factor = Q8_0_FACTOR if fmt == "gguf" else MLX_Q8_FACTOR
        if fit >= target:
            ctx = target
        elif quant_ok and avail > 0:
            ctx, quant = min(target, avail / (per_token * factor)), True
        else:
            ctx = fit
        ctx = ladder_floor(int(ctx), model_max)
        if quant and ctx <= ladder_floor(int(fit), model_max):
            quant = False  # quantizing would not buy a longer context
        if ctx < 4096:
            ctx = min(4096, model_max)
            warnings.append("Weights alone nearly fill the memory budget; a smaller variant would leave room for context.")
        kv_bytes = ctx * per_token * (Q8_0_FACTOR if quant and fmt == "gguf" else MLX_Q8_FACTOR if quant else 1)
        why = "longest context whose full KV cache (%.1f GiB at %s/token) fits the %.1f GiB budget (%s) beside %.1f GiB of weights" % (
            kv_bytes / GIB, _fmt_bytes(per_token), budget / GIB, budget_why, weights_eff / GIB)
        if ctx == model_max:
            why = "model maximum; full KV cache (%.1f GiB) fits the %.1f GiB budget (%s) beside %.1f GiB of weights" % (
                kv_bytes / GIB, budget / GIB, budget_why, weights_eff / GIB)
        _set_field(new, "load", K_CTX, ctx)
        reasons[K_CTX] = why
    elif not budget:
        warnings.append(budget_why)

    # Flash attention and GPU offload stay on LM Studio's automatic defaults: in 0.4.x
    # flash attention is "auto" (on for Apple/CUDA GPUs and whenever the V cache is
    # quantized) and full offload is chosen automatically when the model fits.
    if fmt == "gguf":
        for k in (K_KQ, K_VQ):
            if quant:
                _set_field(new, "load", k, {"checked": True, "value": "q8_0"})
                reasons[k] = "8-bit KV cache (near-lossless) to reach the longer context within budget"
            elif per_token and budget:
                _del_field(new, "load", k)  # back to LM Studio's 16-bit default
                reasons[k] = ("16-bit KV cache: KV-cache quantization is set to Never" if not quant_ok
                              else "16-bit KV cache: the context fits without quantizing")
    elif quant:
        _set_field(new, "load", K_MLXQ, {"enabled": True, "bits": 8, "groupSize": 64, "quantizedStart": 5000})
        reasons[K_MLXQ] = "8-bit KV cache past 5k tokens to reach the longer context within budget"
    elif per_token and budget:
        _del_field(new, "load", K_MLXQ)
        reasons[K_MLXQ] = ("16-bit KV cache: KV-cache quantization is set to Never" if not quant_ok
                           else "16-bit KV cache: the context fits without quantizing")

    if mtp is not None and mtp_supported:
        _set_field(new, "load", K_MTP, mtp_on)
        reasons[K_MTP] = mtp.get("reason") or ("Draft MTP on" if mtp_on else "Draft MTP off")
        if mtp_on and prof.get("mtp_layers"):
            reasons[K_CTX] = (reasons.get(K_CTX, "") + "; includes the KV cache of %d MTP layer(s)" % prof["mtp_layers"]).lstrip("; ")

    if not is_hub:  # hub models already ship vendor sampling defaults via model.yaml
        for k, v in sampling_defaults(model).items():
            if k not in op_now:
                _set_field(new, "operation", k, v)
                reasons[k] = "vendor-recommended sampling (from the model file)"

    new_text = json.dumps(new, indent=2) + "\n"
    changes = []
    load_new, op_new = _fields(new, "load"), _fields(new, "operation")
    for section, before, after in (("load", load_now, load_new), ("operation", op_now, op_new)):
        for k, v in after.items():
            if before.get(k) != v:
                changes.append({"section": section, "key": k, "old": before.get(k), "new": v,
                                "reason": reasons.get(k, "")})
        for k in before:
            if k not in after:  # removed: LM Studio falls back to its default
                changes.append({"section": section, "key": k, "old": before[k], "new": None,
                                "reason": reasons.get(k, "")})
    return {
        "rel": config_rel(model), "format": fmt, "weights_bytes": weights_eff,
        "kv_per_token": per_token, "kv_per_token_base": per_token_base, "kv_mtp_extra": mtp_extra,
        "kv_fixed": fixed, "kv_source": source,
        "kv_confidence": "high" if source == "LM Studio estimate" else (prof or {}).get("conf"),
        "kv_notes": (prof or {}).get("notes", []), "budget_bytes": budget, "overhead_bytes": overhead,
        "model_max_context": model_max, "current_context": load_now.get(K_CTX),
        "proposed_context": _fields(new, "load").get(K_CTX), "kv_quantized": quant,
        "mtp_supported": mtp_supported, "mtp_note": (prof or {}).get("mtp_note"), "mtp_current": load_now.get(K_MTP), "mtp_proposed": _fields(new, "load").get(K_MTP),
        "current_text": current_text, "proposed_text": new_text if changes else current_text,
        "changes": changes, "warnings": warnings, "vocab": model.get("vocab"),
    }


def _fmt_bytes(n):
    return "%.1f KiB" % (n / 1024) if n < 1024 ** 2 else "%.2f MiB" % (n / 1024 ** 2)


def plan(probe, settings, estimates=None, mtp_prefs=None):
    """Proposals for every model in the library.

    estimates: {concrete rel: {base, per_token}}; mtp_prefs: {config rel: {enabled, reason}}.
    """
    estimates = estimates or {}
    mtp_prefs = mtp_prefs or {}
    configs = probe.get("configs") or {}
    memory = probe.get("memory") or {}
    hub_keys = {k.lower() for k in (probe.get("hub") or {})}
    out = []
    for item in resolve_library(probe):
        e = item["entry"]
        row = {"model_key": e.get("modelKey"), "display_name": e.get("displayName") or e.get("modelKey"),
               "type": e.get("type"), "params": e.get("paramsString"), "arch": e.get("architecture"),
               "variants": [], "note": None}
        if e.get("type") == "embedding":
            row["note"] = "Embedding model: its context is fixed by the model, nothing to tune."
        elif not item["concretes"]:
            row["note"] = "Model files not found on disk (external drive unplugged?)."
        else:
            is_hub = (e.get("path") or "").lower() in hub_keys
            for m in item["concretes"]:
                p = propose(m, e, configs.get(config_rel(m)), memory, settings,
                            estimates.get(m["rel"]), is_hub, mtp_prefs.get(config_rel(m)))
                p["concrete"] = m["rel"]
                p["selected_variant"] = _is_selected(e, m)
                row["variants"].append(p)
        out.append(row)
    attach_draft_candidates(out)
    return out


MAX_DRAFT_CANDIDATES = 3
DRAFT_NOTE_MLX = ("Draft models aren't offered for MLX models: LM Studio's MLX engine refuses them for vision "
                  "models and for models loaded with more than one parallel prediction.")
DRAFT_NOTE_NONE = ("No smaller model in your library splits text into the same tokens as this one, "
                   "so there's no draft model to try.")


def attach_draft_candidates(rows):
    """Pair each GGUF model with smaller GGUF models that can draft tokens for it.

    A draft model must use the identical vocabulary (LM Studio checks this), be at most half
    the size (a bigger one can't save time), and be its model's selected variant, because
    LM Studio loads a draft model by its key.
    """
    pool = [(row["model_key"], v) for row in rows if row.get("type") == "llm"
            for v in row["variants"] if v.get("format") == "gguf" and v.get("vocab") and v.get("selected_variant")]
    for row in rows:
        for v in row["variants"]:
            if v.get("format") != "gguf":
                v["draft_candidates"], v["draft_note"] = [], DRAFT_NOTE_MLX
                continue
            found = sorted(({"model_key": key, "concrete": d["concrete"], "weights_bytes": d["weights_bytes"]}
                            for key, d in pool
                            if key != row["model_key"] and v.get("vocab")
                            and d["vocab"]["sha256"] == v["vocab"]["sha256"]
                            and d["weights_bytes"] * 2 <= v["weights_bytes"]),
                           key=lambda c: c["weights_bytes"])
            v["draft_candidates"] = found[:MAX_DRAFT_CANDIDATES]
            v["draft_note"] = None if found else DRAFT_NOTE_NONE


def _is_selected(entry, model):
    sel = (entry.get("selectedVariant") or "").lower()
    rel = model["rel"].lower()
    if not sel:
        return True
    tail = sel.split("@", 1)[-1]
    return tail in rel or rel.endswith(tail)


def config_facts(text, variant, *, context=None, mtp_override=None):
    """Context, Draft MTP, KV precision and full-context memory for one per-model config text."""
    try:
        cfg = json.loads(text) if text else {}
    except ValueError:
        cfg = {}
    load = _fields(cfg, "load") if cfg else {}
    ctx = context if context is not None else load.get(K_CTX)
    mtp = load.get(K_MTP) if mtp_override is None else mtp_override
    kq = load.get(K_KQ) if variant.get("format") == "gguf" else None
    mq = load.get(K_MLXQ) if variant.get("format") != "gguf" else None
    q8 = bool((isinstance(kq, dict) and kq.get("checked")) or (isinstance(mq, dict) and mq.get("enabled")))
    factor = (Q8_0_FACTOR if variant.get("format") == "gguf" else MLX_Q8_FACTOR) if q8 else 1
    memory = None
    if ctx and variant.get("kv_per_token_base"):
        per = variant["kv_per_token_base"] + (variant.get("kv_mtp_extra") or 0 if mtp else 0)
        memory = variant["weights_bytes"] + variant["overhead_bytes"] + (variant.get("kv_fixed") or 0) + ctx * per * factor
    return {"context": ctx, "mtp": mtp, "kv_8bit": q8, "memory_bytes": memory}
