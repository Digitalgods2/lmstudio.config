//go:build bundled

package main

import "testing"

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
