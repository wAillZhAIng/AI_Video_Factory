// UNIT_ONLY: render the actual background page with in-memory task and asset state.
/* eslint-disable @typescript-eslint/no-require-imports -- Existing CommonJS harness. */
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),ts=require('typescript'),React=require('react');
const {renderToStaticMarkup}=require('react-dom/server');
function render(state,requested='unit-task',serial={data:{status:'NONE'}}) {
  const seen=[];const child=props=>React.createElement('div',null,props.title,props.description,props.children);
  const mocks={'react':React,'next/link':props=>React.createElement('a',{href:props.href},props.children),
    'next/navigation':{useSearchParams:()=>({get:key=>key==='task'?requested:null})},
    '@tanstack/react-query':{useQuery:()=>serial},
    '@/components/factory-ui':{EmptyState:child,FactoryGuard:child,PageHeading:child,TaskPicker:()=>null},
    '@/components/model-api-config':{ModelApiConfig:props=>React.createElement('button',{'data-scope':props.scope},'AI 大模型 API 配置')},
    '@/components/person-serial-queue':{PersonSerialQueue:()=>{throw Error('serial selector must not render in background');}},
    '@/components/real-workbench':{RealWorkbench:props=>{seen.push(props.task.id);return React.createElement('span',null,'WORKBENCH '+props.task.id);}},
    '@/lib/api':{useFactory:()=>({data:state})}};
  const source=fs.readFileSync(path.join(__dirname,'../src/app/background/page.tsx'),'utf8');
  const code=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText;
  const loaded={exports:{}};new Function('require','module','exports',code)(name=>Object.hasOwn(mocks,name)?mocks[name]:require(name),loaded,loaded.exports);
  return {html:renderToStaticMarkup(React.createElement(loaded.exports.default)),seen};
}
function fixture(){return {tasks:[{id:'unit-task',execution_mode:'integration',status:'FAILED',current_stage:'cutout',context:{production:{current_person_asset_id:'person'}}}],
 assets:[{id:'person',task_id:'unit-task',type:'person',registry_status:'registered',status:'READY',legacy_reference:{}}],prompts:[],runs:[]};}
test('registered current person remains visible before prompt generation even when AI failed',()=>{
 const state=fixture();const result=render(state);assert.deepEqual(result.seen,['unit-task']);assert.match(result.html,/WORKBENCH unit-task/);assert.doesNotMatch(result.html,/双人像串行生产|第一条人像|第二条人像|开始串行生产/);
});
test('removed, wrong, unregistered, failed, superseded and cancelled persons never become eligible',()=>{
 for(const change of [s=>{s.tasks[0].context.production.asset_family_deleted=true;},s=>{s.tasks[0].status='CANCELLED';},
 s=>{s.assets[0].id='older';},s=>{s.assets[0].registry_status='pending';},s=>{s.assets[0].status='FAILED';},
 s=>{s.assets[0].legacy_reference.superseded_by_person_asset_id='newer';},s=>{s.assets[0].legacy_reference.execution_scope='TECHNICAL_VALIDATION';}]) {
  const state=fixture();change(state);const result=render(state);assert.deepEqual(result.seen,[]);assert.match(result.html,/当前任务不能进入背景工作台/);
  assert.match(result.html,/<button data-scope="background">AI 大模型 API 配置<\/button>/);
 }
});
test('background workbench follows the live queue head after the first task completes',()=>{
 const state=fixture();state.tasks[0].status='COMPLETED';
 state.tasks.push({...state.tasks[0],id:'next-task',country:'墨西哥',keyword:'测试人像',status:'WAITING_MANUAL',collector_result:{video_id:'7660626698181823758'},context:{production:{current_person_asset_id:'next-person'}}});
 state.assets.push({...state.assets[0],id:'next-person',task_id:'next-task'});
 const serial={data:{status:'ACTIVE',task_ids:['unit-task'],active_task_id:'next-task',items:[
  {task_id:'unit-task',status:'COMPLETED'},{task_id:'next-task',status:'WAITING_MANUAL'},{task_id:'later-task',status:'WAITING_TURN'}],
  message:'当前任务的背景费用授权不足。',error_code:'EXTERNAL_TASK_NOT_AUTHORIZED'}};
 const result=render(state,null,serial);assert.deepEqual(result.seen,['next-task']);
 assert.match(result.html,/当前生产队首/);assert.match(result.html,/视频 7660626698181823758/);assert.match(result.html,/后续排队：1 条/);
 assert.match(result.html,/当前任务的背景费用授权不足。/);assert.match(result.html,/EXTERNAL_TASK_NOT_AUTHORIZED/);
 assert.doesNotMatch(result.html,/双人像串行生产|第一条人像|第二条人像|开始串行生产/);
 const history=render(state,'unit-task',serial);assert.deepEqual(history.seen,['unit-task']);
 assert.match(history.html,/切换到队首任务/);assert.match(history.html,/href="\/tasks\/next-task"/);
 const syncing=render({...state,tasks:[state.tasks[0]]},null,serial);assert.deepEqual(syncing.seen,[]);
 assert.match(syncing.html,/队首已确定，正在同步任务详情/);
 const pending=render(state,null,{isPending:true});assert.deepEqual(pending.seen,[]);
 assert.match(pending.html,/正在读取后台生产队列/);
 const unavailable=render(state,null,{isError:true});assert.deepEqual(unavailable.seen,['unit-task']);
 assert.match(unavailable.html,/暂时无法刷新后台生产队列/);assert.doesNotMatch(unavailable.html,/当前生产队首/);
});

