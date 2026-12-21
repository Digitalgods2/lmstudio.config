package main

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"time"
)

func command(timeout time.Duration, exe string, args ...string) string {
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	c := exec.CommandContext(ctx, exe, args...)
	hide(c)
	out, _ := c.Output()
	return strings.TrimSpace(string(out))
}
func memory() M {
	m := M{"unified": runtime.GOOS == "darwin" && runtime.GOARCH == "arm64"}
	switch runtime.GOOS {
	case "windows":
		m["total_bytes"] = num(command(10*time.Second, "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory"))
	case "darwin":
		m["total_bytes"] = num(command(time.Second*5, "sysctl", "-n", "hw.memsize"))
		m["gpu_wired_limit_bytes"] = num(command(time.Second*5, "sysctl", "-n", "iogpu.wired_limit_mb")) * (1 << 20)
	case "linux":
		b, _ := os.ReadFile("/proc/meminfo")
		var kb int64
		fmt.Sscanf(string(b), "MemTotal: %d", &kb)
		m["total_bytes"] = kb * 1024
	}
	var vram float64
	for _, v := range strings.Fields(command(10*time.Second, "nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits")) {
		vram += num(v) * (1 << 20)
	}
	if vram > 0 {
		m["vram_bytes"] = vram
	}
	return m
}
func lms() string {
	name := "lms"
	if runtime.GOOS == "windows" {
		name += ".exe"
	}
	p := filepath.Join(homeDir(), "bin", name)
	if exists(p) {
		return p
	}
	return name
}
func estimate(s M, key string) M {
	if key == "" || strings.HasPrefix(key, "-") {
		return nil
	}
	r := M{}
	if s["access"] == "ssh" {
		r, _ = remote(s, "estimate", M{"model_key": key, "contexts": []int{8192, 131072}})
	} else {
		for _, ctx := range []string{"8192", "131072"} {
			c, cancel := context.WithTimeout(context.Background(), 120*time.Second)
			cmd := exec.CommandContext(c, lms(), "load", key, "--estimate-only", "-y", "-c", ctx)
			hide(cmd)
			out, _ := cmd.CombinedOutput()
			cancel()
			for _, line := range strings.Split(string(out), "\n") {
				if strings.HasPrefix(strings.TrimSpace(line), "Estimated Total Memory") {
					parts := strings.Fields(strings.ReplaceAll(line, ":", " "))
					n := len(parts)
					r[ctx] = num(parts[n-2]) * map[string]float64{"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "KiB": 1024, "MiB": 1 << 20, "GiB": 1 << 30}[parts[n-1]]
				}
			}
		}
	}
	lo, hi := num(r["8192"]), num(r["131072"])
	per := (hi - lo) / (131072 - 8192)
	if lo <= 0 || per <= 0 || lo <= 8192*per {
		return nil
	}
	return M{"per_token": per, "base": lo - 8192*per}
}
func probe(s M) (M, error) {
	if s["access"] == "ssh" {
		return remote(s, "probe", nil)
	}
	home := homeDir()
	settings, _ := readMap(filepath.Join(home, "settings.json"))
	downloads := expand(str(settings["downloadsFolder"]))
	if downloads == "" {
		downloads = filepath.Join(home, "models")
	}
	models := []any{}
	seen := map[string]bool{}
	for _, root := range []string{downloads, filepath.Join(home, "models"), filepath.Join(home, ".internal", "bundled-models")} {
		if !seen[root] {
			models = append(models, scanModels(root)...)
			seen[root] = true
		}
	}
	hub := M{}
	paths, _ := filepath.Glob(filepath.Join(home, "hub", "models", "*", "*", "manifest.json"))
	for _, p := range paths {
		meta, e := readMap(p)
		if e != nil {
			continue
		}
		keys := []any{}
		for _, d := range list(meta["dependencies"]) {
			if obj(d)["purpose"] == "baseModel" {
				keys = append(keys, list(obj(d)["modelKeys"])...)
			}
		}
		hub[str(meta["owner"])+"/"+str(meta["name"])] = keys
	}
	var library []any
	if e := json.Unmarshal([]byte(command(time.Minute, lms(), "ls", "--json")), &library); e != nil {
		library = nil
	}
	current, e := configs(s)
	if e != nil {
		return nil, e
	}
	host, _ := os.Hostname()
	return M{"os": runtime.GOOS, "machine": runtime.GOARCH, "hostname": host, "python": "native Go", "home_exists": exists(home), "lmstudio_home": home, "downloads_folder": downloads, "downloads_mounted": exists(downloads), "memory": memory(), "models": models, "hub": hub, "lms_ls": library, "configs": current}, nil
}
func scanModels(root string) []any {
	dirs := []string{root}
	models := []any{}
	for i := 0; i < len(dirs); i++ {
		dir := dirs[i]
		files, _ := os.ReadDir(dir)
		rel, _ := filepath.Rel(root, dir)
		rel = filepath.ToSlash(rel)
		var total int64
		mm := []any{}
		weights := []string{}
		gg := []os.FileInfo{}
		for _, f := range files {
			name := f.Name()
			if f.IsDir() {
				if !strings.Contains(rel, "/") && !strings.HasPrefix(name, ".") {
					dirs = append(dirs, filepath.Join(dir, name))
				}
				continue
			}
			info, e := f.Info()
			if e != nil {
				continue
			}
			if f.Type()&os.ModeSymlink != 0 {
				info, e = os.Stat(filepath.Join(dir, name))
				if e != nil {
					continue
				}
			}
			total += info.Size()
			switch {
			case strings.HasPrefix(strings.ToLower(name), "mmproj"):
				mm = append(mm, info.Size())
			case strings.EqualFold(filepath.Ext(name), ".gguf"):
				gg = append(gg, info)
			case filepath.Ext(name) == ".safetensors":
				weights = append(weights, filepath.Join(dir, name))
			}
		}
		if i == 0 {
			continue
		}
		if len(weights) > 0 && exists(filepath.Join(dir, "config.json")) {
			cfg, _ := readMap(filepath.Join(dir, "config.json"))
			arch := obj(cfg["text_config"])
			if arch == nil {
				arch = obj(cfg["llm_config"])
			}
			if arch == nil {
				arch = cfg
			}
			if arch != nil {
				arch["top_model_type"] = cfg["model_type"]
				mtp := obj(cfg["mtp_config"])
				if n := first(num(arch["mtp_num_hidden_layers"]), num(arch["num_nextn_predict_layers"])); mtp == nil && n > 0 {
					mtp = M{"num_hidden_layers": n}
				}
				if mtp != nil {
					arch["mtp"] = mtp
					if present, e := mtpWeights(dir, weights, num(arch["num_hidden_layers"])); e == nil {
						arch["mtp_weights"] = present
					}
				}
			}
			models = append(models, M{"rel": rel, "format": "safetensors", "size_bytes": total, "arch": arch})
		}
		for _, g := range gg {
			meta, e := gguf(filepath.Join(dir, g.Name()))
			m := M{"rel": rel + "/" + g.Name(), "format": "gguf", "size_bytes": g.Size(), "mmproj_bytes": mm, "gguf": meta, "vocab": meta["_vocab"]}
			if e != nil {
				m["error"] = e.Error()
			}
			models = append(models, m)
		}
	}
	return models
}

var tensorRE = regexp.MustCompile("(?i)(^|\\.)(mtp|nextn)")
var layerRE = regexp.MustCompile("\\blayers\\.(\\d+)\\.")

func mtpWeights(dir string, files []string, layers float64) (bool, error) {
	idx, e := readMap(filepath.Join(dir, "model.safetensors.index.json"))
	for _, p := range files {
		names := obj(idx["weight_map"])
		if e != nil {
			f, err := os.Open(p)
			if err != nil {
				return false, err
			}
			var n uint64
			if binary.Read(f, binary.LittleEndian, &n) != nil || n > 100<<20 {
				f.Close()
				return false, fmt.Errorf("bad tensor header")
			}
			err = json.NewDecoder(io.LimitReader(f, int64(n))).Decode(&names)
			f.Close()
			if err != nil {
				return false, err
			}
		}
		for k := range names {
			m := layerRE.FindStringSubmatch(k)
			if tensorRE.MatchString(k) || m != nil && layers > 0 && num(m[1]) >= layers && !strings.Contains(k, "vision") && !strings.Contains(k, "visual") {
				return true, nil
			}
		}
		if e == nil {
			break
		}
	}
	return false, nil
}

// Header reads are bounded independently of tensor size. Hash length-prefixed
// tokenizer strings without retaining the vocabulary in memory.
type header struct {
	r   *bufio.Reader
	err error
}

func (h *header) uint(n int) uint64 {
	var b [8]byte
	if h.err == nil {
		_, h.err = io.ReadFull(h.r, b[:n])
	}
	return binary.LittleEndian.Uint64(b[:])
}
func (h *header) text() string {
	n := h.uint(8)
	if n > 16<<20 {
		h.err = fmt.Errorf("oversized GGUF string")
		return ""
	}
	b := make([]byte, n)
	if h.err == nil {
		_, h.err = io.ReadFull(h.r, b)
	}
	return string(b)
}
func (h *header) value(t uint64, key string) any {
	switch t {
	case 0:
		return h.uint(1)
	case 1:
		return int8(h.uint(1))
	case 2:
		return h.uint(2)
	case 3:
		return int16(h.uint(2))
	case 4:
		return h.uint(4)
	case 5:
		return int32(h.uint(4))
	case 6:
		return math.Float32frombits(uint32(h.uint(4)))
	case 7:
		return h.uint(1) != 0
	case 8:
		return h.text()
	case 10:
		return h.uint(8)
	case 11:
		return int64(h.uint(8))
	case 12:
		return math.Float64frombits(h.uint(8))
	case 9:
		et, n := h.uint(4), h.uint(8)
		if et == 9 || n > 16<<20 {
			h.err = fmt.Errorf("invalid GGUF array")
			return nil
		}
		if key == "tokenizer.ggml.tokens" && et == 8 {
			hash := sha256.New()
			for i := uint64(0); i < n && h.err == nil; i++ {
				size := h.uint(8)
				if size > 16<<20 {
					h.err = fmt.Errorf("oversized token")
					break
				}
				if h.err != nil {
					break
				}
				binary.Write(hash, binary.LittleEndian, size)
				_, h.err = io.CopyN(hash, h.r, int64(size))
			}
			return M{"size": n, "sha256": fmt.Sprintf("%x", hash.Sum(nil)[:8])}
		}
		var items []any
		for i := uint64(0); i < n && h.err == nil; i++ {
			v := h.value(et, "")
			if n <= 1024 {
				items = append(items, v)
			}
		}
		return items
	}
	h.err = fmt.Errorf("unknown GGUF field type")
	return nil
}
func gguf(path string) (M, error) {
	f, e := os.Open(path)
	if e != nil {
		return nil, e
	}
	defer f.Close()
	h := header{r: bufio.NewReader(io.LimitReader(f, 256<<20))}
	if h.uint(4) != 0x46554747 || h.uint(4) < 2 {
		return nil, fmt.Errorf("unsupported GGUF")
	}
	h.uint(8)
	count := h.uint(8)
	if count > 1000000 {
		return nil, fmt.Errorf("oversized GGUF header")
	}
	meta := M{}
	for i := uint64(0); i < count && h.err == nil; i++ {
		key := h.text()
		v := h.value(h.uint(4), key)
		if key == "tokenizer.ggml.tokens" {
			meta["_vocab"] = v
		} else if !strings.HasPrefix(key, "tokenizer.") {
			meta[key] = v
		}
	}
	if h.err != nil {
		return nil, h.err
	}
	return meta, nil
}
