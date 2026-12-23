package main

import (
	"encoding/json"
	"fmt"
	"sort"
	"strings"
)

type modelGroup struct {
	entry  M
	models []M
	hub    bool
}

func resolve(probe M) []modelGroup {
	byRel := map[string]M{}
	paths := []string{}
	hub := map[string][]any{}
	for _, x := range list(probe["models"]) {
		m := obj(x)
		r := strings.ToLower(str(m["rel"]))
		if byRel[r] == nil {
			paths = append(paths, r)
		}
		byRel[r] = m
	}
	sort.Strings(paths)
	for k, v := range obj(probe["hub"]) {
		hub[strings.ToLower(k)] = list(v)
	}
	entries := list(probe["lms_ls"])
	if entries == nil {
		for _, r := range paths {
			rel := byRel[r]["rel"]
			entries = append(entries, M{"modelKey": rel, "path": rel, "type": "llm", "displayName": rel})
		}
	}
	out := []modelGroup{}
	for _, x := range entries {
		entry := obj(x)
		path := strings.ToLower(strings.ReplaceAll(str(entry["path"]), "\\", "/"))
		g := modelGroup{entry: entry}
		_, g.hub = hub[path]
		if m := byRel[path]; m != nil {
			g.models = []M{m}
		} else {
			seen := map[string]bool{}
			for _, k := range []string{path, strings.ToLower(str(entry["modelKey"]))} {
				for _, dep := range hub[k] {
					key := strings.ToLower(str(dep))
					for _, r := range paths {
						if !seen[r] && (r == key || byRel[key] == nil && strings.HasPrefix(r, key+"/") && byRel[r]["format"] == "gguf") {
							g.models = append(g.models, byRel[r])
							seen[r] = true
						}
					}
				}
			}
		}
		out = append(out, g)
	}
	return out
}
func attachDrafts(rows []M) {
	type draft struct {
		key string
		v   M
	}
	pool := []draft{}
	for _, row := range rows {
		for _, v := range row["variants"].([]M) {
			if row["type"] == "llm" && v["format"] == "gguf" && v["selected_variant"] == true && obj(v["vocab"]) != nil {
				pool = append(pool, draft{str(row["model_key"]), v})
			}
		}
	}
	sort.Slice(pool, func(i, j int) bool { return num(pool[i].v["weights_bytes"]) < num(pool[j].v["weights_bytes"]) })
	for _, row := range rows {
		for _, v := range row["variants"].([]M) {
			matches := []M{}
			hash := str(obj(v["vocab"])["sha256"])
			if v["format"] != "gguf" {
				v["draft_note"] = "Draft models are unavailable for MLX."
			} else {
				for _, d := range pool {
					if d.key != row["model_key"] && hash != "" && obj(d.v["vocab"])["sha256"] == hash && num(d.v["weights_bytes"])*2 <= num(v["weights_bytes"]) {
						matches = append(matches, M{"model_key": d.key, "concrete": d.v["concrete"], "weights_bytes": d.v["weights_bytes"]})
						if len(matches) == 3 {
							break
						}
					}
				}
				if len(matches) == 0 {
					v["draft_note"] = "No smaller compatible model with the same vocabulary was found."
				}
			}
			v["draft_candidates"] = matches
		}
	}
}
func (a *Desktop) scan(tid string) (M, error) {
	a.plan = nil
	restored, e := a.recoverPending(tid)
	if e != nil {
		return nil, e
	}
	p, e := probe(a.settings)
	if e != nil {
		return nil, e
	}
	if p["home_exists"] != true {
		return nil, fmt.Errorf("no LM Studio folder found at %v on %s", p["lmstudio_home"], tid)
	}
	live := obj(p["configs"])
	mem := obj(p["memory"])
	snaps, e := a.query("SELECT id FROM snapshots WHERE target=? LIMIT 1", tid)
	if e != nil {
		return nil, e
	}
	if len(snaps) == 0 {
		if _, e = a.record(tid, "backup", "Automatic first backup of every per-model config", live, live); e != nil {
			return nil, e
		}
	}
	prefs, e := a.query("SELECT rel,enabled,reason FROM mtp_prefs WHERE target=?", tid)
	if e != nil {
		return nil, e
	}
	choices := map[string]M{}
	for _, row := range prefs {
		row["enabled"] = num(row["enabled"]) != 0
		choices[str(row["rel"])] = row
	}
	runs, e := a.query("SELECT rel,kind,result,created_at FROM benchmarks WHERE id IN (SELECT MAX(id) FROM benchmarks WHERE target=? GROUP BY rel,kind)", tid)
	if e != nil {
		return nil, e
	}
	previous := map[string]M{}
	for _, r := range runs {
		var v M
		if json.Unmarshal([]byte(str(r["result"])), &v) == nil && v != nil {
			v["measured_at"] = r["created_at"]
			previous[str(r["rel"])+"/"+str(r["kind"])] = v
		}
	}
	rows := []M{}
	plan := map[string][3]any{}
	for _, g := range resolve(p) {
		entry := g.entry
		key := str(entry["modelKey"])
		name := str(entry["displayName"])
		if name == "" {
			name = key
		}
		row := M{"model_key": key, "display_name": name, "type": entry["type"], "params": entry["paramsString"], "arch": entry["architecture"]}
		variants := []M{}
		if entry["type"] == "embedding" {
			row["note"] = "Embedding models have a fixed context."
		} else if len(g.models) == 0 {
			row["note"] = "Model files missing. Check the downloads folder."
		} else {
			var est M
			attempted := false
			for _, m := range g.models {
				if m["format"] == "gguf" && entry["type"] == "llm" && !attempted {
					est = estimate(a.settings, key)
					attempted = true
				}
				rel := str(m["rel"]) + ".json"
				var effective M
				if m["format"] == "gguf" {
					effective = est
				}
				v := propose(m, entry, live[rel], mem, a.settings, effective, choices[rel], g.hub)
				sel := strings.ToLower(str(entry["selectedVariant"]))
				if _, tail, ok := strings.Cut(sel, "@"); ok {
					sel = tail
				}
				v["selected_variant"] = strings.Contains(strings.ToLower(str(m["rel"])), sel)
				for _, kind := range []string{"mtp", "draft", "speed", "compare", "setup"} {
					field := kind + "_benchmark"
					if kind == "compare" {
						field = "comparison"
					}
					v[field] = previous[rel+"/"+kind]
				}
				variants = append(variants, v)
				plan[rel] = [3]any{key, key, v}
			}
		}
		row["variants"] = variants
		rows = append(rows, row)
	}
	attachDrafts(rows)
	a.plan = plan
	a.scanID++
	a.target = tid
	orphans := []string{}
	for k := range live {
		if _, ok := plan[k]; !ok {
			orphans = append(orphans, k)
		}
	}
	sort.Strings(orphans)
	host := M{}
	for _, k := range []string{"os", "machine", "hostname", "downloads_folder", "downloads_mounted"} {
		host[k] = p[k]
	}
	b, why := budget(mem, a.settings)
	return M{"scan_id": a.scanID, "target": tid, "host": host, "memory": mem, "budget_bytes": b, "budget_why": why, "models": rows, "orphan_configs": orphans, "restored_pending": restored}, nil
}
