package main

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func fixture(t *testing.T) *Desktop {
	t.Helper()
	dir := t.TempDir()
	t.Setenv("LMCONFIG_DATA_DIR", dir)
	t.Setenv("LMSTUDIO_HOME", t.TempDir())
	app, e := openDesktop(dir)
	if e != nil {
		t.Fatal(e)
	}
	t.Cleanup(app.close)
	return app
}
func call(t *testing.T, a *Desktop, path string, b M) M {
	t.Helper()
	r, e := a.Request("/api/"+path, string(encode(b)))
	if e != nil {
		t.Fatal(path, e)
	}
	return r
}
func TestApplyRestore(t *testing.T) {
	a := fixture(t)
	t.Setenv("PATH", t.TempDir())
	call(t, a, "settings", M{"memory_budget_gb": "16", "theme": "midnight"})
	dir := filepath.Join(homeDir(), "models", "pub", "model")
	for file, text := range map[string]string{"config.json": "{\"num_hidden_layers\":8,\"head_dim\":128,\"num_attention_heads\":2,\"max_position_embeddings\":65536}", "weights.safetensors": "dummy"} {
		if e := atomicWrite(filepath.Join(dir, file), []byte(text)); e != nil {
			t.Fatal(e)
		}
	}
	rel := "pub/model.json"
	before := "{\r\n \"custom\": 9007199254740993\r\n}\r\n"
	if _, e := writeConfigs(a.settings, M{rel: before}); e != nil {
		t.Fatal(e)
	}
	scan := call(t, a, "scan", M{})
	if len(scan["models"].([]M)) != 1 {
		t.Fatal(scan)
	}
	if len(call(t, a, "history", nil)["snapshots"].([]M)) != 1 {
		t.Fatal("missing initial backup")
	}
	apply := M{"rels": []string{rel}}
	r := call(t, a, "apply", apply)
	current, _ := configs(a.settings)
	if !strings.Contains(str(current[rel]), "9007199254740993") || !strings.Contains(str(current[rel]), "65536") {
		t.Fatal(current)
	}
	if _, e := a.Request("/api/apply", string(encode(apply))); e == nil {
		t.Fatal("stale scan accepted")
	}
	call(t, a, "restore", M{"snapshot_id": r["snapshot_id"]})
	current, _ = configs(a.settings)
	if current[rel] != before {
		t.Fatal("restore changed bytes")
	}
	if _, e := a.db.Exec("INSERT INTO pending_restores VALUES(?,?,?,?)", "this computer", rel, nil, "now"); e != nil {
		t.Fatal(e)
	}
	call(t, a, "scan", M{})
	current, _ = configs(a.settings)
	if current[rel] != nil {
		t.Fatal("failed pending restore")
	}
}
func TestSetupProtectsLaterEdits(t *testing.T) {
	a := fixture(t)
	a.target = "this computer"
	rel := "user/model.json"
	a.plan = map[string][3]any{rel: {"model", "model", M{"current_text": nil, "proposed_text": "{}"}}}
	a.scanID = 2
	body := M{"target": "other", "setup": true, "scan_id": a.scanID, "rels": []string{rel}}
	if _, err := a.Request("/api/apply", string(encode(body))); err == nil {
		t.Fatal("saved to a different target")
	}
	body["target"] = a.target
	a.scanID++
	if _, err := a.Request("/api/apply", string(encode(body))); err == nil {
		t.Fatal("saved recommendations from a different scan")
	}
	body["scan_id"] = a.scanID
	r := call(t, a, "apply", body)
	edited := `{"preset":"custom"}`
	if _, err := writeConfigs(a.settings, M{rel: edited}); err != nil {
		t.Fatal(err)
	}
	restore := M{"setup": true, "snapshot_id": r["snapshot_id"]}
	if _, err := a.Request("/api/restore", string(encode(restore))); err == nil {
		t.Fatal("allowed automatic undo over a later edit")
	}
	if files, err := configs(a.settings); err != nil || files[rel] != edited {
		t.Fatal("failed to preserve edit", err)
	}
}

