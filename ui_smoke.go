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
 await quickSetup.open();
 const setupWait = async (text) => {
   for (let i=0; i<60; i++) {
     if (document.querySelector('#setup-panel').textContent.includes(text)) return;
     await new Promise(r => setTimeout(r,100));
   }
   throw new Error('Quick Setup: '+document.querySelector('#setup-panel').textContent);
 };
 document.querySelector('#setup-panel .primary').click();
 await setupWait('saved and verified');
 if (!scan.models[0].variants[0].current_text) throw new Error('Auto-configuration did not save');
 document.querySelector('#setup-panel .setup-receipt button').click();
 document.querySelector('dialog.ask .primary').click();
 await setupWait('Previous settings restored');
 if (scan.models[0].variants[0].current_text) throw new Error('Quick Setup undo failed');
 step('quick setup');
 openTab('models');
 await rescan();
 step('scan');
 await researchTab();
 if (!document.querySelector('#research-form select') || !document.querySelector('#research-results p')) {
   throw new Error('Research form or history unavailable: '+document.querySelector('#research-status').textContent);
 }
 const variant = scan.models[0].variants[0];
 const source = {kind:'File defaults',values:{temperature:1,top_p:0.95,top_k:64},url:'https://huggingface.co/example/tiny/blob/main/generation_config.json'};
 const report = {id:1,repo:'example/tiny',size:variant.weights_bytes,docs:[source,source],notes:[],warnings:[],date:new Date().toISOString()};
 const preview = {changes:{temperature:{before:null,after:1}}};
 report.trial = {target:scan.target,changes:preview.changes,measured_at:report.date,
   inputs:researchSettings(report,variant).inputs,
   before:{tokens_per_second:10,time_to_first_token_s:2},
   after:{tokens_per_second:12,time_to_first_token_s:1.5}};
 const panel = document.querySelector('#research-results');
 renderResearchReport(panel, report, variant, null, () => {}, false);
 if (panel.querySelectorAll('tbody tr').length !== 3 || panel.querySelectorAll('input:checked').length !== 1 ||
     !panel.textContent.includes('20% faster') || !panel.textContent.includes('25% less wait')) throw new Error('Research comparison mismatch');
 panel.querySelector('input:checked').click();
 if (!panel.querySelector('.trial-actions button').disabled) throw new Error('Empty selection should not run');
 const decision = researchDialog(variant, preview, source, report.trial, false);
 document.querySelector('dialog.review-dialog .bar button').click();
 if (await decision) throw new Error('Keep current settings should not save');
 step('research');
 if (!document.querySelector('#apply').disabled) throw new Error('Bulk changes must be opt-in');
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
 for (let i = 0; i < 15 && document.querySelector('#apply').classList.contains('working'); i++) await new Promise(r => setTimeout(r, 300));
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
