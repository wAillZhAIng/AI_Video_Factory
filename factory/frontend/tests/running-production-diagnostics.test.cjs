// UNIT_ONLY: execute the actual component and inspect its hook args and HTML.
/* eslint-disable @typescript-eslint/no-require-imports -- Existing CommonJS test harness. */
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),ts=require('typescript'),React=require('react');
const {renderToStaticMarkup}=require('react-dom/server');

function harness({status='QUEUED',queueStatus='RUNNING',itemStatus='RUNNING',success=true,queueError=false,waiting,requestedAction,foreign=false,planError=false,active=false}={}) {
  const calls=[],buttons=[],requests=[],refetches=[];
  const task={id:'task-current',execution_mode:'integration',status,current_stage:'background',context:{
    ai_cutout_jobs:[{run_id:'old-ai',status:'FAILED'}],production:{waiting,requested_action:requestedAction}}};
  const plan={task_id:task.id,status:'WAITING_MANUAL',action:'NONE',can_auto_repair:false,
    known_bug_id:'AI-LOCAL-FAMILY-REVIEW',known_bug_title:'旧模型历史失败',message:'旧模型诊断'};
  const empty=()=>null,children=p=>React.createElement('div',null,p.children);
  const api={ApiRequestError:class extends Error {},request:async(...args)=>{requests.push(args);return {};},
    useProductionQueue:()=>({isSuccess:success,isError:queueError,isLoading:!success&&!queueError,
      error:queueError?new Error('queue unavailable'):undefined,
      data:{status:queueStatus,items:[{task_id:foreign?'other-task':task.id,status:itemStatus}]}}),
    useProductionRepairPlan:(id,enabled)=>{calls.push({id,enabled});return {data:plan,isError:planError,
      error:planError?new Error('diagnosis unavailable'):undefined,refetch:async()=>{refetches.push('plan');return {data:plan};}};}};
  const mocks={'react':React,'next/link':p=>React.createElement('a',{href:p.href},p.children),
    'next/navigation':{useRouter:()=>({push:()=>{}})},'@tanstack/react-query':{useQuery:()=>({})},
    'lucide-react':{ArrowDown:empty,Copy:empty,Play:empty,Upload:empty},
    '@/components/ui/button':{Button:p=>{buttons.push(p);return React.createElement('button',{disabled:p.disabled},p.children);},buttonVariants:()=>''},
    '@/components/ui/input':{Input:empty},'@/components/ui/textarea':{Textarea:empty},
    '@/components/factory-ui':{Field:children,Panel:children,ProgressBar:empty,StatusBadge:p=>React.createElement('span',null,p.status)},
    '@/components/production-ui':{AssetPreview:empty,RunLogDrawer:empty},'@/components/providers':{useNotice:()=>()=>{}},
    '@/components/integration-collector':{display:String},'@/lib/api':api,'@/lib/types':{durationLabel:String},'@/lib/issue-segments':{resolveIssueSegment:()=>({})}};
  const source=fs.readFileSync(path.join(__dirname,'../src/components/real-workbench.tsx'),'utf8')+'\nexport const UnitControl=AutomaticProductionControl;';
  const code=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText;
  const loaded={exports:{}};new Function('require','module','exports',code)(name=>Object.hasOwn(mocks,name)?mocks[name]:require(name),loaded,loaded.exports);
  const factory={data:{runs:[{id:'old-ai',task_id:task.id,status:'failed',stage:'cutout',provider:'FactoryAICutout'},
    ...(active?[{id:'actual-run',task_id:task.id,status:'running',stage:'compose'}]:[])],assets:[],reviews:[]},working:false,refresh:async()=>{},act:async()=>{throw Error('unexpected production');}};
  const html=renderToStaticMarkup(React.createElement(loaded.exports.UnitControl,{task,factory,backgroundWorkbench:true}));
  return {html,calls,buttons,requests,refetches};
}

test('confirmed current queued production pauses repair polling and hides cached AI diagnosis',async()=>{
  const h=harness();assert.deepEqual(h.calls,[{id:'task-current',enabled:false}]);
  assert.doesNotMatch(h.html,/AI-LOCAL-FAMILY-REVIEW|旧模型历史失败|旧模型诊断|正在读取修复方案/);
  assert.match(h.html,/生产中…|已进入串行生产队列/);
  const button=h.buttons.find(p=>p.disabled);assert.ok(button);
  await button.onClick();assert.equal(h.requests.length,0);assert.equal(h.refetches.length,0);
});

test('confirmed running production keeps normal run progress and hides cached diagnosis errors',()=>{
  const h=harness({status:'RUNNING',active:true,planError:true});assert.equal(h.calls[0].enabled,false);
  assert.match(h.html,/正在执行 compose/);assert.doesNotMatch(h.html,/AI-LOCAL-FAMILY-REVIEW|修复方案读取失败/);
});

test('failure manual wait pause foreign queue and unreadable queue restore existing diagnosis',()=>{
  for(const options of [{status:'FAILED',itemStatus:'FAILED'},
    {status:'WAITING_MANUAL',waiting:{reason:'SOURCE_WATERMARK_REVIEW_REQUIRED',stage:'background',message:'待人工'},itemStatus:'WAITING_MANUAL'},
    {status:'WAITING_REVIEW',itemStatus:'WAITING_REVIEW'}, {queueStatus:'PAUSED',itemStatus:'QUEUED'},
    {queueError:true,success:false}, {success:false}, {foreign:true}, {requestedAction:'pause'}]) {
    const h=harness(options);assert.equal(h.calls[0].enabled,true,JSON.stringify(options));
    assert.match(h.html,/AI-LOCAL-FAMILY-REVIEW/,JSON.stringify(options));
  }
  const h=harness({queueError:true,success:false,planError:true});
  assert.match(h.html,/修复方案读取失败/);
});
