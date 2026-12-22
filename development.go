//go:build !bundled || !(windows || darwin)

package main

import (
	"fmt"
	"os"
	"path/filepath"
	"runtime"
)

func sdkPaths(dir string) (string, string, error) {
	root, _ := os.Getwd()
	if !exists(filepath.Join(root, "tools", "sdk_worker.py")) {
		exe, _ := os.Executable()
		root = filepath.Clean(filepath.Join(filepath.Dir(exe), "../.."))
	}
	py := filepath.Join(root, ".venv", "bin", "python")
	if runtime.GOOS == "windows" {
		py = filepath.Join(root, ".venv", "Scripts", "python.exe")
	}
	if !exists(py) {
		return "", "", fmt.Errorf("SDK environment missing. See README for build instructions")
	}
	return py, filepath.Join(root, "tools", "sdk_worker.py"), nil
}
