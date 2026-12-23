// Run with node --test tests/research.test.cjs
const fs = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");

const context = vm.createContext({show: String});
vm.runInContext(fs.readFileSync("lmconfig/static/research.js","utf8"), context);
const {researchSettings, researchMetrics, researchSummary, samplerText, trialMatches} = context;
const defaults = values => ({kind:"File defaults", values});
const fresh = (...docs) => ({date:new Date().toISOString(), size:100, docs});
const file = (fields={}) => ({weights_bytes:100, current_text:JSON.stringify({operation:{
  fields:Object.entries(fields).map(([key,value]) => ({key:"llm.prediction."+key,value}))
}})});
const options = defaults({temperature:1,top_p:.95,top_k:64});
const run = (speed,seconds) => ({tokens_per_second:speed,time_to_first_token_s:seconds,prompt_tokens:120,loaded_context:8192});

test("settings are unique and only come from the first generation file", () => {
  const docs = fresh(options, defaults({...options.values,min_p:.04}), {kind:"Card mentions",values:{temperature:[1],top_k:[64]}});
  const {entries} = researchSettings(docs,file());
  assert.equal(entries.length,3);
  assert.ok(entries.every(e => e.selected && !e.matches && samplerText(e.saved) === "Default"));
  assert.equal(researchSettings(fresh(docs.docs[2]),file()).entries.length,0);
  assert.equal(researchSettings(fresh(defaults({top_k:0})),file()).entries.length,0);
});

test("a saved zero, a disabled Top P and a matching setting are distinct", () => {
  const {entries} = researchSettings(fresh(options),file({
    temperature:0,topPSampling:{checked:false,value:.95},topKSampling:64
  }));
  assert.equal(samplerText(entries[0].saved),"0");
  assert.ok(entries[1].matches && !entries[1].editable && !entries[1].selected);
  assert.equal(samplerText(entries[2].saved),"Off");
  assert.equal(entries[2].selected,true);
  assert.ok(researchSettings(fresh(options),file({topPSampling:{checked:true,value:.95}})).entries[2].matches);
});

test("source disagreement and old reports require deliberate selection", () => {
  const doc = fresh(options,{kind:"Card mentions",values:{temperature:[1,.7]}});
  const {entries} = researchSettings(doc,file());
  assert.ok(entries[0].editable && !entries[0].selected);
  assert.equal(entries[0].alternatives[0],.7);
  assert.ok(entries[1].selected);
  doc.date = "2000-01-01";
  assert.ok(researchSettings(doc,file()).entries.every(e => !e.selected));
});

test("offline, changed and unreadable variants cannot be selected or called saved", () => {
  for(const variant of [null,{...file({temperature:1}),weights_bytes:5},{...file(),current_text:"{"}]) {
    const {entries} = researchSettings(fresh(options),variant);
    assert.ok(entries.every(e => !e.editable && !e.matches && !e.selected));
  }
});

test("percentages use the baseline and lower time is better", () => {
  const metrics = researchMetrics({before:run(20,2),after:run(25,1.6)});
  assert.equal(metrics[0].change,"25% faster");
  assert.equal(metrics[1].change,"20% less wait");
  assert.ok(metrics.every(m => m.tone === "good"));
  const mixed = researchMetrics({before:run(20,2),after:run(18,1)});
  assert.equal(mixed[0].change,"10% slower");
  assert.match(researchSummary(mixed),/shorter wait.*slower/);
  const worse = researchMetrics({before:run(20,2),after:run(18,3)});
  assert.equal(worse[1].change,"50% more wait");
  assert.ok(worse.every(m => m.tone === "warn"));
});

test("invalid results, mismatched test runs and near ties never get a win label", () => {
  for(const v of [0,-1,undefined,null,NaN,Infinity]) {
    const metrics = researchMetrics({before:run(v,2),after:run(20,v)});
    assert.ok(metrics.every(m => m.delta == null && !m.tone && !m.change.includes("%")));
  }
  for(const key of ["loaded_context","prompt_tokens"]) {
    const metrics = researchMetrics({before:run(20,2),after:{...run(30,1),[key]:1}});
    assert.ok(metrics.every(m => m.mismatch && m.delta == null));
  }
  const close = researchMetrics({before:run(20,2),after:run(20.1,2)});
  assert.ok(close.every(m => !m.tone));
  assert.match(researchSummary(close),/within 3%/);
});

test("the test shown on review must match the device, selection, and before and after values", () => {
  const {entries} = researchSettings(fresh(options),file());
  const trial = {target:"Mac",changes:{temperature:{before:null,after:1}}};
  const fields = new Set(["temperature"]);
  assert.ok(trialMatches(trial,entries,fields,"Mac"));
  assert.ok(!trialMatches(trial,entries,fields,"PC"));
  assert.ok(!trialMatches(trial,entries,new Set(["temperature","top_k"]),"Mac"));
  assert.ok(!trialMatches(trial,entries,new Set(["top_k"]),"Mac"));
  entries[0].saved = 0;
  assert.ok(!trialMatches(trial,entries,fields,"Mac"));
  entries[0].saved = null;
  trial.changes.temperature.after = .8;
  assert.ok(!trialMatches(trial,entries,fields,"Mac"));
});

test("a change to the load context or an unselected sampler invalidates the comparison", () => {
  const variant = {...file({topKSampling:20}), proposed_context:8192};
  const {entries,inputs} = researchSettings(fresh(options),variant);
  const trial = {target:"Mac",changes:{temperature:{before:null,after:1}},inputs};
  const matches = state => trialMatches(trial,entries,new Set(["temperature"]),"Mac",state);
  assert.ok(matches(inputs));
  assert.ok(!matches({...inputs,context:4096}));
  assert.ok(!matches({...inputs,samplers:{...inputs.samplers,top_k:40}}));
});

test("saved comparisons stay separate when another setting, context or device changes", () => {
  const before = {context:8192, samplers:{temperature:0, top_k:32, top_p:{checked:false,value:.95}}};
  const after = {context:8192, samplers:{...before.samplers, top_p:{checked:true,value:.95}}};
  const trial = {target:"PC", inputs:before, changes:{top_p:{before:before.samplers.top_p,after:after.samplers.top_p}}};
  const matches = (state, device="PC") => context.sameTrialSetup(trial,device,state,true);
  assert.ok(matches(after));
  assert.ok(!matches(before));
  assert.ok(!matches(after,"Mac"));
  assert.ok(!matches({...after,context:4096}));
  assert.ok(!matches({...after,samplers:{...after.samplers,temperature:null}}));
  assert.ok(!matches({...after,samplers:{...after.samplers,top_k:64}}));
  assert.ok(!context.sameTrialSetup({...trial,inputs:null},"PC",after,true));
});
