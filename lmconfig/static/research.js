"use strict";

const RESEARCH_FIELDS = {
  temperature: {key:"temperature", title:"Temperature", hint:"Higher values give replies more variety."},
  top_k: {key:"topKSampling", title:"Top K", hint:"Limits the number of choices for each next token."},
  top_p: {key:"topPSampling", title:"Top P", hint:"Lower values favor the most likely choices."}
};

function samplerText(value) {
  if (value == null) return "Default";
  if (typeof value === "object" && "checked" in value) return value.checked ? show(value.value) : "Off";
  return show(value);
}

// Never combine card examples with values we can actually write. The server uses the same first file.
function researchSettings(report, variant) {
  const config = report.docs.find(d => d.kind === "File defaults");
  let fields = [], unreadable = false;
  try {
    fields = JSON.parse(variant?.current_text || "{}").operation?.fields ?? [];
    if (!Array.isArray(fields) || fields.some(f => !f?.key)) throw Error();
  } catch { unreadable = true; fields = []; }
  const offline = !variant, wrongSize = !!variant && variant.weights_bytes !== report.size;
  const old = Date.now() - Date.parse(report.date) > 14 * 86400000;
  const entries = [], samplers = {};
  for (const [name, field] of Object.entries(RESEARCH_FIELDS)) {
    const raw = fields.find(f => f.key === "llm.prediction." + field.key)?.value;
    samplers[name] = raw;
    const value = config?.values[name];
    if (!Number.isFinite(value) || (name === "top_k" && value <= 0)) continue;
    const saved = raw && typeof raw === "object" ? (raw.checked ? raw.value : "Off") : raw;
    const others = new Set(report.docs.flatMap(d => [d.values[name]].flat()).filter(n => Number.isFinite(n) && n !== value));
    const matches = !offline && !wrongSize && !unreadable && saved === value;
    const editable = !offline && !wrongSize && !unreadable && !matches;
    entries.push({...field, name, value, saved, matches, editable, alternatives:[...others],
      selected:editable && !others.size && !old});
  }
  const inputs = {context:variant?.proposed_context ?? null, samplers};
  return {config, entries, offline, wrongSize, unreadable, old, inputs};
}

// Report raw relative changes. A shorter wait is good, even though the percentage change is negative.
function researchMetrics(trial, compareLoad = false) {
  const {before, after} = trial;
  const mismatch = (compareLoad ? ["prompt_tokens"] : ["loaded_context","prompt_tokens"]).some(key =>
    before[key] != null && after[key] != null && before[key] !== after[key]);
  function metric(key, label, unit, lower) {
    const a = before[key], b = after[key];
    const valid = [a,b].every(n => Number.isFinite(n) && n > 0);
    const raw = valid && !mismatch ? (b-a) / a * 100 : null;
    const delta = Number.isFinite(raw) ? Math.round(raw * 10) / 10 : null;
    const direction = lower ? (delta < 0 ? "less wait" : "more wait") : (delta > 0 ? "faster" : "slower");
    const change = delta == null ? (mismatch ? "Different inputs" : "No comparison") :
      delta === 0 ? "About the same" : Math.abs(delta).toLocaleString() + "% " + direction;
    const tone = delta == null || Math.abs(delta) < 3 ? "" : (lower ? delta < 0 : delta > 0) ? "good" : "warn";
    return {label, unit, lower, a, b, delta, change, tone, mismatch};
  }
  return [metric("tokens_per_second","Generation speed","tokens/s",false),
          metric("time_to_first_token_s","Time to first token","s",true)];
}

function researchSummary(metrics) {
  const [speed, wait] = metrics;
  if (speed.mismatch) return "These runs used different inputs.";
  if (metrics.some(m => m.delta == null)) return "Some measurements are missing.";
  if (speed.tone && wait.tone) {
    if (speed.tone === wait.tone) return speed.tone === "good" ?
      "The reply started sooner and came out faster." : "The reply started later and came out slower.";
    return speed.tone === "good" ? "Faster writing, but a longer wait to start." : "A shorter wait, but slower writing.";
  }
  if (speed.tone) return speed.tone === "good" ? "Faster writing with a similar wait." : "Slower writing with a similar wait.";
  if (wait.tone) return wait.tone === "good" ? "A shorter wait with similar writing speed." : "A longer wait with similar writing speed.";
  return "Both results were within 3% of the original.";
}

// Check the whole setup, including settings that weren't selected for the test.
function sameTrialSetup(trial, target, inputs, applied = false) {
  if (!trial || trial.target !== target) return false;
  if (!inputs) return true;
  if (!trial.inputs?.samplers || inputs.context !== trial.inputs.context) return false;
  return Object.keys(RESEARCH_FIELDS).every(name => {
    const expected = applied && trial.changes[name] ? trial.changes[name].after : trial.inputs.samplers[name];
    return samplerText(inputs.samplers[name]) === samplerText(expected);
  });
}

