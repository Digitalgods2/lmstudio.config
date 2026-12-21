package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"math"
	"strings"
)

const (
	gib  = 1 << 30
	kCtx = "llm.load.contextLength"
	kMTP = "llm.load.speculativeDecoding.draftMtp"
	kK   = "llm.load.llama.kCacheQuantizationType"
	kV   = "llm.load.llama.vCacheQuantizationType"
	kMLX = "llm.load.mlx.kvCacheQuantization"
)

func first(ns ...float64) float64 {
	for _, n := range ns {
		if n > 0 {
			return n
		}
	}
	return 0
}
func maximum(x any) float64 {
	n := num(x)
	for _, v := range list(x) {
		n = max(n, num(v))
	}
	return n
}
func budget(mem, s M) (float64, string) {
	if n := num(s["memory_budget_gb"]); n > 0 {
		return math.Floor(n * gib), "set manually in Settings"
	}
	total := num(mem["vram_bytes"])
	kind := "VRAM"
	if total == 0 {
		kind = "RAM"
		total = num(mem["total_bytes"])
	}
	if total <= 0 {
		return 0, "memory size unknown, set a budget in Settings"
	}
	pct := first(num(s["memory_budget_percent"]), 70)
	b := math.Floor(total * pct / 100)
	if limit := num(mem["gpu_wired_limit_bytes"]); limit > 0 && limit < b {
		return limit, "GPU wired-memory limit"
	}
	return b, fmt.Sprintf("%.0f%% of %.0f GiB %s", pct, total/gib, kind)
}
func ladder(fit, limit float64) float64 {
	if fit >= limit {
		return limit
	}
	best := 0
	for _, n := range []int{4096, 8192, 16384, 32768, 65536, 98304, 131072, 196608, 262144, 393216, 524288, 786432, 1048576} {
		if float64(n) <= fit {
			best = n
		}
	}
	return float64(best)
}

type profile struct {
	per, fixed, layer, full, extra float64
	mtp                            bool
	note, confidence               string
	notes                          []string
}

