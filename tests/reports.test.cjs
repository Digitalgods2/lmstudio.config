// Run with node --test tests/reports.test.cjs. No browser dependencies.
const fs = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");
const assert = require("node:assert/strict");
const context = vm.createContext({
  localStorage:{getItem:()=>null}, $:()=>({addEventListener(){}}),
  shortName:s=>s, day:s=>s, gib:String, GIB:2**30
});
for (const file of ["reports","simple"]) {
  vm.runInContext(fs.readFileSync("lmconfig/static/"+file+".js","utf8"),context,{filename:file+".js"});
}
const {buildFacts,compareFor,goalResult,validRecall} = context;
function model(rel, results) {
  return buildFacts({models:{[rel]:{rel}},benchmarks:[],results:results.map(([test,result,status="ok"])=>({rel,test,status,result}))})[0];
}
const speed = (n,context=16384)=>["speed",{tokens_per_second:n,context}];
const coding = (passed,total=8)=>["coding",{passed,total,score:passed/total}];

test("Research counts only matching model files, newest comparison first",()=>{
  const rows=["first","second","replaced","untested"].map(rel=>({rel,m:{weights_bytes:123}}));
  const trials={
    first:{size:123,measured_at:"2026-02-01"},
    second:{size:123,measured_at:"2026-02-03"},
    replaced:{size:321,measured_at:"2026-02-04"}
  };
  assert.deepEqual(context.comparedModels(rows,trials).map(f=>f.rel),["second","first"]);
  assert.equal(context.comparedModels(rows,undefined).length,0);
});

test("a skipped size is never a perfect result or a zero",()=>{
  const f = model("a",[["recall_long",{sizes:{131072:{found:2,of:3},262144:{skipped:"maximum context"}}}]]);
  assert.equal(f.recallBest,null);
  assert.equal(f.recallScore,2/3);
  assert.equal(goalResult(f,"documents",262144).score,null);
  for(const x of [{},{found:0,of:0},{found:4,of:3},{found:3,of:3,error:"unavailable"}])assert.equal(validRecall(x),false);
});
test("an actual zero stays a measurement, missing data stays unranked",()=>{
  const a = model("a",[coding(0)]), b = model("b",[]);
  const out=compareFor([a,b],"coding");
  assert.equal(out.eligible.length,1);
  assert.equal(out.eligible[0].score,0);
  assert.equal(out.excluded.length,1);
  assert.equal(out.leaders.length,0);
});
test("the latest failure supersedes a past success only in Simple",()=>{
  const f=model("a",[speed(44),["speed",{error:"timeout"},"failed"]]);
  assert.equal(f.tps,44);
  assert.match(goalResult(f,"speed").reason,/failed/);
});
test("results within 5% tie, settings and question counts must match",()=>{
  const a=model("a",[speed(79.7),coding(8)]), b=model("b",[speed(78.7),coding(7)]), c=model("c",[speed(40,8192),coding(5,6)]);
  assert.equal(compareFor([a,b],"speed").leaders.length,2);
  assert.equal(compareFor([a,b],"coding").leaders.length,1);
  for(const goal of ["speed","coding"])assert.equal(compareFor([a,c],goal).leaders.length,0);
  assert.equal(compareFor([a,b],"automation").eligible.length,0);
});
test("balance requires every category and favors speed within the accuracy band",()=>{
  const rows=["tools","instructions","reasoning","json"].map(k=>[k,{passed:4,total:4,score:1}]);
  const out=compareFor([model("a",[...rows,coding(8),speed(20)]),model("b",[...rows,coding(7),speed(75)])],"balance");
  assert.equal(out.leaders[0].f.rel,"b");
});
test("each existing report has a guide entry",()=>{
  assert.equal(vm.runInContext("REPORT_INDEX.length",context),17);
  assert.ok(vm.runInContext("REPORT_INDEX.every(([id])=>simpleGuide[id]?.length===2)",context));
});
test("a speed tie-break is explained only when the same speed test exists for each contender",()=>{
  const rows=[model("slow",[speed(20),coding(8)]),model("fast",[speed(40),coding(8)])];
  const describe=()=>context.closeOptions(compareFor(rows,"coding").leaders,rows,"coding");
  assert.match(describe(),/fast writes fastest/);
  rows.push(model("unknown",[coding(8)]));
  assert.doesNotMatch(describe(),/writes fastest/);
});
test("at a specific length only complete recall measurements count",()=>{
  const rows=[3,2,null].map((found,i)=>model("file"+i,[["recall_long",{sizes:{262144:{found,of:3}}}]]));
  const result=compareFor(rows,"documents",262144);
  assert.equal(result.leaders[0].f.rel,"file0");
  assert.equal(result.excluded.length,1);
  assert.equal(compareFor(rows,"documents",131072).eligible.length,0);
});
