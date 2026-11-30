// UNIT_ONLY: actual hook/guard contracts, no network or production mutations.
/* eslint-disable @typescript-eslint/no-require-imports -- existing CommonJS TypeScript harness. */
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),ts=require('typescript'),React=require('react');
const {renderToStaticMarkup}=require('react-dom/server');
function load(file,mocks,fetch){
 const code=ts.transpileModule(fs.readFileSync(path.join(__dirname,'..',file),'utf8'),{fileName:file,compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText;
 const m={exports:{}};new Function('require','module','exports','fetch','AbortSignal',code)(n=>Object.hasOwn(mocks,n)?mocks[n]:require(n),m,m.exports,fetch,mocks.__abort || AbortSignal);return m.exports;
}
function apiHarness(queryState={}){
 const queries=[],calls=[],notices=[],timeouts=[];
 const data={tasks:[],assets:[],reviews:[],prompts:[],collector:[],publishing:[]};
 const api=load('src/lib/api.ts',{
  __abort:{timeout:ms=>{timeouts.push(ms);return AbortSignal.timeout(ms);},any:signals=>AbortSignal.any(signals)},
  '@tanstack/react-query':{useQuery:options=>{queries.push(options);return{data,...queryState,refetch:async()=>{}};},useQueryClient:()=>({invalidateQueries:async()=>{}}),useMutation:()=>({isPending:false,mutateAsync:async input=>{calls.push(input);return{};}})},
  'next/navigation':{usePathname:()=>'/review'},'@/components/providers':{useNotice:()=>message=>notices.push(message)},'./types':{taskSchema:{parse:v=>v}}
 },async(url,options)=>{calls.push({url,options});return{ok:true,json:async()=>data};});
 return{api,queries,calls,notices,timeouts};
}
test('full state reads have bounded long timeout and do not automatically duplicate retry requests',async()=>{
 const h=apiHarness();h.api.useFactory();const q=h.queries[0];assert.equal(q.retry,false);
 await q.queryFn({signal:new AbortController().signal});assert.equal(h.calls.length,1);assert.equal(h.calls[0].options.signal.aborted,false);assert.equal(h.timeouts[0],120000);assert.equal(q.refetchInterval,30000);
});
test('cached state after an error remains accessible but programmatic mutations are blocked',async()=>{
 const h=apiHarness({isError:true,error:new Error('slow read')});const factory=h.api.useFactory();
 assert.ok(factory.data);assert.equal(factory.working,true);assert.equal(await factory.act('review.approve','r'),null);
 assert.equal(h.calls.length,0);assert.match(h.notices[0],/状态尚未确认/);
});
test('fresh state unlocks ordinary actions while missing or pending state cannot submit',async()=>{
 for(const state of [{data:undefined},{isPending:true}]){const h=apiHarness(state);await h.api.useFactory().act('review.approve','r');assert.equal(h.calls.length,0);}
 const h=apiHarness({isError:false,isPending:false});await h.api.useFactory().act('review.approve','r');assert.equal(h.calls.length,1);
});
test('repair plan enabled predicate controls both automatic fetch and interval using current cached plan',()=>{
 const h=apiHarness();h.api.useProductionRepairPlan('task',p=>p?.status!=='RUNNING');const q=h.queries[0];
 for(const [status,allowed] of [['RUNNING',false],['READY_TO_REPAIR',true]]){const v={state:{data:{status}}};assert.equal(q.enabled(v),allowed);assert.equal(q.refetchInterval(v),allowed?30000:false);}
});
function guard(factory){
 const Child=props=>React.createElement('button',null,props.children);
 const ui=load('src/components/factory-ui.tsx',{
  'next/image':{default:()=>null},'lucide-react':new Proxy({},{get:()=>()=>null}),
  '@/components/ui/button':{Button:props=>React.createElement('button',{disabled:props.disabled},props.children)},
  '@/lib/api':{useFactory:()=>{}},'@/lib/types':{durationLabel:()=>''}
 });
 return renderToStaticMarkup(React.createElement(ui.FactoryGuard,{factory},React.createElement(Child,null,'retained-review-content')));
}
test('failed background refresh preserves last good content, identifies staleness and locks controls',()=>{
 const html=guard({data:{tasks:[]},isError:true,error:new Error('timeout'),refresh:()=>{}});
 assert.match(html,/retained-review-content/);assert.match(html,/上次成功读取/);assert.match(html,/<fieldset disabled=""/);assert.match(html,/刷新生产状态/);
});
test('initial error never invents content and a successful refresh removes the stale lock',()=>{
 const failed=guard({isError:true,error:new Error('timeout'),refresh:()=>{}});assert.doesNotMatch(failed,/retained-review-content/);assert.match(failed,/生产数据暂时无法加载/);
 const fresh=guard({data:{tasks:[]},isError:false});assert.match(fresh,/retained-review-content/);assert.doesNotMatch(fresh,/<fieldset disabled/);
});

test('idle repair diagnosis avoids repeatedly loading history while active runs keep their short polling interval',()=>{
 const h=apiHarness();h.api.useProductionRepairPlan('task');const q=h.queries[0];
 for(const [status,interval] of [['RUNNING',5000],['READY_TO_REPAIR',30000],['WAITING_MANUAL',30000],[undefined,30000]]){
  assert.equal(q.refetchInterval({state:{data:status?{status}:undefined}}),interval);
 }
});
