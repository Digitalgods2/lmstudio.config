"use strict";
const TOKEN = document.querySelector('meta[name="lmconfig-token"]').content;
const $ = (s) => document.querySelector(s);
const GIB = 1024 ** 3;

// Build DOM nodes without innerHTML: model names and file contents come from another machine.
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  return el;
}

async function api(path, body) {
  if (TOKEN === "__LMCONFIG_TOKEN__") {
    try {
      return await window.go.main.Desktop.Request(path, JSON.stringify(body ?? null));
    } catch (err) {
      throw new Error(err.message || String(err));
    }
  }
  const opts = { headers: { "X-LMConfig-Token": TOKEN } };
  if (body !== undefined) {
    opts.method = "POST";
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const r = await fetch(path, opts);
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || r.statusText);
  return data;
}

function status(msg, cls) { const s = $("#status"); s.textContent = msg || ""; s.className = cls || "muted"; }
// Work in progress: a spinner and elapsed time on the button, and a spinner in the header
// for as long as anything is running.
let running = 0;
function activity(delta) {
  running += delta;
  $("#activity").classList.toggle("hidden", running === 0);
  document.querySelector("main").setAttribute("aria-busy", running > 0 ? "true" : "false");
}
async function busy(btn, label, fn) {
  const old = btn.textContent;
  const text = document.createTextNode(label);
  const started = Date.now();
  const tick = setInterval(() => {
    const s = Math.round((Date.now() - started) / 1000);
    if (s >= 2) text.textContent = `${label} ${s}s`;
  }, 1000);
  btn.disabled = true;
  btn.classList.add("working");
  btn.replaceChildren(h("span", { class: "spinner", "aria-hidden": "true" }), text);
  activity(+1);
  status(label);  // the task may replace this with something more specific
  try { return await fn(); }
  catch (e) { status(e.message, "bad-text"); }
  finally {
    clearInterval(tick);
    activity(-1);
    if ($("#status").textContent === label) status("");
    btn.classList.remove("working");
    btn.disabled = false;
    btn.textContent = old;
  }
}
const gib = (n) => n == null ? "?" : (n / GIB).toFixed(1) + " GiB";
const tok = (n) => n == null ? "default" : n >= 1024 ? (n / 1024).toLocaleString() + "K" : String(n);
const show = (v) => v === undefined || v === null ? "(not set)" : typeof v === "object" ? JSON.stringify(v) : String(v);
// The app's own yes/no box: confirm() doesn't work in the Mac desktop window.
function ask(message) {
  return new Promise((done) => {
    const answer = (yes) => { box.remove(); done(yes); };
    const box = h("dialog", { class: "ask", oncancel: () => answer(false) }, h("p", {}, message),
      h("div", { class: "bar" }, h("button", { class: "primary", onclick: () => answer(true) }, "OK"), h("button", { onclick: () => answer(false) }, "Cancel")));
    document.body.append(box);
    box.showModal();
  });
}
function viewText(title, text) { $("#viewer-text").textContent = title + "\n\n" + (text ?? "(file did not exist)"); $("#viewer").showModal(); }

// ---------------------------------------------------------------- tabs
document.querySelectorAll("nav button").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll("nav button").forEach((x) => x.classList.toggle("active", x === b));
  document.querySelectorAll("main > section").forEach((s) => s.classList.toggle("hidden", s.id !== "tab-" + b.dataset.tab));
  if (b.dataset.tab === "history") loadHistory();
  if (b.dataset.tab === "settings") loadSettings();
  if (b.dataset.tab === "testing") loadTesting();
  if (b.dataset.tab === "reports") loadReports();
}));
const openTab = (name) => document.querySelector(`nav button[data-tab="${name}"]`).click();

// ---------------------------------------------------------------- background tasks
// Long tasks run on the server, one at a time. This panel shows each one's stage, a progress
// bar and the time left, and picks them up again when the page is reopened.
const jobWaiters = new Map();  // job id -> { resolve, reject } for tasks this page is waiting on
const dismissedJobs = new Set(JSON.parse(localStorage.getItem("lmconfig-dismissed-jobs") || "[]"));
let jobsTimer = null, jobsMin = false, lastJobs = [];
const isActive = (j) => j.status === "queued" || j.status === "running";
const jobKey = (j) => j.id + "@" + j.created_at;
const jobPct = (j) => j.total ? Math.min(j.status === "done" ? 100 : 99, Math.floor((100 * j.step) / j.total)) : null;
function dur(s) {
  if (s == null) return "";
  s = Math.round(s);
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, "0")} s`;
  return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
}

async function pollJobs() {
  clearTimeout(jobsTimer);
  try { lastJobs = (await api("/api/jobs")).jobs; } catch (e) { /* the app may be restarting: keep the last view */ }
  for (const j of lastJobs) {
    const w = jobWaiters.get(j.id);
    if (!w || isActive(j)) continue;
    jobWaiters.delete(j.id);
    if (j.status === "done") api("/api/job?id=" + j.id).then((full) => w.resolve(full.result), w.reject);
    else w.reject(new Error(j.status === "cancelled" ? "Stopped." : j.error || "Failed."));
  }
  renderJobs();
  jobsTimer = setTimeout(pollJobs, lastJobs.some(isActive) || jobWaiters.size ? 1000 : 10000);
}

// Start a long task and wait for its result; the panel shows its progress meanwhile.
async function runJob(path, body) {
  const r = await api(path, body);
  const done = new Promise((resolve, reject) => jobWaiters.set(r.job.id, { resolve, reject }));
  pollJobs();
  return done;
}

function renderJobs() {
  const box = $("#jobs");
  const active = lastJobs.filter(isActive);
  const finished = lastJobs.filter((j) => !isActive(j) && !dismissedJobs.has(jobKey(j))).slice(0, 4);
  const running = active.find((j) => j.status === "running");
  const pct = running ? jobPct(running) : null;
  document.title = running ? `${pct != null ? pct + "% · " : ""}${running.kind === "tests" ? "Testing" : "Working"} · lmstudio.config` : "lmstudio.config";
  box.classList.toggle("hidden", !active.length && !finished.length);
  box.classList.toggle("min", jobsMin);
  if (!active.length && !finished.length) return;
  const label = active.length ? `${active.length === 1 ? "1 task" : active.length + " tasks"} in progress` + (jobsMin && pct != null ? ` · ${pct}%` : "") : "Background tasks";
  box.replaceChildren(...[
    h("div", { class: "jobs-head" }, running ? h("span", { class: "spinner big", "aria-hidden": "true" }) : null, h("span", { class: "grow" }, label),
      h("button", { title: jobsMin ? "Show the progress details." : "Shrink this panel to one line. The tasks keep running.", onclick: () => { jobsMin = !jobsMin; renderJobs(); } }, jobsMin ? "Show" : "Hide")),
    ...active.map(jobCard), ...finished.map(jobCard),
    active.length ? h("p", { class: "jobs-note" }, "You can use other tabs. Keep the app open until the job finishes.") : null].filter(Boolean));
}

function jobCard(j) {
  const pct = jobPct(j);
  const card = h("div", { class: "job" }, h("div", { class: "job-title" }, j.title));
  if (isActive(j)) {
    const bar = h("span");
    if (pct != null) bar.style.width = Math.max(2, pct) + "%";
    card.append(
      h("div", { class: "job-stage" }, j.status === "queued" ? "Queued: starts when the task above finishes." : j.stage),
      h("div", { class: "progress" + (pct == null || j.status === "queued" ? " indeterminate" : ""), role: "progressbar", "aria-label": j.title, "aria-valuemin": 0, "aria-valuemax": 100, "aria-valuenow": pct ?? false }, bar),
      h("div", { class: "job-meta" },
        pct != null && j.status === "running" ? h("b", {}, pct + "%") : null,
        j.elapsed_s != null ? h("span", {}, dur(j.elapsed_s) + " so far") : null,
        j.eta_s != null ? h("span", { title: "Estimated from the steps done so far (or from measured speeds before the first step finishes)." }, "about " + dur(j.eta_s) + " left") : null,
        h("button", { title: "Stop this task. The test copy of the model is unloaded, any settings file it swapped is put back, and results so far are kept.", disabled: j.cancel_requested, onclick: (e) => stopJob(e.target, j) }, j.cancel_requested ? "Stopping…" : "Stop")));
  } else {
    const text = { done: "✓ Finished", failed: "✗ Failed", cancelled: "■ Stopped" }[j.status] + (j.error ? ": " + j.error : "");
    card.append(h("div", { class: "job-stage " + (j.status === "done" ? "good-text" : j.status === "failed" ? "bad-text" : "muted") }, text),
      h("div", { class: "job-meta" }, j.finished_at ? h("span", {}, new Date(j.finished_at).toLocaleString()) : null,
        j.kind === "tests" ? h("button", { title: "See the charts for these results.", onclick: () => openTab("reports") }, "Open reports") : null,
        h("button", { title: "Remove this from the panel.", onclick: () => { dismissedJobs.add(jobKey(j)); localStorage.setItem("lmconfig-dismissed-jobs", JSON.stringify([...dismissedJobs].slice(-100))); renderJobs(); } }, "Dismiss")));
  }
  return card;
}

async function stopJob(btn, j) {
  if (!await ask(`Stop "${j.title}"?\n\nThe test copy of the model is unloaded and any settings file it swapped is put back. Results finished so far are kept.`)) return;
  btn.disabled = true;
  try { await api("/api/job/cancel", { id: j.id }); } catch (e) { status(e.message, "bad-text"); }
  pollJobs();
}

// ---------------------------------------------------------------- models
let scan = null;
$("#scan").addEventListener("click", (e) => busy(e.target, "Scanning…", async () => {
  status("Reading models and configs…");
  scan = await api("/api/scan", {});
  renderModels();
  status("Scanned " + scan.target, "good-text");
  notePutBack(scan);
}));

function renderModels() {
  const box = $("#models"); box.replaceChildren();
  const m = scan.memory;
  $("#scan-summary").textContent = `${scan.host.hostname} · ${gib(m.total_bytes)} RAM${m.unified ? " (unified)" : ""} · budget ${gib(scan.budget_bytes)} (${scan.budget_why})`;
  if (!scan.host.downloads_mounted) box.append(h("p", { class: "warn-text" }, `Models folder ${scan.host.downloads_folder} isn't available (external drive not mounted?).`));
  box.append(speedSummary(scan.models));
  scan.models.forEach((row, i) => { const c = modelCard(row); c.id = "card-" + i; box.append(c); });
  if (scan.orphan_configs.length) box.append(h("p", { class: "muted" }, `Configs for models no longer in the library are left alone: ${scan.orphan_configs.join(", ")}`));
  updateApply();
}

