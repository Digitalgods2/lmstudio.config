//go:build uicheck

package main

import (
	"context"
	"github.com/wailsapp/wails/v2/pkg/runtime"
	"os"
	"path/filepath"
	"time"
)

var testRoot string

func cleanupUI() {
	if testRoot != "" {
		os.RemoveAll(testRoot)
	}
}

// Only linked by the UI integration build. Never probe a user's real library.
func init() {
	root, e := os.MkdirTemp("", "lmconfig-ui-")
	if e != nil {
		panic(e)
	}
	testRoot = root
	os.Setenv("LMCONFIG_DATA_DIR", root)
	home := filepath.Join(root, "home")
	os.Setenv("LMSTUDIO_HOME", home)
	os.Setenv("PATH", root)
	dir := filepath.Join(home, "models", "example", "tiny")
	if e = atomicWrite(filepath.Join(dir, "config.json"), encode(M{"head_dim": 128, "num_hidden_layers": 16, "num_attention_heads": 4})); e != nil {
		panic(e)
	}
	if e = atomicWrite(filepath.Join(dir, "test.safetensors"), []byte("fake")); e != nil {
		panic(e)
	}
	if e = atomicWrite(filepath.Join(root, "settings.json"), encode(M{"memory_budget_gb": 8, "theme": "midnight"})); e != nil {
		panic(e)
	}
}
func uiCheck(ctx context.Context) {
	done := make(chan string, 1)
	runtime.EventsOnce(ctx, "ui-result", func(v ...interface{}) { done <- str(v[0]) })
	runtime.WindowExecJS(ctx, `(async()=>{
 try{
 await loadSettings();
 await rescan();
 await loadHistory();
 await loadTesting();
 await loadReports();
 for(const selector of ['#models .variant','#testing .card','#reports .card','#history .card','html[data-theme="midnight"]']){
 if(!document.querySelector(selector))throw new Error(selector+' missing '+document.body.textContent.slice(-800));
 }
 window.runtime.EventsEmit('ui-result','PASS');
 }catch(e){window.runtime.EventsEmit('ui-result',String(e)+' '+e.stack)}
 })()`)
	go func() {
		var message string
		select {
		case message = <-done:
		case <-time.After(60 * time.Second):
			message = "timeout"
		}
		exe, _ := os.Executable()
		os.WriteFile(filepath.Join(filepath.Dir(exe), "ui-check.txt"), []byte(message), 0600)
		runtime.Quit(ctx)
	}()
}
