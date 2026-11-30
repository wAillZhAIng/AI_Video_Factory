// UNIT_ONLY: execute actual request/hooks/query options; no app, service, or production mutations.
/* eslint-disable @typescript-eslint/no-require-imports -- Existing CommonJS test harness. */
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),ts=require('typescript');
const {QueryClient,QueryObserver}=require('@tanstack/react-query');
const source=name=>fs.readFileSync(path.join(__dirname,'../src',name),'utf8');
const compile=text=>ts.transpileModule(text,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText;
function loadApi({fetchImpl,signalApi=AbortSignal,client={invalidateQueries:async()=>{}},effect=()=>{},timers={setTimeout,clearTimeout},document={},WebSocket=function(){}}={}) {
  const queries=[],mutations=[],loaded={exports:{}};
  const mocks={'@tanstack/react-query':{useQuery:options=>{queries.push(options);return {};},useMutation:options=>{mutations.push(options);return {};},useQueryClient:()=>client},
    react:{useEffect:effect},'next/navigation':{usePathname:()=>'/background'},'@/components/providers':{useNotice:()=>()=>{}},'./types':{taskSchema:{parse:value=>value}}};
  new Function('require','module','exports','fetch','AbortSignal','setTimeout','clearTimeout','document','window','WebSocket','process',compile(source('lib/api.ts')))(
    name=>Object.hasOwn(mocks,name)?mocks[name]:require(name),loaded,loaded.exports,fetchImpl,signalApi,timers.setTimeout,timers.clearTimeout,document,{location:{href:'http://localhost:3000/background'}},WebSocket,{env:{}});
  return {api:loaded.exports,queries,mutations};
}
function controlledFetch() {
  const calls=[];
  return {calls,fetchImpl:(url,options)=>new Promise((resolve,reject)=>{
    const call={url,options,resolve:data=>resolve({ok:true,json:async()=>data})};calls.push(call);
    options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true});
    if(options.signal.aborted)reject(options.signal.reason);
  })};
}
function socketHarness(client) {
  let next=0,cleanup;const pending=new Map(),listeners=new Set(),sockets=[],invalidations=[];
  const timers={setTimeout:(fn,ms)=>{const id=++next;pending.set(id,{fn,ms});return id;},clearTimeout:id=>pending.delete(id)};
  const document={visibilityState:'visible',addEventListener:(name,fn)=>{assert.equal(name,'visibilitychange');listeners.add(fn);},removeEventListener:(_name,fn)=>listeners.delete(fn)};
  class Socket {static OPEN=1;readyState=1;constructor(url){this.url=url;sockets.push(this);}close(){this.readyState=3;this.onclose?.();}}
  const h=loadApi({client:client || {invalidateQueries:async(...args)=>invalidations.push(args)},effect:fn=>{cleanup=fn();},timers,document,WebSocket:Socket});
  h.api.useProductionEvents('task /1');
  function flush(ms){for(const [id,timer] of [...pending])if(timer.ms===ms){pending.delete(id);timer.fn();}}
  flush(0);
  return {invalidations,pending,listeners,sockets,flush,cleanup:()=>cleanup(),event:message=>sockets.at(-1).onmessage({data:JSON.stringify(message)}),visible:value=>{document.visibilityState=value;for(const fn of listeners)fn();}};
}
function queryOptions(file,functionName,variable,bindings={}) {
  const text=source(file),ast=ts.createSourceFile(file,text,ts.ScriptTarget.Latest,true,ts.ScriptKind.TSX);
  const fn=ast.statements.find(node=>ts.isFunctionDeclaration(node)&&node.name?.text===functionName);
  assert.ok(fn,`${functionName} exists`);let initializer;
  function find(node){if(ts.isVariableDeclaration(node)&&node.name.getText(ast)===variable)initializer=node.initializer;ts.forEachChild(node,find);}
  find(fn);assert.ok(initializer,`${variable} exists`);
  const names=['useQuery','request',...Object.keys(bindings)],requests=[];
  const values=[options=>options,(...args)=>{requests.push(args);return Promise.resolve([]);},...Object.values(bindings)];
  const code=compile(`export function options(){return ${initializer.getText(ast)};}`);
  const loaded={exports:{}};new Function(...names,'exports',code)(...values,loaded.exports);
  return {options:loaded.exports.options(),requests};
}

