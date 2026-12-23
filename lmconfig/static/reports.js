"use strict";
// Reports: charts built from stored test results (Testing tab) and benchmarks (Models tab).
// Every chart has a table view and a CSV download. Uses h(), svg(), tip(), api() from app.js.

let reportData = null;
let reportOnlySelected = false;
const AGENT_WEIGHTS = { tools: 30, recall: 25, speed: 20, context: 15, format: 10 };  // adjustable on the page
const QUALITY = [["tools", "Tool calling"], ["json", "JSON"], ["instructions", "Instructions"], ["reasoning", "Reasoning"], ["coding", "Coding"]];
const RECALL_COLS = [8192, 32768, 131072, 262144];
const PREFILL_COLS = [1024, 8192, 32768];

const f1 = (x) => x == null ? "–" : x.toFixed(1);
const fSec = (x) => x == null ? "–" : x < 10 ? x.toFixed(2) : x.toFixed(1);
const fPct = (x) => x == null ? "–" : Math.round(x * 100) + "%";
const fGib = (x) => x == null ? "–" : (x / GIB).toFixed(1);
const fInt = (x) => x == null ? "–" : Math.round(x).toLocaleString();
const kTok = (n) => n >= 1048576 ? n / 1048576 + "M" : n >= 1024 ? Math.round(n / 1024) + "K" : String(n);

async function loadReports() {
  const box = $("#reports");
  try {
    if (!scan) {
      box.replaceChildren(h("p", { class: "muted" }, h("span", { class: "spinner", "aria-hidden": "true" }), "Reading your models from LM Studio…"));
      scan = await api("/api/scan", {});
      renderModels();
      notePutBack(scan);
    }
    const data = await api("/api/reports");
    try {
      const {trials} = await api("/api/research/history", {comparison_target:data.target});
      data.trials = trials;
    } catch {
      // Reports can still show local test results when the research worker is unavailable.
      data.trialsUnavailable = true;
    }
    reportData = data;
  } catch (e) { box.replaceChildren(h("p", { class: "bad-text" }, e.message)); return; }
  renderReports();
}

// ---------------------------------------------------------------- data
function validRecall(x) {
  return !!x && !x.skipped && !x.error && Number.isInteger(x.of) && x.of > 0 &&
    Number.isInteger(x.found) && x.found >= 0 && x.found <= x.of;
}
// One row per model variant: the newest successful result of each test, or why it was skipped.
function buildFacts(d) {
  const ok = {}, last = {};
  for (const r of d.results) {  // oldest first, so newer results replace older ones
    (last[r.rel] ||= {})[r.test] = r;
    if (r.status === "ok") (ok[r.rel] ||= {})[r.test] = r;
  }
  const bench = {};
  for (const b of d.benchmarks) (bench[b.rel] ||= {})[b.kind] = b;
  return Object.values(d.models).map((m) => {
    const O = ok[m.rel] || {}, L = last[m.rel] || {}, B = bench[m.rel] || {};
    const res = (t) => O[t] ? O[t].result : null;
    const speed = res("speed"), bs = B.speed ? B.speed.result : null;
    const f = { rel: m.rel, name: shortName(m.rel), m, selected: m.selected, modelKey: m.model_key, dates: [] };
    for (const t of Object.values(O)) f.dates.push(t.created_at);
    f.tps = speed ? speed.tokens_per_second : bs ? bs.tokens_per_second : null;
    f.tpsMin = speed ? speed.min : null; f.tpsMax = speed ? speed.max : null;
    f.tpsSource = speed ? "Generation speed test, " + day(O.speed.created_at) : bs ? "Benchmark on the Models tab, " + day(B.speed.created_at) : null;
    f.load = speed && speed.load_seconds != null ? speed.load_seconds : bs ? bs.load_seconds : null;
    f.prefill = {};
    for (const t of ["prefill", "prefill_long"]) for (const [k, v] of Object.entries((res(t) || {}).sizes || {})) f.prefill[k] = v;
    f.recall = {};
    for (const t of ["recall", "recall_long"]) for (const [k, v] of Object.entries((res(t) || {}).sizes || {})) f.recall[k] = v;
    f.latest = L;
    f.benchmarks = B;
    const tried = RECALL_COLS.filter((s) => validRecall(f.recall[s]));
    const proven = tried.filter((s) => f.recall[s].found === f.recall[s].of);
    f.recallBest = proven.length ? Math.max(...proven) : null;
    f.recallScore = tried.length ? tried.reduce((a, s) => a + (f.recall[s].of ? f.recall[s].found / f.recall[s].of : 0), 0) / tried.length : null;
    const mem = res("memory");
    f.memMeasured = mem ? mem.measured_bytes : null; f.memEstimate = mem ? mem.estimate_bytes : null; f.memContext = mem ? mem.context : null;
    f.quality = {};
    for (const [q] of QUALITY) if (res(q)) f.quality[q] = res(q);
    const qs = Object.values(f.quality).map((q) => q.score);
    f.qualityScore = qs.length ? qs.reduce((a, b) => a + b, 0) / qs.length : null;
    f.qualityN = qs.length;
    f.conc = (res("concurrency") || {}).levels || null;
    const mtp = res("mtp") || (B.mtp ? B.mtp.result : null);
    f.mtpGain = mtp && mtp.engaged !== false ? mtp.speedup : null;
    const draft = res("draft") || (B.draft ? B.draft.result : null);
    f.draftBest = draft && draft.best ? draft.best : null;
    f.draftGain = draft && draft.best ? draft.drafts[draft.best].speedup : null;
    f.context = m.current_context || null;
    f.maxContext = m.model_max_context || null;
    f.skipped = {};
    for (const [t, r] of Object.entries(L)) if (r.status !== "ok") f.skipped[t] = r.result.reason || r.result.error || r.status;
    f.perGb = f.tps && m.weights_bytes ? f.tps / (m.weights_bytes / GIB) : null;
    return f;
  });
}

// The agent score: each part scaled 0..1, then weighted. Missing parts count as 0 and are listed.
function agentParts(f, rows) {
  const maxTps = Math.max(...rows.map((r) => r.tps || 0)) || 1;
  const fmt = ["json", "instructions"].filter((q) => f.quality[q]).map((q) => f.quality[q].score);
  const ctx = f.context || f.maxContext;
  return {
    tools: f.quality.tools ? f.quality.tools.score : null,
    recall: f.recallScore,
    speed: f.tps ? f.tps / maxTps : null,
    context: ctx ? Math.max(0, Math.min(1, (Math.log2(ctx) - 13) / 7)) : null,  // 8K -> 0, 1M -> 1
    format: fmt.length ? fmt.reduce((a, b) => a + b, 0) / fmt.length : null,
  };
}
function agentScore(f, rows) {
  const p = agentParts(f, rows), wsum = Object.values(AGENT_WEIGHTS).reduce((a, b) => a + b, 0) || 1;
  const contrib = {};
  for (const k of Object.keys(AGENT_WEIGHTS)) contrib[k] = ((p[k] || 0) * AGENT_WEIGHTS[k]) / wsum;
  return { parts: p, contrib, total: Object.values(contrib).reduce((a, b) => a + b, 0), missing: Object.keys(p).filter((k) => p[k] == null) };
}

