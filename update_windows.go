package main

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
)

// installedAt is the installed copy's folder, or "" for a copy that can't update itself.
func installedAt() string {
	exe, err := os.Executable()
	if err != nil || !exists(filepath.Join(filepath.Dir(exe), "unins000.exe")) {
		return ""
	}
	return filepath.Dir(exe)
}
func prepareInstall(file, _, _ string) (func() error, error) {
	return func() error {
		c := exec.Command(file, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", fmt.Sprintf("/waitpid=%d", os.Getpid()))
		c.SysProcAttr = &syscall.SysProcAttr{CreationFlags: 0x8} // DETACHED_PROCESS
		return c.Start()
	}, nil
}