// ---------------------------------------------------------------- speed summary
const day = (iso) => new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric" });
const meanTps = (runs) => { const t = (runs || []).map((r) => r.tokens_per_second).filter(Boolean); return t.length ? t.reduce((a, b) => a + b) / t.length : null; };

function latestSpeed(v) {
  // Newest measurement that matches the model's settings now.
  const mtpOn = (v.mtp_proposed ?? v.mtp_current) === true, found = [];
  if (v.speed_benchmark) found.push([v.speed_benchmark.measured_at, v.speed_benchmark.tokens_per_second, "speed test"]);
  const c = v.comparison;
  if (c && c.settle_s && c.after.label.startsWith("Current")) found.push([c.measured_at, c.after.tokens_per_second, "before/after test"]);
  const m = v.mtp_benchmark;
  if (m) found.push([m.measured_at, mtpOn ? m.on_tokens_per_second : m.off_tokens_per_second, "MTP test"]);
  const d = v.draft_benchmark;
  if (d && !mtpOn) found.push([d.measured_at, meanTps(d.baseline_runs), "draft-model test"]);
  return found.filter((f) => f[1]).sort((a, b) => b[0].localeCompare(a[0]))[0];
}

function mtpCell(v) {
  const m = v.mtp_benchmark, on = (v.mtp_proposed ?? v.mtp_current) === true;
  if (m && !m.engaged) return ["no effect: no drafts produced", ""];
  if (m) return [`${pct(m.speedup)} · ${on ? "on" : "off"}`, m.recommend && on ? "good-text" : ""];
  if (v.mtp_supported) return ["not tested", "warn-text"];
  if (v.mtp_note) return ["layers missing from these files", ""];
  return ["not supported", "muted"];
}

function draftCell(v) {
  const d = v.draft_benchmark;
  if (d?.best) return [`${pct(d.drafts[d.best].speedup)} with ${d.best}`, d.recommend ? "good-text" : ""];
  if (v.draft_candidates?.length) return [`not tested (${v.draft_candidates.length} compatible)`, "warn-text"];
  return [v.format === "gguf" ? "no compatible model" : "not offered for MLX", "muted"];
}

function nextStep(v, speed) {
  const m = v.mtp_benchmark, d = v.draft_benchmark, on = (v.mtp_proposed ?? v.mtp_current) === true;
  if (!speed) return "Click Benchmark on its card to measure it.";
  if (v.mtp_supported && !m) return "Click Benchmark MTP on its card.";
  if (m?.recommend && !on) return `Click Use MTP on its card (${pct(m.speedup)} measured).`;
  if (v.draft_candidates?.length && !d) return "Click Benchmark draft models on its card.";
  if (d?.recommend) return `Pick ${d.best} under Speculative Decoding in LM Studio.`;
  if (v.format !== "gguf" && (v.mtp_note || (m && !m.engaged)))
    return "LM Studio's MLX engine can't run this model's MTP layers. A GGUF build that includes them could.";
  return "Nothing more to try with these files.";
}

function bestSpeed(v) {
  // What this variant can reach: with MTP if MTP was measured worth using.
  const m = v.mtp_benchmark, s = latestSpeed(v)?.[1];
  return Math.max(s || 0, m?.recommend ? m.on_tokens_per_second : 0) || null;
}

const FASTER_VARIANT_MIN = 0.05;  // same bar as the MTP verdict; above run-to-run noise

function fasterVariant(row, v) {
  const mine = bestSpeed(v);
  const others = row.variants.filter((x) => x !== v && bestSpeed(x)).sort((a, b) => bestSpeed(b) - bestSpeed(a));
  if (!mine || !others.length || bestSpeed(others[0]) < mine * (1 + FASTER_VARIANT_MIN)) return null;
  const o = others[0], mtp = o.mtp_benchmark?.recommend && bestSpeed(o) === o.mtp_benchmark.on_tokens_per_second;
  return `The ${o.format === "gguf" ? "GGUF" : "MLX"} variant ${o.concrete} measured ${bestSpeed(o).toFixed(1)} tokens/s${mtp ? " with Draft MTP" : ""} (${pct(bestSpeed(o) / mine - 1)}). To use it, select it in LM Studio's My Models${mtp ? ", then turn on MTP for it here" : ""}.`;
}

