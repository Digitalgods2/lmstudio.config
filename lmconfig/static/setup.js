"use strict";

// Keep the optimizer as the only source of settings. Quick Setup just filters its plan.
function setupEstimate(v) {
  const memory = v.weights_bytes + v.overhead_bytes + (v.kv_fixed || 0) +
    v.proposed_context * v.kv_per_token * (v.kv_quantized ? 34/64 : 1);
  return Number.isFinite(memory) ? memory : null;
}

function setupPlan(library, only = "") {
  const ready = [], skipped = [], unchanged = [];
  const seen = new Set();
  for (const model of library.models) {
    if (!only && !model.variants.length) skipped.push({name:model.display_name, reason:model.note || "No supported files found."});
    for (const v of model.variants) {
      if ((only && only !== v.rel) || seen.has(v.rel)) continue;
      seen.add(v.rel);
      let reason = "";
      if (v.current_text != null) {
        try {
          const file = JSON.parse(v.current_text);
          if (!file || typeof file !== "object" || Array.isArray(file)) throw Error();
        } catch { reason = "We couldn’t read the saved settings."; }
      }
      if (!reason && (v.warnings?.length || !["high","medium"].includes(v.kv_confidence) ||
          !(v.kv_per_token > 0 && v.weights_bytes > 0 && v.proposed_context > 0 && v.budget_bytes > 0))) {
        reason = v.warnings?.[0] || "We couldn’t estimate memory use reliably.";
      }
      if (!reason && (!setupEstimate(v) || setupEstimate(v) > v.budget_bytes)) reason = "May need more memory than your budget allows.";
      if (reason) skipped.push({name:v.concrete, reason});
      else if (!v.changes.length || v.proposed_text === v.current_text) unchanged.push(v);
      else if (v.proposed_text) ready.push(v);
      else skipped.push({name:v.concrete, reason:"No settings to save."});
    }
  }
  return {ready, skipped, unchanged};
}

function setupVerified(plan, receipt, library) {
  const live = new Map(library.models.flatMap(m => m.variants.map(v => [v.rel, v])));
  return plan.ready.filter(v => receipt.written?.includes(v.rel) && !receipt.verify_failed?.includes(v.rel) &&
    live.get(v.rel)?.current_text === v.proposed_text);
}

// Rebuild the comparison from the verified backup without saving settings files in the webview.
function setupFromSnapshot(snap, library) {
  if (!snap || snap.kind !== "apply" || snap.note !== "Quick Setup" || snap.target !== library.target) return null;
  const live = new Map(library.models.flatMap(m => m.variants.map(v => [v.rel,v])));
  const saved = [], tests = new Map();
  for (const file of snap.files) {
    const v = live.get(file.rel);
    if (!v || v.current_text !== file.after || v.changes.length || !setupEstimate(v) ||
        !v.proposed_context || !v.budget_bytes || v.warnings?.length) return null;
    const before = JSON.parse(file.before || "{}"), after = JSON.parse(file.after);
    const changes = [];
    let current_context;
    for (const section of ["load","operation"]) {
      const fields = cfg => new Map((cfg[section]?.fields || []).map(f => [f.key,f.value]));
      const from = fields(before), to = fields(after);
      if (section === "load") current_context = from.get("llm.load.contextLength");
      for (const key of new Set([...from.keys(),...to.keys()])) {
        if (JSON.stringify(from.get(key)) !== JSON.stringify(to.get(key))) {
          changes.push({key,old:from.get(key),new:to.get(key),reason:"Quick Setup"});
        }
      }
    }
    saved.push({...v,current_context,changes});
    const test = v.setup_benchmark;
    if (test?.apply_snapshot_id === snap.id && test.weights_bytes === v.weights_bytes) tests.set(v.rel,test);
  }
  if (!saved.length) return null;
  saved.sort((a,b) => (tests.get(b.rel)?.measured_at || "").localeCompare(tests.get(a.rel)?.measured_at || ""));
  return {host:snap.target, plan:{ready:saved,skipped:[],unchanged:[]}, saved, snapshot:snap.id, tests, active:saved[0]};
}

