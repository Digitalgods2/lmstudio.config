package main

import (
	"context"
	"embed"
	"github.com/wailsapp/wails/v2"
	"github.com/wailsapp/wails/v2/pkg/options"
	"github.com/wailsapp/wails/v2/pkg/options/assetserver"
	"github.com/wailsapp/wails/v2/pkg/runtime"
	"io/fs"
	"log"
	"os"
	"path/filepath"
)

//go:embed lmconfig/static
var assets embed.FS

func dataDirectory() (string, error) {
	if p := os.Getenv("LMCONFIG_DATA_DIR"); p != "" {
		return filepath.Abs(p)
	}
	exe, err := os.Executable()
	if err != nil {
		return "", err
	}
	dir := filepath.Dir(exe)
	// Reuse the source checkout's data when running build/bin/LMStudioConfig.
	if filepath.Base(dir) == "bin" && filepath.Base(filepath.Dir(dir)) == "build" {
		root := filepath.Dir(filepath.Dir(dir))
		if _, err := os.Stat(filepath.Join(root, "wails.json")); err == nil {
			return filepath.Join(root, "data"), nil
		}
	}
	if p := filepath.Join(dir, "data"); exists(filepath.Join(p, "lmconfig.db")) || exists(filepath.Join(p, "settings.json")) {
		return p, nil
	}
	home, err := os.UserConfigDir()
	return filepath.Join(home, "LMStudioConfig"), err
}
func exists(path string) bool { _, e := os.Stat(path); return e == nil }
func main() {
	defer cleanupUI()
	dir, err := dataDirectory()
	if err != nil {
		log.Fatal(err)
	}
	app, err := openDesktop(dir)
	if err != nil {
		log.Fatal(err)
	}
	defer app.close()
	if len(os.Args) == 2 && os.Args[1] == "--self-test" {
		if err := app.selfTest(); err != nil {
			log.Fatal(err)
		}
		return
	}
	ui, _ := fs.Sub(assets, "lmconfig/static")
	var window context.Context
	err = wails.Run(&options.App{Title: "lmstudio.config", Width: 1360, Height: 900, MinWidth: 820, MinHeight: 600,
		BackgroundColour: options.NewRGB(26, 29, 35), AssetServer: &assetserver.Options{Assets: ui},
		OnStartup:  func(ctx context.Context) { window = ctx; app.window = ctx },
		OnDomReady: uiCheck,
		SingleInstanceLock: &options.SingleInstanceLock{UniqueId: "a1594cb1-b221-41ac-948e-f3c3bfc64fc5", OnSecondInstanceLaunch: func(options.SecondInstanceData) {
			if window != nil {
				runtime.WindowUnminimise(window)
				runtime.WindowShow(window)
			}
		}},
		OnBeforeClose: func(ctx context.Context) bool {
			if app.leaving.Load() {
				return false
			}
			if !app.mu.TryLock() {
				return true
			}
			defer app.mu.Unlock()
			if app.busy() {
				runtime.MessageDialog(ctx, runtime.MessageDialogOptions{Title: "Work in progress", Message: "Stop the active jobs in the Jobs panel or let them finish before closing.", Type: runtime.InfoDialog})
				return true
			}
			return false
		},
		Bind: []interface{}{app}})
	if err != nil {
		log.Print(err)
	}
}