function speedSummary(rows) {
  const body = [];
  rows.forEach((row, i) => {
    if (row.type !== "llm" || !row.variants.length) return;
    const v = row.variants.find((x) => x.selected_variant) || row.variants[0];
    const speed = latestSpeed(v), [mt, mc] = mtpCell(v), [dt, dc] = draftCell(v);
    body.push(h("tr", {},
      h("td", {}, h("a", { href: "#card-" + i, title: "Jump to this model's card, where its benchmarks and settings are.",
        onclick: (e) => { e.preventDefault(); $("#card-" + i).scrollIntoView({ behavior: "smooth" }); } }, row.display_name),
        " ", h("span", { class: "pill" }, v.format === "gguf" ? "GGUF" : "MLX")),
      h("td", { class: "num" }, speed ? h("b", {}, speed[1].toFixed(1)) : h("span", { class: "warn-text" }, "not measured"),
        speed && h("div", { class: "muted small" }, `${speed[2]}, ${day(speed[0])}`)),
      h("td", { class: mc }, mt), h("td", { class: dc }, dt), h("td", {}, fasterVariant(row, v) || nextStep(v, speed))));
  });
  return h("div", { class: "card summary" },
    h("h3", {}, "Speed summary"),
    h("p", { class: "muted" }, "Generation speed in tokens per second from each model's newest benchmark at its current settings, and what was tried to raise it. Changes are measured against the model running alone."),
    h("table", {}, h("tr", {}, h("th", {}, "Model"), h("th", { class: "num" }, "Tokens/s"), h("th", {}, "Draft MTP"), h("th", {}, "Draft model"), h("th", {}, "Next step")), body));
}

function modelCard(row) {
  const card = h("div", { class: "card" }, h("h3", {}, row.display_name, h("span", { class: "muted" }, row.model_key), row.params && h("span", { class: "pill" }, row.params), row.arch && h("span", { class: "pill" }, row.arch)));
  if (row.note) card.append(h("p", { class: "muted" }, row.note));
  for (const v of row.variants) card.append(variantBlock(row, v));
  return card;
}

function memoryBar(v, ctx) {
  const total = v.budget_bytes || 1;
  const q = v.kv_quantized ? (v.format === "gguf" ? 34 / 64 : 8.5 / 16) : 1;
  const kv = (ctx || 0) * (v.kv_per_token || 0) * q + (v.kv_fixed || 0);
  const bar = h("div", { class: "memory", title: `weights ${gib(v.weights_bytes)} · KV at full context ${gib(kv)} · runtime ${gib(v.overhead_bytes)} · budget ${gib(total)}` });
  for (const [cls, n] of [["m-w", v.weights_bytes], ["m-k", kv], ["m-o", v.overhead_bytes]]) {
    const s = h("span", { class: cls }); s.style.width = Math.min(100, (100 * n) / total) + "%"; bar.append(s);
  }
  const key = (cls, name, n) => h("span", {}, h("i", { class: cls }), `${name} ${gib(n)}`);
  return [bar, h("span", { class: "mem-legend" }, key("m-w", "weights", v.weights_bytes), key("m-k", "KV cache", kv), key("m-o", "runtime", v.overhead_bytes),
    h("b", {}, `${gib(v.weights_bytes + kv + v.overhead_bytes)} of ${gib(total)} at full context`))];
}

function variantBlock(row, v) {
  const changed = v.changes.length > 0;
  const cb = h("input", { type: "checkbox", "data-rel": v.rel, checked: changed, disabled: !changed, onchange: updateApply,
    title: changed ? "Include this model file when you click Apply selected." : "Nothing to change: this file already has the optimal settings." });
  const block = h("div", { class: "variant" },
    h("div", { class: "row" },
      h("label", {}, cb, " ", h("code", {}, v.concrete)),
      v.selected_variant && row.variants.length > 1 && h("span", { class: "pill" }, "selected variant"),
      h("span", { class: "pill" }, v.format.toUpperCase()),
      h("span", {}, "context ", h("b", {}, tok(v.current_context)), " → ", h("b", {}, tok(v.proposed_context)), h("span", { class: "muted" }, ` (max ${tok(v.model_max_context)})`)),
      v.kv_quantized && h("span", { class: "pill warn" }, "8-bit KV"),
      changed ? h("span", { class: "pill warn" }, `${v.changes.length} change${v.changes.length > 1 ? "s" : ""}`) : h("span", { class: "pill good" }, "already optimal")),
    h("div", { class: "row" }, memoryBar(v, v.proposed_context),
      h("span", { class: "muted" }, `KV ${v.kv_per_token ? (v.kv_per_token / 1024).toFixed(1) + " KiB/token" : "unknown"} · from ${v.kv_source}` + (v.kv_confidence ? ` (${v.kv_confidence} confidence)` : ""))));
  for (const w of v.warnings) block.append(h("p", { class: "warn-text" }, w));
  if (v.kv_notes.length) block.append(h("p", { class: "muted" }, v.kv_notes.join(" · ")));
  if (changed) {
    block.append(h("table", {}, h("tr", {}, h("th", {}, "Setting"), h("th", {}, "Now"), h("th", {}, "New"), h("th", {}, "Why")),
      v.changes.map((c) => h("tr", {}, h("td", {}, h("code", {}, c.key)), h("td", {}, show(c.old)), h("td", {}, show(c.new)), h("td", { class: "muted" }, c.reason)))));
  }
  if (v.mtp_supported) block.append(mtpBlock(v));
  else if (v.mtp_note) block.append(h("p", { class: "muted" }, "Draft MTP isn't available: " + v.mtp_note));
  if (v.draft_candidates?.length || v.draft_benchmark) block.append(draftBlock(v));
  else if (v.draft_note) block.append(h("p", { class: "muted" }, v.draft_note));
  block.append(compareBlock(v));
  block.append(h("div", { class: "bar" },
    h("button", { title: "Show the JSON settings file LM Studio has saved for this model right now.", onclick: () => viewText("Current: " + v.rel, v.current_text) }, "View current file"),
    changed && h("button", { title: "Show the JSON settings file the app would write for this model.", onclick: () => viewText("Proposed: " + v.rel, v.proposed_text) }, "View proposed file"),
    h("button", { title: "Load this model with the proposed settings, time a ~3,000-token prompt (first-token time and tokens per second), then unload it." + NOT_SELECTED_NOTE(v), onclick: (e) => runBenchmark(e.target, v) }, "Benchmark"),
    h("span", { class: "muted", id: "bench-" + CSS.escape(v.rel) }, v.speed_benchmark ? speedText(v.speed_benchmark) : "")));
  return block;
}

const speedText = (r) => `load ${r.load_seconds}s · first token ${r.time_to_first_token_s?.toFixed(2)}s for ${r.prompt_tokens} prompt tokens · ${r.tokens_per_second?.toFixed(1)} tokens/s · loaded context ${tok(r.loaded_context)}`;
const pct = (x) => x == null ? "?" : (x >= 0 ? "+" : "") + (x * 100).toFixed(1) + "%";

