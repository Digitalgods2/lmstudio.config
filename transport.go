package main

import (
	"bytes"
	"context"
	_ "embed"
	"encoding/json"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

//go:embed lmconfig/agent.py
var agentSource string
var targetRE = regexp.MustCompile("^(?:[a-zA-Z0-9._-]+@)?(?:[a-zA-Z0-9._-]+|\\[[0-9a-fA-F:]+\\])$")
var pythonRE = regexp.MustCompile("^[a-zA-Z0-9_./\\\\:-]+$")

func validateTarget(s M) error {
	if s["access"] == "local" {
		return nil
	}
	t := str(s["ssh_target"])
	py := str(s["remote_python"])
	if s["access"] != "ssh" || !targetRE.MatchString(t) || strings.HasPrefix(t, "-") || strings.HasPrefix(str(s["ssh_identity"]), "-") || py != "" && !pythonRE.MatchString(py) {
		return fmt.Errorf("invalid SSH host, identity or Python command")
	}
	if p := s["ssh_port"]; p != nil && p != "" {
		n, e := strconv.Atoi(fmt.Sprint(p))
		if e != nil || n < 1 || n > 65535 {
			return fmt.Errorf("invalid SSH port")
		}
	}
	return nil
}
func expand(p string) string {
	if strings.HasPrefix(p, "~/") || strings.HasPrefix(p, "~\\") {
		home, _ := os.UserHomeDir()
		return filepath.Join(home, p[2:])
	}
	return p
}
func remote(s M, op string, req M) (M, error) {
	if e := validateTarget(s); e != nil {
		return nil, e
	}
	if req == nil {
		req = M{}
	}
	req["op"] = op
	args := []string{"-o", "BatchMode=yes", "-o", "ConnectTimeout=10"}
	if p := s["ssh_port"]; p != nil && p != "" {
		args = append(args, "-p", fmt.Sprint(p))
	}
	if f := str(s["ssh_identity"]); f != "" {
		args = append(args, "-i", expand(f))
	}
	py := str(s["remote_python"])
	if py == "" {
		py = "python3"
	}
	args = append(args, "--", str(s["ssh_target"]), py, "-")
	script := "REQUEST = " + string(encode(string(encode(req)))) + "\n" + agentSource
	for try := 0; try < 2; try++ {
		ctx, cancel := context.WithTimeout(context.Background(), 180*time.Second)
		c := exec.CommandContext(ctx, "ssh", args...)
		hide(c)
		c.Stdin = strings.NewReader(script)
		var stderr bytes.Buffer
		c.Stderr = &stderr
		out, e := c.Output()
		cancel()
		_, rest, ok := strings.Cut(string(out), "<<<LMCONFIG-JSON>>>")
		if !ok {
			if try == 0 && strings.Contains(stderr.String(), "Could not resolve hostname") {
				time.Sleep(time.Second)
				continue
			}
			return nil, fmt.Errorf("SSH failed: %v %s", e, stderr.String())
		}
		data, _, _ := strings.Cut(rest, "<<<END-LMCONFIG-JSON>>>")
		var r struct {
			OK     bool
			Result M
			Error  string
		}
		if e = json.Unmarshal([]byte(data), &r); e != nil {
			return nil, e
		}
		if !r.OK {
			return nil, fmt.Errorf("%s", r.Error)
		}
		return r.Result, nil
	}
	return nil, fmt.Errorf("SSH failed")
}
func homeDir() string {
	if h := os.Getenv("LMSTUDIO_HOME"); h != "" {
		return expand(h)
	}
	home, _ := os.UserHomeDir()
	root := filepath.Join(home, ".lmstudio")
	alt := filepath.Join(home, ".cache", "lm-studio")
	if !exists(root) && exists(alt) {
		return alt
	}
	return root
}
func configDir() string {
	return filepath.Join(homeDir(), ".internal", "user-concrete-model-default-config")
}
func configs(s M) (M, error) {
	if s["access"] == "ssh" {
		return remote(s, "configs", nil)
	}
	root := configDir()
	out := M{}
	if _, e := os.Stat(root); os.IsNotExist(e) {
		return out, nil
	}
	e := filepath.WalkDir(root, func(path string, d fs.DirEntry, e error) error {
		if e != nil {
			return e
		}
		if d.Type()&os.ModeSymlink != 0 {
			return fmt.Errorf("linked config path refused: %s", path)
		}
		if d.IsDir() || filepath.Ext(path) != ".json" {
			return nil
		}
		rel, e := filepath.Rel(root, path)
		if e != nil {
			return e
		}
		b, e := os.ReadFile(path)
		if e != nil {
			return e
		}
		out[filepath.ToSlash(rel)] = string(b)
		return nil
	})
	return out, e
}
func writeConfigs(s, writes M) (M, error) {
	for rel, v := range writes {
		if !fs.ValidPath(rel) || !filepath.IsLocal(rel) || strings.ContainsAny(rel, "\\:") || filepath.Ext(rel) != ".json" {
			return nil, fmt.Errorf("unsafe config path: %s", rel)
		}
		if v != nil && !json.Valid([]byte(str(v))) {
			return nil, fmt.Errorf("invalid JSON in %s", rel)
		}
	}
	if s["access"] == "ssh" {
		r, e := remote(s, "write", M{"files": writes})
		return obj(r["configs"]), e
	}
	for rel := range writes {
		path := homeDir()
		for _, part := range strings.Split(".internal/user-concrete-model-default-config/"+rel, "/") {
			path = filepath.Join(path, part)
			info, e := os.Lstat(path)
			if os.IsNotExist(e) {
				break
			}
			if e != nil {
				return nil, e
			}
			if info.Mode()&os.ModeSymlink != 0 {
				return nil, fmt.Errorf("linked config path refused: %s", path)
			}
		}
	}
	for rel, v := range writes {
		path := filepath.Join(configDir(), rel)
		if v == nil {
			if err := os.Remove(path); err != nil && !os.IsNotExist(err) {
				return nil, err
			}
		} else if e := atomicWrite(path, []byte(str(v))); e != nil {
			return nil, e
		}
	}
	return configs(s)
}