test('query cancellation reaches the actual transport; factory keeps its 120-second budget',async()=>{
  const transport=controlledFetch(),deadlines=[];
  const signalApi={timeout:ms=>{deadlines.push(ms);return new AbortController().signal;},any:AbortSignal.any.bind(AbortSignal)};
  const h=loadApi({...transport,signalApi});h.api.useFactory();
  const client=new QueryClient({defaultOptions:{queries:{retry:false}}});
  try {
    const promise=client.fetchQuery(h.queries[0]);assert.equal(transport.calls.length,1);
    assert.deepEqual(deadlines,[120000]);assert.equal(transport.calls[0].options.signal.aborted,false);
    await client.cancelQueries({queryKey:['factory']});await promise.catch(()=>{});
    assert.equal(transport.calls[0].options.signal.aborted,true);assert.equal(transport.calls.length,1);
  }finally{client.clear();}
});

test('query deadline still aborts transport even with a live TanStack signal',async()=>{
  const transport=controlledFetch(),h=loadApi(transport),controller=new AbortController();
  const keepAlive=setTimeout(()=>{},1000);
  try{await assert.rejects(h.api.request('/slow',{signal:controller.signal},20),error=>error.name==='TimeoutError');}
  finally{clearTimeout(keepAlive);}
  assert.equal(controller.signal.aborted,false);assert.equal(transport.calls[0].options.signal.aborted,true);
});

test('legacy POST preserves its exact explicit signal and does not resubmit on failure',async()=>{
  const deadlines=[],controller=new AbortController(),calls=[];
  const h=loadApi({signalApi:{timeout:ms=>{deadlines.push(ms);return controller.signal;},any:()=>{throw Error('legacy signal must not be changed');}},
    fetchImpl:async(...args)=>{calls.push(args);throw Error('connection lost');}});
  await assert.rejects(h.api.request('/legacy',{method:'POST',signal:controller.signal}),/connection lost/);
  assert.equal(calls.length,1);assert.equal(calls[0][1].signal,controller.signal);assert.deepEqual(deadlines,[]);
  await assert.rejects(h.api.request('/default',{method:'POST'}),/connection lost/);assert.deepEqual(deadlines,[10000]);assert.equal(calls.length,2);
});

test('API read hooks consume cancellation signals and retain original deadlines',async()=>{
  const calls=[],deadlines=[],h=loadApi({fetchImpl:async(url,options)=>{calls.push({url,options});return {ok:true,json:async()=>({})};},
    signalApi:{timeout:ms=>{deadlines.push(ms);return new AbortController().signal;},any:AbortSignal.any.bind(AbortSignal)}});
  h.api.useCollectorRules();h.api.useAppMode();h.api.useProductionReadiness('background','task /1');h.api.useProductionQueue();h.api.useProductionRepairPlan('task /1');
  for(const options of h.queries){assert.equal(options.retry,false);const controller=new AbortController();await options.queryFn({signal:controller.signal});controller.abort();assert.equal(calls.at(-1).options.signal.aborted,true);}
  assert.deepEqual(deadlines,[10000,10000,30000,10000,120000]);assert.match(calls[2].url,/task_id=task\+%2F1/);
});

test('WS bursts coalesce and do not cancel reads; hidden events catch up exactly once when visible',()=>{
  const h=socketHarness();h.event({type:'heartbeat'});assert.equal(h.pending.size,0);
  h.sockets[0].onmessage({data:'invalid JSON'});assert.equal(h.pending.size,0);
  h.event({type:'update'});h.event({type:'update'});assert.equal(h.pending.size,1);
  h.flush(2000);assert.deepEqual(h.invalidations,[[{queryKey:['factory']},{cancelRefetch:false}],[{queryKey:['production-queue']},{cancelRefetch:false}]]);
  h.visible('hidden');h.event({type:'update'});h.event({type:'update'});assert.equal(h.pending.size,0);assert.equal(h.invalidations.length,2);
  h.visible('visible');h.visible('visible');assert.equal(h.pending.size,1);h.flush(2000);assert.equal(h.invalidations.length,4);
  // Becoming hidden after scheduling must also defer, not drop, the refresh.
  h.event({type:'update'});h.visible('hidden');h.flush(2000);assert.equal(h.invalidations.length,4);
  h.visible('visible');h.flush(2000);assert.equal(h.invalidations.length,6);
  h.cleanup();assert.equal(h.listeners.size,0);assert.equal(h.pending.size,0);assert.equal(h.sockets[0].readyState,3);
});