function mtpBlock(v) {
  const state = v.mtp_proposed ?? v.mtp_current;
  const b = v.mtp_benchmark;
  const box = h("div", { class: "mtp" },
    h("div", { class: "row" },
      h("b", {}, "Draft MTP (multi-token prediction)"),
      h("span", { class: "pill" + (state ? " good" : "") }, state === true ? "on" : state === false ? "off" : "LM Studio default"),
      v.mtp_proposed !== undefined && v.mtp_proposed !== v.mtp_current && h("span", { class: "pill warn" }, "pending: click Apply selected")));
  if (b) {
    box.append(h("p", { class: b.recommend ? "good-text" : "muted" }, b.explanation));
    box.append(h("table", {}, h("tr", {}, h("th", {}, "Prompt"), h("th", {}, "Without MTP"), h("th", {}, "With MTP"), h("th", {}, "Change")),
      (b.runs?.off || []).map((r, i) => {
        const on = b.runs.on[i] || {};
        return h("tr", {}, h("td", {}, r.prompt), h("td", {}, `${r.tokens_per_second?.toFixed(1)} tok/s`),
          h("td", {}, `${on.tokens_per_second?.toFixed(1)} tok/s` + (on.draft_tokens ? ` · ${on.accepted_draft_tokens}/${on.draft_tokens} drafts accepted` : "")),
          h("td", {}, pct(b.per_prompt_speedup?.[r.prompt])));
      })));
    box.append(h("p", { class: "muted" }, `Measured ${new Date(b.measured_at).toLocaleString()} at ${tok(b.context)} context.`));
  } else {
    box.append(h("p", { class: "muted" }, "This model has multi-token-prediction layers. Benchmark it to see whether Draft MTP actually speeds it up on this machine."));
  }
  box.append(h("div", { class: "bar" },
    h("button", { title: "Load the model twice (Draft MTP off, then on), run the same two prompts each time, and compare tokens per second. Unloads afterwards." + (v.selected_variant ? "" : " This variant isn't selected in LM Studio, so it's loaded by its file name and MTP is switched in its settings file for the test (backed up first, put back afterwards)."), onclick: (e) => runMtpBenchmark(e.target, v) }, b ? "Benchmark MTP again" : "Benchmark MTP"),
    state !== true && h("button", { class: b?.recommend ? "primary" : "", title: "Add Draft MTP to this model's proposed settings (context is re-sized for its extra memory). Written when you click Apply selected.", onclick: () => setMtp(v, true) }, "Use MTP"),
    state !== false && h("button", { title: "Set Draft MTP off in this model's proposed settings. Written when you click Apply selected.", onclick: () => setMtp(v, false) }, "Turn MTP off")));
  return box;
}

const NOT_SELECTED_NOTE = (v) => v.selected_variant ? "" : " This variant isn't the one selected in LM Studio, so it's loaded by its file name for the test.";

function draftBlock(v) {
  const b = v.draft_benchmark, names = (v.draft_candidates || []).map((c) => `${c.model_key} (${gib(c.weights_bytes)})`);
  const box = h("div", { class: "mtp" },
    h("div", { class: "row" }, h("b", {}, "Draft model (speculative decoding)"),
      b && h("span", { class: "pill" + (b.recommend ? " good" : "") }, b.recommend ? "worth using: " + b.best : "not worth using")));
  box.append(h("p", { class: "muted" }, names.length
    ? `A smaller model with the same vocabulary guesses tokens ahead and this model checks them. Compatible: ${names.join(", ")}.`
    : "The draft models measured earlier are no longer in your library."));
  if (b) {
    box.append(h("p", { class: b.recommend ? "good-text" : "muted" }, b.explanation));
    const rows = [];
    for (const [draft, d] of Object.entries(b.drafts || {}))
      (b.baseline_runs || []).forEach((r, i) => {
        const on = d.runs?.[i] || {};
        rows.push(h("tr", {}, h("td", {}, h("code", {}, draft)), h("td", {}, r.prompt), h("td", {}, `${r.tokens_per_second?.toFixed(1)} tok/s`),
          h("td", {}, `${on.tokens_per_second?.toFixed(1)} tok/s` + (on.draft_tokens ? ` · ${on.accepted_draft_tokens}/${on.draft_tokens} drafts accepted` : "")),
          h("td", {}, pct(d.per_prompt_speedup?.[r.prompt]))));
      });
    box.append(h("table", {}, h("tr", {}, h("th", {}, "Draft model"), h("th", {}, "Prompt"), h("th", {}, "Alone"), h("th", {}, "With draft"), h("th", {}, "Change")), rows));
    box.append(h("p", { class: "muted" }, `Measured ${new Date(b.measured_at).toLocaleString()} at ${tok(b.context)} context, Draft MTP off.`));
  }
  if (names.length) box.append(h("div", { class: "bar" },
    h("button", { title: v.selected_variant ? "Load this model alone, then with each compatible draft model (Draft MTP off), run the same two prompts each time, and compare tokens per second. Unloads afterwards. Changes no settings." : "Draft models can only be tested on the variant selected in LM Studio (they're attached when the model loads, which only works for the selected variant). Select this variant in LM Studio's My Models to test it.",
      disabled: !v.selected_variant, onclick: (e) => runDraftBenchmark(e.target, v) }, b ? "Benchmark draft models again" : "Benchmark draft models")));
  return box;
}

async function runDraftBenchmark(btn, v) {
  const s = await api("/api/sdk");
  if (!s.installed && !(await installSdk(btn))) return;
  const n = v.draft_candidates.length;
  const extra = Math.max(...v.draft_candidates.map((c) => c.weights_bytes));
  if (!await ask(`Benchmark draft models for ${v.concrete}?\n\nThe model is loaded ${n + 1} times at 8K context (alone, then with ${n === 1 ? "the draft model" : "each of " + n + " draft models"}), runs two test prompts each time, and is unloaded. It needs about ${gib(v.weights_bytes + extra)} of free memory. No settings are changed.\n\nIt runs in the background: the progress panel at the bottom right shows each step and the time left.`)) return;
  await busy(btn, "Benchmarking draft models…", async () => {
    status("Benchmarking draft models for " + v.concrete + "…");
    const r = await runJob("/api/benchmark/draft", { rel: v.rel });
    status(r.explanation, r.recommend ? "good-text" : "muted");
    await rescan();
  });
}

async function runMtpBenchmark(btn, v) {
  const s = await api("/api/sdk");
  if (!s.installed && !(await installSdk(btn))) return;
  if (!await ask(`Benchmark Draft MTP for ${v.concrete}?\n\nThe model is loaded twice at 8K context (MTP off, then on), runs two test prompts each time, and is unloaded. It needs about ${gib(v.weights_bytes)} of free memory and takes a minute or two. Progress shows in the panel at the bottom right.` + (v.selected_variant ? "" : "\n\nThis variant isn't selected in LM Studio, so MTP is switched in its settings file for the test. The file is backed up first and put back afterwards."))) return;
  await busy(btn, "Benchmarking MTP…", async () => {
    status("Benchmarking Draft MTP for " + v.concrete + "…");
    const r = await runJob("/api/benchmark/mtp", { rel: v.rel });
    status(r.explanation, r.recommend ? "good-text" : "muted");
    await rescan();
  });
}

async function setMtp(v, enabled) {
  try {
    await api("/api/mtp", { rel: v.rel, enabled });
    await rescan();
    status(`Draft MTP ${enabled ? "on" : "off"} for ${v.concrete} is now part of the plan. Click Apply selected to write it (it's backed up first).`, "good-text");
  } catch (e) { status(e.message, "bad-text"); }
}

async function rescan() {
  activity(+1);
  try { scan = await api("/api/scan", {}); renderModels(); }
  finally { activity(-1); }
}
// Settings files a test had swapped out when the app was closed mid-test are put back at scan time.
function notePutBack(r) {
  if (r.restored_pending && r.restored_pending.length) status(`Put back ${r.restored_pending.length} settings file(s) that a test had swapped out when the app was closed mid-test (recorded in History).`, "good-text");
}

// ---------------------------------------------------------------- before / after comparison
const SVG_NS = "http://www.w3.org/2000/svg";
function svg(tag, attrs, ...kids) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
  for (const kid of kids.flat()) if (kid != null) el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  return el;
}
const METRICS = [
  { key: "tokens_per_second", label: "Generation speed", unit: "tokens/s", better: "higher", src: "measured", fmt: (x) => x.toFixed(1) },
  { key: "prompt_tokens_per_second", label: "Prompt processing", unit: "tokens/s", better: "higher", src: "measured", fmt: (x) => Math.round(x).toLocaleString() },
  { key: "time_to_first_token_s", label: "Time to first token", unit: "s", better: "lower", src: "measured", fmt: (x) => x.toFixed(2) },
  { key: "context", label: "Context window", unit: "tokens", better: "higher", src: "config", fmt: (x) => tok(x) },
  { key: "memory_bytes", label: "Memory at full context", unit: "GiB", better: "lower", src: "config", fmt: (x) => (x / GIB).toFixed(1) },
];