// ---------------------------------------------------------------- chart helpers
const LABEL_W = 230, CHART_W = 780, ROW_H = 30;
function niceTicks(max, n = 5) {
  if (!(max > 0)) return [0, 1];
  const raw = max / n, mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((s) => s * mag).find((s) => s >= raw);
  const out = [];
  for (let v = 0; v <= max + step * 0.001; v += step) out.push(+v.toFixed(10));
  if (out[out.length - 1] < max) out.push(out[out.length - 1] + step);
  return out;
}
function cut(s, n = 30) { return s.length > n ? s.slice(0, n - 1) + "…" : s; }
function hover(el, text) {
  el.addEventListener("mousemove", (e) => tip(e, text));
  el.addEventListener("mouseleave", (e) => tip(e, null));
  return el;
}
function barPath(x0, y, w, hgt, r = 4) {  // rounded at the data end only, square on the baseline
  r = Math.max(0, Math.min(r, w, hgt / 2));
  return `M${x0},${y}h${w - r}a${r},${r} 0 0 1 ${r},${r}v${hgt - 2 * r}a${r},${r} 0 0 1 ${-r},${r}h${-(w - r)}z`;
}
function axisFrame(g, x, ticks, top, bottom, fmt) {
  for (const t of ticks) {
    g.append(svg("line", { x1: x(t), x2: x(t), y1: top, y2: bottom, class: t === ticks[0] ? "axis" : "grid" }));
    g.append(svg("text", { x: x(t), y: bottom + 16, class: "tick", "text-anchor": "middle" }, fmt(t)));
  }
}
function rowLabel(g, y, f, best) {
  const t = svg("text", { x: LABEL_W - 10, y: y + 5, "text-anchor": "end", class: best ? "best" : "" }, (best ? "★ " : "") + cut(f.name));
  t.append(svg("title", {}, f.m.concrete || f.rel));
  g.append(t);
}

// Horizontal bars, one series, sorted best first.
function hbars(rows, o) {
  const higher = o.better !== "lower";
  rows = rows.filter((r) => o.value(r) != null).sort((a, b) => higher ? o.value(b) - o.value(a) : o.value(a) - o.value(b));
  const max = Math.max(...rows.map((r) => (o.hi && o.hi(r)) || o.value(r)));
  const ticks = niceTicks(max), x = (v) => LABEL_W + ((CHART_W - LABEL_W - 60) * v) / ticks[ticks.length - 1];
  const H = rows.length * ROW_H + 30;
  const g = svg("svg", { class: "chart", viewBox: `0 0 ${CHART_W} ${H}`, width: CHART_W, role: "img", "aria-label": o.title });
  axisFrame(g, x, ticks, 0, rows.length * ROW_H, o.tickFmt || ((t) => String(t)));
  rows.forEach((r, i) => {
    const y = i * ROW_H + ROW_H / 2, v = o.value(r);
    rowLabel(g, y, r, i === 0);
    g.append(svg("path", { d: barPath(x(0), y - 8, Math.max(1, x(v) - x(0)), 16), class: "bar " + (v < 0 ? "fneg" : "f1") }));
    let end = x(v);
    if (o.lo && o.hi && o.lo(r) != null && o.hi(r) != null) {
      const a = x(o.lo(r)), b = x(o.hi(r));
      g.append(svg("line", { x1: a, x2: b, y1: y, y2: y, class: "whisker" }), svg("line", { x1: a, x2: a, y1: y - 5, y2: y + 5, class: "whisker" }), svg("line", { x1: b, x2: b, y1: y - 5, y2: y + 5, class: "whisker" }));
      end = Math.max(end, b);
    }
    g.append(svg("text", { x: end + 6, y: y + 4, class: "val" }, o.fmt(v)));
    g.append(hover(svg("rect", { x: 0, y: y - ROW_H / 2, width: CHART_W, height: ROW_H, class: "hit" }), o.tip(r)));
  });
  return g;
}

// Dot rows: up to three series per row (colour and shape), joined by a thin line.
const SHAPES = ["circle", "square", "diamond"];
function marker(shape, cx, cy, cls) {
  if (shape === "circle") return svg("circle", { cx, cy, r: 6, class: "mark " + cls });
  if (shape === "square") return svg("rect", { x: cx - 5.5, y: cy - 5.5, width: 11, height: 11, rx: 2, class: "bar " + cls });
  return svg("path", { d: `M${cx},${cy - 7.5}l7.5,7.5l-7.5,7.5l-7.5,-7.5z`, class: "bar " + cls });
}
function legend(series, round) {
  return h("div", { class: "legend" }, series.map((s, i) => h("span", {}, h("i", { class: "l" + (i + 1) + (round && i === 0 ? " round" : "") }), s.label + (s.shape ? " (" + s.shape + ")" : ""))));
}
function dotRows(rows, series, o) {
  rows = rows.filter((r) => series.some((s) => s.value(r) != null));
  if (o.sort) rows.sort(o.sort);
  const vals = rows.flatMap((r) => series.map((s) => s.value(r)).filter((v) => v != null));
  let x, ticks, tickFmt = o.tickFmt || ((t) => String(t));
  if (o.log2) {
    const lo = Math.floor(Math.log2(Math.min(...vals))), hi = Math.ceil(Math.log2(Math.max(...vals)));
    ticks = []; for (let e = lo; e <= hi; e++) ticks.push(2 ** e);
    x = (v) => LABEL_W + ((CHART_W - LABEL_W - 40) * (Math.log2(v) - lo)) / Math.max(1, hi - lo);
    tickFmt = kTok;
  } else {
    ticks = niceTicks(Math.max(...vals));
    x = (v) => LABEL_W + ((CHART_W - LABEL_W - 40) * v) / ticks[ticks.length - 1];
  }
  const H = rows.length * ROW_H + 30;
  const g = svg("svg", { class: "chart", viewBox: `0 0 ${CHART_W} ${H}`, width: CHART_W, role: "img", "aria-label": o.title });
  axisFrame(g, x, ticks, 0, rows.length * ROW_H, tickFmt);
  rows.forEach((r, i) => {
    const y = i * ROW_H + ROW_H / 2;
    rowLabel(g, y, r, false);
    const pts = series.map((s) => s.value(r)).filter((v) => v != null).map(x);
    if (pts.length > 1) g.append(svg("line", { x1: Math.min(...pts), x2: Math.max(...pts), y1: y, y2: y, class: "axis" }));
    series.forEach((s, k) => {
      const v = s.value(r);
      if (v == null) return;
      // each series sits a little above or below the row line, so equal values don't hide each other
      g.append(marker(SHAPES[k], x(v), y + (k - (series.length - 1) / 2) * 6, "f" + (k + 1)));
    });
    const text = r.name + "\n" + series.map((s) => `${s.label}: ${s.value(r) == null ? (s.missing ? s.missing(r) : "not measured") : o.fmt(s.value(r))}`).join("\n");
    g.append(hover(svg("rect", { x: 0, y: y - ROW_H / 2, width: CHART_W, height: ROW_H, class: "hit" }), text));
  });
  return h("div", {}, h("div", { class: "legend" }, series.map((s, k) => h("span", {}, h("i", { class: "l" + (k + 1) + (k === 0 ? " round" : "") }), `${s.label} (${SHAPES[k]})`))), g);
}

