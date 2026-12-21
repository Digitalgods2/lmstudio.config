//go:build bundled && windows

package main

import (
	"archive/zip"
	"bytes"
	"crypto/sha256"
	_ "embed"
	"fmt"
	"io"
	"os"
	"path/filepath"
)

//go:embed worker.zip
var archive []byte

func sdkPaths(dir string) (string, string, error) {
	// Use a fresh private directory for each SDK version, outside the history folder.
	cache, err := os.UserCacheDir()
	if err != nil {
		return "", "", err
	}
	if os.Getenv("LMCONFIG_DATA_DIR") != "" {
		cache = dir
	}
	root := filepath.Join(cache, "LMStudioConfig", fmt.Sprintf("sdk-%x", sha256.Sum256(archive)))
	if !exists(filepath.Join(root, "sdk_worker.py")) {
		if err = unpack(root); err != nil {
			return "", "", err
		}
	}
	return filepath.Join(root, "python.exe"), filepath.Join(root, "sdk_worker.py"), nil
}
func unpack(root string) error {
	parent := filepath.Dir(root)
	if err := os.MkdirAll(parent, 0700); err != nil {
		return err
	}
	tmp, err := os.MkdirTemp(parent, ".sdk-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(tmp)
	z, err := zip.NewReader(bytes.NewReader(archive), int64(len(archive)))
	if err != nil {
		return err
	}
	for _, f := range z.File {
		if !filepath.IsLocal(f.Name) {
			return fmt.Errorf("invalid SDK path")
		}
		path := filepath.Join(tmp, f.Name)
		if err = os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			return err
		}
		in, err := f.Open()
		if err != nil {
			return err
		}
		data, err := io.ReadAll(in)
		in.Close()
		if err != nil {
			return err
		}
		if err = os.WriteFile(path, data, 0600); err != nil {
			return err
		}
	}
	return os.Rename(tmp, root)
}
