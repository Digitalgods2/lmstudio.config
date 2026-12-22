//go:build rehearse

package main

import (
	"context"
	"os"
	"path/filepath"

	"github.com/wailsapp/wails/v2/pkg/runtime"
)

// Only linked into the older copy used to rehearse an update: it clicks through the update
// by itself and notes what the window said in rehearsal.txt in the data folder.
func init() {
	uiCheck = func(ctx context.Context) {
		dir, _ := dataDirectory()
		runtime.EventsOn(ctx, "rehearsal", func(v ...interface{}) {
			f, _ := os.OpenFile(filepath.Join(dir, "rehearsal.txt"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
			f.WriteString(str(v[0]) + "\n")
			f.Close()
		})
		runtime.WindowExecJS(ctx, `(async()=>{
 const say = (s) => window.runtime.EventsEmit('rehearsal', s);
 const find = async (s) => { for (let i = 0; i < 40; i++) { const e = document.querySelector(s); if (e) return e; await new Promise(r => setTimeout(r, 500)); } throw new Error('missing ' + s); };
 try {
   const banner = await find('#update-banner:not(.hidden)');
   say('version ' + document.querySelector('#app-version').textContent);
   say('banner: ' + banner.innerText.replace(/\s+/g, ' '));
   banner.querySelector('.primary').click();
   const box = await find('dialog.ask');
   say('asks: ' + box.innerText.replace(/\s+/g, ' '));
   new MutationObserver(() => say('status: ' + document.querySelector('#status').textContent)).observe(document.querySelector('#status'), { childList: true, attributes: true });
   box.querySelector('.primary').click();
 } catch (e) { say('FAILED ' + e); }
})()`)
	}
}
