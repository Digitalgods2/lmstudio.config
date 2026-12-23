"use strict";

// Simple comparisons use the most recent attempt, including failed attempts.
// Keep the original historical values available through Advanced reports.
function measured(f, test) {
  const r = f.latest[test];
  return r?.status === "ok" ? r.result : null;
}
function recallTest(size) { return size >= 131072 ? "recall_long" : "recall"; }
function recallAt(f, size) { return measured(f, recallTest(size))?.sizes?.[size]; }
function speedRate(f) { return measured(f, "speed")?.tokens_per_second; }
function qualityResult(f, key) {
  const q = measured(f, key);
  return q && Number.isInteger(q.passed) && q.passed >= 0 && Number.isInteger(q.total) &&
    q.total > 0 && q.passed <= q.total ? q : null;
}
function dateLabel(iso) {
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) return "Date unknown";
  return day(iso) + (Date.now() - ms > 30 * 86400000 ? " · Over 30 days old" : "");
}
function reasonFor(f, test, size) {
  const r = f.latest[test];
  if (r?.status === "failed") return "Test failed";
  const part = r?.result?.sizes?.[size];
  if (part?.error) return "Test failed";
  const reason = part?.skipped || r?.result?.reason || "";
  if (/maximum context|too short|no multi-token|only load|aren't offered|no compatible/i.test(reason)) return "Unsupported";
  if (part?.skipped || r?.status === "skipped") return "Skipped";
  return r ? "No confirmed result" : "Not tested";
}
const simpleGoals = {
  everyday: { title: "Everyday tasks", tests: ["instructions", "reasoning"], chart: "quality",
    why: "Compares following instructions and solving short problems. Each category counts equally." },
  coding: { title: "Writing code", tests: ["coding"], chart: "quality",
    why: "Compares short coding exercises. These check specific answers and syntax, not entire projects." },
  documents: { title: "Reading long documents", chart: "recall",
    why: "Compares how many hidden details each model found at the same document length. This tests retrieval, not overall understanding." },
  automation: { title: "Automating tasks", tests: ["tools", "json", "instructions"], chart: "agents",
    why: "Compares choosing tools, producing structured data and following instructions. Each counts equally. The tools are simulated." },
  speed: { title: "Writing answers quickly", tests: ["speed"], chart: "fastest",
    why: "Compares writing speed on the same test. Times below estimate a 500-token reply, roughly 375 words in English, excluding loading and reading." },
  wait: { title: "Starting an answer quickly", tests: ["prefill"], chart: "ttft",
    why: "Compares the wait for the first part of an answer after sending about 6,000 English words to a loaded model." },
  memory: { title: "Using less memory", tests: ["memory"], chart: "mem-check",
    why: "Compares the measured increase in system memory at the same test setting. Other apps can affect it. Lower is better." },
  balance: { title: "Balancing speed and accuracy", tests: [...QUALITY.map(([id]) => id), "speed"], chart: "speed-quality",
    why: "Averages all five question categories equally. Among models within five percentage points of the highest accuracy, it favors faster writing." },
};
function goalTests(goal, size) { return simpleGoals[goal].tests || [recallTest(size)]; }
function goalResult(f, goal, size) {
  const tests = goalTests(goal, size);
  const missing = [], facts = [], scores = [], signature = [];
  for (const t of tests) {
    const r = measured(f, t);
    let value, label, group;
    if (t === "speed") {
      const rate = speedRate(f);
      if (Number.isFinite(rate) && rate > 0 && r.context > 0) {
        value = rate; group = r.context;
        label = "About " + f1(500 / rate) + " seconds for a reply";
      }
    } else if (t === "memory") {
      if (Number.isFinite(r?.measured_bytes) && r.measured_bytes > 0 && r.context > 0) {
        value = 1 / r.measured_bytes; group = r.context;
        label = gib(r.measured_bytes) + " used at " + kTok(r.context) + " tokens";
      }
    } else if (t === "prefill") {
      const seconds = r?.sizes?.[8192]?.time_to_first_token_s;
      if (Number.isFinite(seconds) && seconds > 0) {
        value = 1 / seconds; label = fSec(seconds) + " seconds to start";
      }
    } else if (t === "recall" || t === "recall_long") {
      const x = recallAt(f, size);
      if (validRecall(x)) {
        value = x.found / x.of; group = x.of;
        label = x.found + " of " + x.of + " details found at " + kTok(size);
      }
    } else {
      const q = qualityResult(f, t);
      if (q) {
        value = q.passed / q.total; group = q.total;
        label = q.passed + " of " + q.total + " correct on " + simpleTestNames[t];
      }
    }
    if (value == null) missing.push(t);
    else {
      facts.push(label); signature.push(group ?? t);
      if (goal !== "balance" || t !== "speed") scores.push(value);
    }
  }
  const dates = tests.map(t => f.latest[t]?.created_at).filter(Boolean).sort();
  const score = missing.length ? null : scores.reduce((a,b) => a+b, 0) / scores.length;
  const reason = missing.map(t => simpleTestNames[t] + " · " + reasonFor(f, t, size)).join(" / ");
  const detail = scores.length > 1 && score !== null ? fPct(score) + " average" +
    (goal === "balance" ? " · " + facts.at(-1) : "") : facts[0];
  return { f, score, signature: signature.join("/"), missing, reason, detail, facts, date: dates[0] };
}
const simpleTestNames = { speed: "Writing speed", memory: "Memory", tools: "Tool use", json: "Structured answers",
  instructions: "Following directions", coding: "Coding", reasoning: "Reasoning", prefill: "Reading speed",
  recall: "Finding details", recall_long: "Finding details in long documents", draft: "Draft model", mtp: "Draft MTP" };

function compareFor(rows, goal, size) {
  const results = rows.map(f => goalResult(f, goal, size));
  const eligible = results.filter(r => r.score !== null).sort((a,b) => b.score - a.score);
  const excluded = results.filter(r => r.score === null);
  if (new Set(eligible.map(r => r.signature)).size > 1)
    return { results, eligible, excluded, leaders: [], note: "Test settings or question counts differ. Retest together for a fair comparison." };
  let leaders = [];
  if (eligible.length) {
    const top = eligible[0].score;
    const byRate = ["speed", "wait", "memory"].includes(goal);
    leaders = eligible.filter(r => byRate ? top < r.score * 1.05 : top - r.score <= 0.05000001);
    if (goal === "balance") {
      leaders.sort((a,b) => speedRate(b.f) - speedRate(a.f));
      leaders = leaders.filter(r => speedRate(leaders[0].f) < 1.05 * speedRate(r.f));
    }
  }
  const note = !eligible.length ? "More testing needed" : eligible.length === 1 ? "One measured result" :
    !eligible[0].score ? "No successful answers" : leaders.length > 1 ? "Too close to call" : "Best measured result";
  if (!eligible[0]?.score) leaders = [];
  return { results: [...eligible, ...excluded], eligible, excluded, leaders, note };
}

// UI state lasts through refreshes. Only the preferred mode persists across launches.
let simpleMode = localStorage.getItem("lmconfig-report-mode") !== "advanced";
let simpleGoal = "balance", documentSize = null, simpleModel = "";
let comparisonSet = null;
const simpleButton = (text, onclick, cls = "") => h("button", { type: "button", class: cls, onclick }, text);
function reportMode(simple, chart) {
  simpleMode = simple;
  localStorage.setItem("lmconfig-report-mode", simple ? "simple" : "advanced");
  if (chart) reportOnlySelected = false;
  if (reportData) renderReports();
  if (chart) document.getElementById("report-" + chart)?.scrollIntoView({block:"start"});
}
function renderReports() {
  for (const [id, on] of [["simple-mode", simpleMode], ["advanced-mode", !simpleMode]]) {
    const btn = document.getElementById(id);
    btn.setAttribute("aria-pressed", String(on));
    btn.classList.toggle("on", on);
  }
  if (!simpleMode) return renderAdvancedReports();
  renderSimpleReports(buildFacts(reportData));
}
function planTests(tests, rows) {
  picked.tests = new Set(tests);
  picked.rels = new Set(rows.map(f => f.rel));
  picked.preset = null;
  openTab("testing");
}
function viewModel(f) {
  const index = scan.models.findIndex(m => m.variants.some(v => v.rel === f.rel));
  openTab("models");
  findModel.value = "";
  filterModels();
  document.getElementById("card-" + index)?.scrollIntoView({block:"center"});
}
function choice(values, selected, change, label) {
  const el = h("select", {"aria-label":label, onchange:e => change(e.target.value)},
    values.map(([id, name]) => h("option", {value:id}, name)));
  el.value = String(selected);
  return el;
}
function simpleP(text, cls = "muted") { return h("p", {class:cls}, text); }
function focusReport(id) {
  const section = document.getElementById(id);
  section.focus({preventScroll:true});
  section.scrollIntoView({block:"start"});
}
function modelName(f, rows) {
  return rows.some(x => x !== f && x.name === f.name) ? f.m.concrete || f.rel : f.name;
}
function closeOptions(leaders, rows, key) {
  const tied = leaders.map(r => r.f);
  if (key !== "speed") {
    const speeds = compareFor(tied, "speed");
    if (speeds.eligible.length === tied.length && speeds.leaders.length === 1) {
      return modelName(speeds.leaders[0].f, rows) + " writes fastest among these " + tied.length + ".";
    }
  }
  return tied.slice(0,2).map(f => modelName(f, rows)).join(" and ") +
    (tied.length > 2 ? " plus " + (tied.length-2) + " more" : "") + ".";
}
function summaryTile(rows, key, size) {
  const { leaders, eligible, note } = compareFor(rows, key, size);
  const first = leaders[0] || eligible[0];
  const names = leaders.length > 1 ? leaders.length + " models are close" :
    leaders.length ? modelName(first.f, rows) : note;
  return h("article", {class:"card sr-tile"},
    h("h3", {}, simpleGoals[key].title),
    h("strong", {}, names),
    simpleP(leaders.length > 1 ? closeOptions(leaders, rows, key) : leaders.length ? first.detail :
      eligible.length ? "Review the individual results below." : "Choose tests to get a recommendation."),
    leaders.length > 1 && h("small", {}, "Top result · " + first.detail),
    h("small", {class:"muted"}, eligible.length + " of " + rows.length + " measured" +
      (eligible.length === 1 ? " · No comparison yet" : "")),
    simpleButton("Compare", () => {
      simpleGoal = key; comparisonSet = null;
      renderReports(); focusReport("simple-comparison");
    }));
}
function comparisonPanel(rows) {
  const panel = h("section", {class:"card sr-panel", id:"simple-comparison", tabindex:"-1"});
  const output = h("div", {"aria-live":"polite"});
  const lengthBox = h("span", {});
  const toggle = h("details", {class:"sr-picker"});
  const selected = () => rows.filter(f => !comparisonSet || comparisonSet.has(f.rel));
  const summary = h("summary", {});
  const checks = h("div", {class:"sr-options"});
  function selectAll(on) {
    comparisonSet = on ? null : new Set();
    checks.querySelectorAll("input").forEach(el => el.checked = on);
    draw();
  }
  for (const f of rows) {
    const cb = h("input", {type:"checkbox", checked: !comparisonSet || comparisonSet.has(f.rel), onchange:e => {
      if (!comparisonSet) comparisonSet = new Set(rows.map(x => x.rel));
      if (e.target.checked) comparisonSet.add(f.rel); else comparisonSet.delete(f.rel);
      draw();
    }});
    checks.append(h("label", {}, cb, " ", modelName(f, rows)));
  }
  toggle.append(summary, h("div", {class:"bar"}, simpleButton("Select all", () => selectAll(true)),
    simpleButton("Clear", () => selectAll(false))), checks);
  function draw() {
    const group = selected();
    summary.textContent = "Choose models · " + group.length + " of " + rows.length + " selected";
    const goal = simpleGoals[simpleGoal];
    const { results, eligible, excluded, leaders, note } = compareFor(group, simpleGoal, documentSize);
    lengthBox.replaceChildren();
    if (simpleGoal === "documents") {
      lengthBox.append(choice(RECALL_COLS.map(n => [n, kTok(n) + " tokens · roughly " + fInt(n * .75) + " English words"]),
        documentSize, v => {
          documentSize = +v;
          $(".sr-tiles").children[2].replaceWith(summaryTile(rows, "documents", documentSize));
          draw();
          lengthBox.querySelector("select").focus({preventScroll:true});
        }, "Document length"));
    }
    output.replaceChildren(h("h4", {class:"sr-print"}, goal.title), simpleP(goal.why));
    if (!group.length) {output.append(simpleP("Select at least two models to compare."));return;}
    const headline = leaders.length === 1 && eligible.length > 1 ? "Try " + modelName(leaders[0].f, rows) : note;
    const caption = eligible.length < 2 ? "Choose at least two models with matching results for a recommendation." :
      leaders.length > 1 ? closeOptions(leaders, rows, simpleGoal) + " Another test could change the order." :
      leaders.length ? leaders[0].detail + ". Compared across " + eligible.length + " measured models." : "";
    output.append(h("div", {class:"sr-find"}, h("strong", {}, headline), caption && h("div", {}, caption)));
    if (simpleGoal === "speed" && eligible.length === 2 && leaders.length === 1) {
      output.append(simpleP("The faster model writes " + Math.round(100 * (eligible[0].score / eligible[1].score - 1)) +
        "% more text per second in this test. This result does not measure accuracy."));
    }
    if (excluded.length) output.append(simpleP(excluded.length + " excluded because a required result is missing. See the reasons below."));
    const table = h("table", {class:"sr-table"},
      h("thead", {}, h("tr", {}, ["Model", "Result", "Oldest test used"].map(s => h("th", {scope:"col"},s)))));
    const body = h("tbody", {});
    for (const r of results) {
      const text = r.missing.length ? r.reason : r.detail;
      body.append(h("tr", {},
        h("th", {scope:"row"}, simpleButton(modelName(r.f, rows), () => {
          simpleModel = r.f.rel; renderReports(); focusReport("simple-card");
        }, "sr-link"), h("span", {class:"sr-print"}, modelName(r.f, rows))),
        h("td", {}, leaders.includes(r) && eligible.length > 1 ? h("span",{class:"pill good"}, leaders.length > 1 ? "Close" : "Top pick") : null,
          " ", text, !r.missing.length && r.facts.length > 1 && h("details", {}, h("summary", {}, "Breakdown"), r.facts.map(v => h("div", {}, v)))),
        h("td", {class:"muted"}, r.missing.length ? "—" : dateLabel(r.date))));
    }
    table.append(body);
    output.append(table, simpleP("Select a model name for its report card. A 5% difference in speed or memory, or more than five percentage points on question tests, separates the leaders. Results over 30 days old may need a refresh.", "muted small"),
      h("div", {class:"bar"}, simpleButton(excluded.length ? "Choose missing tests" : "Set up a retest", () =>
        planTests(excluded.length ? excluded.flatMap(x => x.missing) : goalTests(simpleGoal, documentSize),
          excluded.length ? excluded.map(x => x.f) : group), "primary"),
        simpleButton("See detailed chart", () => reportMode(false, goal.chart))),
      simpleP("Review the selection and time estimate in Testing before starting. No tests run automatically.", "muted small"));
  }
  panel.append(h("h3", {}, "Compare models"), h("div", {class:"sr-controls"},
    h("label", {}, "My priority ", choice(Object.entries(simpleGoals).map(([id,g]) => [id,g.title]), simpleGoal,
      id => {simpleGoal = id; draw();}, "My priority")), lengthBox), toggle, output);
  draw();
  return panel;
}

function modelPanel(rows) {
  const panel = h("section", {class:"card sr-panel", id:"simple-card", tabindex:"-1"});
  const f = rows.find(x => x.rel === simpleModel) || rows[0];
  const name = modelName(f, rows);
  const details = h("dl", {class:"sr-facts"});
  function line(label, text, kind, date) {
    details.append(h("dt", {}, label), h("dd", {}, h("span", {class:kind || ""}, text),
      date && h("small", {class:"muted"}, " · " + dateLabel(date))));
  }
  panel.append(h("h3", {}, "Model report card"), h("h4", {class:"sr-print"}, name),
    choice(rows.map(r => [r.rel,modelName(r, rows)]), f.rel, id => {
      simpleModel = id; panel.replaceWith(modelPanel(rows));
      $("#simple-card select").focus({preventScroll:true});
    }, "Report card model"),
    simpleP(f.selected ? "Selected in LM Studio" : "Another version of this model"));
  const rate = speedRate(f);
  const benchmark = f.benchmarks.speed;
  if (rate > 0) {
    line("Writing a reply", "About " + f1(500/rate) + " seconds for 500 tokens, after reading", "", f.latest.speed.created_at);
  } else {
    line("Writing a reply", reasonFor(f,"speed"));
    if (benchmark?.result?.tokens_per_second > 0) line("Separate benchmark",
      "About " + f1(500/benchmark.result.tokens_per_second) + " seconds for 500 tokens. Different prompt, excluded from rankings.", "", benchmark.created_at);
  }
  const load = measured(f,"speed")?.load_seconds;
  if (load != null) line("Starting the model", f1(load) + " seconds to load");
  const first = measured(f,"prefill")?.sizes?.[8192]?.time_to_first_token_s;
  line("Waiting for an answer", first > 0 ? fSec(first) + " seconds after sending about 6,000 words" : reasonFor(f,"prefill"), "", f.latest.prefill?.created_at);
  const strengths = [], limits = [];
  for (const [id] of QUALITY) {
    const q = qualityResult(f,id);
    const ratio = q && q.passed / q.total;
    const grade = !q ? "" : ratio >= .9 ? "Excellent" : ratio >= .75 ? "Good" : ratio >= .5 ? "Mixed" : "Needs work";
    if (q && ratio >= .9) strengths.push(simpleTestNames[id].toLowerCase());
    if (q && ratio < .75) limits.push(simpleTestNames[id].toLowerCase());
    line(simpleTestNames[id], q ? grade + " · " + q.passed + " of " + q.total + " correct" : reasonFor(f,id),
      !q ? "muted" : ratio >= .9 ? "good-text" : ratio < .75 ? "warn-text" : "", f.latest[id]?.created_at);
  }
  line("Text capacity", "Your setting is " + (f.context ? kTok(f.context) + " tokens" : "LM Studio’s default") +
    (f.maxContext ? ". The model allows up to " + kTok(f.maxContext) + "." : "."));
  for (const n of RECALL_COLS) {
    const x = recallAt(f,n), test = recallTest(n);
    const good = validRecall(x) && x.found === x.of;
    line("Finding details at " + kTok(n), validRecall(x) ? x.found + " of " + x.of + " found" : reasonFor(f,test,n),
      good ? "good-text" : validRecall(x) ? "warn-text" : "muted", f.latest[test]?.created_at);
    if (validRecall(x) && !good) limits.push("finding details at " + kTok(n));
  }
  const mem = measured(f,"memory");
  line("Memory test", mem?.measured_bytes > 0 ? gib(mem.measured_bytes) + " at " + kTok(mem.context) + " tokens" :
    reasonFor(f,"memory"), "", f.latest.memory?.created_at);
  const over = f.m.memory_now > 0 && f.m.budget_bytes > 0 && f.m.memory_now > f.m.budget_bytes;
  line("At your settings", f.m.memory_now > 0 ? "Estimated " + gib(f.m.memory_now) +
    (f.m.budget_bytes > 0 ? (over ? ", above " : ", within ") + "your " + gib(f.m.budget_bytes) + " budget." : "") :
    "No estimate. Check the context and memory settings.", over ? "warn-text" : "");
  for (const key of ["mtp","draft"]) {
    const r = f.latest[key] || f.benchmarks[key];
    const data = r?.status === "ok" || r?.kind ? r.result : null;
    const gain = key === "mtp" ? data?.speedup : data?.drafts?.[data?.best]?.speedup;
    const text = data?.engaged === false ? "No draft tokens produced" : Number.isFinite(gain) ?
      pct(gain) + " writing speed" + (gain >= .05 && data.recommend ? ". Review this option in Models." : ". No clear reason to switch.") :
      reasonFor(f,key);
    line(simpleTestNames[key], text, "", r?.created_at);
  }
  if (strengths.length) panel.append(simpleP("Strong test results for " + strengths.join(", ") + ".", "good-text"));
  if (limits.length) panel.append(simpleP("Check results carefully for " + limits.join(", ") + ".", "warn-text"));
  if (over) panel.append(simpleP("Try a shorter context or a smaller model to reduce memory use.", "warn-text"));
  panel.append(details, simpleP("Question grades use these cutoffs. Excellent ≥ 90%, good ≥ 75%, mixed ≥ 50%, needs work below 50%. Small question sets give limited evidence.", "muted small"));
  const issues = Object.entries(f.latest).filter(([,r]) => r.status !== "ok");
  if (issues.length) panel.append(h("details", {}, h("summary", {}, "Why some results are missing"),
    issues.map(([id,r]) => simpleP((simpleTestNames[id] || id) + " · " + (r.result.reason || r.result.error || r.status)))));
  const missing = ["speed","prefill","memory","recall", ...QUALITY.map(([id]) => id)].filter(t => !measured(f,t));
  panel.append(h("div", {class:"bar"}, simpleButton("Review model settings", () => viewModel(f)),
    simpleButton("Research settings", () => { researchTab.selected = f.rel; openTab("research"); }),
    missing.length > 0 ? simpleButton("Choose missing tests", () => planTests(missing,[f])) : null,
    simpleButton("Compare versions", () => reportMode(false,"variants"))));
  return panel;
}

// Same IDs as REPORT_INDEX so each explanation opens its existing chart.
const simpleGuide = {
  leaderboard: ["How do my models compare?", "Each row is a model version. Choose a column to sort. A star marks the best measured value in that column."],
  fastest: ["Which writes fastest?", "Higher is faster. A model writing 50 tokens per second takes about 10 seconds to write 500 tokens, after reading."],
  prefill: ["Which reads my files fastest?", "Compare the same input size. Higher numbers mean the model processes more text each second."],
  ttft: ["How long before the answer starts?", "Lower is better. Check the input length closest to your usual task."],
  context: ["How much text can I send?", "The maximum is a limit. Your setting can be lower. A successful recall test shows where it found every hidden detail."],
  recall: ["Will it find details in a long file?", "Three out of three means it found all the hidden codes in that test. A missing result tells us nothing about accuracy."],
  memory: ["Will it fit on my computer?", "The bars estimate memory at your settings. Above the budget line, try a shorter context or a smaller version."],
  "mem-check": ["How close was the memory estimate?", "Compare the estimate with the measured change in memory at the test setting. Other applications can affect this reading."],
  "per-gb": ["Which gives more speed for its size?", "Higher means more writing speed per unit of model weight. Extra working memory is separate."],
  quality: ["Which gets more questions right?", "Choose the category that matters to you. A perfect result on a handful of questions cannot guarantee future answers."],
  "speed-quality": ["Which is fast and accurate?", "Look toward the upper right. Check that the same question categories were tested before deciding."],
  agents: ["Which can handle automation?", "The detailed score combines tool use, recall, speed, capacity and formatting. Adjust their importance here. Missing tests reduce this score."],
  concurrency: ["Can it handle several jobs?", "Compare total output with one, two and four requests. A higher total can still mean a longer wait for each person."],
  load: ["How long does it take to start?", "Lower means less waiting when you switch models. A model already in memory can start faster."],
  speedups: ["Can I make it faster?", "Look for an improvement of at least 5%. Smaller changes may disappear on another run."],
  variants: ["Which version should I use?", "Compare different downloads of the same model. Check memory and accuracy alongside speed before switching."],
  trends: ["Is it slowing down?", "Look for repeated changes across runs. Retest with the same settings before drawing conclusions."],
};
const simpleGlossary = {
  Token: "A piece of text. Around 1,000 tokens often covers 750 English words. Code and other languages vary.",
  "Context window": "The space shared by your instructions, conversation, documents and the answer. 8K means 8,192 tokens.",
  "KV cache": "Working memory for text the model has already processed.",
  Quantization: "Storing numbers with fewer bits to save memory. It can affect speed and accuracy.",
  "Draft MTP": "The model tries to predict several pieces of an answer at once.",
  "Draft model": "A smaller model suggests text for the larger model to check.",
  Prefill: "Reading your message and documents before writing an answer.",
  Concurrency: "Handling several requests at once.",
  "GiB and VRAM": "GiB measures memory capacity. VRAM is memory on a graphics card.",
  Recall: "Finding details provided earlier in a document.",
  Variant: "Another download of the same model, often compressed differently.",
  Agent: "Software that uses a model to choose tools and carry out several steps.",
};
function comparedModels(rows, trials) {
  return rows.filter(f => trials?.[f.rel] && trials[f.rel].size === f.m.weights_bytes)
    .sort((a,b) => trials[b.rel].measured_at.localeCompare(trials[a.rel].measured_at));
}

function settingsComparison(rows, results) {
  const panel = h("div", {class:"card report-trial"});
  const picker = choice(results.map(f => [f.rel, modelName(f,rows)]), results[0].rel, showTrial, "Tested model");
  function showTrial(rel) {
    const trial = reportData.trials[rel];
    panel.replaceChildren(h("div", {class:"section-head"}, h("h3", {}, "Last settings comparison"), picker),
      simpleP("From Research · " + new Date(trial.measured_at).toLocaleString() + " · " +
        Object.keys(trial.changes).map(k => RESEARCH_FIELDS[k].title).join(", "), "small muted"),
      researchChart(trial), simpleButton("View comparison in Research", () => {
        researchTab.selected = rel;
        researchTab.reportId = trial.id;
        openTab("research");
      }));
  }
  showTrial(picker.value);
  return panel;
}
function renderSimpleReports(rows) {
  const box = $("#reports");
  const root = h("div", {class:"sr-root"});
  box.replaceChildren(root);
  const tested = rows.filter(f => Object.values(f.latest).some(r => r.status === "ok")).length;
  const compared = comparedModels(rows, reportData.trials);
  const summary = [reportData.target, rows.length + (rows.length === 1 ? " model version" : " model versions")];
  if (compared.length) summary.push(compared.length + " with settings comparisons");
  if (tested) summary.push(tested + " with results from Testing");
  root.append(h("div", {class:"bar sr-intro"}, h("div", {}, h("h3", {}, tested ? "Which model should I use?" : compared.length ? "Your Research results" : "Your library"),
    simpleP(summary.join(" · "))),
    simpleButton("Refresh", e => busy(e.target,"Refreshing…",loadReports)),
    simpleButton("Print / Save PDF", () => TOKEN === "__LMCONFIG_TOKEN__" ? api("/api/print") : window.print())));
  if (!rows.length) {
    root.append(h("div", {class:"card"}, simpleP("No model files found. Check your connection and scan the library."),
      simpleButton("Go to Models", () => openTab("models"))));
    return;
  }
  if (compared.length) root.append(settingsComparison(rows, compared));
  if (reportData.trialsUnavailable) root.append(simpleP("Saved Research comparisons couldn’t be loaded. Refresh to try again.", "warn-text"));
  if (!tested) root.append(h("div", {class:"card"}, h("h3", {}, "Compare models with Quick tests"),
    simpleP("Run the same speed, memory and instruction checks across your library. Research compares settings on one model separately."),
    simpleButton("Choose Quick tests", () => planTests(["speed","memory","instructions","json","tools"],rows.filter(f => f.selected)), "primary")));
  if (comparisonSet?.size && !rows.some(f => comparisonSet.has(f.rel))) comparisonSet = null;
  if (!documentSize) documentSize = [...RECALL_COLS].reverse().find(n => rows.filter(f => validRecall(recallAt(f,n))).length >= 2) || 32768;
  if (!rows.some(f => f.rel === simpleModel)) {
    simpleModel = compareFor(rows,"balance").leaders[0]?.f.rel || rows[0].rel;
  }
  if (tested) root.append(h("div", {class:"sr-tiles"}, ["speed","coding","documents","automation"].map(key => summaryTile(rows,key,documentSize))));
  root.append(h("div", {class:"sr-links"},
      simpleButton("View a model card", () => focusReport("simple-card"), "sr-link"),
      simpleButton("Explain the charts", () => focusReport("simple-guide"), "sr-link"),
      simpleButton("Explain the terms", () => focusReport("simple-terms"), "sr-link")),
    ...(tested ? [comparisonPanel(rows)] : []), modelPanel(rows));
  const guide = h("section", {class:"card sr-help",id:"simple-guide",tabindex:"-1"},h("h3",{},"What do the charts mean?"),
    simpleP("Simple reports use the latest attempt for each test. Advanced charts can show earlier successful runs and separate benchmarks."),
    REPORT_INDEX.map(([id]) => h("details", {}, h("summary",{},simpleGuide[id][0]),simpleP(simpleGuide[id][1]),
      simpleButton("Open advanced chart", () => reportMode(false,id),"sr-link"))));
  const glossary = h("section", {class:"card sr-help",id:"simple-terms",tabindex:"-1"},h("h3",{},"What do these terms mean?"),
    Object.entries(simpleGlossary).map(([term, meaning]) => h("details",{},h("summary",{},term),simpleP(meaning))));
  root.append(h("div", {class:"sr-guides"}, guide, glossary));
}
$("#simple-mode").addEventListener("click", () => reportMode(true));
$("#advanced-mode").addEventListener("click", () => reportMode(false));
