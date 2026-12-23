package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
)

type worker struct {
	cmd    *exec.Cmd
	in     io.WriteCloser
	out    *bufio.Reader
	stderr bytes.Buffer
}

func (w *worker) stop() {
	if w.cmd != nil {
		w.in.Close()
		w.cmd.Wait()
		w.cmd = nil
	}
}
func (w *worker) start(dir string) error {
	python, script, err := sdkPaths(dir)
	if err != nil {
		return err
	}
	w.stderr.Reset()
	cmd := exec.Command(python, "-B", "-X", "utf8", script, dir)
	cmd.Dir = filepath.Dir(script)
	cmd.Stderr = &w.stderr
	hide(cmd)
	if w.in, err = cmd.StdinPipe(); err != nil {
		return err
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		return err
	}
	w.out = bufio.NewReader(out)
	if err = cmd.Start(); err != nil {
		return err
	}
	w.cmd = cmd
	return nil
}
func (a *Desktop) sdk(path string, args any) (M, error) {
	w := &a.worker
	if w.cmd == nil {
		if path == "/api/jobs" {
			return M{"jobs": []M{}}, nil
		}
		if err := w.start(a.dir); err != nil {
			return nil, err
		}
	}
	req := M{"path": path, "args": args}
	switch path {
	case "/api/research", "/api/research/trial", "/api/research/preview", "/api/tests", "/api/tests/run", "/api/compare", "/api/benchmark", "/api/benchmark/mtp", "/api/benchmark/draft":
		req["plan"] = a.plan
	}
	if err := json.NewEncoder(w.in).Encode(req); err != nil {
		w.stop()
		return nil, err
	}
	line, err := w.out.ReadBytes('\n')
	if err != nil {
		w.stop()
		return nil, fmt.Errorf("SDK worker stopped: %v %s", err, w.stderr.String())
	}
	var reply struct {
		Data  M
		Error string
	}
	if err = json.Unmarshal(line, &reply); err != nil {
		return nil, err
	}
	if reply.Error != "" {
		return nil, fmt.Errorf("%s", reply.Error)
	}
	return reply.Data, nil
}
func (a *Desktop) busy() bool {
	r, err := a.sdk("/api/jobs", nil)
	if err != nil {
		return a.worker.cmd != nil // a worker that crashed was cleared, and its jobs ended with it
	}
	for _, j := range list(r["jobs"]) {
		s := obj(j)["status"]
		if s == "queued" || s == "running" {
			return true
		}
	}
	return false
}
func (a *Desktop) selfTest() error {
	s, err := a.sdk("/api/sdk", nil)
	if err != nil {
		return err
	}
	if s["installed"] != true {
		return fmt.Errorf("SDK unavailable")
	}
	_, err = a.history(0)
	if err != nil {
		return err
	}
	return os.WriteFile(filepath.Join(a.dir, "self-test.json"), encode(s), 0600)
}
