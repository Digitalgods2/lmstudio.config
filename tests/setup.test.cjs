const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const ctx = vm.createContext({show:String});
vm.runInContext(fs.readFileSync("lmconfig/static/setup.js","utf8").split("const quickSetup =")[0],ctx);
vm.runInContext(fs.readFileSync("lmconfig/static/research.js","utf8"),ctx);
const variant = (rel, extra={}) => ({rel,concrete:rel,changes:[{}],current_text:null,proposed_text:"{}",
  kv_confidence:"high",kv_fixed:0,kv_per_token:1,overhead_bytes:1,weights_bytes:4,budget_bytes:15,
  proposed_context:10,...extra});
const library = (...variants) => ({models:[{variants}]});

test("Quick Setup runs only once per eligible file and respects a single selection",()=>{
  const scan=library(variant("a"),variant("a"),variant("b"),variant("c",{changes:[]}));
  const plan=ctx.setupPlan(scan);
  assert.equal(plan.ready.length,2);
  assert.equal(plan.unchanged.length,1);
  const single=ctx.setupPlan(scan,"b");
  assert.equal(single.ready.length,1);
  assert.equal(single.ready[0].rel,"b");
  assert.equal(ctx.setupPlan(scan,"missing").ready.length,0);
});

test("unknown, unreadable or over-budget proposals are left for manual review",()=>{
  const cases=[{kv_confidence:"low"},{kv_confidence:null},{kv_per_token:0},{current_text:"{bad"},
    {current_text:"null"},{budget_bytes:14},{kv_fixed:2},{warnings:["Not enough memory"]},
    {weights_bytes:0},{proposed_text:null, current_text:"{}"},{proposed_context:null}];
  const scan=library(...cases.map((c,i)=>variant(String(i),c)));
  const plan=ctx.setupPlan(scan);
  assert.equal(plan.ready.length,0);
  assert.equal(plan.skipped.length,cases.length);
  assert.equal(ctx.setupPlan(library()).skipped.length,1);
  assert.equal(ctx.setupEstimate(variant("q",{kv_quantized:true})),5+10*34/64);
});

test("a successful receipt also requires matching settings on a fresh scan",()=>{
  const plan=ctx.setupPlan(library(...["a","b","c","d","e"].map(k=>variant(k))));
  const receipt={written:["a","b","c","d"],verify_failed:["b"]};
  const scan=library(...["a","b","c","e"].map(k=>variant(k,{current_text:k==="c"?"changed":"{}"})));
  const saved=ctx.setupVerified(plan,receipt,scan);
  assert.equal(saved.length,1);
  assert.equal(saved[0].rel,"a");
});

test("changing the context is intentional only in Quick Setup, prompt lengths must match",()=>{
  const before={loaded_context:8192,prompt_tokens:3100,tokens_per_second:10};
  const after={...before,loaded_context:16384,tokens_per_second:9};
  assert.equal(ctx.researchMetrics({before,after})[0].delta,null);
  assert.equal(ctx.researchMetrics({before,after},true)[0].change,"10% slower");
  after.prompt_tokens=500;
  assert.equal(ctx.researchMetrics({before,after},true)[0].delta,null);
});

test("review uses the matching backup, file and benchmark only",()=>{
  const after=JSON.stringify({load:{fields:[{key:"llm.load.contextLength",value:10}]}});
  const v=variant("a",{current_text:after,proposed_text:after,changes:[],
    setup_benchmark:{apply_snapshot_id:7,weights_bytes:4}});
  const snap={id:7,kind:"apply",note:"Quick Setup",target:"local",files:[{rel:"a",before:null,after}]};
  const scan={...library(v),target:"local"};
  const review=()=>ctx.setupFromSnapshot(snap,scan);
  assert.equal(review().active.changes[0].new,10);
  assert.ok(review().tests.has("a"));
  v.setup_benchmark.apply_snapshot_id=6;
  assert.equal(review().tests.size,0);
  v.current_text="{}";
  assert.equal(review(),null);
  v.current_text=after;
  scan.target="other";
  assert.equal(review(),null);
});
