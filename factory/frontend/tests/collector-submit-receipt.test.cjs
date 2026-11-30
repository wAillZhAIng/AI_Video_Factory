// UNIT_ONLY actual API and button contracts; no real Task, browser, or paid request.
/* eslint-disable @typescript-eslint/no-require-imports -- CommonJS loads real TypeScript modules in an isolated harness. */
const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const path=require("node:path");
const ts=require("typescript");
const React=require("react");
function load(filename,mocks,fetch) {
  const source=fs.readFileSync(path.join(__dirname,"..",filename),"utf8");
  const code=ts.transpileModule(source,{fileName:filename,compilerOptions:{module:ts.ModuleKind.CommonJS,
    target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText;
  const loaded={exports:{}};
  new Function("require","module","exports","fetch","AbortSignal",code)(
    name=>Object.hasOwn(mocks,name)?mocks[name]:require(name),loaded,loaded.exports,fetch,
    {timeout:milliseconds=>({milliseconds})});
  return loaded.exports;
}
const task=id=>({id,status:"QUEUED",country:"MX",keyword:"UNIT_ONLY",execution_mode:"integration",
  context:{collector_start_intent:{stage:"collector",status:"QUEUED",batch_id:"same-batch"},
    production:{batch_id:"same-batch",requested_stage:"collector"}}});
const tasks=[task("first"),task("second"),task("third")];
const queue={batch_id:"same-batch",status:"RUNNING",items:tasks.map(row=>({task_id:row.id,status:"QUEUED",stage:"analysis"}))};
function apiHarness(options={}) {
  const calls=[];
  const scenario={post:"timeout",tasks:structuredClone(tasks),queue:structuredClone(queue),...options};
  const fetch=async(url,init)=>{
    const pathname=new URL(url,"https://factory.example").pathname.replace(/^\/factory-api/,"");
    calls.push({path:pathname,options:init});
    if(init.method==="POST") {
      if(scenario.post==="timeout")throw Object.assign(new Error("signal timed out"),{name:"TimeoutError"});
      if(scenario.post==="refused")return {ok:false,status:409,json:async()=>({detail:{code:"ENV_MISSING",message:"real refusal"}})};
      return {ok:true,json:async()=>scenario.post};
    }
    if(scenario.readError)throw new Error("readback unavailable");
    return {ok:true,json:async()=>pathname==="/api/tasks"?scenario.tasks:scenario.queue};
  };
  const mocks={"@tanstack/react-query":{},"next/navigation":{},"@/components/providers":{},
    "./types":{taskSchema:{parse:value=>value}}};
  return {api:load("src/lib/api.ts",mocks,fetch),calls,scenario};
}
test("start-created waits 120 seconds only; normal requests retain ten seconds",async()=>{
  const h=apiHarness({post:{started:true,message:"queue receipt",status:"QUEUED"}});
  assert.equal((await h.api.startCreatedCollection(tasks.map(row=>row.id))).started,true);
  assert.equal(h.calls.length,1);
  assert.equal(h.calls[0].options.signal.milliseconds,120000);
  assert.deepEqual(JSON.parse(h.calls[0].options.body),{task_ids:tasks.map(row=>row.id)});
  await h.api.request("/api/tasks");
  assert.equal(h.calls[1].options.signal.milliseconds,10000);
});
test("timeout reads exact original Tasks, persisted intent, and queue without another POST",async()=>{
  const h=apiHarness();
  const result=await h.api.startCreatedCollection(tasks.map(row=>row.id));
  assert.equal(result.started,true);
  assert.equal(result.status,"RUNNING");
  assert.deepEqual(result.queued_task_ids,tasks.map(row=>row.id));
  assert.deepEqual(h.calls.map(row=>row.path),["/api/collector/start-created","/api/tasks","/api/production/queue"]);
  assert.equal(h.calls.filter(row=>row.options.method==="POST").length,1);
});
test("PAUSED admission is reported as queued, never as started execution",async()=>{
  const h=apiHarness({queue:{...queue,status:"PAUSED"}});
  const result=await h.api.startCreatedCollection(tasks.map(row=>row.id));
  assert.equal(result.started,true);
  assert.equal(result.status,"PAUSED");
  assert.match(result.message,/需点击继续后执行/);
});
for(const [name,alter] of [
  ["different queue",h=>{h.scenario.queue.batch_id="different";}],
  ["pending intent",h=>{h.scenario.tasks[0].context.collector_start_intent.status="PENDING";}],
  ["other production stage",h=>{h.scenario.tasks[0].context.production.requested_stage="cutout";}],
  ["missing original task",h=>{h.scenario.tasks.pop();}],
  ["mock task",h=>{h.scenario.tasks[0].execution_mode="mock";}],
  ["unavailable readback",h=>{h.scenario.readError=true;}],
])test(`${name} stays UNKNOWN and never retries POST`,async()=>{
  const h=apiHarness();alter(h);
  const result=await h.api.startCreatedCollection(tasks.map(row=>row.id));
  assert.equal(result.started,false);
  assert.equal(result.status,"UNKNOWN");
  assert.match(result.message,/不要重复/);
  assert.equal(h.calls.filter(row=>row.options.method==="POST").length,1);
});
test("explicit backend rejection preserves the error and does not read back or resubmit",async()=>{
  const h=apiHarness({post:"refused"});
  await assert.rejects(h.api.startCreatedCollection(["first"]),error=>error instanceof h.api.ApiRequestError && error.status===409);
  assert.equal(h.calls.length,1);
});
test("create-batch waits 120 seconds and an unknown result never invents IDs or creates another batch",async()=>{
  const h=apiHarness();
  const input={rules:{min_views:100,min_likes:20},start_collection:true,rows:[{country:"MX",keyword:"UNIT_ONLY"}]};
  const result=await h.api.createCollectorBatch(input);
  assert.equal(result.status,"UNKNOWN");
  assert.equal(result.started,false);
  assert.deepEqual(result.created,[]);
  assert.equal(h.calls.length,1);
  assert.equal(h.calls[0].path,"/api/collector/create-batch");
  assert.equal(h.calls[0].options.signal.milliseconds,120000);
  assert.deepEqual(JSON.parse(h.calls[0].options.body),input);
});
function elements(value,found=[]) {
  if(Array.isArray(value))value.forEach(item=>elements(item,found));
  else if(React.isValidElement(value)){found.push(value);elements(value.props.children,found);}
  return found;
}
function label(value) {
  if(Array.isArray(value))return value.map(label).join("");
  if(typeof value==="string" || typeof value==="number")return String(value);
  return React.isValidElement(value)?label(value.props.children):"";
}
function collectorHarness(h,{creation=false}={}) {
  const empty=()=>null,children=props=>React.createElement("div",null,props.children,props.action);
  const values=[],notices=[];let cursor=0;
  values[13]=tasks.map(row=>row.id);values[14]=tasks.map(row=>row.id);
  if(creation){values[5]=[{id:"source-row",country:"MX",keyword:"UNIT_ONLY",product_images:["/UNIT_ONLY/product.png"],source_document:"manual",source_row:1}];
    values[15]={min_views:100,min_likes:20,product_match_min_confidence:0.85};}
  const mocks={
    react:{...React,useState:initial=>{const index=cursor++;if(!(index in values))values[index]=initial;
      return [values[index],next=>{values[index]=typeof next==="function"?next(values[index]):next;}];},useEffect:()=>{},useRef:()=>({current:null})},
    "next/link":children,"lucide-react":Object.fromEntries(["Copy","FileSpreadsheet","ImagePlus","Pause","Play","Plus","RefreshCw","Save","Square","Trash2"].map(name=>[name,empty])),
    "@/components/ui/button":{Button:children},"@/components/ui/input":{Input:empty},
    "@/components/factory-ui":{EmptyState:children,Field:children,Panel:children,StatusBadge:empty},
    "@/components/providers":{useNotice:()=>message=>notices.push(message)},
    "@/components/production-ui":{ProductionReadinessPanel:empty,RunLogDrawer:empty},
    "@/components/cancelled-batch-restore":{CancelledBatchRestore:empty},
    "@/components/collector-unattended":{CollectorUnattendedPanel:empty,useUnattendedPolicy:()=>({data:{enabled:true}})},
    "@/components/collector-candidate-review":{candidateReviewable:()=>false,candidateState:()=>"CREATED",collectorDuplicate:()=>false,CollectorBatchReview:empty,CollectorCandidateDrawer:empty,CollectorIdentityNotice:empty},
    "@tanstack/react-query":{useQueryClient:()=>({invalidateQueries:async()=>{}}),
      useQuery:()=>({data:{items:tasks.map(row=>({...row,status:"CREATED"})),runs:[],total:3,total_pages:1,page:1,categories:[],filters:{countries:[],project_ids:[],platforms:[]}}}),
      useMutation:()=>({isPending:false,mutateAsync:()=>{throw new Error("must not dispatch a second production action");}})},
    "@/lib/api":{...h.api,useCollectorRules:()=>({data:{rules:{}}}),useFactory:()=>({data:{}}),
      useProductionQueue:()=>({data:queue,isError:false}),useProductionReadiness:()=>({data:{ready:true,checks:[]},check:()=>{}}),useProductionEvents:()=>{}},
  };
  const {IntegrationCollector}=load("src/components/integration-collector.tsx",mocks);
  const render=()=>{cursor=0;return elements(IntegrationCollector());};
  const findButton=(rows,text)=>rows.find(row=>typeof row.props.onClick==="function" && label(row.props.children).startsWith(text));
  return {values,notices,render,findButton};
}
test("actual Collector button consumes verified receipt without false failure or second dispatch",async()=>{
  const h=apiHarness();const ui=collectorHarness(h);
  await ui.findButton(ui.render(),"开始采集").props.onClick();
  assert.equal(ui.values[12],"");
  assert.equal(ui.values[21],null);
  assert.match(ui.notices.at(-1),/已只读核实/);
  assert.equal(h.calls.filter(row=>row.options.method==="POST").length,1);
});
test("UNKNOWN locks actual start button; read-only verification retains original IDs and clears only proved admission",async()=>{
  const h=apiHarness({readError:true});const ui=collectorHarness(h);
  await ui.findButton(ui.render(),"开始采集").props.onClick();
  assert.equal(ui.values[21].kind,"start");
  assert.deepEqual(ui.values[21].task_ids,tasks.map(row=>row.id));
  assert.equal(ui.findButton(ui.render(),"开始采集").props.disabled,true);
  h.scenario.readError=false;
  await ui.findButton(ui.render(),"只读核对原任务与队列").props.onClick();
  assert.equal(ui.values[21],null);
  assert.equal(ui.values[12],"");
  assert.equal(h.calls.filter(row=>row.options.method==="POST").length,1);
});
test("actual create button retains source rows and stays locked after unknown creation",async()=>{
  const h=apiHarness();const ui=collectorHarness(h,{creation:true});
  await ui.findButton(ui.render(),"创建并开始采集").props.onClick();
  assert.equal(ui.values[21].kind,"create");
  assert.equal(ui.values[5].length,1);
  assert.equal(ui.findButton(ui.render(),"创建并开始采集").props.disabled,true);
  await ui.findButton(ui.render(),"只读核对原任务与队列").props.onClick();
  assert.equal(ui.values[21].kind,"create","no invented identity clears the lock");
  assert.equal(h.calls.filter(row=>row.options.method==="POST").length,1);
  assert.ok(ui.notices.every(message=>!message.startsWith("已创建")));
});