function trialMatches(trial, entries, selected, target, inputs) {
  if (!sameTrialSetup(trial, target, inputs) || Object.keys(trial.changes).length !== selected.size) return false;
  return [...selected].every(name => {
    const entry = entries.find(e => e.name === name);
    const change = trial.changes[name];
    return !!entry?.editable && !!change && samplerText(change.before) === samplerText(entry.saved)
      && samplerText(change.after) === String(entry.value);
  });
}

function researchChart(trial, compareLoad = false) {
  const metrics = researchMetrics(trial, compareLoad);
  const chart = h("div", {class:"speed-chart"},
    h("p", {class:"speed-summary"}, researchSummary(metrics)));
  for (const m of metrics) {
    const max = Math.max(0, ...[m.a,m.b].filter(Number.isFinite));
    const track = (label, value) => {
      const valid = Number.isFinite(value) && value > 0;
      const bar = h("span");
      bar.style.width = (valid ? value / max * 100 : 0) + "%";
      const display = valid ? (value < 0.01 ? value.toPrecision(2) : value.toLocaleString(undefined,
        {maximumFractionDigits: value < 1 ? 3 : 2})) + " " + m.unit : "Unavailable";
      return h("div", {class:"speed-row"}, h("span", {}, label),
        h("div", {class:"speed-track", "aria-hidden":"true"}, bar), h("b", {}, display));
    };
    chart.append(h("div", {class:"speed-group"},
      h("div", {class:"speed-title"}, h("strong", {}, m.label), h("span", {class:"delta " + m.tone}, m.change)),
      h("div", {class:"speed-key"}, m.lower ? "Shorter wait is better" : "More tokens per second is better"),
      track("Before", m.a), track("After", m.b)));
  }
  chart.append(h("p", {class:metrics[0].mismatch ? "warn-text" : "small muted"},
    metrics[0].mismatch ? "The prompt length or context differed. Run again for a fair comparison." :
    "One test per setup. Speed varies between runs. Check the replies for quality."));
  return chart;
}

function researchTestDetails(trial) {
  const runs = [trial.before, trial.after];
  const detail = h("details", {class:"disclosure"},
    h("summary", {}, icon("compare"), "Compare replies and test details"),
    h("p", {class:"muted"}, "Both runs asked for a five-point summary of the same text about distributed systems. Each reply had a 256-token limit and may be incomplete."),
    h("div", {class:"sample-grid"}, runs.map((run, i) => h("div", {},
      h("h4", {}, i ? "After" : "Before"),
      h("p", {class:"review"}, run.sample || "No sample text available."),
      h("div", {class:"muted small"}, [
        run.prompt_tokens != null && run.prompt_tokens + " input tokens",
        run.predicted_tokens != null && run.predicted_tokens + " output tokens",
        run.loaded_context && tok(run.loaded_context) + " context",
        run.stop_reason
      ].filter(Boolean).join(" · "))))));
  return detail;
}

function researchChanges(changes) {
  return h("div", {class:"review-changes"},
    h("div", {class:"changes-head"}, h("span",{}, "Setting"), "Before", h("span"), "After"), Object.entries(changes).map(([key,v]) =>
    h("div", {}, h("b", {}, RESEARCH_FIELDS[key]?.title || key), samplerText(v.before),
      icon("next", 16), h("strong", {}, samplerText(v.after)))));
}

function researchDialog(variant, preview, config, trial, testing) {
  const title = testing ? "Compare these settings?" : "Save these settings?";
  const settings = h("div", {class:"review-settings"}, h("h3", {}, "Selected changes"),
    researchChanges(preview.changes), h("p", {class:"muted small"}, "Source · ", sourceLink(config.url, sourceName(config.url))));
  const content = h("div", {class:"review-body" + (trial ? " has-comparison" : "")},
    h("h2", {tabindex:"-1",autofocus:true}, title), h("p", {class:"muted"}, variant.concrete));
  if (testing) {
    settings.append(h("p", {}, "We’ll load a test copy twice with the same proposed load settings and prompt. Each run generates up to 256 tokens."),
      h("p", {class:"muted small"}, "The report keeps the results and sample replies. Your model settings stay unchanged until you save."));
  } else {
    if (!trial) settings.append(h("p", {class:"muted"}, "You’re saving without a new speed test."));
    settings.append(h("p", {}, "Only these settings will change. You can undo this save in History."));
  }
  if (trial) {
    content.append(h("div", {class:"review-columns"},
      h("div", {class:"review-performance"}, h("h3", {}, "Speed comparison"), researchChart(trial),
        h("p", {class:"muted small"}, "Tested " + new Date(trial.measured_at).toLocaleString())),
      settings), researchTestDetails(trial));
  } else content.append(settings);
  return ask(content, testing ? "Run comparison" : "Save settings", testing ? "Cancel" : "Keep current settings");
}