test('real QueryClient joins an event-triggered in-flight read instead of starting another request',async()=>{
  const transport=controlledFetch(),api=loadApi(transport).api,client=new QueryClient({defaultOptions:{queries:{retry:false}}});
  client.setQueryData(['factory','production'],{tasks:[]});
  const observer=new QueryObserver(client,{queryKey:['factory','production'],queryFn:({signal})=>api.request('/api/state',{signal},120000),retry:false,staleTime:0});
  const unsubscribe=observer.subscribe(()=>{}),h=socketHarness(client);
  try {
    assert.equal(transport.calls.length,1);h.event({type:'update'});h.flush(2000);
    assert.equal(transport.calls.length,1);assert.equal(transport.calls[0].options.signal.aborted,false);
    transport.calls[0].resolve({tasks:[]});await client.getQueryCache().find({queryKey:['factory','production']}).promise;
    h.event({type:'update'});h.flush(2000);assert.equal(transport.calls.length,2);
    unsubscribe();assert.equal(transport.calls[1].options.signal.aborted,true);
  }finally{h.cleanup();unsubscribe();client.clear();}
});

test('factory mutation still awaits both refreshes before success completes',async()=>{
  const calls=[],releases=[],client={invalidateQueries:filters=>{calls.push(filters);return new Promise(resolve=>releases.push(resolve));}};
  const h=loadApi({client});h.api.useFactory();let finished=false;
  const promise=h.mutations[0].onSuccess({message:'submitted'}).then(()=>{finished=true;});
  assert.deepEqual(calls,[{queryKey:['factory']}]);assert.equal(finished,false);
  releases.shift()();await Promise.resolve();assert.deepEqual(calls,[{queryKey:['factory']},{queryKey:['production-queue']}]);assert.equal(finished,false);
  releases.shift()();await promise;assert.equal(finished,true);
});

test('both workbenches fetch only their own task media, with isolated keys and finite idle polling',async()=>{
  for(const functionName of ['BackgroundWorkbench','CompositionWorkbench'])for(const id of ['task /1','task-2']){
    const {options,requests}=queryOptions('components/real-workbench.tsx',functionName,'media',{task:{id,status:'COMPLETED'}});
    assert.deepEqual(options.queryKey,['asset-media-status','production',id]);assert.equal(options.refetchInterval,30000);assert.equal(options.retry,false);
    const signal=new AbortController().signal;await options.queryFn({signal});
    assert.deepEqual(requests,[[`/api/assets/media-status?scope=production&task_id=${encodeURIComponent(id)}`,{signal},10000]]);
  }
});

test('detail polls running tasks every 5 seconds and terminal tasks every 30 seconds, not forever stale',async()=>{
  const {options,requests}=queryOptions('components/integration-task-detail.tsx','IntegrationTaskDetail','detail',{initialTask:{id:'task /1',status:'RUNNING'}});
  assert.equal(options.refetchInterval({state:{}}),5000);
  assert.equal(options.refetchInterval({state:{data:{task:{status:'COMPLETED'},runs:[]}}}),30000);
  assert.equal(options.refetchInterval({state:{data:{task:{status:'FAILED'},runs:[{status:'running'}]}}}),5000);
  const signal=new AbortController().signal;await options.queryFn({signal});assert.deepEqual(requests,[[`/api/tasks/task%20%2F1`,{signal},10000]]);assert.equal(options.retry,false);
});

test('workflow queries retain refresh at rest and use 10-second polling only while active',async()=>{
  for(const active of [false,true]){
    const history=queryOptions('components/production-ui.tsx','WorkflowHistory','snapshots',{taskId:'task /1',active});
    const composition=queryOptions('components/real-workbench.tsx','CompositionWorkbench','snapshots',{task:{id:'task /1'},runs:active?[{status:'running'}]:[]});
    for(const {options,requests} of [history,composition]){
      assert.equal(options.refetchInterval,active?10000:30000);assert.equal(options.retry,false);
      const signal=new AbortController().signal;await options.queryFn({signal});assert.deepEqual(requests,[[`/api/tasks/task%20%2F1/workflows`,{signal},10000]]);
    }
  }
});