let tipEl = null;
function tip(e, text) {
  if (!tipEl) { tipEl = h("div", { class: "viz-tip", role: "tooltip" }); document.body.append(tipEl); }
  if (!text) { tipEl.classList.remove("on"); return; }
  tipEl.textContent = text;
  tipEl.style.left = (e.pageX + 12) + "px";
  tipEl.style.top = (e.pageY + 12) + "px";
  tipEl.classList.add("on");
}

function dumbbell(cmp) {
  const W = 360, ROW = 50, PAD = 14;
  const chart = h("div", { class: "viz" });
  chart.append(h("div", { class: "viz-legend" },
    h("span", {}, h("i", { class: "dot before" }), "Before: " + cmp.before.label),
    h("span", {}, h("i", { class: "dot after" }), "After: " + cmp.after.label)));
  for (const m of METRICS) {
    const a = cmp.before[m.key], b = cmp.after[m.key];
    const row = h("div", { class: "viz-row" }, h("div", { class: "viz-label" }, m.label, h("small", {}, `${m.unit} · ${m.src === "measured" ? "measured" : "from config"} · ${m.better} is better`)));
    const vals = [a, b].filter((x) => typeof x === "number");
    const max = Math.max(...vals, 0) * 1.12 || 1;
    const x = (val) => PAD + (W - 2 * PAD) * (val / max);
    const g = svg("svg", { width: W, height: ROW, viewBox: `0 0 ${W} ${ROW}`, role: "img", "aria-label": `${m.label}: before ${a == null ? "not set" : m.fmt(a)}, after ${b == null ? "not set" : m.fmt(b)} ${m.unit}` });
    g.append(svg("line", { x1: PAD, x2: W - PAD, y1: 28, y2: 28, class: "viz-track" }));
    if (typeof a === "number" && typeof b === "number") g.append(svg("line", { x1: x(a), x2: x(b), y1: 28, y2: 28, class: "viz-link" }));
    const same = typeof a === "number" && a === b;
    for (const [side, val, cls] of [["Before", a, "before"], ["After", b, "after"]]) {
      if (typeof val !== "number") continue;
      const label = svg("text", { x: x(val), y: 14, class: "viz-value", "text-anchor": "middle" }, m.fmt(val) + (same ? " (both)" : ""));
      if (same && cls === "after") label.setAttribute("visibility", "hidden");
      if (typeof a === "number" && typeof b === "number" && Math.abs(x(a) - x(b)) < 44) label.setAttribute("y", cls === "before" ? 14 : ROW - 1);
      const dot = svg("circle", { cx: x(val), cy: 28, r: 6, class: "viz-dot " + cls });
      const hit = svg("circle", { cx: x(val), cy: 28, r: 14, class: "viz-hit" });
      const text = `${side}: ${(cls === "before" ? cmp.before : cmp.after).label}\n${m.label}: ${m.fmt(val)} ${m.unit}`;
      hit.addEventListener("mousemove", (e) => tip(e, text));
      hit.addEventListener("mouseleave", (e) => tip(e, null));
      g.append(label, dot, hit);
    }
    row.append(h("div", { class: "viz-plot" }, g));
    let delta = "not set before";
    let cls = "muted";
    if (typeof a === "number" && typeof b === "number" && a !== 0) {
      const d = b / a - 1;
      const good = m.better === "higher" ? d > 0.03 : d < -0.03;
      const bad = m.better === "higher" ? d < -0.03 : d > 0.03;
      delta = `${pct(d)} ${good ? "▲ better" : bad ? "▼ worse" : "≈ same"}`;
      cls = good ? "good-text" : bad ? "bad-text" : "muted";
    } else if (a == null && b != null) delta = "LM Studio default before";
    row.append(h("div", { class: "viz-delta " + cls }, delta));
    chart.append(row);
  }
  return chart;
}

function compareTable(cmp) {
  return h("table", { class: "viz-table" },
    h("tr", {}, h("th", {}, "Metric"), h("th", {}, "Before"), h("th", {}, "After"), h("th", {}, "Change")),
    METRICS.map((m) => {
      const a = cmp.before[m.key], b = cmp.after[m.key];
      return h("tr", {}, h("td", {}, `${m.label} (${m.unit})`), h("td", {}, a == null ? "not set" : m.fmt(a)), h("td", {}, b == null ? "not set" : m.fmt(b)),
        h("td", {}, typeof a === "number" && typeof b === "number" && a ? pct(b / a - 1) : "–"));
    }),
    h("tr", {}, h("td", {}, "Draft MTP"), h("td", {}, show(cmp.before.mtp)), h("td", {}, show(cmp.after.mtp)), h("td", {}, "")),
    h("tr", {}, h("td", {}, "8-bit KV cache"), h("td", {}, cmp.before.kv_8bit ? "yes" : "no"), h("td", {}, cmp.after.kv_8bit ? "yes" : "no"), h("td", {}, "")));
}

function compareBlock(v) {
  const cmp = v.comparison;
  const box = h("div", { class: "compare" }, h("div", { class: "row" }, h("b", {}, "Before vs after"),
    h("button", { title: "Benchmark this model with its original settings and with the new ones (same prompts, same 8K test context), and chart the difference. Your live settings file is backed up first and put back afterwards." + NOT_SELECTED_NOTE(v), onclick: (e) => runCompare(e.target, v) }, cmp ? "Compare again" : "Compare before vs after")));
  if (!cmp) {
    box.append(h("p", { class: "muted" }, "Measures tokens per second and response time with the original settings and with the new ones, so you can keep the new settings or go back."));
    return box;
  }
  const tableWrap = h("div", { class: "hidden" }, compareTable(cmp));
  box.append(h("p", { class: "muted" }, `Measured ${new Date(cmp.measured_at).toLocaleString()}. Speeds are measured at the same ${tok(cmp.test_context)} test context for both; context and memory come from each settings file.`));
  if (!cmp.settle_s) box.append(h("p", { class: "warn-text" }, "Measured before a fix to this comparison: LM Studio may have loaded the other side's settings for one of the runs, so treat these numbers with caution."));
  box.append(dumbbell(cmp), tableWrap);
  const applied = cmp.apply_snapshot_id != null;
  box.append(h("div", { class: "bar" },
    h("button", { title: "Show the same numbers as a table.", onclick: (e) => { tableWrap.classList.toggle("hidden"); e.target.textContent = tableWrap.classList.contains("hidden") ? "Show as table" : "Hide table"; } }, "Show as table"),
    applied
      ? h("button", { class: "primary", title: "Keep the new settings. Nothing is changed.", onclick: () => status(`Keeping the new settings for ${v.concrete}.`, "good-text") }, "Keep new config")
      : h("button", { class: "primary", title: "Back up the current file, then write the proposed settings for this model.", onclick: (e) => applyOne(e.target, v) }, "Apply new config"),
    applied
      ? h("button", { title: `Put this model's settings file back to how it was before snapshot #${cmp.apply_snapshot_id}. The current version is recorded first, so this can be undone.`, onclick: (e) => restore(e.target, { id: cmp.apply_snapshot_id }, v.rel).then(rescan) }, "Revert to original")
      : h("button", { title: "Leave this model's current settings as they are.", onclick: () => status(`Keeping the current settings for ${v.concrete}.`, "good-text") }, "Keep current config")));
  return box;
}