function sourceLink(url, text) {
  return h("a", {href:url.startsWith("https://") ? url : null, target:"_blank", rel:"noopener noreferrer",
    title:url}, text, icon("external",14));
}

function sourceName(url) {
  return url.replace(/^https:\/\/(huggingface.co|github.com)\//, "").replace("/blob/main/", " / ");
}

function researchSources(report, config, variant) {
  const panel = h("details", {class:"disclosure sources"},
    h("summary", {}, icon("file"), "Sources and details", h("span", {class:"pill"}, report.docs.length)),
    h("p", {class:"muted"}, "Only supported settings from the first available generation file can be saved. Model cards give examples that may vary by task."));
  const facts = [report.mode + " lookup", report.depth + " depth", report.workload, report.hardware].filter(Boolean);
  panel.append(h("p", {class:"small muted"}, facts.join(" · ")));
  if (report.reasoning?.length) panel.append(h("p", {}, "Reasoning levels reported by LM Studio · " + report.reasoning.join(", ")));
  report.docs.forEach((doc,i) => {
    const values = Object.entries(doc.values).map(([key,value]) =>
      (RESEARCH_FIELDS[key]?.title || key.replaceAll("_"," ")) + " " + [value].flat().join(" / "));
    panel.append(h("div", {class:"source-item"},
      h("div", {class:"source-title"}, "["+(i+1)+"]", sourceLink(doc.url,sourceName(doc.url)),
        h("span", {class:"pill"}, doc === config ? "Settings source" : doc.kind)),
      values.length ? h("p", {}, values.join("  ·  ")) : null,
      doc.summary && h("details",{}, h("summary", {}, "Read excerpt"), h("p", {class:"review muted"},doc.summary))));
  });
  for (const w of report.warnings) panel.append(h("p",{class:"warn-text"},w));
  if (variant) panel.append(h("button", {onclick:() => viewText(variant.rel,variant.current_text)}, "View saved settings file"));
  return panel;
}

function researchNotes(notes) {
  return notes.map(note => h("details", {class:"disclosure", open:true},
    h("summary", {}, icon("file"), note.provider + " review · " + note.model),
    h("p", {class:"muted small"}, "AI suggestions are for reference. Check them against the sources."),
    h("p", {class:"review"}, note.text),
    note.links.map(url => h("p", {}, sourceLink(url, url)))));
}

// Only refresh previously researched repositories. Never schedule a paid call.
async function refreshResearch(library) {
  if (localStorage.getItem("research-refresh") !== "yes") return;
  const {latest} = await api("/api/research/history", {});
  if (library !== scan) return;
  const targets = library.models.flatMap(m => m.variants).flatMap(v => {
    const saved = latest[v.rel];
    if (!saved || (saved.size === v.weights_bytes && Date.now() - Date.parse(saved.date) < 14*86400000)) return [];
    return [{rel:v.rel, repo:saved.repo}];
  });
  if (targets.length) {
    const done = await runJob("/api/research", {targets:targets.slice(0,500)});
    status(done.completed + " research reports refreshed." + (done.failed.length ? " Some sources were unavailable." : ""));
  }
}

// Only one active view owns the controls. Background jobs may finish after navigation.
async function researchTab(saved = null) {
  const form = $("#research-form"), results = $("#research-results"), notice = $("#research-status");
  const tools = $("#research-tools");
  let requestedReport = researchTab.reportId;
  researchTab.reportId = null;
  const row = (...items) => h("div", {class:"row"}, ...items);
  const label = (title, control, wide=false) => h("label", {class:wide ? "wide" : ""}, title, control);
  const select = values => h("select", {}, values.map(v => h("option", {value:v}, v)));
  const button = (title, fn, cls="", glyph=null) => h("button", {class:cls,
    onclick:e => busy(e.currentTarget, "Working…", async () => {
      try { await fn(); }
      catch (err) { if (current()) announce(err.message, "bad-text"); else status(err.message, "bad-text"); }
    })}, glyph && icon(glyph), title);
  const tip = text => h("p", {class:"muted"}, text);
  const generation = (researchTab.generation || 0) + 1;
  researchTab.generation = generation;
  const current = () => researchTab.generation === generation;
  function announce(text, tone="") {
    notice.className = tone;
    notice.textContent = text;
    if (tone === "bad-text") notice.scrollIntoView({block:"nearest"});
  }
  tools.replaceChildren();
  results.inert = false;
  form.replaceChildren(tip("Reading research reports…"));
  results.replaceChildren();
  announce("");
  try {
    const items = (scan?.models || []).flatMap(m => m.variants.map(v => ({...v, key:m.model_key})));
    const {library:cached, latest} = await api("/api/research/history", {});
    if (!current()) return;
    const live = new Map(items.map(v => [v.rel, v]));
    const picker = select([...new Set([...live.keys(), ...cached])]);
    for (const option of picker.options) {
      const v = live.get(option.value);
      option.textContent = v?.concrete || option.value.replace(/\.json$/, "") + " · Report only";
    }
    const scanButton = button("Scan library", async () => {
      await rescan();
      notePutBack(scan);
      await refreshResearch(scan);
      await researchTab();
    }, picker.length ? "" : "primary", "scan");
    if (!picker.length) {
      form.replaceChildren(h("div", {class:"card welcome"},
        h("div", {class:"symbol"}, icon("research",30)),
        h("h3", {}, scan ? "No models found" : "Start with your library"),
        tip(scan ? "Check your connection and make sure you’ve downloaded a model in LM Studio." :
          "Scan to choose a model. We’ll look for its published settings only when you ask."),
        row(scanButton, h("button", {onclick:() => openTab("connect")}, "Check connection"))));
      results.append(researchGuide());
      return;
    }
    tools.append(scanButton);
    if ([...picker.options].some(o => o.value === researchTab.selected)) picker.value = researchTab.selected;
    else if (items.some(v => latest[v.rel])) picker.value = items.find(v => latest[v.rel]).rel;
    const repo = h("input", {placeholder:"owner/model", spellcheck:"false"});
    const guess = rel => latest[rel]?.repo || rel.replaceAll("\\","/").split("/").slice(0,2).join("/").replace(/\.json$/, "");
    const mode = select(["Standard","Local","Cloud","Hybrid"]);
    const modes = ["Sources only","Local AI","Cloud AI","Local and cloud AI"];
    [...mode.options].forEach((option,i) => { option.textContent = modes[i]; });
    const depth = select(["Quick","Standard","Deep"]);
    depth.value = "Standard";
    const task = select(["General","Coding","Reasoning","Creative writing"]);
    const local = select([...new Set(items.map(v => v.key))]);
    const provider = select(["OpenAI","Gemini","Anthropic","OpenRouter","Custom"]);
    const model = h("input", {placeholder:"Provider model ID"});
    const key = h("input", {type:"password", autocomplete:"off", placeholder:"Used for this run only"});
    const endpoint = h("input", {placeholder:"https://example.com/v1"});
    const limit = h("input", {type:"number", min:1, max:500, value:1});
    const custom = label("API base URL", endpoint, true);
    const auto = h("input", {type:"checkbox", checked:localStorage.getItem("research-refresh") === "yes",
      onchange:e => localStorage.setItem("research-refresh", e.target.checked ? "yes" : "no")});
    const hardware = h("input", {value:scan ? [scan.host.os,scan.host.machine,gib(scan.memory.total_bytes)+" RAM",
      scan.memory.unified ? "unified memory" : ""].filter(Boolean).join(" ") : "", maxlength:120});
    const hardwareRow = row(label("Hardware shared with AI (optional)",hardware,true));
    const cloudRow = row(label("Provider",provider), custom, label("Cloud model",model),
      label("API key",key), label("Max cloud requests",limit));
    const localRow = row(label("LM Studio research model", local,true), tip("May load this model into memory."));
    const useCloud = () => ["Cloud","Hybrid"].includes(mode.value);
    const useLocal = () => ["Local","Hybrid"].includes(mode.value);
    const description = tip("");
    const optionHint = h("span");
    function update() {
      optionHint.textContent = [mode.value !== "Standard" && mode.selectedOptions[0].textContent,
        depth.value !== "Standard" && depth.value, task.value !== "General" && task.value].filter(Boolean).join(" · ");
      hardwareRow.classList.toggle("hidden", !useLocal() && !useCloud());
      cloudRow.classList.toggle("hidden", !useCloud());
      localRow.classList.toggle("hidden", !useLocal());
      custom.classList.toggle("hidden", provider.value !== "Custom");
      description.textContent = ({Quick:"Reads the model card and generation config on Hugging Face.",
        Standard:"Also checks the base model when the card identifies one.",
        Deep:"Also checks the latest llama.cpp and MLX LM releases on GitHub."})[depth.value]
        + (useCloud() && depth.value === "Deep" && provider.value === "OpenAI" ? " Enables one paid web search tool call per review." : "");
    }
    mode.onchange = depth.onchange = task.onchange = update;
    provider.onchange = () => { key.value = ""; update(); };
    update();
    const options = h("details", {class:"lookup-options"},
      h("summary", {}, icon("settings",16), "Lookup options",optionHint),
      row(label("Hugging Face repository",repo,true),label("Review mode",mode),
        label("Search depth",depth),label("Workload",task)), description, localRow, cloudRow, hardwareRow,
      h("label",{class:"auto-refresh"}, auto, " Refresh earlier reports on manual scans after 14 days or a file size change. Uses Hugging Face only, without AI."),
      button("Research all models", () => start(true)));
    const lookup = button("Find settings", () => start(false), "primary", "research");
    const lookupTitle = h("span");
    lookup.replaceChildren(icon("research"), lookupTitle);
    const searchCard = h("div", {class:"card lookup-card"},
      h("div", {class:"lookup-controls"}, h("div", {class:"symbol"}, icon("cube",24)),
        label("Model",picker,true), lookup), options);
    form.replaceChildren(searchCard);

    async function start(all) {
      const targets = (all ? items : [live.get(picker.value)]).map(v => ({
        rel:v.rel, repo:v.rel === picker.value ? repo.value.trim() : guess(v.rel)
      }));
      const b = {mode:mode.value, depth:depth.value, workload:task.value, targets};
      let msg = "Find published settings on Hugging Face for " + (all ? targets.length + " models" : "this model") + "?\n\n" +
        [...new Set(targets.map(t => t.repo))].join(", ");
      if (useCloud() || useLocal()) {
        b.hardware = hardware.value.trim();
        msg += "\nAI reviews include available reasoning choices and hardware details (" + (b.hardware || "none") + ").";
      }
      if (useLocal()) {
        b.localUrl = (await api("/api/settings")).lmstudio_url.replace(/\/+$/, "");
        b.local = local.value;
        msg += "\nSend public excerpts, format, weight size and workload to " + b.localUrl + " using " + b.local + ".";
      }
      if (useCloud()) {
        Object.assign(b, {model:model.value.trim(), provider:provider.value, key:key.value.trim(),
          budget:Number(limit.value), endpoint:endpoint.value.trim()});
        if (!b.key || !b.model || targets.length > b.budget || !limit.checkValidity()) {
          options.open = true;
          throw Error("Check the API key and cloud model, then set the request limit to at least " + targets.length + ".");
        }
        msg += "\nSend the repository IDs, public excerpts, format, weight size and workload to " +
          (b.provider === "Custom" ? b.endpoint : b.provider) + " using " + b.model +
          ". Up to " + targets.length + " paid requests. Provider charges may apply.";
        if (b.depth === "Deep" && b.provider === "OpenAI") msg += " Web search may incur additional charges.";
      }
      if (b.depth !== "Quick") msg += "\nWe’ll also check the base model if listed.";
      if (b.depth === "Deep") msg += "\nDeep search checks runtime releases on GitHub.";
      if (!await ask(msg + "\n\nThis saves a report and leaves your model unchanged.", "Start research")) return;
      key.value = "";
      announce("Looking up published settings… You can stop the lookup in Tasks.");
      const rel = picker.value;
      searchCard.inert = true;
      results.inert = true;
      try {
        const done = await runJob("/api/research", b);
        if (!current()) { reload(); return; }
        for (const target of targets) {
          if (!done.failed.includes(target.repo)) latest[target.rel] = {repo:target.repo};
        }
        if (done.failed.length) {
          announce("No sources found for " + done.failed.join(", ") + ". Check the repository or connection. Any earlier reports are unchanged.", "warn-text");
          options.open = true;
        } else {
          options.open = false;
          announce(all ? done.completed + " reports ready. Model settings are unchanged." : "");
        }
        if (rel === picker.value && done.completed) { saved = null; await load(); }
      } catch (e) { if (current()) announce(e.message, "bad-text"); }
      finally { searchCard.inert = false; if (current()) results.inert = false; }
    }
    let loadNumber = 0;
    async function load() {
      const rel = picker.value;
      const request = ++loadNumber;
      researchTab.selected = rel;
      options.classList.toggle("hidden", !live.has(rel));
      lookup.classList.toggle("hidden", !live.has(rel));
      lookup.disabled = true;
      repo.value = guess(rel);
      results.replaceChildren(tip("Checking for previous reports…"));
      const {reports} = await api("/api/research/history", {rel});
      if (!current() || rel !== picker.value || request !== loadNumber) return;
      lookup.disabled = false;
      lookupTitle.textContent = reports.length ? "Refresh research" : "Find settings";
      lookup.classList.toggle("primary", !reports.length);
      results.replaceChildren();
      if (!reports.length) {
        results.append(researchGuide());
        return;
      }
      const history = h("select", {"aria-label":"Research report"}, reports.map((r,i) => h("option", {value:i},
        (i === 0 ? "Latest · " : "") + new Date(r.date).toLocaleString() + (r.trial ? " · Tested" : "") + " · " + r.mode + " · " + r.workload)));
      const fromReports = requestedReport;
      if (saved?.rel === rel || requestedReport != null) {
        const index = reports.findIndex(r => r.id === (requestedReport ?? saved.id));
        requestedReport = null;
        if (index >= 0) history.value = String(index);
      }
      const panel = h("div", {class:"report-body"});
      const meta = h("div", {class:"report-meta"});
      results.append(meta, panel);
      history.onchange = () => {
        const report = reports[history.value];
        meta.replaceChildren(h("span", {class:"report-label"}, icon("file",16),
          "Report from " + report.repo), reports.length > 1 ? history :
          h("span", {}, new Date(report.date).toLocaleString()));
        renderResearchReport(panel, report, live.get(rel), saved, reload, fromReports === report.id);
      };
      history.onchange();
    }
    picker.onchange = () => {
      announce("");
      options.open = false;
      load().catch(e => announce(e.message,"bad-text"));
    };
    await load();

  } catch (e) { if (current()) announce(e.message, "bad-text"); }
  function reload() {
    if (!$("#tab-research").classList.contains("hidden")) researchTab();
  }
}

function researchGuide() {
  const steps = [
    ["research", "Find settings", "Check the model’s published defaults on Hugging Face."],
    ["compare", "Compare results", "See the changes, then test speed and compare sample replies."],
    ["save", "Choose what to keep", "Save only the settings you want. Undo a save in History."]
  ];
  return h("div", {class:"research-guide"}, steps.map(([glyph,title,text],i) =>
    h("div", {class:"card"}, h("div", {class:"symbol"},icon(glyph,22)),
      h("h3", {}, (i+1) + ". " + title), h("p", {class:"muted"},text))));
}

function renderResearchReport(panel, report, variant, saved, reload, fromReports) {
  const {config, entries, offline, wrongSize, unreadable, old, inputs} = researchSettings(report,variant);
  const avail = entries.filter(e => e.editable);
  const justSaved = saved?.rel === variant?.rel && saved?.id === report.id &&
    Object.keys(saved.changes).every(name => entries.some(e => e.name === name && e.matches));
  const previous = new Set(Object.keys(report.trial?.changes || {}));
  const preferred = avail.filter(e => e.selected).map(e => e.name);
  const repeat = [...previous].every(name => preferred.includes(name)) &&
    trialMatches(report.trial, entries, previous, scan?.target, inputs);
  const selected = new Set(justSaved ? [] : repeat ? previous : preferred);
  const locked = offline || wrongSize || unreadable;
  const allSaved = !locked && entries.length && entries.every(e => e.matches);
  const warnings = [];
  if (offline) warnings.push("Report only. Scan the library to check this model’s current settings.");
  else if (wrongSize) warnings.push("This model file has changed. Refresh research before testing or saving.");
  else if (unreadable) warnings.push("We couldn’t read this settings file. Check it in LM Studio and scan again.");
  else if (old) warnings.push("This report is over 14 days old. Refresh it to check for newer settings.");
  if (config && !config.url.startsWith("https://huggingface.co/" + report.repo + "/")) {
    warnings.push("These defaults come from the base model. Check the source before saving.");
  }
  const conflicts = entries.filter(e => e.alternatives.length);
  if (conflicts.length) warnings.push("Sources disagree about " + conflicts.map(e => e.title).join(", ") +
    ". Other examples are shown for reference.");
  panel.replaceChildren();
  if (justSaved) {
    const changed = Object.entries(saved.changes);
    const receipt = changed.length === entries.length ? "" : " · " + changed.map(([name, change]) =>
      RESEARCH_FIELDS[name].title + " " + samplerText(change.before) + " → " + samplerText(change.after)).join(", ");
    panel.append(h("div", {class:"save-receipt",role:"status"}, icon("check",22),
      h("div", {}, h("strong", {}, "Saved and verified" + receipt),
        h("div", {}, "Reload this model in LM Studio to use the changes. Undo with snapshot #" + saved.snapshot + ".")),
      h("button", {onclick:() => { loadHistory.snapshotId = saved.snapshot; openTab("history"); }}, "View history")));
  }
  for (const w of warnings) panel.append(h("p", {class:"notice-line warn-text"}, w));
  const statusBadge = h("span", {class:"pill", role:"status"});
  const heading = h("div", {class:"section-head"}, h("h3", {}, "Model settings"), statusBadge);
  const settings = h("div", {class:"card setting-panel"}, heading);
  const board = h("div", {class:"research-board"}, settings);
  const testedSaved = !locked && sameTrialSetup(report.trial, scan?.target, inputs, true);
  const prior = allSaved && (justSaved ? saved.changes : testedSaved ? report.trial.changes : null);
  const controls = [], side = h("div", {class:"card trial-panel"});
  const extras = h("div", {class:"research-extras"});
  let working = false, feedback = "", error = false;
  const message = h("div", {class:"action-feedback",role:"status"});
  const testButton = h("button", {class:"primary", onclick:() => review(true)});
  const saveButton = h("button", {onclick:() => review(false)});
  const sourcePanel = researchSources(report,config,variant);

  if (entries.length) {
    const rows = h("tbody");
    const table = h("table", {class:"settings-table", "aria-label":"Settings before and after"},
      h("thead", {}, h("tr", {}, ["Setting", prior ? justSaved ? "Before save" : "Before test" : "Current", "", allSaved ? "Saved now" : "Published"].map(t => h("th",{scope:"col"},t)))), rows);
    for (const entry of entries) {
      const {title, name, hint, editable, matches, value, alternatives} = entry;
      const box = editable ? h("input", {type:"checkbox", checked:selected.has(name),
        "aria-label":"Include " + title, onchange:e => {
          e.target.checked ? selected.add(name) : selected.delete(name);
          feedback = "";
          refresh();
        }}) : null;
      if (box) controls.push(box);
      const description = h("div", {}, h("strong", {}, title), h("small", {},hint),
        alternatives.length ? h("small",{class:"warn-text"}, "Other sources · " + alternatives.join(", ")) : null);
      const before = offline || unreadable ? "Unknown" : samplerText(prior?.[name] ? prior[name].before : entry.saved);
      rows.append(h("tr", {},
        h("td", {}, h(box ? "label" : "div", {class:"setting-name"}, box, description)),
        h("td", {class:before === "Default" ? "muted" : ""}, before),
        h("td", {}, matches && !prior?.[name] ? null : icon("next",16)), h("td", {}, h("strong", {}, value),
          matches && h("span", {class:"saved-label"}, icon("check",14), "Saved"))));
    }
    settings.append(table);
    if (prior && Object.values(prior).some(c => c.before == null)) {
      settings.append(h("p", {class:"default-help"}, "“Default” means LM Studio chose the value before this change."));
    } else if (!offline && !unreadable && entries.some(e => e.saved == null)) {
      settings.append(h("p", {class:"default-help"}, "“Default” means LM Studio chooses the value. It may already use the published setting."));
    }
    const reveal = h("button", {class:"text-button",onclick:() => {
      sourcePanel.open = true;
      sourcePanel.scrollIntoView({block:"nearest"});
      sourcePanel.querySelector("summary").focus({preventScroll:true});
    }}, "View " + report.docs.length + (report.docs.length === 1 ? " source" : " sources"), icon("next",15));
    settings.append(h("div", {class:"setting-footer"}, reveal,
      avail.length > 1 && h("button", {class:"text-button",onclick:() => {
        const check = selected.size !== avail.length;
        controls.forEach(c => { c.checked = check; });
        selected.clear();
        if (check) avail.forEach(e => selected.add(e.name));
        feedback = "";
        refresh();
      }}, "Select all")));
  } else {
    heading.replaceChildren(h("h3", {}, "No settings to apply"));
    settings.append(h("p", {class:"muted"}, "We didn’t find a supported temperature, Top K or Top P in the generation file. You can still read the sources below."),
      h("p", {}, "Check the repository under Lookup options if this isn’t the model you expected."));
  }
  panel.append(board, extras);
  if (avail.length || (offline && report.trial) || allSaved) board.append(side);
  else board.classList.add("single");
  panel.append(...researchNotes(report.notes), sourcePanel);

  function refresh() {
    const trial = report.trial;
    const matchesTrial = trialMatches(trial, entries, selected, scan?.target, inputs);
    const savedCount = entries.filter(e => e.matches).length;
    const summary = allSaved ? "All saved" : locked ? "View only" : selected.size ? selected.size + " selected · Not saved" :
      savedCount ? savedCount + " of " + entries.length + " match" : "None selected";
    statusBadge.className = "pill" + (allSaved ? " good" : selected.size ? " pending" : "");
    statusBadge.textContent = summary;
    const bulk = settings.querySelector(".setting-footer button:nth-child(2)");
    if (bulk) {
      bulk.disabled = working;
      bulk.textContent = selected.size === avail.length ? "Clear selection" : "Select all";
    }
    controls.forEach(c => { c.disabled = working; });
    side.replaceChildren();
    extras.replaceChildren();
    if (trial) {
      const tested = h("div", {class:"tested-result"},
        h("div", {class:"section-head"},h("h3", {}, "Speed comparison"),
          h("span", {class:"small muted"}, new Date(trial.measured_at).toLocaleDateString())),
        researchChart(trial));
      if (matchesTrial || (testedSaved && !selected.size) || offline) {
        if (!matchesTrial) tested.prepend(h("div", {class:"small muted"}, "Last test · " + trial.target));
        side.append(tested);
      } else {
        extras.append(h("details", {class:"disclosure"},
          h("summary", {},icon("history"), "View previous test · Different settings or device"), tested));
      }
      const detail = researchTestDetails(trial);
      detail.querySelector("summary").after(h("p", {class:"muted small"},
        "Tested " + new Date(trial.measured_at).toLocaleString() + " on " + trial.target), researchChanges(trial.changes));
      if (side.contains(tested)) extras.append(detail);
      else extras.firstChild.append(detail);
    }
    if (!side.childElementCount && avail.length) {
      side.append(h("div", {class:"trial-intro"},
        h("div", {class:"section-head"}, h("h3", {}, "Speed comparison"),h("span", {class:"pill"}, "Not tested")),
        h("p", {class:"muted"}, "Run the same prompt with your current settings and the selected changes."),
        h("div", {class:"measure"}, icon("speed",22),h("div",{}, h("strong", {}, "Generation speed"),h("small", {}, "How fast the reply is written"))),
        h("div", {class:"measure"}, icon("time",22),h("div",{}, h("strong", {}, "Time to first token"),h("small", {}, "How long you wait for a reply to start")))));
    }
    if (avail.length) {
      if (!working) {
        testButton.replaceChildren(icon("compare"), matchesTrial ? "Test again" : "Compare settings");
        saveButton.replaceChildren(matchesTrial ? "Review & save" : "Save without testing");
        saveButton.classList.toggle("primary", !!matchesTrial);
        testButton.classList.toggle("primary", !matchesTrial);
        testButton.disabled = saveButton.disabled = !selected.size;
      }
      message.className = "action-feedback" + (error && feedback ? " bad-text" : "");
      message.textContent = feedback || (!selected.size ? "Select a setting to compare or save." : "");
      side.append(message, h("div", {class:"trial-actions"}, ...(matchesTrial ? [saveButton,testButton] : [testButton,saveButton])));
    } else if (allSaved) {
      if (!testedSaved) side.append(h("div",{class:"symbol"},icon("check",24)), h("h3", {}, "Settings match"),
        h("p", {class:"muted"}, "Your saved values match the published settings. There’s nothing new to test or save."));
      if (!justSaved) side.append(h("button", {onclick:() => openTab("history")}, icon("history"), "View history"));
    }
  }

  async function review(test) {
    if (working || !selected.size) return;
    const b = {rel:variant.rel, id:report.id, fields:[...selected]};
    const attached = () => panel.isConnected && settings.isConnected && !$("#tab-research").classList.contains("hidden");
    let written = null;
    working = true;
    error = false;
    feedback = "";
    testButton.disabled = saveButton.disabled = true;
    refresh();
    activity(1);
    try {
      const preview = await api("/api/research/preview", b);
      b.preview = preview.text;
      if (!attached()) return;
      let trial = trialMatches(report.trial, entries, selected, scan?.target, inputs) ? report.trial : null;
      if (test) {
        if (!await researchDialog(variant, preview, config, null, true)) return;
        if (!(await api("/api/sdk")).installed) throw Error("Install the LM Studio SDK on the Models tab to run a comparison.");
        testButton.replaceChildren(h("span", {class:"spinner"}), "Comparing…");
        message.textContent = "Two test runs in progress. See Tasks for details or to stop.";
        trial = await runJob("/api/research/trial", b);
        report.trial = trial;
        if (!attached()) {
          status("Comparison ready in Research for " + variant.concrete + ". No settings saved.", "good-text");
          reload();
          return;
        }
        refresh();
      }
      if (!await researchDialog(variant, preview, config, trial, false)) {
        feedback = "Current settings kept. Your model hasn’t changed.";
        return;
      }
      message.textContent = "Saving and verifying…";
      written = await api("/api/research/apply", b);
      if (written.verify_failed?.length || !written.written?.includes(b.rel)) {
        throw Error("Couldn’t verify the save. Check History and scan again.");
      }
      await rescan();
      if (attached()) {
        status("");
        await researchTab({rel:b.rel, id:b.id, snapshot:written.snapshot_id, changes:preview.changes});
        $(".save-receipt")?.scrollIntoView({block:"nearest"});
      } else {
        status("Settings saved and verified. Undo in History, snapshot #" + written.snapshot_id + ".", "good-text");
        reload();
      }
    } catch (e) {
      error = true;
      feedback = written?.written?.includes(b.rel) && !written.verify_failed?.length ?
        "Settings saved, but the library couldn’t refresh. Scan again. " + e.message : e.message;
      if (!attached()) status(feedback, "bad-text");
    } finally {
      activity(-1);
      working = false;
      if (settings.isConnected) {
        refresh();
        if (attached()) (test ? testButton : saveButton).focus({preventScroll:true});
      }
    }
  }
  refresh();
  if (fromReports && extras.querySelector(".tested-result")) {
    extras.firstChild.open = true;
    extras.firstChild.scrollIntoView({block:"nearest"});
  }
}