func TestValidation(t *testing.T) {
	a := fixture(t)
	for _, b := range []M{{"theme": "bad"}, {"access": "ssh", "ssh_target": "-x"}, {"access": "ssh", "ssh_target": "u@host", "remote_python": "python; ls"}, {"lmstudio_url": "file:///tmp"}} {
		if _, e := a.save(b); e == nil {
			t.Fatal(b)
		}
	}
	for _, bad := range []M{{"../bad.json": "{}"}, {"bad.txt": "{}"}, {"oops.json": "["}, {"a/../x.json": nil}} {
		bad["good.json"] = "{}"
		if _, e := writeConfigs(a.settings, bad); e == nil || exists(filepath.Join(configDir(), "good.json")) {
			t.Fatal(bad)
		}
	}
}
func TestSizing(t *testing.T) {
	types := []any{}
	for i := 0; i < 64; i++ {
		if i < 48 {
			types = append(types, "linear_attention")
		} else {
			types = append(types, "full_attention")
		}
	}
	m := M{"rel": "pub/model", "format": "safetensors", "size_bytes": 27.5 * gib, "arch": M{"num_hidden_layers": 64, "num_attention_heads": 24, "num_key_value_heads": 4, "head_dim": 256, "layer_types": types, "max_position_embeddings": 262144}}
	mem := M{"total_bytes": 64 * gib}
	s := defaults()
	p := propose(m, nil, nil, mem, s, nil, nil, false)
	if num(p["proposed_context"]) != 196608 {
		t.Fatal(p)
	}
	p = propose(m, nil, p["proposed_text"], mem, s, nil, nil, false)
	if len(p["changes"].([]M)) != 0 {
		t.Fatal(p)
	}
	r := []any{}
	for i := 0; i < 10; i++ {
		r = append(r, true, true, true, false)
	}
	r = append(r, false)
	gg := M{"format": "gguf", "rel": "m.gguf", "size_bytes": 36 * gib, "gguf": M{"general.architecture": "x", "x.block_count": 41, "x.attention.head_count": 16, "x.attention.head_count_kv": 2, "x.attention.key_length": 256, "x.nextn_predict_layers": 1, "x.context_length": 1048576, "x.attention.recurrent_layers": r}}
	est := M{"base": 23.5 * gib, "per_token": 20884}
	for _, mode := range []string{"auto", "never"} {
		s["kv_quant_gguf"] = mode
		v := propose(gg, nil, nil, mem, s, est, M{"enabled": true}, false)
		want := 1048576
		if mode == "never" {
			want = 786432
		}
		if v["kv_quantized"] != (mode == "auto") || num(v["proposed_context"]) != float64(want) || num(v["kv_per_token"]) != 22972.4 {
			t.Fatal(v)
		}
	}
}
func TestHeaderAndDraft(t *testing.T) {
	var b bytes.Buffer
	put := func(x any) { binary.Write(&b, binary.LittleEndian, x) }
	text := func(s string) { put(uint64(len(s))); b.WriteString(s) }
	b.WriteString("GGUF")
	put(uint32(3))
	put(uint64(0))
	put(uint64(2))
	text("general.architecture")
	put(uint32(8))
	text("test")
	text("tokenizer.ggml.tokens")
	put(uint32(9))
	put(uint32(8))
	put(uint64(2))
	text("a")
	text("b")
	path := filepath.Join(t.TempDir(), "a.gguf")
	if e := os.WriteFile(path, b.Bytes(), 0600); e != nil {
		t.Fatal(e)
	}
	meta, e := gguf(path)
	if e != nil || meta["general.architecture"] != "test" || len(str(obj(meta["_vocab"])["sha256"])) != 16 {
		t.Fatal(meta, e)
	}
	rows := []M{}
	for i, key := range []string{"a", "b"} {
		rows = append(rows, M{"model_key": key, "type": "llm", "variants": []M{{"format": "gguf", "weights_bytes": i + 1, "vocab": meta["_vocab"], "selected_variant": true}}})
	}
	attachDrafts(rows)
	if len(rows[1]["variants"].([]M)[0]["draft_candidates"].([]M)) != 1 {
		t.Fatal(rows)
	}
}
func TestIdentify(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/api/v1/models" {
			http.NotFound(w, r)
			return
		}
		json.NewEncoder(w).Encode(M{"data": []M{{"id": "model", "state": "loaded"}}})
	}))
	defer srv.Close()
	if r := identify(srv.URL); r["api"] != "v0" || len(r["loaded"].([]string)) != 1 {
		t.Fatal(r)
	}
}

// A worker that crashed has no jobs left, so it must not keep the window from closing.
func TestCrashedWorkerIsNotBusy(t *testing.T) {
	cmd := exec.Command(os.Args[0], "-test.run=^$")
	in, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err = cmd.Start(); err != nil {
		t.Fatal(err)
	}
	r := bufio.NewReader(out)
	for err == nil {
		_, err = r.ReadByte()
	}
	a := &Desktop{worker: worker{cmd: cmd, in: in, out: r}}
	if a.busy() {
		t.Fatal("a crashed worker counts as busy")
	}
}
