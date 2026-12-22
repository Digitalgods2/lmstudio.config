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
	step := "page start"
	runtime.EventsOn(ctx, "ui-step", func(v ...interface{}) { step = str(v[0]) })
	runtime.EventsOnce(ctx, "ui-result", func(v ...interface{}) { done <- str(v[0]) })
	runtime.WindowExecJS(ctx, `(async()=>{
 try{
 const step = (s) => window.runtime.EventsEmit('ui-step', s);
 step('script');
 await loadSettings();
 step('settings');
 await rescan();
 step('scan');
 document.querySelector('#models input[type=checkbox]').checked = true;
 updateApply();
 document.querySelector('#apply').click();
 step('apply asked');
 document.querySelector('dialog.ask .primary').click();
 let kind = '';
 for (let i = 0; i < 15 && kind !== 'apply'; i++) {
   await new Promise(r => setTimeout(r, 300));
   kind = (await api('/api/history')).snapshots[0].kind;
 }
 if (kind !== 'apply') throw new Error('Apply did not run after OK: ' + document.querySelector('#status').textContent);
 step('applied');
 for (let i = 0; i < 15 && document.querySelector('#scan').disabled; i++) await new Promise(r => setTimeout(r, 300));
 await loadHistory();
 step('apply done');
 await loadTesting();
 step('testing');
 await loadReports();
 for(const selector of ['#models .variant','#testing .card','#reports .card','#history .card','html[data-theme="midnight"]']){
 if(!document.querySelector(selector))throw new Error(selector+' missing '+document.body.textContent.slice(-800));
 }
 const prior = simpleMode;
 document.querySelector('#simple-mode').click();
 if (!document.querySelector('#simple-card')) throw new Error('Missing model report card');
 const original = Object.values(reportData.models)[0];
 for (const [i, rate] of [40, 80].entries()) {
   const rel = 'example/sample'+i+'.json';
   reportData.models[rel] = {...original,rel,model_key:'sample'+i};
   reportData.results.push({rel,test:'speed',status:'ok',created_at:new Date().toISOString(),
     result:{context:16384,tokens_per_second:rate}});
 }
 renderReports();
 document.querySelector('.sr-tile button').click();
 if (!document.querySelector('.sr-find').textContent.includes('sample1')) throw new Error('Unexpected speed leader');
 document.querySelector('.sr-table button').click();
 if (document.querySelector('#simple-card select').value !== 'example/sample1.json') throw new Error('Wrong report card');
 document.querySelectorAll('.sr-tile button')[2].click();
 const size = document.querySelector('[aria-label="Document length"]');
 size.value = '262144';
 size.dispatchEvent(new Event('change'));
 if (documentSize !== 262144 || !document.querySelector('.sr-find').textContent.includes('More testing')) throw new Error('Missing document state');
 document.querySelector('.sr-options input').click();
 if (document.querySelectorAll('.sr-table tbody tr').length !== 2) throw new Error('Model filter failed');
 document.querySelector('#advanced-mode').click();
 if (!REPORT_INDEX.every(([id]) => document.getElementById('report-'+id))) throw new Error('Missing advanced chart');
 reportMode(prior);
 window.runtime.EventsEmit('ui-result','PASS');
 }catch(e){window.runtime.EventsEmit('ui-result',String(e)+' '+e.stack)}
 })()`)
	go func() {
		var message string
		select {
		case message = <-done:
		case <-time.After(60 * time.Second):
			message = "timeout after " + step
		}
		exe, _ := os.Executable()
		os.WriteFile(filepath.Join(filepath.Dir(exe), "ui-check.txt"), []byte(message), 0600)
		runtime.Quit(ctx)
	}()
}