// UNIT_ONLY: execute both real-workbench click paths using a simulated repair API.
async function clickRepairControl(backgroundWorkbench, probeId, manualSerial=false) {
  const buttons=[],calls=[];
  const plan=manualSerial ? {status:'WAITING_MANUAL',can_auto_repair:false,action:'OPEN_PERSON_SERIAL_QUEUE',task_id:'unit/task',stage:'background',message:'请在背景页选择两条人像'} : {status:'READY_TO_REPAIR',can_auto_repair:true,action:'RESTORE_RPA_PROBE_ONLY',task_id:'unit/task',stage:'background',message:'test',probe_recheck_of:probeId};
  const wrap=props=>React.createElement('div',null,props.children);
  const api={useProductionQueue:()=>({data:{status:'IDLE',items:[]}}),useProductionRepairPlan:()=>({data:plan,isError:false,refetch:async()=>({data:plan})}),
    request:async(url,init)=>{calls.push({url,init});return {message:'ok',action:plan.action,task_id:plan.task_id,accepted:false};},ApiRequestError:class extends Error {}};
  const mocks={react:{...React,useState:init=>[init,()=>{}],useRef:init=>({current:init})},
    'next/link':props=>React.createElement('a',{href:props.href},props.children),'next/navigation':{useRouter:()=>({push:()=>{}})},
    '@tanstack/react-query':{useQuery:()=>({})},'lucide-react':{ArrowDown:wrap,Copy:wrap,Play:wrap,Upload:wrap},
    '@/components/ui/button':{Button:props=>{buttons.push(props);return React.createElement('button',{disabled:props.disabled},props.children);},buttonVariants:()=>''},
    '@/components/ui/input':{Input:wrap},'@/components/ui/textarea':{Textarea:wrap},
    '@/components/factory-ui':{Field:wrap,Panel:wrap,ProgressBar:wrap,StatusBadge:wrap},
    '@/components/production-ui':{AssetPreview:wrap,RunLogDrawer:wrap},'@/components/providers':{useNotice:()=>()=>{}},
    '@/lib/api':api,'@/lib/types':{durationLabel:()=>''},'@/components/integration-collector':{display:x=>String(x)},
    '@/lib/issue-segments':{resolveIssueSegment:()=>{throw Error('repair controls must not resolve video issue segments');}}};
  const source=fs.readFileSync(path.join(__dirname,'../src/components/real-workbench.tsx'),'utf8');
  const code=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText+'\nexports.__unit_control=AutomaticProductionControl;';
  const loaded={exports:{}};new Function('require','module','exports',code)(name=>Object.hasOwn(mocks,name)?mocks[name]:require(name),loaded,loaded.exports);
  const task={id:'unit/task',status:manualSerial?'COLLECTED':'FAILED',current_stage:'quality',context:{production:{}}};
  const factory={data:{runs:[{task_id:task.id,status:'failed',stage:'quality',provider:'unit'}],reviews:[],assets:[]},refresh:async()=>{},act:async()=>{throw Error('unexpected production action');}};
  renderToStaticMarkup(React.createElement(loaded.exports.__unit_control,{task,factory,backgroundWorkbench}));
  if(manualSerial && !backgroundWorkbench) {
    const disabled=buttons.find(item=>item.disabled && (Array.isArray(item.children)?item.children:[]).some(child=>typeof child==='string' && child.includes('等待自动生产队列')));
    assert.ok(disabled,'manual serial is explicitly disabled outside the background workbench');
    disabled.onClick();await new Promise(resolve=>setImmediate(resolve));
    assert.equal(calls.length,0);return null;
  }
  const button=buttons.find(item=>!item.disabled && (Array.isArray(item.children)?item.children:item.children?[item.children]:[]).some(child=>typeof child==='string' && child.includes('修复')));
  assert.ok(button,'enabled repair button');button.onClick();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(calls.length,1);assert.equal(calls[0].init.method,'POST');
  return calls[0].url;
}
test('background and non-background repair clicks both bind the explicit probe recheck',async()=>{
  const id='b'.repeat(32), expected='/api/production/repair?task_id=unit%2Ftask&expected_probe_recheck='+id;
  assert.equal(await clickRepairControl(true,id),expected);
  assert.equal(await clickRepairControl(false,id),expected);
  assert.equal(await clickRepairControl(false,undefined),'/api/production/repair?task_id=unit%2Ftask');
});
test('manual serial diagnosis never selects external reconciliation',async()=>{
  assert.equal(await clickRepairControl(false,undefined,true),null);
  assert.equal(await clickRepairControl(true,undefined,true),'/api/production/repair?task_id=unit%2Ftask');
});
