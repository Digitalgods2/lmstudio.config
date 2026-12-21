package main

import (
	_ "embed"
	"encoding/json"
	"fmt"
	"github.com/wailsapp/wails/v2/pkg/runtime"
	"path/filepath"
	"strings"
)

//go:embed lmconfig/catalogue.json
var catalogue json.RawMessage

func currentMemory(v M) any {
	var cfg M
	if json.Unmarshal([]byte(str(v["current_text"])), &cfg) != nil {
		return nil
	}
	ctx := num(field(cfg, "load", kCtx))
	per := num(v["kv_per_token_base"])
	if ctx <= 0 || per <= 0 {
		return nil
	}
	if field(cfg, "load", kMTP) == true {
		per += num(v["kv_mtp_extra"])
	}
	if v["format"] == "gguf" && obj(field(cfg, "load", kK))["checked"] == true || v["format"] != "gguf" && obj(field(cfg, "load", kMLX))["enabled"] == true {
		per *= 34.0 / 64
	}
	return num(v["weights_bytes"]) + num(v["overhead_bytes"]) + num(v["kv_fixed"]) + ctx*per
}
func (a *Desktop) reports() (M, error) {
	if len(a.plan) == 0 {
		return nil, fmt.Errorf("scan your models first")
	}
	models := M{}
	for rel, entry := range a.plan {
		v := obj(entry[2])
		row := M{"model_key": entry[0], "selected": v["selected_variant"], "memory_now": currentMemory(v)}
		for _, k := range strings.Fields("rel concrete format weights_bytes overhead_bytes kv_fixed kv_per_token model_max_context current_context proposed_context budget_bytes mtp_supported") {
			row[k] = v[k]
		}
		models[rel] = row
	}
	result := M{"target": a.target, "models": models, "tests": catalogue}
	for key, q := range map[string]string{
		"results":    "SELECT run_id,created_at,rel,model_key,test,status,result FROM test_results WHERE target=? ORDER BY id",
		"runs":       "SELECT r.*,(SELECT COUNT(*) FROM test_results t WHERE t.run_id=r.id) AS results FROM test_runs r WHERE target=? ORDER BY id DESC LIMIT 50",
		"benchmarks": "SELECT rel,kind,created_at,result FROM benchmarks WHERE target=? ORDER BY id"} {
		rows, e := a.query(q, a.target)
		if e != nil {
			return nil, e
		}
		field := "result"
		if key == "runs" {
			field = "plan"
		}
		for _, row := range rows {
			data := json.RawMessage(str(row[field]))
			if !json.Valid(data) {
				return nil, fmt.Errorf("invalid %s data in history", key)
			}
			row[field] = data
		}
		result[key] = rows
	}
	return result, nil
}
func (a *Desktop) exportCSV(b M) (M, error) {
	name := filepath.Base(str(b["name"]))
	if !strings.HasPrefix(name, "lmconfig-") || strings.ContainsAny(name, "/\\:") {
		return nil, fmt.Errorf("invalid filename")
	}
	path, e := runtime.SaveFileDialog(a.window, runtime.SaveDialogOptions{Title: "Export report", DefaultFilename: name + ".csv", Filters: []runtime.FileFilter{{DisplayName: "CSV files", Pattern: "*.csv"}}})
	if e != nil || path == "" {
		return M{"saved": false}, e
	}
	if !strings.EqualFold(filepath.Ext(path), ".csv") {
		return nil, fmt.Errorf("choose a .csv filename")
	}
	return M{"saved": true}, atomicWrite(path, []byte(str(b["text"])))
}