const quickSetup = (() => {
  const panel = $("#setup-panel"), target = $("#setup-target");
  let running = false, selected = "", result = null, connection = null, revision = 0;
  const btn = (title, fn, glyph, cls="") => h("button", {class:cls, onclick:fn}, glyph && icon(glyph), title);
  const note = text => h("p", {class:"muted"}, text);
  const history = id => btn("View backup", () => {loadHistory.snapshotId = id; openTab("history");}, "history");
  const count = n => n + (n === 1 ? " model" : " models");
  const variants = () => scan?.models.flatMap(m => m.variants) || [];
  target.onclick = () => openTab("connect");
  const location = s => s.access === "ssh" ? s.ssh_target : "This computer";
  const recentKey = () => "quick-setup-last-" + connection;
  function remember(id) {
    try {
      if (id) localStorage.setItem(recentKey(),String(id));
      else localStorage.removeItem(recentKey());
    } catch { /* History still has the backup if web storage is full. */ }
  }

  async function open() {
    if (running) return;
    const id = ++revision;
    try {
      const s = await api("/api/settings");
      if (id !== revision || running) return;
      connection = location(s);
      target.replaceChildren(icon("connect",16), connection);
      if (result) showResult();
      else startPage();
    } catch (e) { if (id === revision) failure(e, false); }
  }

  function startPage(choose = false) {
    const list = variants();
    choose = choose || !!selected;
    if (!list.some(v => v.rel === selected)) selected = "";
    const actions = h("div", {class:"row setup-actions"});
    const go = btn(choose ? "Auto-configure this model" : "Auto-configure my models", () => {
      if (!choose || selected) run(false);
    }, "setup","primary");
    go.disabled = choose && !selected;
    const picker = h("select", {"aria-label":"Models to configure", onchange:e => {
      selected = e.target.value;
      go.disabled = !selected;
    }}, h("option", {value:"",disabled:true}, "Choose a model…"), list.map(v => h("option", {value:v.rel}, v.concrete)));
    picker.value = selected;
    actions.append(go);
    if (choose) actions.append(btn("Cancel", () => { selected = ""; startPage(); }));
    else actions.append(btn("Choose one model", () => list.length ? startPage(true) : run(true)));
    const art = h("div",{class:"setup-art","aria-hidden":"true"}, icon("speed",128),
      h("span",{}, icon("check",26)));
    panel.replaceChildren(h("div",{class:"card setup-hero"},
      h("div",{}, h("div",{class:"setup-kicker"},icon("shield",16),"Automatic backup"),
        h("h3",{}, choose ? "Set up one model" : "Set up your models in one click"),
        note(choose ? "Pick a model below. Your other models will stay as they are." :
          "We’ll check your computer’s memory, back up your settings and save a suitable configuration for each model that fits."),
        choose && picker, actions,
        h("div",{class:"muted small"}, "You can undo the changes. No cloud account or speed test required.")), art),
      h("div",{class:"research-guide"}, [
        ["scan","Check your library","Find downloaded models and skip any with uncertain memory needs."],
        ["settings","Adjust the settings","Set how much text each model can handle at once, based on your memory budget."],
        ["compare","See what changed","Compare the old and new settings, then test reply speed if you like."]
      ].map(([glyph,title,info]) => h("div",{class:"card"},h("div",{class:"symbol"},icon(glyph,22)),h("h3",{},title),note(info)))),
      h("details",{class:"disclosure setup-info"},h("summary",{},icon("file"),"What will Quick Setup change?"),
        note("This updates LM Studio’s settings for each chosen model. It may increase or reduce the text limit, adjust memory use and fill in missing reply settings from the model file. It respects the limits and Draft MTP choices you’ve set in the app."),
        note("The budget is for one model at a time. Quick Setup doesn’t download models or send model names to a research service."),
        btn("Review models manually",()=>openTab("models"),"models")));
    if (choose) picker.focus();
    else {
      const id = Number(localStorage.getItem(recentKey()));
      if (id > 0) panel.append(btn("Review last setup", () => reviewLast(id), "history"));
    }
  }

  async function reviewLast(id) {
    if (running) return;
    running = true;
    activity(1);
    panel.replaceChildren(h("div",{class:"card",role:"status"},"Checking the saved settings against your library…"));
    try {
      const snap = await api("/api/snapshot?id=" + id);
      await rescan();
      result = setupFromSnapshot(snap, scan);
      if (result) showResult();
      else panel.replaceChildren(h("div",{class:"card"},h("h3",{},"The library or recommendations have changed"),
        note("Open History to review your earlier settings. You can start a new setup to get a fresh comparison."),
        h("div",{class:"row"}, history(id),btn("Back to setup",open,"refresh"))));
    } catch (e) { failure(e,false); }
    finally { running = false; activity(-1); }
  }

  function progress(index, message) {
    const steps = ["Scan library","Back up and save","Check results"];
    panel.replaceChildren(h("div",{class:"card setup-progress",role:"status"},
      h("span",{class:"spinner big"}), h("h3",{},message),
      h("div",{class:"setup-steps"},steps.map((label,i) => h("div",{class:i < index ? "good-text" : i === index ? "current" : "muted"},
        i < index ? icon("check",16) : (i+1) + ". ",label))),
      note("Keep this window open. Larger libraries can take a few minutes.")));
  }

  function failure(e, saving, id) {
    panel.replaceChildren(h("div",{class:"card",role:"alert"},
      h("h3",{}, saving ? "We couldn’t confirm all changes" : "Quick Setup paused"),
      note(saving ? "Check History before trying again. A backup is made before writing any files." :
        "No new settings were applied. Check your connection and make sure you have a model downloaded."),
      h("p",{class:"warn-text"},e.message),
      h("div",{class:"row"}, saving && history(id), btn("Check connection",()=>openTab("connect"),"connect"),
        btn("Back to setup",open,"refresh"))));
  }

  async function run(choose) {
    if (running) return;
    running = true;
    activity(1);
    let saving = false, receipt;
    const scope = selected;
    try {
      progress(0,"Checking your models and available memory…");
      await rescan();
      notePutBack(scan);
      if (!scan.host.downloads_mounted) throw Error("Connect the drive containing your models and try again.");
      if (!scan.models.length) throw Error("We didn’t find any models in this library.");
      if (choose) {
        if (!variants().length) throw Error("There are no supported models to choose from.");
        return startPage(true);
      }
      if (scope && !variants().some(v => v.rel === scope)) throw Error("That model is no longer in your library.");
      const plan = setupPlan(scan, scope);
      const host = scan.target;
      const scanId = scan.scan_id;
      if (!plan.ready.length) {
        result = {plan, saved:[], host};
        return showResult();
      }
      if (location(await api("/api/settings")) !== connection || scan.target !== host) {
        throw Error("The connection changed. Start again to use the new computer.");
      }
      progress(1,"Backing up and configuring " + count(plan.ready.length) + "…");
      saving = true;
      receipt = await api("/api/apply",{setup:true,target:host,scan_id:scanId,rels:plan.ready.map(v => v.rel)});
      progress(2,"Reading your settings back to verify the save…");
      await rescan();
      if (scan.target !== host || !receipt.snapshot_id) throw Error("Please check the saved settings in History.");
      const saved = setupVerified(plan,receipt,scan);
      result = {plan, host, saved, snapshot:receipt.snapshot_id, tests:new Map(), active:saved[0]};
      if (saved.length === plan.ready.length) remember(receipt.snapshot_id);
      showResult();
      if ($("#tab-setup").classList.contains("hidden")) status("Quick Setup finished. Open Quick Setup to review the results.");
    } catch (e) {
      if (saving) clearLibrary();
      failure(e, saving, receipt?.snapshot_id);
    } finally { running = false; activity(-1); }
  }

  function skippedList(plan) {
    if (!plan.skipped.length) return null;
    return h("details",{class:"disclosure"},h("summary",{},icon("shield"),count(plan.skipped.length) + " left for review"),
      plan.skipped.map(item => h("p",{},h("strong",{},item.name), " · ", item.reason)),
      btn("Review in Models",()=>openTab("models"),"models"));
  }

  function showResult() {
    const {plan, saved, snapshot, host, active} = result;
    const failed = plan.ready.filter(v => !saved.includes(v));
    const live = new Map(variants().map(v => [v.rel,v.current_text]));
    const stale = scan?.target !== host || saved.some(v => live.get(v.rel) !== v.proposed_text);
    const again = btn("Back to setup",()=>{ result = null; selected = ""; open(); },"refresh");
    const heading = failed.length ? "Some changes couldn’t be verified" : stale ? "Earlier setup" : saved.length ?
      count(saved.length) + " saved and verified" : plan.skipped.length ? "No changes made" : "You’re already set up";
    const info = failed.length ? "Review the backup in History before trying again." : stale ?
      "Your library has changed since this setup. These results describe the earlier save." : saved.length ?
      "Reload the updated models in LM Studio to use the new settings." : plan.skipped.length ?
      "We left uncertain settings alone. See the details below." : "Your settings already match the recommendations.";
    const caution = failed.length || stale || (!saved.length && plan.skipped.length);
    panel.replaceChildren(h("div",{class:"card setup-receipt" + (caution ? " caution" : ""),role:"status"},
      icon(caution ? "file" : "check",25),
      h("div",{},h("h3",{},heading),h("div",{}, info)),
      snapshot && !stale && btn("Undo this setup",undo,"history")),
      ...(failed.length ? [h("p",{class:"warn-text"},"Unverified · " + failed.map(v => v.concrete).join(", "))] : []),
      h("div",{class:"setup-tally muted small"}, [host, snapshot && "Backup #" + snapshot,
        plan.unchanged.length && count(plan.unchanged.length) + " already set up",
        plan.skipped.length && plan.skipped.length + " skipped"].filter(Boolean).join(" · ")));
    if (active) {
      const picker = h("select", {"aria-label":"Model to compare",title:active.concrete, onchange:e=>{
        result.active = saved.find(v => v.rel === e.target.value);
        showResult();
        panel.querySelector("select").focus({preventScroll:true});
      }}, saved.map(v => h("option",{value:v.rel},(result.tests.has(v.rel) ? "Tested · " : "") + v.concrete)));
      picker.value = active.rel;
      const box = h("div",{class:"card setup-comparison"},
        h("div",{class:"section-head"}, h("h3",{},"Before and after"), saved.length > 1 ? picker : h("strong",{},active.concrete)),
        capacity(active), h("details",{class:"model-detail"},h("summary",{},"See exact changes"),
          h("table",{},h("thead",{},h("tr",{},["Setting","Before","After","Why"].map(t=>h("th",{},t)))),h("tbody",{},active.changes.map(modelSetting)))));
      panel.append(box);
      if (!stale) panel.append(speedCard(active));
    }
    const skipped = skippedList(plan);
    if (skipped) panel.append(skipped);
    panel.append(h("div",{class:"row setup-end"},again, snapshot && history(snapshot)));
  }

  function capacity(v) {
    const trial = result.tests.get(v.rel);
    const measured = trial?.before.loaded_context > 0 && trial?.after.loaded_context > 0;
    const a = measured ? trial.before.loaded_context : v.current_context;
    const b = measured ? trial.after.loaded_context : v.proposed_context;
    const known = Number.isFinite(a) && a > 0;
    const percent = known ? Math.abs((b-a)/a*100) : null;
    const change = !known ? "LM Studio chose the previous limit. Compare speed to check the loaded limits." : a === b ? "Text limit unchanged" :
      (percent < .1 ? "Under 0.1" : percent.toLocaleString(undefined,{maximumFractionDigits:1})) + "% " + (b>a ? "more room for text" : "less room for text");
    const line = (name,value) => {
      const fill = h("span");
      fill.style.width = value ? 100 * value / Math.max(known ? a : 0,b) + "%" : "0";
      return h("div",{class:"speed-row"},name,h("div",{class:"speed-track","aria-hidden":"true"},fill),
        h("b",{}, value ? value.toLocaleString() : "Default"));
    };
    const meter = h("meter",{min:0,max:v.budget_bytes,value:setupEstimate(v),"aria-label":"Estimated share of memory budget"});
    return h("div",{class:"setup-facts"},
      h("div",{},h("strong",{},measured ? "Text limit during the test" : "Text limit in tokens"),
        h("div",{class:"small muted"},"Tokens are pieces of text, such as words or parts of words."),
        h("div",{class:"speed-group"},line("Before",known ? a : null),line("After",b)),
        h("div",{class:"small " + (known && b>a ? "good-text" : "muted")},change)),
      h("div",{},h("strong",{},"Estimated memory at the new limit"),meter,
        h("div",{},h("strong",{},gib(setupEstimate(v)))," of ",gib(v.budget_bytes)," budget"),
        h("div",{class:"small muted"},"For this model running on its own.")));
  }

  function speedCard(v) {
    const trial = result.tests.get(v.rel);
    const box = h("div",{class:"card setup-speed"});
    const action = btn(trial ? "Test again" : "Compare speed", async () => {
      if (running) return;
      running = true;
      panel.inert = true;
      activity(1);
      action.replaceChildren(h("span",{class:"spinner"}),"Testing…");
      message.textContent = "Testing both versions. Follow progress or stop in Tasks.";
      try {
        if (!(await api("/api/sdk")).installed) throw Error("Install the LM Studio SDK from Models to test speed.");
        const r = await runJob("/api/compare",{rel:v.rel,setup_snapshot:result.snapshot});
        if (!r.restored || r.apply_snapshot_id !== result.snapshot || r.rel !== v.rel) throw Error("Check the saved settings in History.");
        result.tests.set(v.rel,r);
        showResult();
      } catch (e) {
        try {
          await rescan();
          if (scan.target !== result.host || !variants().some(x => x.rel === v.rel && x.current_text === v.proposed_text)) {
            throw Error("Your settings changed.");
          }
          message.className = "warn-text";
          message.textContent = e.message === "Stopped." ? "Test stopped. Your saved settings are in place." :
            "Your settings are saved. The speed test couldn’t finish. " + e.message;
          action.replaceChildren("Try again");
        } catch (check) {
          const id = result.snapshot;
          result = null;
          failure(check,true,id);
        }
      } finally { panel.inert = false; running=false; activity(-1); }
    },"speed","primary");
    const message = note(trial ? "Test complete. Your saved settings are back in place. Results and sample replies stay on this computer." :
      "This loads the model twice and temporarily switches between the old and saved settings. Keep the app open and leave this model idle until the test finishes. Results and sample replies stay on this computer.");
    box.append(h("div",{class:"section-head"},h("h3",{},"Reply speed"), action));
    if (trial) {
      if (trial.measured_at) box.append(h("div",{class:"small muted"}, "Tested " + new Date(trial.measured_at).toLocaleString()));
      box.append(researchChart(trial,true),researchTestDetails(trial));
    } else box.append(note("See how quickly the same prompt gets a reply with each setup."));
    message.classList.add("small");
    box.append(message);
    return box;
  }

  async function undo() {
    if (running) return;
    const id = result.snapshot;
    const scope = result.plan.ready.length === 1 ? "this model" : "all " + count(result.plan.ready.length);
    if (!await ask("Restore the settings for " + scope + " from backup #" + id + "? Your current settings will also be backed up.", "Undo setup","Cancel")) return;
    running = true;
    activity(1);
    panel.inert = true;
    try {
      const r = await api("/api/restore",{snapshot_id:id,setup:true});
      if (r.verify_failed?.length) throw Error("We couldn’t verify the restore. Check History.");
      await rescan();
      remember(null);
      result = null;
      selected = "";
      panel.replaceChildren(h("div",{class:"card setup-receipt",role:"status"},icon("check",24),
        h("div",{},h("h3",{},"Previous settings restored"),"Reload the models in LM Studio to use them.")),
        btn("Back to setup", open, "refresh"));
    } catch(e) {
      panel.prepend(h("p",{class:"notice-line warn-text",role:"alert"},"Couldn’t confirm the restore. " + e.message));
    } finally { panel.inert=false; running=false; activity(-1); }
  }
  document.addEventListener("library-cleared", () => { if (!running) { result=null; selected=""; } });
  return {open};
})();
quickSetup.open();