async function runCompare(btn, v) {
  const s = await api("/api/sdk");
  if (!s.installed && !(await installSdk(btn))) return;
  if (!await ask(`Compare ${v.concrete} before and after?\n\nThe model is loaded twice at an 8K test context (once with each settings file), runs two test prompts each time, and is unloaded. Its live settings file is backed up and put back afterwards. Don't load this model in LM Studio until it finishes (about a minute).\n\nIt runs in the background: the progress panel at the bottom right shows each step and the time left.`)) return;
  await busy(btn, "Comparing…", async () => {
    status("Benchmarking " + v.concrete + " before and after…");
    const r = await runJob("/api/compare", { rel: v.rel });
    status(r.restored ? "Comparison done; live settings file put back." : "Comparison done, but the live settings file could not be verified: check History.", r.restored ? "good-text" : "bad-text");
    await rescan();
  });
}

async function applyOne(btn, v) {
  if (!await ask(`Back up and then write the proposed settings for ${v.concrete}?`)) return;
  await busy(btn, "Applying…", async () => {
    const r = await api("/api/apply", { rels: [v.rel] });
    if (r.verify_failed?.length) throw new Error("Verification failed. Check History for snapshot #" + r.snapshot_id);
    status(r.message || `Applied. Backup is snapshot #${r.snapshot_id}.`, "good-text");
    await rescan();
  });
}

function updateApply() { $("#apply").disabled = !document.querySelector("#models input[type=checkbox]:checked"); }

$("#apply").addEventListener("click", (e) => busy(e.target, "Applying…", async () => {
  const rels = [...document.querySelectorAll("#models input[type=checkbox]:checked")].map((c) => c.dataset.rel);
  if (!await ask(`Back up and then write optimized settings for ${rels.length} model file(s)?`)) return;
  const r = await api("/api/apply", { rels });
  if (r.verify_failed && r.verify_failed.length) status("Written, but verification failed for: " + r.verify_failed.join(", "), "bad-text");
  else status(r.message || `Applied to ${r.written.length} file(s). Backup is snapshot #${r.snapshot_id}. LM Studio uses the new settings the next time each model loads.`, "good-text");
  $("#scan").click();
}));

$("#backup").addEventListener("click", (e) => busy(e.target, "Backing up…", async () => {
  const r = await api("/api/backup", {});
  status(`Backed up ${r.files} config file(s) as snapshot #${r.snapshot_id}.`, "good-text");
}));

// ---------------------------------------------------------------- SDK + benchmark
async function refreshSdk() {
  const s = await api("/api/sdk");
  const b = $("#sdk-banner");
  if (s.installed) { b.classList.add("hidden"); return s; }
  b.replaceChildren(h("span", {}, "Benchmarks use the LM Studio Python SDK, which isn't installed."),
    h("button", { class: "primary", title: "Install LM Studio's Python SDK (pip package 'lmstudio') into this app's own Python environment. Asks first.", onclick: (e) => installSdk(e.target) }, "Install SDK"));
  b.classList.remove("hidden");
  return s;
}
async function installSdk(btn) {
  if (!await ask("Install the LM Studio Python SDK (pip package 'lmstudio') into this app's Python environment?")) return false;
  return busy(btn, "Installing…", async () => {
    const r = await api("/api/sdk/install", { confirm: true });
    if (!r.ok) throw new Error("Install failed: " + r.log);
    status("LM Studio SDK " + r.version + " installed.", "good-text");
    await refreshSdk();
    return true;
  });
}
async function runBenchmark(btn, v) {
  const s = await api("/api/sdk");
  if (!s.installed && !(await installSdk(btn))) return;
  if (!await ask(`Load ${v.concrete} with the proposed settings, run a ~3,000-token test prompt, then unload it?\n\nThis uses up to ${gib(v.weights_bytes)} of extra memory while it runs.`)) return;
  const out = document.getElementById("bench-" + CSS.escape(v.rel));
  await busy(btn, "Benchmarking…", async () => {
    out.textContent = "running: see the progress panel at the bottom right…";
    const r = await runJob("/api/benchmark", { rel: v.rel });
    out.textContent = speedText(r);
  });
}

// ---------------------------------------------------------------- connection
$("#discover").addEventListener("click", (e) => busy(e.target, "Searching…", async () => {
  const box = $("#discover-results"); box.replaceChildren(h("p", { class: "muted" }, "Scanning…"));
  const r = await api("/api/discover", {});
  box.replaceChildren();
  if (!r.found.length) {
    box.append(h("p", { class: "warn-text" }, `No LM Studio server found on ${r.scanned_hosts} addresses (ports ${r.ports.join(", ")}). Make sure LM Studio's server is running and set to listen on the network, or enter the URL in Settings.`));
    return;
  }
  for (const f of r.found) {
    box.append(h("div", { class: "card row" },
      h("b", {}, f.url), f.name && h("span", { class: "muted" }, f.name), f.local && h("span", { class: "pill good" }, "this computer"),
      h("span", { class: "muted" }, `${f.model_count} models` + (f.loaded.length ? ` · loaded: ${f.loaded.join(", ")}` : "")),
      h("button", { class: "primary", title: f.local ? "Use this LM Studio server; its settings files are on this computer." : "Use this LM Studio server and fill in the SSH host for it in Settings.", onclick: () => useServer(f) }, "Use this")));
  }
}));

async function useServer(f) {
  const s = await api("/api/settings");
  const host = f.ssh_host || f.host;  // a name SSH already trusts, which also survives IP changes
  const patch = { lmstudio_url: f.local ? f.url : `http://${host}:${f.port}`, access: f.local ? "local" : "ssh" };
  if (!f.local) {
    const user = (s.ssh_target.includes("@") ? s.ssh_target.split("@")[0] : "");
    patch.ssh_target = (user ? user + "@" : "") + host;
  }
  await api("/api/settings", patch);
  status(f.local ? "Using LM Studio on this computer." : "Using " + f.url + ". Check the SSH login in Settings, then Test connection.", "good-text");
  document.querySelector('nav button[data-tab="settings"]').click();
}

$("#test").addEventListener("click", (e) => busy(e.target, "Testing…", async () => {
  const r = await api("/api/test", {});
  const box = $("#test-results"); box.replaceChildren();
  box.append(h("div", { class: "card" }, h("h3", {}, "Server (HTTP)"),
    r.http.error ? h("p", { class: "bad-text" }, r.http.error) : h("p", { class: "good-text" }, `${r.http.url}: ${r.http.model_count} models`)));
  box.append(h("div", { class: "card" }, h("h3", {}, "Config files"),
    r.files.error ? h("p", { class: "bad-text" }, r.files.error)
      : h("p", { class: r.files.home_exists ? "good-text" : "bad-text" }, `${r.files.hostname} (${r.files.os}, ${r.files.python === 'native Go' ? 'Go' : 'Python ' + r.files.python}): ${r.files.lmstudio_home}` + (r.files.home_exists ? `, ${r.files.config_count} per-model config files` : " not found"))));
}));

// ---------------------------------------------------------------- settings
async function loadSettings() {
  const s = await api("/api/settings");
  const f = $("#settings-form");
  for (const el of f.elements) {
    if (!el.name || !(el.name in s)) continue;
    if (el.type === "radio") el.checked = el.value === s[el.name];
    else el.value = s[el.name];
  }
  toggleSsh();
}
function toggleSsh() { $("#ssh-fields").classList.toggle("hidden", $("#settings-form").access.value !== "ssh"); }
$("#settings-form").addEventListener("change", toggleSsh);
$("#settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const data = Object.fromEntries(new FormData(e.target).entries());
  try {
    await api("/api/settings", data);
    scan = null;
    $("#models").replaceChildren(h("p", { class: "muted" }, "Settings saved. Scan the library to update proposals."));
    updateApply();
    $("#settings-msg").textContent = "Saved.";
    $("#settings-msg").className = "good-text";
  }
  catch (err) { $("#settings-msg").textContent = err.message; $("#settings-msg").className = "bad-text"; }
});