func architecture(m M) profile {
	p := profile{notes: []string{}}
	if m["format"] == "gguf" {
		meta := obj(m["gguf"])
		prefix := str(meta["general.architecture"]) + "."
		get := func(k string) float64 { return maximum(meta[prefix+k]) }
		layers := get("block_count")
		heads := first(get("attention.head_count"), 1)
		kv := first(get("attention.head_count_kv"), heads)
		key := first(get("attention.key_length"), math.Floor(get("embedding_length")/heads))
		if layers == 0 || key == 0 {
			return p
		}
		p.extra = get("nextn_predict_layers")
		p.mtp = p.extra > 0
		p.full = layers - p.extra
		if recurrent := list(meta[prefix+"attention.recurrent_layers"]); recurrent != nil {
			p.full = -p.extra
			for _, r := range recurrent {
				if r != true && num(r) == 0 {
					p.full++
				}
			}
		} else if interval := get("full_attention_interval"); interval > 0 {
			p.full = math.Floor(p.full / interval)
		}
		p.layer = kv * (key + first(get("attention.value_length"), key)) * 2
		p.per = p.layer * p.full
		p.confidence = "medium"
		p.notes = append(p.notes, fmt.Sprintf("%.0f of %.0f layers grow with context", p.full, layers))
		return p
	}
	a := obj(m["arch"])
	get := func(k string) float64 { return num(a[k]) }
	layers := get("num_hidden_layers")
	heads := first(get("num_attention_heads"), 1)
	kv := first(get("num_key_value_heads"), heads)
	dim := first(get("head_dim"), math.Floor(get("hidden_size")/heads))
	if layers == 0 || dim == 0 {
		return p
	}
	p.confidence = "high"
	if rank := get("kv_lora_rank"); rank > 0 {
		p.per = layers * (rank + first(get("qk_rope_head_dim"), 64)) * 2
		p.confidence = "medium"
		p.notes = append(p.notes, "latent (MLA) KV cache")
		return p
	}
	sliding := float64(len(list(a["local_layer_ids"])))
	p.full = layers - sliding
	if types := list(a["layer_types"]); len(types) > 0 {
		sliding = 0
		p.full = 0
		linear := 0
		for _, t := range types {
			switch t {
			case "sliding_attention":
				sliding++
			case "linear_attention":
				linear++
			case "full_attention":
				p.full++
			default:
				p.full++
				p.confidence = "medium"
			}
		}
		if linear > 0 {
			p.notes = append(p.notes, fmt.Sprintf("%d linear-attention layers have fixed state", linear))
		}
	}
	mtp := obj(a["mtp"])
	loops := 1.0
	if strings.Contains(str(a["model_type"])+str(a["top_model_type"]), "loop") {
		loops = 2
		if ids := mtp["target_layer_ids"]; len(list(ids)) > 0 {
			loops = math.Ceil((maximum(ids) + 1) / layers)
		}
		p.confidence = "low"
		p.notes = append(p.notes, fmt.Sprintf("Assumed %.0fx layer reuse", loops))
	}
	p.full *= loops
	p.layer = 4 * first(get("num_global_key_value_heads"), kv) * first(get("global_head_dim"), dim)
	p.per = p.layer * p.full
	p.fixed = sliding * loops * first(get("sliding_window"), get("sliding_window_size")) * first(get("swa_num_key_value_heads"), kv) * first(get("swa_head_dim"), dim) * 4
	p.notes = append(p.notes, fmt.Sprintf("%.0f of %.0f layers grow with context", p.full, layers*loops))
	if mtp != nil {
		if a["mtp_weights"] == false {
			p.note = "The model declares MTP layers but this download lacks their weights."
		} else {
			p.mtp = true
			p.extra = max(0, num(mtp["num_hidden_layers"])-float64(len(list(mtp["local_layer_ids"]))))
		}
	}
	return p
}
func field(cfg M, section, key string) any {
	for _, x := range list(obj(cfg[section])["fields"]) {
		if obj(x)["key"] == key {
			return obj(x)["value"]
		}
	}
	return nil
}
func propose(m, entry M, current any, mem, s, est, pref M, hub bool) M {
	cfg := M{"preset": "", "operation": M{"fields": []any{}}, "load": M{"fields": []any{}}}
	warnings := []string{}
	changes := []M{}
	if current != nil {
		dec := json.NewDecoder(strings.NewReader(str(current)))
		dec.UseNumber()
		cfg = nil
		if dec.Decode(&cfg) != nil || cfg == nil || !json.Valid([]byte(str(current))) {
			panic("invalid config for " + str(m["rel"]))
		}
	}
	set := func(section, key string, value any, why string) {
		old := field(cfg, section, key)
		if bytes.Equal(encode(old), encode(value)) {
			return
		}
		sec := obj(cfg[section])
		if sec == nil {
			if cfg[section] != nil {
				panic("invalid config section")
			}
			sec = M{}
			cfg[section] = sec
		}
		fields := list(sec["fields"])
		if fields == nil && sec["fields"] != nil {
			panic("invalid fields")
		}
		changes = append(changes, M{"section": section, "key": key, "old": old, "new": value, "reason": why})
		for i, x := range fields {
			if obj(x)["key"] == key {
				if value == nil {
					sec["fields"] = append(fields[:i], fields[i+1:]...)
				} else {
					obj(x)["value"] = value
				}
				return
			}
		}
		sec["fields"] = append(fields, M{"key": key, "value": value})
	}
	p := architecture(m)
	weights := num(m["size_bytes"])
	for _, n := range list(m["mmproj_bytes"]) {
		weights += num(n)
	}
	overhead := math.Floor(gib + 0.08*weights)
	source := "architecture"
	extra := p.extra * p.layer
	if num(est["per_token"]) > 0 {
		weights = num(est["base"])
		p.per = num(est["per_token"])
		p.fixed = 0
		overhead = gib / 2
		source = "LM Studio estimate"
		p.confidence = "high"
		if p.full > 0 {
			extra = p.per * p.extra / p.full
		}
	} else if p.per <= 0 {
		warnings = append(warnings, "Could not determine KV cost. Context left unchanged.")
	}
	ctxNow := field(cfg, "load", kCtx)
	mtpNow := field(cfg, "load", kMTP)
	on := mtpNow == true
	if pref != nil {
		on = pref["enabled"] == true
	}
	per := p.per
	if on && p.mtp {
		per += extra
	}
	meta, arch := obj(m["gguf"]), obj(m["arch"])
	limit := first(num(entry["maxContextLength"]), num(arch["max_position_embeddings"]), num(arch["model_max_length"]), num(meta[str(meta["general.architecture"])+".context_length"]), 8192)
	target := min(limit, first(num(s["context_cap"]), limit))
	b, why := budget(mem, s)
	quant := false
	gg := m["format"] == "gguf"
	if b > 0 && per > 0 {
		fit := max(0, b-weights-overhead-p.fixed) / per
		ctx := ladder(min(target, fit), limit)
		mode := s["kv_quant_mlx"]
		if gg {
			mode = s["kv_quant_gguf"]
		}
		if mode == "auto" && fit < target {
			longer := ladder(min(target, fit*64/34), limit)
			if longer > ctx {
				ctx = longer
				quant = true
			}
		}
		if ctx < 4096 {
			ctx = min(target, 4096)
			if fit < ctx {
				warnings = append(warnings, "The minimum context may exceed the memory budget. Try a smaller variant.")
			}
		}
		reason := fmt.Sprintf("Longest context within the %.1f GiB budget (%s) beside %.1f GiB of weights", b/gib, why, weights/gib)
		if on && p.mtp {
			reason += fmt.Sprintf(", including %.0f MTP layer(s)", p.extra)
		}
		set("load", kCtx, ctx, reason)
		keys := []string{kMLX}
		if gg {
			keys = []string{kK, kV}
		}
		for _, key := range keys {
			if quant {
				v := M{"enabled": true, "bits": 8, "groupSize": 64, "quantizedStart": 5000}
				if gg {
					v = M{"checked": true, "value": "q8_0"}
				}
				set("load", key, v, "8-bit KV cache allows a longer context within budget")
			} else {
				reason := "16-bit KV cache fits the selected context"
				if mode == "never" {
					reason = "KV-cache quantization is set to Never"
				}
				set("load", key, nil, reason)
			}
		}
	} else if b == 0 {
		warnings = append(warnings, why)
	}
	if pref != nil && p.mtp {
		set("load", kMTP, on, str(pref["reason"]))
	}
	if !hub {
		for i, id := range []string{"temp", "top_k", "top_p"} {
			key := "llm.prediction." + []string{"temperature", "topKSampling", "topPSampling"}[i]
			if x := meta["general.sampling."+id]; x != nil && field(cfg, "operation", key) == nil {
				var val any = math.Round(num(x)*1000) / 1000
				if i == 2 {
					val = M{"checked": true, "value": val}
				}
				set("operation", key, val, "Vendor sampling default from the model file")
			}
		}
	}
	proposed := current
	if len(changes) > 0 {
		data, e := json.MarshalIndent(cfg, "", "  ")
		if e != nil {
			panic(e)
		}
		proposed = string(data) + "\n"
	}
	return M{"rel": str(m["rel"]) + ".json", "concrete": m["rel"], "format": m["format"], "weights_bytes": weights, "kv_per_token": per, "kv_per_token_base": p.per, "kv_mtp_extra": extra, "kv_fixed": p.fixed, "kv_source": source, "kv_confidence": p.confidence, "kv_notes": p.notes, "budget_bytes": b, "overhead_bytes": overhead, "model_max_context": limit, "current_context": ctxNow, "proposed_context": field(cfg, "load", kCtx), "kv_quantized": quant, "mtp_supported": p.mtp, "mtp_note": p.note, "mtp_current": mtpNow, "mtp_proposed": field(cfg, "load", kMTP), "current_text": current, "proposed_text": proposed, "changes": changes, "warnings": warnings, "vocab": m["vocab"]}
}
