// UNIT_ONLY selected background rendering; no requests, DOM automation or production.
/* eslint-disable @typescript-eslint/no-require-imports -- Existing CommonJS rendering harness. */
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),ts=require('typescript'),React=require('react');
const {renderToStaticMarkup}=require('react-dom/server');
function fixture(){
 const task={id:'task',status:'RUNNING',current_stage:'compose',context:{production:{current_person_asset_id:'person',
  results:{'background:p9':{status:'WAITING_MANUAL',run_id:'old-5b',error_code:'UNKNOWN_EXTERNAL_REQUEST',error_message:'chatgpt_image_timeout'}},
  existing_background_adoption:{status:'CONSUMED',decision:'ADOPT_EXISTING_IMAGE',authority:'EXPLICIT_USER_CHOICE',
   binding:{task_id:'task',prompt_id:'p9',run_id:'old-5b'},resolution:{original_run_id:'old-5b',image_asset_id:'adopted',image_sha256:'image-sha'}}}}};
 return {tasks:[task],products:[],quality_assessments:[],errors:[],reviews:[],prompts:[{id:'p9',task_id:'task',ordinal:9,status:'READY',prompt:'saved',negative_prompt:'saved negative'}],
  assets:[{id:'person',task_id:'task',type:'person',registry_status:'registered',status:'approved',legacy_reference:{}},
   {id:'adopted',task_id:'task',type:'background',registry_status:'registered',status:'READY',source_system:'MANUAL_EXTERNAL_RETRY',sha256:'image-sha',legacy_reference:{prompt_id:'p9',processing_run_id:'capture'}}],
  runs:[{id:'old-5b',task_id:'task',stage:'background',provider:'BackgroundRPAAdapter',status:'failed',error_code:'UNKNOWN_EXTERNAL_REQUEST'},
   {id:'capture',task_id:'task',stage:'background',provider:'FactoryExistingImageAdoption',status:'success'},
   {id:'compose',task_id:'task',stage:'compose',status:'running'}]};
}
function render(data,mediaReady=true){
 const calls=[],histories=[],empty=()=>null,children=p=>React.createElement('div',null,p.children),readiness={data:{ready:false,checks:[{name:'ChatGPT login',status:'NOT_READY',message:'请登录ChatGPT'}]},isPending:false,isError:false,check:()=>{throw Error('no check');}};
 const mocks={'react':React,'next/link':p=>React.createElement('a',{href:p.href},p.children),'next/navigation':{useRouter:()=>({push:()=>{}})},
  '@tanstack/react-query':{useQuery:()=>({data:data.assets.map(a=>({asset_id:a.id,available:mediaReady,preview_available:mediaReady})),isPending:false,isError:false})},
  'lucide-react':{ArrowDown:empty,Copy:empty,Play:empty,Upload:empty},
  '@/components/ui/button':{Button:p=>React.createElement('button',{disabled:p.disabled},p.children),buttonVariants:()=>''},
  '@/components/ui/input':{Input:empty},'@/components/ui/textarea':{Textarea:empty},
  '@/components/factory-ui':{Field:children,Panel:p=>React.createElement('section',{'data-panel':p.title},p.children,p.action),ProgressBar:empty,StatusBadge:p=>React.createElement('span',null,p.status)},
  '@/components/production-ui':{AssetPreview:p=>React.createElement('span',null,p.asset?.id),RunLogDrawer:p=>{histories.push(p.runs);return null;}},
  '@/components/providers':{useNotice:()=>()=>{}},'@/components/integration-collector':{display:String},'@/lib/types':{durationLabel:String},'@/lib/issue-segments':{resolveIssueSegment:()=>({})},
  '@/lib/api':{ApiRequestError:class extends Error{},request:async(...args)=>{calls.push(args);throw Error('unexpected request');},
   useProductionQueue:()=>({isSuccess:true,data:{status:'RUNNING',items:[{task_id:'task',status:'RUNNING'}]}}),
   useProductionRepairPlan:()=>({data:undefined,isError:false}),useProductionReadiness:()=>readiness}};
 const source=fs.readFileSync(path.join(__dirname,'../src/components/real-workbench.tsx'),'utf8')+'\nexport const UnitBackground=BackgroundWorkbench;';
 const code=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText;
 const moduleValue={exports:{}};new Function('require','module','exports',code)(name=>Object.hasOwn(mocks,name)?mocks[name]:require(name),moduleValue,moduleValue.exports);
 const html=renderToStaticMarkup(React.createElement(moduleValue.exports.UnitBackground,{task:data.tasks[0],factory:{data,working:false,act:()=>{throw Error('no business');}},readiness}));
 return {html,card:html.match(/<section data-panel="Background Provider">([\s\S]*?)<\/section>/)?.[1],calls,histories};
}
test('consumed exact current image labels old error as history and makes RPA a future dependency',()=>{
 const h=render(fixture());assert.match(h.card,/原生成失败（历史保留），当前复用本人采纳图片/);
 assert.doesNotMatch(h.card,/UNKNOWN_EXTERNAL_REQUEST：请先人工确认外部结果|ChatGPT \/ RPA 尚未就绪/);
 assert.match(h.card,/后续背景生成依赖/);assert.match(h.card,/UNKNOWN_EXTERNAL_REQUEST.*chatgpt_image_timeout/);
 assert.ok(h.histories.some(r=>r.some(x=>x.id==='old-5b')));assert.equal(h.calls.length,0);
});
test('unconsumed foreign prompt image hash registry or run never hides current confirmation',()=>{
 for(const mutate of [s=>s.tasks[0].context.production.existing_background_adoption.status='PENDING_CAPTURE',
  s=>s.tasks[0].context.production.existing_background_adoption.binding.prompt_id='p8',
  s=>s.tasks[0].context.production.existing_background_adoption.binding.task_id='other-task',
  s=>s.tasks[0].context.production.existing_background_adoption.resolution.original_run_id='other-run',
  s=>s.tasks[0].context.production.existing_background_adoption.resolution.image_asset_id='other',
  s=>s.tasks[0].context.production.existing_background_adoption.resolution.image_sha256='other',
  s=>s.assets[1].source_system='other',s=>s.assets[1].registry_status='pending',
  s=>s.tasks[0].context.production.results['background:p9'].run_id='other-run']) {
  const data=fixture();mutate(data);const h=render(data);assert.doesNotMatch(h.card,/原生成失败（历史保留）/);
  assert.match(h.card,/UNKNOWN_EXTERNAL_REQUEST：请先人工确认外部结果/);
 }
 const h=render(fixture(),false);assert.doesNotMatch(h.card,/原生成失败（历史保留）/);assert.match(h.card,/请先人工确认外部结果/);
});
test('another unknown stays a current confirmation hold while original history remains visible',()=>{
 for(const other of [{stage:'background',status:'failed',error_code:'UNKNOWN_EXTERNAL_REQUEST'},
  {stage:'cutout',status:'failed',error_code:'UNKNOWN_EXTERNAL_REQUEST'},
  {stage:'quality',status:'failed',error_code:'UNKNOWN_EXTERNAL_RESULT'},
  {stage:'cutout',status:'UNKNOWN'}, {stage:'background',status:'unknown_external_result'}]){
  const data=fixture();data.runs.push({id:'another',task_id:'task',...other});
  const h=render(data);assert.match(h.card,/请先人工确认外部结果/);assert.equal(h.calls.length,0);
 }
});
