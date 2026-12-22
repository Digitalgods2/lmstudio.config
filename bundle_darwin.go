//go:build bundled && darwin

package main

import (
	"fmt"
	"os"
	"path/filepath"
)

// The Mac app carries its Python and SDK in Contents/Resources/sdk, signed with the rest of the app.
func sdkPaths(string) (string, string, error) {
	exe, err := os.Executable()
	if err != nil {
		return "", "", err
	}
	root := filepath.Join(filepath.Dir(filepath.Dir(exe)), "Resources", "sdk")
	if !exists(filepath.Join(root, "sdk_worker.py")) {
		return "", "", fmt.Errorf("the app is incomplete, so download it again")
	}
	return filepath.Join(root, "python", "bin", "python3"), filepath.Join(root, "sdk_worker.py"), nil
}
