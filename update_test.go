package main

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestFindUpdate(t *testing.T) {
	sum := strings.Repeat("a", 64)
	feed := func(version, hash string, size int) []byte {
		return []byte(fmt.Sprintf(`{"version":%q,"improvements":["x"],"installers":{"win32-x64":{"size":%d,"sha256":%q}}}`, version, size, hash))
	}
	for _, c := range []struct {
		data    []byte
		current string
		system  string
		found   bool
		bad     bool
	}{
		{feed("1.0.10", sum, 5), "1.0.9", "win32-x64", true, false},
		{feed("1.0.9", sum, 5), "1.0.9", "win32-x64", false, false},
		{feed("1.0.9", sum, 5), "1.1.0", "win32-x64", false, false},
		{feed("2.0.0", sum, 5), "1.1.0", "darwin-arm64", false, false}, // not published for this system
		{feed("2.0.0", "zz", 5), "1.0.0", "win32-x64", false, true},
		{feed("2.0.0", sum, 0), "1.0.0", "win32-x64", false, true},
		{feed("../2.0", sum, 5), "1.0.0", "win32-x64", false, true},
		{[]byte("<html>"), "1.0.0", "win32-x64", false, true},
	} {
		u, e := findUpdate(c.data, c.current, c.system)
		if (u != nil) != c.found || (e != nil) != c.bad {
			t.Fatal(string(c.data), c.current, u, e)
		}
	}
	if !versionForm.MatchString(appVersion) {
		t.Fatal("bad version in wails.json", appVersion)
	}
}
func TestDownloadUpdate(t *testing.T) {
	body := strings.Repeat("installer", 100000)
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !strings.HasPrefix(r.URL.Path, "/releases/LMStudioConfig-") {
			http.NotFound(w, r)
			return
		}
		w.Write([]byte(body))
	}))
	defer s.Close()
	old := updateSite
	updateSite = s.URL
	defer func() { updateSite = old }()
	sum := sha256.Sum256([]byte(body))
	good := update{Version: "2.0.0", Size: int64(len(body)), SHA256: hex.EncodeToString(sum[:])}
	last := 0
	path, e := good.download(t.TempDir(), func(p int) { last = p })
	if e != nil || last != 100 || !exists(path) {
		t.Fatal(path, last, e)
	}
	for _, bad := range []update{{Version: "2.0.0", Size: good.Size, SHA256: strings.Repeat("0", 64)}, {Version: "2.0.0", Size: good.Size - 1, SHA256: good.SHA256}, {Version: "2.0.0", Size: good.Size + 1, SHA256: good.SHA256}} {
		if path, e = bad.download(t.TempDir(), func(int) {}); e == nil || path != "" {
			t.Fatal("damaged download accepted", bad)
		}
	}
}
