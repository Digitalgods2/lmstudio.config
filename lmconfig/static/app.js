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
async function busy(btn, label, fn) {
  const old = btn.textContent; btn.disabled = true; btn.textContent = label;
  try { return await fn(); }
  catch (e) { status(e.message, "bad-text"); }
  finally { btn.disabled = false; btn.textContent = old; }
}
const gib = (n) => n == null ? "?" : (n / GIB).toFixed(1) + " GiB";
const tok = (n) => n == null ? "default" : n >= 1024 ? (n / 1024).toLocaleString() + "K" : String(n);
const show = (v) => v === undefined || v === null ? "(not set)" : typeof v === "object" ? JSON.stringify(v) : String(v);
function viewText(title, text) { $("#viewer-text").textContent = title + "\n\n" + (text ?? "(file did not exist)"); $("#viewer").showModal(); }

// ---------------------------------------------------------------- tabs
document.querySelectorAll("nav button").forEach((b) => b.addEventListener("click", () => {
  document.querySelectorAll("nav button").forEach((x) => x.classList.toggle("active", x === b));
  document.querySelectorAll("main > section").forEach((s) => s.classList.toggle("hidden", s.id !== "tab-" + b.dataset.tab));
  if (b.dataset.tab === "history") loadHistory();
  if (b.dataset.tab === "settings") loadSettings();
}));

// ---------------------------------------------------------------- models
let scan = null;
$("#scan").addEventListener("click", (e) => busy(e.target, "Scanning…", async () => {
  status("Reading models and configs…");
  scan = await api("/api/scan", {});
  renderModels();
  status("Scanned " + scan.target, "good-text");
}));

function renderModels() {
  const box = $("#models"); box.replaceChildren();
  const m = scan.memory;
  $("#scan-summary").textContent = `${scan.host.hostname} · ${gib(m.total_bytes)} RAM${m.unified ? " (unified)" : ""} · budget ${gib(scan.budget_bytes)} (${scan.budget_why})`;
  if (!scan.host.downloads_mounted) box.append(h("p", { class: "warn-text" }, `Models folder ${scan.host.downloads_folder} isn't available (external drive not mounted?).`));
  for (const row of scan.models) box.append(modelCard(row));
  if (scan.orphan_configs.length) box.append(h("p", { class: "muted" }, `Configs for models no longer in the library are left alone: ${scan.orphan_configs.join(", ")}`));
  updateApply();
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
  return [bar, h("span", { class: "muted" }, `${gib(v.weights_bytes + kv + v.overhead_bytes)} of ${gib(total)} at full context`)];
}

function variantBlock(row, v) {
  const changed = v.changes.length > 0;
  const cb = h("input", { type: "checkbox", "data-rel": v.rel, checked: changed, disabled: !changed, onchange: updateApply });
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
  block.append(h("div", { class: "bar" },
    h("button", { onclick: () => viewText("Current: " + v.rel, v.current_text) }, "View current file"),
    changed && h("button", { onclick: () => viewText("Proposed: " + v.rel, v.proposed_text) }, "View proposed file"),
    h("button", { onclick: (e) => runBenchmark(e.target, v) }, "Benchmark"),
    h("span", { class: "muted", id: "bench-" + CSS.escape(v.rel) })));
  return block;
}

function updateApply() { $("#apply").disabled = !document.querySelector("#models input[type=checkbox]:checked"); }

$("#apply").addEventListener("click", (e) => busy(e.target, "Applying…", async () => {
  const rels = [...document.querySelectorAll("#models input[type=checkbox]:checked")].map((c) => c.dataset.rel);
  if (!confirm(`Back up and then write optimized settings for ${rels.length} model file(s)?`)) return;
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
    h("button", { class: "primary", onclick: (e) => installSdk(e.target) }, "Install SDK"));
  b.classList.remove("hidden");
  return s;
}
async function installSdk(btn) {
  if (!confirm("Install the LM Studio Python SDK (pip package 'lmstudio') into this app's Python environment?")) return false;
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
  if (!confirm(`Load ${v.concrete} with the proposed settings, run a ~3,000-token test prompt, then unload it?\n\nThis uses up to ${gib(v.weights_bytes)} of extra memory while it runs.`)) return;
  const out = document.getElementById("bench-" + CSS.escape(v.rel));
  await busy(btn, "Benchmarking…", async () => {
    out.textContent = "loading…";
    const r = await api("/api/benchmark", { rel: v.rel });
    out.textContent = `load ${r.load_seconds}s · first token ${r.time_to_first_token_s?.toFixed(2)}s for ${r.prompt_tokens} prompt tokens · ${r.tokens_per_second?.toFixed(1)} tokens/s · loaded context ${tok(r.loaded_context)}`;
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
      h("button", { class: "primary", onclick: () => useServer(f) }, "Use this")));
  }
}));

async function useServer(f) {
  const s = await api("/api/settings");
  const patch = { lmstudio_url: f.url, access: f.local ? "local" : "ssh" };
  if (!f.local) {
    const user = (s.ssh_target.includes("@") ? s.ssh_target.split("@")[0] : "");
    patch.ssh_target = (user ? user + "@" : "") + f.host;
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
      : h("p", { class: r.files.home_exists ? "good-text" : "bad-text" }, `${r.files.hostname} (${r.files.os}, Python ${r.files.python}): ${r.files.lmstudio_home}` + (r.files.home_exists ? `, ${r.files.config_count} per-model config files` : " not found"))));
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
  try { await api("/api/settings", data); $("#settings-msg").textContent = "Saved."; $("#settings-msg").className = "good-text"; }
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
      h("td", {}, h("button", { onclick: () => viewFile(s.id, f.id) }, "View"),
        s.kind !== "backup" ? " " : null,
        h("button", { onclick: (e) => restore(e.target, s, f.rel) }, s.kind === "backup" ? "Restore this file" : "Undo this file")))));
    box.append(h("div", { class: "card" },
      h("h3", {}, `#${s.id} ${s.kind}`, h("span", { class: "muted" }, new Date(s.created_at).toLocaleString()), h("span", { class: "pill" }, s.target), h("span", { class: "muted" }, s.note || "")),
      h("div", { class: "bar" }, h("button", { onclick: (e) => restore(e.target, s) }, s.kind === "backup" ? `Restore all ${s.file_count} files` : "Undo this snapshot")),
      files));
  }
}
async function viewFile(sid, fid) {
  const s = await api("/api/snapshot?id=" + sid);
  const f = s.files.find((x) => x.id === fid);
  viewText(`${f.rel} (snapshot #${sid})\n--- before ---`, (f.before ?? "(did not exist)") + "\n--- after ---\n" + (f.after ?? "(deleted)"));
}
async function restore(btn, s, rel) {
  if (!confirm(`Restore ${rel || "all files in snapshot #" + s.id} to how they were before snapshot #${s.id}? The current state is recorded first, so you can undo this.`)) return;
  await busy(btn, "Restoring…", async () => {
    let r;
    try { r = await api("/api/restore", { snapshot_id: s.id, rel }); }
    catch (e) {
      if (!/taken on/.test(e.message) || !confirm(e.message + "\n\nRestore anyway?")) throw e;
      r = await api("/api/restore", { snapshot_id: s.id, rel, force: true });
    }
    status(r.message || `Restored ${r.written.length} file(s); recorded as snapshot #${r.snapshot_id}.`, r.verify_failed?.length ? "bad-text" : "good-text");
    loadHistory();
  });
}

refreshSdk().catch(() => {});
