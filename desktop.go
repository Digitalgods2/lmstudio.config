package main

import (
	"context"
	"database/sql"
	_ "embed"
	"encoding/json"
	"fmt"
	"math"
	_ "modernc.org/sqlite"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"

	"github.com/wailsapp/wails/v2/pkg/runtime"
)

//go:embed schema.sql
var schema string

type M = map[string]any

func obj(x any) M      { m, _ := x.(M); return m }
func list(x any) []any { l, _ := x.([]any); return l }
func str(x any) string { s, _ := x.(string); return s }
func num(x any) float64 {
	v, _ := strconv.ParseFloat(fmt.Sprint(x), 64)
	if math.IsNaN(v) || math.IsInf(v, 0) {
		return 0
	}
	return v
}
func encode(x any) []byte { b, _ := json.Marshal(x); return b }
func readMap(path string) (M, error) {
	b, e := os.ReadFile(path)
	if e != nil {
		return nil, e
	}
	var m M
	e = json.Unmarshal(b, &m)
	return m, e
}

type Desktop struct {
	window   context.Context
	mu       sync.Mutex
	dir      string
	db       *sql.DB
	settings M
	plan     map[string][3]any
	scanID   int
	target   string
	worker   worker
	updating atomic.Bool
	leaving  atomic.Bool
}

func openDesktop(dir string) (*Desktop, error) {
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	db, err := sql.Open("sqlite", filepath.Join(dir, "lmconfig.db"))
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	if _, err = db.Exec("PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;" + schema); err != nil {
		db.Close()
		return nil, err
	}
	s := defaults()
	old, err := readMap(filepath.Join(dir, "settings.json"))
	if err != nil && !os.IsNotExist(err) {
		db.Close()
		return nil, err
	}
	for k, v := range old {
		s[k] = v
	}
	return &Desktop{db: db, dir: dir, settings: s}, nil
}
func (a *Desktop) close() { a.worker.stop(); a.db.Close() }
func defaults() M {
	return M{"access": "local", "lmstudio_url": "http://127.0.0.1:1234", "ssh_target": "", "ssh_identity": "", "ssh_port": "", "remote_python": "python3", "discovery_ports": "1234", "theme": "system", "check_updates": "on", "memory_budget_percent": 70, "memory_budget_gb": 0, "context_cap": 0, "kv_quant_gguf": "auto", "kv_quant_mlx": "never"}
}
func (a *Desktop) save(b M) (M, error) {
	s := defaults()
	for k, v := range a.settings {
		s[k] = v
	}
	for k, v := range b {
		if _, ok := defaults()[k]; !ok {
			continue
		}
		switch k {
		case "memory_budget_percent", "memory_budget_gb", "context_cap":
			raw := fmt.Sprint(v)
			if raw == "" {
				raw = "0"
			}
			n, err := strconv.ParseFloat(raw, 64)
			if err != nil || math.IsNaN(n) || math.IsInf(n, 0) || n < 0 || k == "memory_budget_percent" && n > 100 || k == "context_cap" && n != math.Trunc(n) {
				return nil, fmt.Errorf("invalid %s", k)
			}
			s[k] = n
		default:
			s[k] = strings.TrimSpace(str(v))
		}
	}
	switch s["theme"] {
	case "system", "dark", "light", "midnight", "charcoal":
	default:
		return nil, fmt.Errorf("invalid theme")
	}
	u, e := url.Parse(str(s["lmstudio_url"]))
	if e != nil || u.Hostname() == "" || u.Scheme != "http" && u.Scheme != "https" {
		return nil, fmt.Errorf("invalid LM Studio URL")
	}
	if e = validateTarget(s); e != nil {
		return nil, e
	}
	if len(b) != 1 || b["theme"] == nil {
		if a.busy() {
			return nil, fmt.Errorf("stop jobs before changing settings")
		}
		a.plan = nil
	}
	data, e := json.MarshalIndent(s, "", "  ")
	if e != nil {
		return nil, e
	}
	if e = atomicWrite(filepath.Join(a.dir, "settings.json"), data); e != nil {
		return nil, e
	}
	a.settings = s
	return s, nil
}
func atomicWrite(path string, data []byte) error {
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return err
	}
	f, err := os.CreateTemp(filepath.Dir(path), ".lmconfig-")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	_, err = f.Write(data)
	if e := f.Close(); err == nil {
		err = e
	}
	if err != nil {
		return err
	}
	return os.Rename(f.Name(), path)
}

// Request is the sole WebView binding. File operations use the server-side scan plan.
func (a *Desktop) Request(path, body string) (result M, err error) {
	if strings.HasPrefix(path, "/api/update") {
		return a.updates(path)
	}
	if path == "/api/print" { // window.print() does nothing in the Mac web view
		runtime.WindowPrint(a.window)
		return M{}, nil
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	defer func() {
		if r := recover(); r != nil {
			result = nil
			err = fmt.Errorf("invalid model or request: %v", r)
		}
	}()
	u, err := url.ParseRequestURI(path)
	if err != nil {
		return nil, err
	}
	var b M
	if err = json.Unmarshal([]byte(body), &b); err != nil {
		return nil, err
	}
	switch u.Path {
	case "/api/reports":
		return a.reports()
	case "/api/export":
		return a.exportCSV(b)
	case "/api/settings":
		if b == nil {
			return a.settings, nil
		}
		return a.save(b)
	case "/api/history":
		return a.history(0)
	case "/api/snapshot":
		id, e := strconv.Atoi(u.Query().Get("id"))
		if e != nil || id <= 0 {
			return nil, fmt.Errorf("invalid snapshot")
		}
		return a.history(id)
	case "/api/discover":
		return discover(a.settings)
	case "/api/test":
		return connection(a.settings), nil
	case "/api/research/apply", "/api/scan", "/api/backup", "/api/apply", "/api/restore", "/api/mtp":
		if a.busy() {
			return nil, fmt.Errorf("wait for active jobs to finish or stop them first")
		}
		tid, e := a.machine()
		if e != nil {
			return nil, e
		}
		if u.Path == "/api/scan" {
			return a.scan(tid)
		}
		return a.change(tid, u.Path, b)
	case "/api/job":
		return a.sdk(u.Path, u.Query())
	case "/api/research/history", "/api/sdk", "/api/jobs", "/api/job/cancel":
		return a.sdk(u.Path, b)
	case "/api/research", "/api/research/trial", "/api/research/preview", "/api/tests", "/api/tests/run", "/api/compare", "/api/benchmark", "/api/benchmark/mtp", "/api/benchmark/draft":
		if len(a.plan) == 0 {
			return nil, fmt.Errorf("scan your models first")
		}
		if u.Path != "/api/tests" {
			target, e := a.machine()
			if e != nil {
				return nil, e
			}
			if a.target != target {
				return nil, fmt.Errorf("target changed, scan again")
			}
		}
		return a.sdk(u.Path, b)
	}
	return nil, fmt.Errorf("unknown request")
}