// Heat table: a one-hue scale with the value written in every cell, so colour is never the only cue.
function heatClass(v) { return v >= 1 ? "q4" : v >= 0.75 ? "q3" : v >= 0.5 ? "q2" : v >= 0.25 ? "q1" : "q0"; }
function heatTable(rows, cols, cell) {
  return h("table", { class: "heat" }, h("tr", {}, h("th", {}, "Model"), cols.map((c) => h("th", {}, c.label))),
    rows.map((r) => h("tr", {}, h("td", { class: "name", title: r.m.concrete || r.rel }, r.name), cols.map((c) => {
      const x = cell(r, c);
      if (!x || x.value == null) return h("td", { class: "cell none", title: x && x.why ? x.why : "Not tested yet" }, x && x.text ? x.text : "–");
      return h("td", { class: "cell " + heatClass(x.value), title: x.tip || "" }, x.text);
    }))));
}

// Stacked horizontal bars with a 2px gap between parts, plus an optional budget line.
function stacked(rows, parts, o) {
  rows = rows.filter((r) => parts.some((p) => p.value(r)));
  if (o.sort) rows.sort(o.sort);
  const totals = rows.map((r) => parts.reduce((a, p) => a + (p.value(r) || 0), 0));
  const max = Math.max(...totals, o.budget || 0);
  const ticks = niceTicks(max), x = (v) => LABEL_W + ((CHART_W - LABEL_W - 70) * v) / ticks[ticks.length - 1];
  const H = rows.length * ROW_H + 30;
  const g = svg("svg", { class: "chart", viewBox: `0 0 ${CHART_W} ${H}`, width: CHART_W, role: "img", "aria-label": o.title });
  axisFrame(g, x, ticks, 0, rows.length * ROW_H, o.tickFmt);
  rows.forEach((r, i) => {
    const y = i * ROW_H + ROW_H / 2;
    rowLabel(g, y, r, o.bestFirst && i === 0);
    let at = 0;
    parts.forEach((p, k) => {
      const v = p.value(r) || 0;
      if (v <= 0) return;
      const last = parts.slice(k + 1).every((q) => !(q.value(r) > 0));
      const w = x(at + v) - x(at);
      g.append(last ? svg("path", { d: barPath(x(at), y - 8, w, 16), class: "bar f" + (k + 1) }) : svg("rect", { x: x(at), y: y - 8, width: w, height: 16, class: "bar f" + (k + 1) }));
      at += v;
    });
    g.append(svg("text", { x: x(at) + 6, y: y + 4, class: "val" }, o.fmt(totals[i])));
    g.append(hover(svg("rect", { x: 0, y: y - ROW_H / 2, width: CHART_W, height: ROW_H, class: "hit" }), o.tip(r)));
  });
  if (o.budget) {
    g.append(svg("line", { x1: x(o.budget), x2: x(o.budget), y1: -4, y2: rows.length * ROW_H, class: "budget" }));
  }
  return h("div", {}, h("div", { class: "legend" }, parts.map((p, k) => h("span", {}, h("i", { class: "l" + (k + 1) }), p.label)),
    o.budget ? h("span", {}, h("i", { class: "lneg" }), o.budgetLabel) : null), g);
}

