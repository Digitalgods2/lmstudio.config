//go:build bundled

package main

import (
	"database/sql"
	"path/filepath"
	"testing"
)

func TestBundledSDK(t *testing.T) {
	a := fixture(t)
	if e := a.selfTest(); e != nil {
		t.Fatal(e)
	}
	v := propose(M{"rel": "a", "format": "gguf", "size_bytes": gib}, nil, nil, M{}, defaults(), nil, nil, false)
	v["selected_variant"] = true
	v["draft_candidates"] = []M{}
	a.plan = map[string][3]any{"a.json": {"a", "a", v}}
	a.target = "this computer"
	for _, path := range []string{"tests", "reports", "jobs"} {
		if r := call(t, a, path, nil); r == nil {
			t.Fatal(path)
		}
	}
	if _, e := a.sdk("/api/benchmark/draft", M{"rel": "a.json", "drafts": []string{"bogus"}}); e == nil {
		t.Fatal("untrusted draft accepted")
	}
}

func TestResearchRoundTrip(t *testing.T) {
	a := fixture(t)
	t.Setenv("PATH", t.TempDir())
	dir := filepath.Join(homeDir(), "models", "pub", "test")
	for file, text := range map[string]string{"config.json": "{}", "weights.safetensors": "dummy"} {
		if err := atomicWrite(filepath.Join(dir, file), []byte(text)); err != nil {
			t.Fatal(err)
		}
	}
	call(t, a, "scan", M{})
	rel := "pub/test.json"
	call(t, a, "research/history", M{})
	db, err := sql.Open("sqlite", filepath.Join(a.dir, "research.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	report := M{"size": obj(a.plan[rel][2])["weights_bytes"], "docs": []M{{"kind": "File defaults", "values": M{"top_p": 0.9}}}}
	if _, err = db.Exec("INSERT INTO reports(rel,data) VALUES(?,?)", rel, string(encode(report))); err != nil {
		t.Fatal(err)
	}
	b := M{"rel": rel, "id": 1, "fields": []string{"top_p"}}
	preview := call(t, a, "research/preview", b)
	b["preview"] = "tampered"
	if _, err = a.Request("/api/research/apply", string(encode(b))); err == nil {
		t.Fatal("accepted a changed preview")
	}
	b["preview"] = preview["text"]
	result := call(t, a, "research/apply", b)
	current, err := configs(a.settings)
	if err != nil || current[rel] != preview["text"] {
		t.Fatal(err, current)
	}
	call(t, a, "restore", M{"snapshot_id": result["snapshot_id"]})
	current, err = configs(a.settings)
	if err != nil || current[rel] != nil {
		t.Fatal(err, current)
	}
}