// ---------------------------------------------------------------- history
async function loadHistory() {
  const box = $("#history");
  const { snapshots } = await api("/api/history");
  box.replaceChildren();
  if (!snapshots.length) { box.append(h("p", { class: "muted" }, "No snapshots yet. The first scan makes a full backup automatically.")); return; }
  for (const s of snapshots) {
    const files = h("table", {}, s.files.map((f) => h("tr", {},
      h("td", {}, h("code", {}, f.rel)),
      h("td", { class: "muted" }, s.kind === "backup" ? "backed up" : f.was_missing ? "created" : f.now_missing ? "deleted" : "changed"),
      h("td", {}, h("button", { title: "Show this file's contents before and after this snapshot.", onclick: () => viewFile(s.id, f.id) }, "View"),
        " ",
        h("button", { title: s.kind === "backup" ? "Put this one file back exactly as it was in this backup. The current version is recorded first." : "Put this one file back the way it was before this snapshot. The current version is recorded first.", onclick: (e) => restore(e.target, s, f.rel) }, s.kind === "backup" ? "Restore this file" : "Undo this file")))));
    box.append(h("div", { class: "card" },
      h("h3", {}, `#${s.id} ${s.kind}`, h("span", { class: "muted" }, new Date(s.created_at).toLocaleString()), h("span", { class: "pill" }, s.target), h("span", { class: "muted" }, s.note || "")),
      h("div", { class: "bar" }, h("button", { title: s.kind === "backup" ? "Put every file in this backup back exactly as it was. The current versions are recorded first, so this can be undone." : "Put every file this snapshot changed back the way it was before. The current versions are recorded first, so this can be undone.", onclick: (e) => restore(e.target, s) }, s.kind === "backup" ? `Restore all ${s.file_count} files` : "Undo this snapshot")),
      files));
  }
}
async function viewFile(sid, fid) {
  const s = await api("/api/snapshot?id=" + sid);
  const f = s.files.find((x) => x.id === fid);
  viewText(`${f.rel} (snapshot #${sid})\n--- before ---`, (f.before ?? "(did not exist)") + "\n--- after ---\n" + (f.after ?? "(deleted)"));
}
async function restore(btn, s, rel) {
  if (!await ask(`Restore ${rel || "all files in snapshot #" + s.id} to how they were before snapshot #${s.id}? The current state is recorded first, so you can undo this.`)) return;
  await busy(btn, "Restoring…", async () => {
    let r;
    try { r = await api("/api/restore", { snapshot_id: s.id, rel }); }
    catch (e) {
      if (!/taken on/.test(e.message) || !await ask(e.message + "\n\nRestore anyway?")) throw e;
      r = await api("/api/restore", { snapshot_id: s.id, rel, force: true });
    }
    status(r.message || `Restored ${r.written.length} file(s); recorded as snapshot #${r.snapshot_id}.`, r.verify_failed?.length ? "bad-text" : "good-text");
    loadHistory();
  });
}

refreshSdk().catch(e => status("Benchmark SDK unavailable. " + e.message, "bad-text"));
pollJobs();

// ---------------------------------------------------------------- theme
const themeSelect = $("#theme");
themeSelect.value = document.documentElement.dataset.theme || "system";
if (TOKEN === "__LMCONFIG_TOKEN__") {
  api("/api/settings").then(s => {
    document.documentElement.dataset.theme = themeSelect.value = s.theme;
  }).catch(e => status(e.message, "bad-text"));
}
themeSelect.addEventListener("change", async () => {
  document.documentElement.dataset.theme = themeSelect.value;
  try { await api("/api/settings", { theme: themeSelect.value }); }
  catch (e) { status("Couldn't save the theme: " + e.message, "bad-text"); }
});

// ---------------------------------------------------------------- updates (desktop app only)
async function checkUpdates() {
  const u = await api("/api/update");
  $("#update-msg").textContent = u.available ? `Version ${u.version} is available.` : "This is the newest version.";
  if (!u.available) return;
  const text = h("span", {}, h("b", {}, `Version ${u.version} is available. `), (u.improvements || []).join(" "));
  const go = h("button", { class: "primary", onclick: async () => {
    if (!u.can_install) return api("/api/update/page");
    if (!await ask(`Download version ${u.version} (${Math.round(u.size / 1e6)} MB), then close and reopen the app to install it?\n\nYour settings and history are kept.`)) return;
    await busy(go, "Updating…", () => api("/api/update/install"));
  } }, u.can_install ? "Update now" : "Open the download page");
  window.runtime.EventsOff("update-progress");
  window.runtime.EventsOn("update-progress", (p) => status(p < 100 ? `Downloading the update: ${p}%` : "Installing the update. The app will reopen."));
  $("#update-banner").replaceChildren(text, go, h("button", { onclick: () => $("#update-banner").classList.add("hidden") }, "Later"));
  $("#update-banner").classList.remove("hidden");
}
if (TOKEN === "__LMCONFIG_TOKEN__") {
  $("#update-settings").classList.remove("hidden");
  api("/api/update/version").then((v) => { $("#app-version").textContent = v.current; });
  $("#check-updates").addEventListener("click", (e) => busy(e.target, "Checking…", checkUpdates));
  const quietly = async () => {
    try { if ((await api("/api/settings")).check_updates !== "off") await checkUpdates(); }
    catch (e) { /* offline: try again tomorrow */ }
  };
  quietly();
  setInterval(quietly, 24 * 3600 * 1000);
}

// ---------------------------------------------------------------- testing
let testing = null;  // what /api/tests returned: tests, presets, models (with time estimates), past runs
const picked = { tests: new Set(), rels: new Set(), preset: null };
const KIND_TITLES = { speed: "Speed and memory", quality: "Quality: fixed questions, graded automatically", context: "Long context", speedup: "Speed-ups" };
const PRESET_INFO = {
  quick: ["Quick", "Speed, memory and the agent basics: tool calling, JSON, instructions."],
  standard: ["Standard", "Quick, plus prompt reading speed, recall at 8K and 32K, reasoning, coding and parallel requests."],
  full: ["Full", "Everything, including recall at 128K and 256K and the speed-up tests. Hours, not minutes."],
};
const shortName = (rel) => (rel || "").replace(/\.json$/, "").split("/").pop();

async function loadTesting() {
  const box = $("#testing");
  try {
    if (!scan) {
      box.replaceChildren(h("p", { class: "muted" }, h("span", { class: "spinner", "aria-hidden": "true" }), "Reading your models from LM Studio…"));
      scan = await api("/api/scan", {});
      renderModels();
      notePutBack(scan);
    }
    testing = await api("/api/tests");
  } catch (e) { box.replaceChildren(h("p", { class: "bad-text" }, e.message)); return; }
  if (!picked.tests.size && !picked.preset) {
    setPreset("standard", false);
    testing.models.filter((m) => m.selected).forEach((m) => picked.rels.add(m.rel));
  }
  for (const rel of [...picked.rels]) if (!testing.models.some((m) => m.rel === rel)) picked.rels.delete(rel);
  renderTesting();
}

function setPreset(p, render = true) {
  picked.preset = p;
  picked.tests = new Set(testing.presets[p]);
  if (render) renderTesting();
}

// Seconds for the picked tests on one model: each applicable test, plus the shared 16K load.
function modelSeconds(m, tests) {
  let s = 0, base = false;
  for (const t of tests) if (m.estimate[t] != null) { s += m.estimate[t]; if (!["prefill_long", "recall_long", "mtp", "draft"].includes(t)) base = true; }
  return s + (base ? m.estimate._load || 0 : 0);
}
const pickedModels = () => testing.models.filter((m) => picked.rels.has(m.rel));
const totalSeconds = (tests) => pickedModels().reduce((a, m) => a + modelSeconds(m, tests), 0);