// Scatter of a few labelled models; the ones nothing beats on both axes are ringed.
function scatter(rows, o) {
  rows = rows.filter((r) => o.x(r) != null && o.y(r) != null);
  const W = CHART_W, H = 360, L = 70, B = 40, T = 34, R = 150;
  const xt = niceTicks(Math.max(...rows.map(o.x))), yt = [0, 0.25, 0.5, 0.75, 1];
  const x = (v) => L + ((W - L - R) * v) / xt[xt.length - 1], y = (v) => T + (H - T - B) * (1 - v);
  const g = svg("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, width: W, role: "img", "aria-label": o.title });
  for (const t of xt) g.append(svg("line", { x1: x(t), x2: x(t), y1: T, y2: H - B, class: t ? "grid" : "axis" }), svg("text", { x: x(t), y: H - B + 16, class: "tick", "text-anchor": "middle" }, String(t)));
  for (const t of yt) g.append(svg("line", { x1: L, x2: W - R, y1: y(t), y2: y(t), class: t ? "grid" : "axis" }), svg("text", { x: L - 8, y: y(t) + 4, class: "tick", "text-anchor": "end" }, fPct(t)));
  g.append(svg("text", { x: (L + W - R) / 2, y: H - 4, class: "tick", "text-anchor": "middle" }, o.xLabel), svg("text", { x: L - 40, y: 14, class: "tick" }, "↑ " + o.yLabel));
  const front = rows.filter((a) => !rows.some((b) => b !== a && o.x(b) >= o.x(a) && o.y(b) >= o.y(a) && (o.x(b) > o.x(a) || o.y(b) > o.y(a))))
    .sort((a, b) => o.x(a) - o.x(b));
  if (front.length > 1) g.append(svg("path", { d: front.map((r, i) => (i ? "L" : "M") + x(o.x(r)) + "," + y(o.y(r))).join(""), class: "frontier" }));
  const placed = [];
  for (const r of rows) {
    const cx = x(o.x(r)), cy = y(o.y(r));
    if (front.includes(r)) g.append(svg("circle", { cx, cy, r: 10, class: "ring" }));
    g.append(svg("circle", { cx, cy, r: 6, class: "mark f1" }));
    let ly = cy + 4;
    while (placed.some((p) => Math.abs(p.y - ly) < 14 && Math.abs(p.x - cx) < 150)) ly += 14;
    placed.push({ x: cx, y: ly });
    g.append(svg("text", { x: cx + 12, y: ly, class: "val" }, cut(r.name, 22)));
    g.append(hover(svg("circle", { cx, cy, r: 14, class: "hit" }), `${r.name}\n${o.xLabel}: ${f1(o.x(r))}\n${o.yLabel}: ${fPct(o.y(r))}${front.includes(r) ? "\nNo other model is both faster and better" : ""}`));
  }
  return h("div", {}, h("div", { class: "legend" }, h("span", {}, h("i", { class: "l1 round" }), "Model"), h("span", {}, "◯ ringed and joined by the dashed line: no other model beats it on both")), g);
}

// Diverging bars around zero: faster to the right (blue), slower to the left (red).
function diverging(items, o) {
  const LW = 340;
  const max = Math.max(...items.map((d) => Math.abs(d.value)), 0.05);
  const mid = LW + (CHART_W - LW) / 2, half = (CHART_W - LW) / 2 - 60;
  const x = (v) => mid + (half * v) / max;
  const H = items.length * ROW_H + 30;
  const g = svg("svg", { class: "chart", viewBox: `0 0 ${CHART_W} ${H}`, width: CHART_W, role: "img", "aria-label": o.title });
  const ticks = niceTicks(max, 3);
  for (const t of ticks) for (const s of t ? [-1, 1] : [1]) {
    g.append(svg("line", { x1: x(s * t), x2: x(s * t), y1: 0, y2: items.length * ROW_H, class: t ? "grid" : "axis" }));
    g.append(svg("text", { x: x(s * t), y: items.length * ROW_H + 16, class: "tick", "text-anchor": "middle" }, (s * t > 0 ? "+" : "") + Math.round(s * t * 100) + "%"));
  }
  items.forEach((d, i) => {
    const y = i * ROW_H + ROW_H / 2;
    const t = svg("text", { x: LW - 10, y: y + 5, "text-anchor": "end" }, cut(d.label, 50));
    t.append(svg("title", {}, d.label));
    g.append(t);
    const w = Math.abs(x(d.value) - mid);
    const path = d.value >= 0 ? barPath(mid, y - 8, Math.max(1, w), 16)
      : `M${mid},${y - 8}h${-(w - 4)}a4,4 0 0 0 -4,4v8a4,4 0 0 0 4,4h${w - 4}z`;
    g.append(svg("path", { d: path, class: "bar " + (d.value >= 0 ? "f1" : "fneg") }));
    g.append(svg("text", { x: d.value >= 0 ? x(d.value) + 6 : x(d.value) - 6, y: y + 4, class: "val", "text-anchor": d.value >= 0 ? "start" : "end" }, pct(d.value)));
    g.append(hover(svg("rect", { x: 0, y: y - ROW_H / 2, width: CHART_W, height: ROW_H, class: "hit" }), d.tip));
  });
  return h("div", {}, h("div", { class: "legend" }, h("span", {}, h("i", { class: "l1" }), "Faster"), h("span", {}, h("i", { class: "lneg" }), "Slower")), g);
}

function sparkline(points) {
  const W = 240, H = 64, P = 8;
  const ys = points.map((p) => p.v), lo = Math.min(...ys) * 0.95, hi = Math.max(...ys) * 1.05 || 1;
  const t0 = points[0].t, t1 = points[points.length - 1].t;
  const x = (t) => P + ((W - 2 * P) * (t - t0)) / Math.max(1, t1 - t0), y = (v) => H - P - ((H - 2 * P) * (v - lo)) / Math.max(1e-9, hi - lo);
  const g = svg("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, width: W, role: "img", "aria-label": "Speed over time" });
  g.append(svg("path", { d: points.map((p, i) => (i ? "L" : "M") + x(p.t) + "," + y(p.v)).join(""), class: "line" }));
  for (const p of points) g.append(svg("circle", { cx: x(p.t), cy: y(p.v), r: 4, class: "mark f1" }), hover(svg("circle", { cx: x(p.t), cy: y(p.v), r: 10, class: "hit" }), `${new Date(p.t).toLocaleString()}\n${f1(p.v)} tokens/s`));
  return g;
}

// ---------------------------------------------------------------- cards, tables, CSV
function downloadCsv(name, cols, rows) {
  const esc = (v) => {
    let s = v == null ? "" : String(v);
    if (/^[=+@\t\r]|^-[^\d.]/.test(s)) s = "'" + s;  // spreadsheets would run these as formulas
    return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  };
  const text = [cols.map((c) => esc(c.label)).join(","), ...rows.map((r) => cols.map((c) => esc(c.csv ? c.csv(r) : c.get(r))).join(","))].join("\r\n");
  if (TOKEN === "__LMCONFIG_TOKEN__") {
    api("/api/export", { name, text }).catch(e => status(e.message, "bad-text"));
    return;
  }
  const a = h("a", { href: URL.createObjectURL(new Blob([text], { type: "text/csv" })), download: name + ".csv" });
  document.body.append(a); a.click(); a.remove();
}
function dataTable(cols, rows) {
  return h("table", {}, h("tr", {}, cols.map((c) => h("th", { class: c.num ? "num" : "" }, c.label))),
    rows.map((r) => h("tr", {}, cols.map((c) => h("td", { class: c.num ? "num" : "" }, c.get(r) ?? "–")))));
}
// A report card: chart, a hidden table of the same numbers, and CSV export. needs: what to run when empty.
function report(o) {
  const card = h("div", { class: "card report", id: "report-" + o.id }, h("h3", {}, o.title), h("p", { class: "lead" }, o.question));
  if (!o.rows || !o.rows.length) {
    card.append(h("p", { class: "muted" }, "No data yet. Run " + o.needs + " from the Testing tab."),
      h("button", { title: "Go to the Testing tab.", onclick: () => openTab("testing") }, "Go to Testing"));
    return card;
  }
  const table = h("div", { class: "hidden" }, dataTable(o.cols, o.rows));
  card.append(o.chart(), table);
  if (o.foot) card.append(h("p", { class: "foot" }, o.foot));
  card.append(h("div", { class: "report-tools" },
    h("button", { title: "Show the same numbers as a table.", onclick: (e) => { table.classList.toggle("hidden"); e.target.textContent = table.classList.contains("hidden") ? "Show as table" : "Hide table"; } }, "Show as table"),
    h("button", { title: "Download these numbers as a CSV file for a spreadsheet.", onclick: () => downloadCsv("lmconfig-" + o.id, o.cols, o.rows) }, "Download CSV")));
  return card;
}

// ---------------------------------------------------------------- the reports
function renderAdvancedReports() {
  const box = $("#reports");
  const d = reportData;
  let all = buildFacts(d);
  if (reportOnlySelected) all = all.filter((f) => f.selected);
  const have = (fn) => all.filter((f) => fn(f) != null && fn(f) !== false);
  const latestRun = d.runs[0];
  const scores = new Map(all.map((f) => [f, agentScore(f, all)]));

  const head = h("div", { class: "card" },
    h("div", { class: "bar" },
      h("span", { class: "muted" }, d.results.length ? `${d.results.length} stored test results from ${d.runs.length} run(s); newest run ${latestRun ? new Date(latestRun.created_at).toLocaleString() + " (" + latestRun.status + ")" : "–"}. Each chart uses every model's newest result.` : "No test results yet: charts below fill in as tests run. Some already use your Models-tab benchmarks."),
      h("button", { title: "Reload the results (new ones appear as each test finishes).", onclick: (e) => busy(e.target, "Refreshing…", loadReports) }, "Refresh"),
      h("button", { class: reportOnlySelected ? "on" : "", title: reportOnlySelected ? "Show every variant that has results." : "Show only the variant LM Studio uses for each model.", onclick: () => { reportOnlySelected = !reportOnlySelected; renderReports(); } }, reportOnlySelected ? "Showing: selected variants" : "Showing: all variants"),
      h("button", { title: "Download every stored test result (one row per model and test) as a CSV file.", onclick: () => exportAll(d) }, "Export all results (CSV)")),
    h("p", { class: "muted" }, "Reports in this page: ", ...REPORT_INDEX.flatMap(([id, t], i) => [i ? " · " : "", h("a", { href: "#report-" + id, onclick: (e) => { e.preventDefault(); document.getElementById("report-" + id).scrollIntoView({ behavior: "smooth" }); } }, t)])));

  const tiles = statTiles(all, scores);
  const cards = [
    leaderboard(all, scores),
    report({ id: "fastest", title: "Fastest models", question: "Which model writes its answers fastest? Generation speed in tokens per second; the whisker shows the slowest and fastest of the three runs.",
      rows: have((f) => f.tps), needs: "Generation speed",
      chart: () => hbars(have((f) => f.tps), { title: "Generation speed", value: (f) => f.tps, lo: (f) => f.tpsMin, hi: (f) => f.tpsMax, fmt: f1,
        tip: (f) => `${f.name}\n${f1(f.tps)} tokens/s` + (f.tpsMin != null ? ` (runs ${f1(f.tpsMin)} to ${f1(f.tpsMax)})` : "") + `\nFrom: ${f.tpsSource}` }),
      cols: [{ label: "Model", get: (f) => f.name }, { label: "Tokens/s", num: true, get: (f) => f1(f.tps), csv: (f) => f.tps }, { label: "Slowest run", num: true, get: (f) => f1(f.tpsMin), csv: (f) => f.tpsMin }, { label: "Fastest run", num: true, get: (f) => f1(f.tpsMax), csv: (f) => f.tpsMax }, { label: "Source", get: (f) => f.tpsSource }],
      foot: "Models without a test run fall back to their newest benchmark from the Models tab, which uses a different prompt." }),
    report({ id: "prefill", title: "Prompt reading speed", question: "How fast does each model read what you give it (documents, code, chat history)? Tokens per second at three prompt sizes; higher is better.",
      rows: have((f) => Object.keys(f.prefill).length || null), needs: "Prompt reading speed",
      chart: () => dotRows(have((f) => Object.keys(f.prefill).length || null), PREFILL_COLS.map((s) => ({ label: kTok(s) + " prompt", value: (f) => f.prefill[s] ? f.prefill[s].prompt_tokens_per_second : null })),
        { title: "Prompt reading speed", fmt: (v) => fInt(v) + " tokens/s", sort: (a, b) => (b.prefill[8192]?.prompt_tokens_per_second || 0) - (a.prefill[8192]?.prompt_tokens_per_second || 0), tickFmt: (t) => t.toLocaleString() }),
      cols: [{ label: "Model", get: (f) => f.name }, ...PREFILL_COLS.map((s) => ({ label: kTok(s) + " (tokens/s)", num: true, get: (f) => fInt(f.prefill[s]?.prompt_tokens_per_second), csv: (f) => f.prefill[s]?.prompt_tokens_per_second }))] }),
    report({ id: "ttft", title: "Time to first word", question: "How long until the answer starts, for a 1K, 8K and 32K-token prompt? Seconds; lower is better.",
      rows: have((f) => Object.keys(f.prefill).length || null), needs: "Prompt reading speed",
      chart: () => dotRows(have((f) => Object.keys(f.prefill).length || null), PREFILL_COLS.map((s) => ({ label: kTok(s) + " prompt", value: (f) => f.prefill[s] ? f.prefill[s].time_to_first_token_s : null })),
        { title: "Time to first word", fmt: (v) => fSec(v) + " s", sort: (a, b) => (a.prefill[8192]?.time_to_first_token_s || 1e9) - (b.prefill[8192]?.time_to_first_token_s || 1e9) }),
      cols: [{ label: "Model", get: (f) => f.name }, ...PREFILL_COLS.map((s) => ({ label: kTok(s) + " (s)", num: true, get: (f) => fSec(f.prefill[s]?.time_to_first_token_s), csv: (f) => f.prefill[s]?.time_to_first_token_s }))] }),
    report({ id: "context", title: "Largest context: allowed vs proven", question: "How much text can each model take, and how much has it been shown to really use? The model's maximum, your current setting, and the longest document where it found all three hidden codes.",
      rows: have((f) => f.maxContext || f.context), needs: "Long-context recall",
      chart: () => dotRows(have((f) => f.maxContext || f.context), [
        { label: "Model maximum", value: (f) => f.maxContext },
        { label: "Your setting", value: (f) => f.context, missing: () => "LM Studio default" },
        { label: "Proven by recall test", value: (f) => f.recallBest, missing: (f) => Object.keys(f.recall).length ? "didn't find all codes at any size" : "not tested" }],
        { title: "Context", log2: true, fmt: (v) => kTok(v) + " tokens", sort: (a, b) => (b.recallBest || 0) - (a.recallBest || 0) || (b.context || 0) - (a.context || 0) }),
      cols: [{ label: "Model", get: (f) => f.name }, { label: "Model maximum", num: true, get: (f) => f.maxContext ? kTok(f.maxContext) : "–", csv: (f) => f.maxContext }, { label: "Your setting", num: true, get: (f) => f.context ? kTok(f.context) : "default", csv: (f) => f.context }, { label: "Proven", num: true, get: (f) => f.recallBest ? kTok(f.recallBest) : "–", csv: (f) => f.recallBest }],
      foot: "The scale doubles at each gridline. 'Proven' only counts sizes that were tested: run the Full preset to test 128K and 256K." }),
    report({ id: "recall", title: "Long-context recall map", question: "At each document length, how many of the three hidden codes did the model find?",
      rows: have((f) => Object.keys(f.recall).length || null), needs: "Long-context recall",
      chart: () => heatTable(have((f) => Object.keys(f.recall).length || null), RECALL_COLS.map((s) => ({ label: kTok(s), s })), (f, c) => {
        const x = f.recall[c.s];
        if (!x) return null;
        if (!validRecall(x)) return { value: null, text: "n/a", why: x.skipped || x.error || "No confirmed result" };
        return { value: x.found / x.of, text: `${x.found}/${x.of}` + (x.found === x.of ? " ✓" : ""), tip: `${x.seconds}s · answer: ${x.answer || "(none)"}${x.note ? " · " + x.note : ""}` };
      }),
      cols: [{ label: "Model", get: (f) => f.name }, ...RECALL_COLS.map((s) => ({ label: kTok(s), get: (f) => f.recall[s] ? (!validRecall(f.recall[s]) ? "n/a" : `${f.recall[s].found}/${f.recall[s].of}`) : "–" }))],
      foot: "n/a: the model's maximum context is shorter, or LM Studio wouldn't load it that large with the memory free at the time (hover for the reason)." }),
    memoryReport(all),
    report({ id: "mem-check", title: "Measured vs estimated memory", question: "Does the app's memory estimate match reality? Measured change in the computer's used memory with the model loaded at a 16K test context, next to the app's estimate.",
      rows: have((f) => f.memMeasured), needs: "Real memory use",
      chart: () => dotRows(have((f) => f.memMeasured), [{ label: "Measured", value: (f) => f.memMeasured / GIB }, { label: "App's estimate", value: (f) => f.memEstimate ? f.memEstimate / GIB : null }],
        { title: "Memory", fmt: (v) => v.toFixed(1) + " GiB", sort: (a, b) => b.memMeasured - a.memMeasured }),
      cols: [{ label: "Model", get: (f) => f.name }, { label: "Measured (GiB)", num: true, get: (f) => fGib(f.memMeasured), csv: (f) => f.memMeasured }, { label: "Estimate (GiB)", num: true, get: (f) => fGib(f.memEstimate), csv: (f) => f.memEstimate }, { label: "Difference", num: true, get: (f) => f.memEstimate ? pct(f.memMeasured / f.memEstimate - 1) : "–" }],
      foot: "Measured from the whole computer's used memory, so other apps starting or stopping during the test can nudge it." }),
    report({ id: "per-gb", title: "Speed per GB of memory", question: "Which models give the most speed for the memory their weights take? Tokens per second divided by the model's size in GiB.",
      rows: have((f) => f.perGb), needs: "Generation speed",
      chart: () => hbars(have((f) => f.perGb), { title: "Speed per GiB", value: (f) => f.perGb, fmt: (v) => v.toFixed(2), tip: (f) => `${f.name}\n${f1(f.tps)} tokens/s ÷ ${fGib(f.m.weights_bytes)} GiB = ${f.perGb.toFixed(2)}` }),
      cols: [{ label: "Model", get: (f) => f.name }, { label: "Tokens/s per GiB", num: true, get: (f) => f.perGb.toFixed(2), csv: (f) => f.perGb }, { label: "Tokens/s", num: true, get: (f) => f1(f.tps) }, { label: "Weights (GiB)", num: true, get: (f) => fGib(f.m.weights_bytes) }] }),
    report({ id: "quality", title: "Quality scorecard", question: "How well does each model answer? The share of fixed questions it got right, by category.",
      rows: have((f) => f.qualityN || null), needs: "the quality tests (Tool calling, JSON, Instruction following, Reasoning, Coding)",
      chart: () => heatTable(have((f) => f.qualityN || null).sort((a, b) => b.qualityScore - a.qualityScore), [...QUALITY.map(([q, label]) => ({ label, q })), { label: "Average", q: "_avg" }], (f, c) => {
        if (c.q === "_avg") return { value: f.qualityScore, text: fPct(f.qualityScore), tip: `Average of ${f.qualityN} categories` };
        const x = f.quality[c.q];
        if (!x) return f.skipped[c.q] ? { value: null, text: "failed", why: f.skipped[c.q] } : null;
        const wrong = x.items.filter((i) => !i.passed).map((i) => i.id + (i.note ? " (" + i.note + ")" : ""));
        return { value: x.score, text: `${x.passed}/${x.total}`, tip: wrong.length ? "Missed: " + wrong.join(", ") : "All correct" };
      }),
      cols: [{ label: "Model", get: (f) => f.name }, ...QUALITY.map(([q, label]) => ({ label, num: true, get: (f) => f.quality[q] ? `${f.quality[q].passed}/${f.quality[q].total}` : "–", csv: (f) => f.quality[q] ? f.quality[q].score : "" })), { label: "Average", num: true, get: (f) => fPct(f.qualityScore), csv: (f) => f.qualityScore }],
      foot: "Small, fixed question sets graded by exact rules: good for ranking your own models, not a substitute for published benchmarks. Hover a cell to see which questions it missed." }),
    report({ id: "speed-quality", title: "Speed vs quality", question: "Which models are both fast and good? Each dot is a model: further right is faster, higher is more accurate.",
      rows: have((f) => f.tps != null && f.qualityScore != null ? 1 : null), needs: "Generation speed and the quality tests",
      chart: () => scatter(have((f) => f.tps != null && f.qualityScore != null ? 1 : null), { title: "Speed vs quality", x: (f) => f.tps, y: (f) => f.qualityScore, xLabel: "Generation speed (tokens/s)", yLabel: "Quality (share correct)" }),
      cols: [{ label: "Model", get: (f) => f.name }, { label: "Tokens/s", num: true, get: (f) => f1(f.tps), csv: (f) => f.tps }, { label: "Quality", num: true, get: (f) => fPct(f.qualityScore), csv: (f) => f.qualityScore }] }),
    agentReport(all),
    report({ id: "concurrency", title: "Several requests at once", question: "How much total output do you get when 1, 2 or 4 requests run together (agents often do this)? Total tokens per second across all requests.",
      rows: have((f) => f.conc), needs: "Several requests at once",
      chart: () => dotRows(have((f) => f.conc), [1, 2, 4].map((n) => ({ label: n === 1 ? "1 request" : n + " at once", value: (f) => f.conc && f.conc[n] ? f.conc[n].total_tokens_per_second : null })),
        { title: "Concurrency", fmt: (v) => f1(v) + " tokens/s total", sort: (a, b) => (b.conc?.[4]?.total_tokens_per_second || 0) - (a.conc?.[4]?.total_tokens_per_second || 0) }),
      cols: [{ label: "Model", get: (f) => f.name }, ...[1, 2, 4].flatMap((n) => [{ label: `${n} at once: total tokens/s`, num: true, get: (f) => f1(f.conc?.[n]?.total_tokens_per_second), csv: (f) => f.conc?.[n]?.total_tokens_per_second }, { label: `${n} at once: each`, num: true, get: (f) => f1(f.conc?.[n]?.per_request_tokens_per_second), csv: (f) => f.conc?.[n]?.per_request_tokens_per_second }])],
      foot: "LM Studio serves up to 4 requests at once per model by default. 'Each' (in the table) is the speed one request gets while sharing." }),
    report({ id: "load", title: "Load time", question: "How long does each model take to load and be ready? Seconds; lower is better.",
      rows: have((f) => f.load), needs: "Generation speed",
      chart: () => hbars(have((f) => f.load), { title: "Load time", value: (f) => f.load, better: "lower", fmt: (v) => f1(v) + " s", tip: (f) => `${f.name}\nLoaded in ${f1(f.load)} s` }),
      cols: [{ label: "Model", get: (f) => f.name }, { label: "Seconds", num: true, get: (f) => f1(f.load), csv: (f) => f.load }],
      foot: "Measured at a 16K test context; a longer context takes a little longer. A model loaded recently can come from the disk cache and load faster." }),
    speedupReport(all),
    variantReport(all),
    trendReport(d, reportOnlySelected),
  ];
  box.replaceChildren(head, tiles, ...cards);
}

const REPORT_INDEX = [["leaderboard", "Overview"], ["fastest", "Fastest"], ["prefill", "Prompt reading"], ["ttft", "Time to first word"], ["context", "Largest context"],
  ["recall", "Recall map"], ["memory", "Memory"], ["mem-check", "Measured memory"], ["per-gb", "Speed per GB"], ["quality", "Quality"], ["speed-quality", "Speed vs quality"],
  ["agents", "Best for agents"], ["concurrency", "Several at once"], ["load", "Load time"], ["speedups", "Speed-ups"], ["variants", "Variant face-off"], ["trends", "Trends"]];

function statTiles(all, scores) {
  const best = (fn, better = "max") => {
    const c = all.filter((f) => fn(f) != null);
    return c.length ? c.reduce((a, b) => (better === "max" ? fn(b) > fn(a) : fn(b) < fn(a)) ? b : a) : null;
  };
  const tile = (label, f, value, sub) => h("div", { class: "card" }, h("div", { class: "muted" }, label),
    f ? [h("div", { class: "big-num" }, value), h("div", {}, h("b", {}, f.name)), sub ? h("div", { class: "muted small" }, sub) : null] : h("div", { class: "muted" }, "Not measured yet"));
  const fast = best((f) => f.tps), agent = best((f) => scores.get(f).total ? scores.get(f).total : null), ctx = best((f) => f.recallBest), qual = best((f) => f.qualityScore);
  return h("div", { class: "tiles" },
    tile("Best for agents", agent, agent ? Math.round(scores.get(agent).total * 100) + " / 100" : "", "Weighted score: see Best for agents below"),
    tile("Fastest", fast, fast ? f1(fast.tps) + " tokens/s" : ""),
    tile("Longest proven context", ctx, ctx ? kTok(ctx.recallBest) + " tokens" : "", "Found all three hidden codes"),
    tile("Most accurate", qual, qual ? fPct(qual.qualityScore) : "", qual ? `Average over ${qual.qualityN} quality categories` : ""));
}

function leaderboard(all, scores) {
  const cols = [
    { key: "name", label: "Model", get: (f) => f.name },
    { key: "agent", label: "Agent score", num: true, better: "max", v: (f) => scores.get(f).total || null, fmt: (v) => Math.round(v * 100) },
    { key: "tps", label: "Tokens/s", num: true, better: "max", v: (f) => f.tps, fmt: f1 },
    { key: "pps", label: "Reading 8K (tokens/s)", num: true, better: "max", v: (f) => f.prefill[8192]?.prompt_tokens_per_second, fmt: fInt },
    { key: "ttft", label: "First word at 8K (s)", num: true, better: "min", v: (f) => f.prefill[8192]?.time_to_first_token_s, fmt: fSec },
    { key: "ctx", label: "Your context", num: true, better: "max", v: (f) => f.context, fmt: kTok },
    { key: "proven", label: "Proven context", num: true, better: "max", v: (f) => f.recallBest, fmt: kTok },
    { key: "mem", label: "Memory at 16K (GiB)", num: true, better: "min", v: (f) => f.memMeasured, fmt: fGib },
    { key: "qual", label: "Quality", num: true, better: "max", v: (f) => f.qualityScore, fmt: fPct },
  ];
  let sortKey = "agent", desc = true;
  const card = h("div", { class: "card report", id: "report-leaderboard" }, h("h3", {}, "Overview leaderboard"),
    h("p", { class: "lead" }, "Every model's key numbers in one table. The best in each column is green with a ★. Click a column heading to sort."));
  const wrap = h("div");
  const draw = () => {
    const rows = all.filter((f) => cols.slice(1).some((c) => c.v(f) != null));
    if (!rows.length) { wrap.replaceChildren(h("p", { class: "muted" }, "No data yet. Run the Quick or Standard preset from the Testing tab.")); return; }
    const sc = cols.find((c) => c.key === sortKey);
    rows.sort((a, b) => sc.key === "name" ? a.name.localeCompare(b.name) * (desc ? -1 : 1) : ((sc.v(b) ?? -Infinity) - (sc.v(a) ?? -Infinity)) * (desc ? 1 : -1));
    const bestOf = {};
    for (const c of cols.slice(1)) {
      const vals = rows.map(c.v).filter((v) => v != null);
      if (vals.length > 1) bestOf[c.key] = c.better === "min" ? Math.min(...vals) : Math.max(...vals);
    }
    wrap.replaceChildren(h("table", { class: "leader" },
      h("tr", {}, cols.map((c) => h("th", { class: c.num ? "num" : "" }, h("button", { title: "Sort by " + c.label, onclick: () => { desc = sortKey === c.key ? !desc : c.better !== "min"; sortKey = c.key; draw(); } }, c.label + (sortKey === c.key ? (desc ? " ▼" : " ▲") : ""))))),
      rows.map((f) => h("tr", {}, cols.map((c) => {
        if (c.key === "name") return h("td", { title: f.m.concrete || f.rel }, f.name, f.selected ? "" : h("span", { class: "muted" }, " (other variant)"));
        const v = c.v(f), top = v != null && bestOf[c.key] === v;
        return h("td", { class: "num" + (top ? " top" : "") }, v == null ? "–" : (top ? "★ " : "") + c.fmt(v));
      })))));
  };
  draw();
  card.append(wrap, h("div", { class: "report-tools" }, h("button", { title: "Download this table as a CSV file.", onclick: () => downloadCsv("lmconfig-overview", cols.map((c) => ({ label: c.label, get: c.get || ((f) => c.v(f)) })), all) }, "Download CSV")));
  return card;
}

function memoryReport(all) {
  const budget = all.find((f) => f.m.budget_bytes)?.m.budget_bytes;
  const rows = all.filter((f) => f.m.memory_now);
  const parts = [
    { label: "Weights", value: (f) => f.m.weights_bytes / GIB },
    { label: "Context (KV cache)", value: (f) => Math.max(0, f.m.memory_now - f.m.weights_bytes - (f.m.overhead_bytes || 0)) / GIB },
    { label: "Runtime", value: (f) => (f.m.overhead_bytes || 0) / GIB },
  ];
  return report({ id: "memory", title: "Memory footprint at your settings", question: "How much memory does each model need with your current context setting, and what is it spent on? The dashed line is the app's memory budget.",
    rows, needs: "a scan (Models tab)",
    chart: () => stacked(rows, parts, { title: "Memory", budget: budget ? budget / GIB : null, budgetLabel: `Budget ${budget ? fGib(budget) : ""} GiB`, fmt: (v) => v.toFixed(1) + " GiB", tickFmt: (t) => t + " GiB",
      sort: (a, b) => b.m.memory_now - a.m.memory_now,
      tip: (f) => `${f.name} at ${f.context ? kTok(f.context) : "?"} context\n` + parts.map((p) => `${p.label}: ${p.value(f).toFixed(1)} GiB`).join("\n") + `\nTotal: ${fGib(f.m.memory_now)} GiB` }),
    cols: [{ label: "Model", get: (f) => f.name }, { label: "Context", num: true, get: (f) => f.context ? kTok(f.context) : "–", csv: (f) => f.context }, ...parts.map((p) => ({ label: p.label + " (GiB)", num: true, get: (f) => p.value(f).toFixed(1), csv: (f) => p.value(f) })), { label: "Total (GiB)", num: true, get: (f) => fGib(f.m.memory_now), csv: (f) => f.m.memory_now / GIB }],
    foot: "The app's own estimate from each settings file, so it covers models that haven't been tested. Models left on LM Studio's default context aren't shown." });
}

function agentReport(all) {
  const card = h("div", { class: "card report", id: "report-agents" }, h("h3", {}, "Best for agents"),
    h("p", { class: "lead" }, "A combined score for agent work: tool calling, long-context recall, speed, context length and following formats. Each part is scaled 0 to 1 (speed against the fastest model here; context from 8K = 0 to 1M = 1), then weighted. Change the weights to match how you work."));
  const chartBox = h("div");
  const names = { tools: "Tool calling", recall: "Recall", speed: "Speed", context: "Context length", format: "JSON + instructions" };
  const weights = h("div", { class: "weights" }, "Weights:", Object.keys(AGENT_WEIGHTS).map((k) =>
    h("label", { title: `How much ${names[k]} counts. Weights are relative: they don't need to add up to 100.` }, names[k],
      h("input", { type: "number", min: 0, max: 100, step: 5, value: AGENT_WEIGHTS[k], oninput: (e) => { AGENT_WEIGHTS[k] = Math.max(0, +e.target.value || 0); draw(); } }))));
  const draw = () => {
    const sc = new Map(all.map((f) => [f, agentScore(f, all)]));
    const rows = all.filter((f) => sc.get(f).total > 0).sort((a, b) => sc.get(b).total - sc.get(a).total);
    if (!rows.length) { chartBox.replaceChildren(h("p", { class: "muted" }, "No data yet. Run the Quick or Standard preset from the Testing tab.")); return; }
    const keys = Object.keys(AGENT_WEIGHTS);
    const cols = [{ label: "Model", get: (f) => f.name }, { label: "Score", num: true, get: (f) => Math.round(sc.get(f).total * 100), csv: (f) => sc.get(f).total },
      ...keys.map((k) => ({ label: names[k] + " (0-1)", num: true, get: (f) => sc.get(f).parts[k] == null ? "missing" : sc.get(f).parts[k].toFixed(2), csv: (f) => sc.get(f).parts[k] }))];
    const table = h("div", { class: "hidden" }, dataTable(cols, rows));
    chartBox.replaceChildren(...[
      stacked(rows, keys.map((k) => ({ label: names[k], value: (f) => sc.get(f).contrib[k] * 100 })), { title: "Agent score", bestFirst: true, fmt: (v) => Math.round(v) + " / 100", tickFmt: (t) => String(t),
        tip: (f) => `${f.name}: ${Math.round(sc.get(f).total * 100)} / 100\n` + keys.map((k) => `${names[k]}: ${sc.get(f).parts[k] == null ? "missing (counts as 0)" : sc.get(f).parts[k].toFixed(2)}`).join("\n") }),
      rows.some((f) => sc.get(f).missing.length) ? h("p", { class: "foot" }, "Parts with no data count as 0: run the Standard preset so every model has every part.") : null,
      table, h("div", { class: "report-tools" },
        h("button", { onclick: (e) => { table.classList.toggle("hidden"); e.target.textContent = table.classList.contains("hidden") ? "Show as table" : "Hide table"; } }, "Show as table"),
        h("button", { onclick: () => downloadCsv("lmconfig-agents", cols, rows) }, "Download CSV"))].filter(Boolean));
  };
  draw();
  card.append(weights, chartBox);
  return card;
}

function speedupReport(all) {
  const items = [];
  for (const f of all) {
    if (f.mtpGain != null) items.push({ label: f.name + " · MTP", value: f.mtpGain, tip: `${f.name}\nDraft MTP changed generation speed by ${pct(f.mtpGain)}` });
    if (f.draftGain != null) items.push({ label: f.name + " · draft " + shortName(f.draftBest), value: f.draftGain, tip: `${f.name}\nBest draft model (${f.draftBest}) changed speed by ${pct(f.draftGain)}` });
  }
  const byModel = {};
  for (const f of all) if (f.tps) (byModel[f.modelKey] ||= []).push(f);
  for (const group of Object.values(byModel)) {
    const sel = group.find((f) => f.selected), other = group.filter((f) => !f.selected && f.tps).sort((a, b) => b.tps - a.tps)[0];
    if (sel && other) items.push({ label: other.name + " vs the selected variant", value: other.tps / sel.tps - 1, tip: `${other.name}: ${f1(other.tps)} tokens/s\n${sel.name} (selected): ${f1(sel.tps)} tokens/s` });
  }
  items.sort((a, b) => b.value - a.value);
  return report({ id: "speedups", title: "Speed-up gains", question: "What do Draft MTP, draft models and switching variant do to generation speed? Right of the line is faster, left is slower.",
    rows: items, needs: "the Draft MTP and Draft-model tests (Full preset), or Generation speed on two variants of a model",
    chart: () => diverging(items, { title: "Speed-ups" }),
    cols: [{ label: "Change", get: (d) => d.label }, { label: "Speed change", num: true, get: (d) => pct(d.value), csv: (d) => d.value }],
    foot: "The app suggests a speed-up only at 5% or more: smaller changes are within run-to-run noise. Variant rows compare the fastest other variant with the one selected in LM Studio." });
}

function variantReport(all) {
  const groups = {};
  for (const f of all) (groups[f.modelKey] ||= []).push(f);
  const multi = Object.values(groups).filter((g) => g.filter((f) => f.tps || f.qualityScore != null).length > 1);
  const metrics = [["Tokens/s", (f) => f.tps, f1, "max"], ["Reading 8K (tokens/s)", (f) => f.prefill[8192]?.prompt_tokens_per_second, fInt, "max"],
    ["Quality", (f) => f.qualityScore, fPct, "max"], ["Proven context", (f) => f.recallBest, (v) => kTok(v), "max"],
    ["Memory at 16K (GiB)", (f) => f.memMeasured, fGib, "min"], ["Weights (GiB)", (f) => f.m.weights_bytes, fGib, "min"], ["Load (s)", (f) => f.load, f1, "min"]];
  const card = h("div", { class: "card report", id: "report-variants" }, h("h3", {}, "Variant face-off"),
    h("p", { class: "lead" }, "For models you have in more than one version (for example 4-bit and 8-bit, or MLX and GGUF): the same numbers side by side. The better value in each row is green."));
  if (!multi.length) {
    card.append(h("p", { class: "muted" }, "No data yet. Tick two variants of the same model on the Testing tab and run Generation speed and the quality tests."));
    return card;
  }
  for (const g of multi) {
    card.append(h("h4", {}, g[0].modelKey), h("table", { class: "leader" },
      h("tr", {}, h("th", {}, "Metric"), g.map((f) => h("th", { class: "num" }, f.name, f.selected ? " (selected)" : ""))),
      metrics.map(([label, v, fmt, better]) => {
        const vals = g.map(v).filter((x) => x != null);
        const bestV = vals.length > 1 ? (better === "min" ? Math.min(...vals) : Math.max(...vals)) : null;
        return h("tr", {}, h("td", {}, label), g.map((f) => { const x = v(f); return h("td", { class: "num" + (x != null && x === bestV ? " top" : "") }, x == null ? "–" : fmt(x)); }));
      })));
  }
  return card;
}

function trendReport(d, onlySelected) {
  const series = {};
  for (const r of d.results) if (r.test === "speed" && r.status === "ok" && r.result.tokens_per_second) (series[r.rel] ||= []).push({ t: Date.parse(r.created_at), v: r.result.tokens_per_second });
  const rows = Object.entries(series).filter(([rel, pts]) => pts.length > 1 && (!onlySelected || d.models[rel]?.selected));
  const card = h("div", { class: "card report", id: "report-trends" }, h("h3", {}, "Speed over time"),
    h("p", { class: "lead" }, "Each model's generation speed in every test run, to catch slowdowns after an LM Studio or model update. One small chart per model, each on its own scale."));
  if (!rows.length) { card.append(h("p", { class: "muted" }, "Needs at least two Generation speed runs of the same model. Run the tests again after your next LM Studio update.")); return card; }
  card.append(h("div", { class: "sparks" }, rows.map(([rel, pts]) => {
    const a = pts[0].v, b = pts[pts.length - 1].v;
    return h("div", { class: "spark" }, h("b", { title: rel }, shortName(rel)), h("span", { class: "muted small" }, `${f1(a)} → ${f1(b)} tokens/s (${pct(b / a - 1)}) over ${pts.length} runs`), sparkline(pts));
  })));
  return card;
}

function exportAll(d) {
  const rows = d.results.map((r) => ({ ...r, summary: summarize(r) }));
  downloadCsv("lmconfig-all-results", [
    { label: "When", get: (r) => r.created_at }, { label: "Run", get: (r) => r.run_id }, { label: "Model file", get: (r) => r.rel }, { label: "Model", get: (r) => r.model_key },
    { label: "Test", get: (r) => r.test }, { label: "Status", get: (r) => r.status }, { label: "Summary", get: (r) => r.summary }, { label: "Full result (JSON)", get: (r) => JSON.stringify(r.result) }], rows);
}
function summarize(r) {
  const x = r.result;
  if (r.status !== "ok") return x.reason || x.error || r.status;
  if (x.score != null) return `${x.passed}/${x.total}`;
  if (x.tokens_per_second != null) return f1(x.tokens_per_second) + " tokens/s";
  if (x.measured_bytes != null) return fGib(x.measured_bytes) + " GiB";
  if (x.sizes) return Object.entries(x.sizes).map(([k, v]) => kTok(+k) + ": " + (v.skipped ? "n/a" : v.found != null ? `${v.found}/${v.of}` : fInt(v.prompt_tokens_per_second) + " tokens/s")).join(", ");
  if (x.levels) return Object.entries(x.levels).map(([k, v]) => `${k}: ${f1(v.total_tokens_per_second)}`).join(", ");
  if (x.speedup != null) return pct(x.speedup);
  return "";
}