function renderTesting() {
  const box = $("#testing");
  const models = pickedModels();
  const presets = h("div", { class: "presets" }, Object.keys(PRESET_INFO).map((p) =>
    h("button", { class: picked.preset === p ? "on" : "", title: PRESET_INFO[p][1], onclick: () => setPreset(p) },
      PRESET_INFO[p][0], h("small", {}, models.length ? "about " + dur(totalSeconds(testing.presets[p])) : "pick models below"))));

  const groups = Object.keys(KIND_TITLES).map((kind) => {
    const tests = testing.tests.filter((t) => t.kind === kind);
    return [h("div", { class: "group-title" }, KIND_TITLES[kind]), h("div", { class: "checklist" }, tests.map((t) => {
      const runs = models.filter((m) => m.estimate[t.id] != null);
      const secs = runs.reduce((a, m) => a + m.estimate[t.id], 0);
      const cb = h("input", { type: "checkbox", checked: picked.tests.has(t.id), onchange: (e) => { e.target.checked ? picked.tests.add(t.id) : picked.tests.delete(t.id); picked.preset = null; renderTesting(); } });
      const na = models.length - runs.length;
      return h("label", { title: t.about, class: runs.length || !models.length ? "" : "off" }, cb,
        h("span", {}, h("span", { class: "t-name" }, t.name), h("small", {}, t.about),
          na ? h("small", { class: "warn-text" }, `Doesn't apply to ${na} of the picked model${na === 1 ? "" : "s"}: ${[...new Set(models.filter((m) => m.estimate[t.id] == null).map((m) => m.skip[t.id] || "not applicable"))].join(" ")}`) : null),
        h("span", { class: "t-time" }, runs.length ? "~" + dur(secs) : "–"));
    }))];
  });

  const modelList = h("div", { class: "checklist" }, testing.models.map((m) => {
    const cb = h("input", { type: "checkbox", checked: picked.rels.has(m.rel), onchange: (e) => { e.target.checked ? picked.rels.add(m.rel) : picked.rels.delete(m.rel); renderTesting(); } });
    return h("label", { title: m.concrete }, cb,
      h("span", {}, h("span", { class: "t-name" }, shortName(m.rel)),
        h("small", {}, [(m.format || "").toUpperCase(), gib(m.weights_bytes), "max " + tok(m.model_max_context), m.selected ? "selected in LM Studio" : "other variant: loaded by file name"].join(" · ")),
        m.measured_speed ? null : h("small", {}, "Speed not measured yet, so its time is a guess.")),
      h("span", { class: "t-time" }, picked.tests.size ? "~" + dur(modelSeconds(m, [...picked.tests])) : ""));
  }));

  const total = totalSeconds([...picked.tests]);
  const long = total > 30 * 60;
  const busyTests = lastJobs.find((j) => j.kind === "tests" && isActive(j));
  const canRun = picked.tests.size && models.length;
  const runBox = h("div", { class: "run-box" + (long ? " long" : "") },
    h("div", { class: "grow" },
      h("b", { class: "big" }, canRun ? `${picked.tests.size} test${picked.tests.size === 1 ? "" : "s"} on ${models.length} model${models.length === 1 ? "" : "s"} · about ${dur(total)}` : "Pick at least one test and one model"),
      h("div", { class: long ? "warn-text" : "muted" }, long
        ? "This is a long run. It works in the background: start it, then come back to the Reports tab later. The estimate is rough; models that think before answering take longer."
        : "A rough estimate from each model's measured speed. Models that think before answering take longer."),
      busyTests ? h("div", { class: "warn-text" }, "A test run is already in progress: a new one waits until it finishes.") : null),
    h("button", { class: "primary", disabled: !canRun, title: "Start the tests in the background. You can watch progress in the panel at the bottom right, or leave and come back.", onclick: (e) => runTests(e.target, total) }, "Run tests"));

  const runs = testing.runs.length ? h("table", {},
    h("tr", {}, h("th", {}, "Started"), h("th", {}, "Preset"), h("th", {}, "Tests"), h("th", {}, "Models"), h("th", {}, "Results"), h("th", {}, "Status"), h("th", {}, "Took")),
    testing.runs.map((r) => h("tr", {}, h("td", {}, new Date(r.created_at).toLocaleString()), h("td", {}, r.preset || "custom"),
      h("td", { title: r.plan.tests.join(", ") }, r.plan.tests.length), h("td", { title: r.plan.rels.map(shortName).join(", ") }, r.plan.rels.length),
      h("td", {}, r.results), h("td", { class: r.status === "done" ? "good-text" : r.status === "running" ? "" : "warn-text", title: r.note || "" }, r.status + (r.note ? " ⓘ" : "")),
      h("td", {}, r.finished_at ? dur((new Date(r.finished_at) - new Date(r.created_at)) / 1000) : "")))) : h("p", { class: "muted" }, "No test runs yet.");

  box.replaceChildren(
    h("div", { class: "card" }, h("h3", {}, "1. Pick a preset, or tick tests yourself"), presets, ...groups.flat()),
    h("div", { class: "card" }, h("h3", {}, "2. Pick models"),
      h("div", { class: "bar" },
        h("button", { title: "Tick every model and variant in the library.", onclick: () => { testing.models.forEach((m) => picked.rels.add(m.rel)); renderTesting(); } }, "All"),
        h("button", { title: "Tick only the variant LM Studio uses for each model.", onclick: () => { picked.rels = new Set(testing.models.filter((m) => m.selected).map((m) => m.rel)); renderTesting(); } }, "Selected variants only"),
        h("button", { title: "Untick every model.", onclick: () => { picked.rels.clear(); renderTesting(); } }, "None")),
      modelList),
    runBox,
    h("div", { class: "card" }, h("h3", {}, "Past test runs"), h("p", { class: "muted" }, "Every result is kept. The reports use each model's newest result for each test."), runs));
}

async function runTests(btn, total) {
  const models = pickedModels();
  const msg = `Run ${picked.tests.size} test(s) on ${models.length} model(s)? About ${dur(total)}.\n\n` +
    "• Each model is loaded on its own as a test copy, next to whatever you already have loaded, then unloaded. Models you loaded yourself are left alone.\n" +
    "• LM Studio refuses a load that won't fit in memory: those tests are skipped and the report says why.\n" +
    "• Don't load or unload these models in LM Studio until it finishes.\n" +
    "• No settings are changed, except that the Draft MTP test on a variant loaded by file name switches MTP in its settings file and puts the file back afterwards.\n" +
    "• Keep the app open. Stop the run any time from the panel at the bottom right. Completed results are kept.";
  if (!await ask(msg)) return;
  btn.disabled = true;
  try {
    const s = await api("/api/sdk");
    if (!s.installed && !(await installSdk(btn))) return;
    const done = runJob("/api/tests/run", { tests: [...picked.tests], rels: [...picked.rels], preset: picked.preset });
    status("Tests started. Progress is in the panel at the bottom right; results appear in Reports as each test finishes.", "good-text");
    setTimeout(() => api("/api/tests").then((t) => { testing = t; renderTesting(); }), 1500);
    done.then(() => { status("Test run finished: see Reports.", "good-text"); if (!$("#tab-reports").classList.contains("hidden")) loadReports(); },
      (e) => status("Test run: " + e.message, e.message === "Stopped." ? "muted" : "bad-text"))
      .finally(() => { if (!$("#tab-testing").classList.contains("hidden")) loadTesting(); });
  } catch (e) { status(e.message, "bad-text"); }
  finally { btn.disabled = false; }
}
