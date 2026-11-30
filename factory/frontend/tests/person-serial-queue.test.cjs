// UNIT_ONLY: render the actual queue component and exercise its real click handler.
/* eslint-disable @typescript-eslint/no-require-imports -- Node test harness. */
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),ts=require('typescript'),React=require('react');
const {renderToStaticMarkup}=require('react-dom/server');
function fixture(id,aiStatus='PERSON_READY'){
 const person=`p-${id}`,run=`run-${id}`;
 return {task:{id,keyword:`item-${id}`,country:'MX',execution_mode:'integration',status:'WAITING_REVIEW',context:{production:{current_person_asset_id:person,ai_person_handoff:{status:'PENDING',run_id:run,person_asset_id:person}},ai_cutout_jobs:[{run_id:run,status:aiStatus,outputs:{person_asset_id:person},person_handoff:{receipt_path:'registered'}}]}},
 asset:{id:person,task_id:id,type:'person',status:'READY',registry_status:'registered',legacy_reference:{}}};
}
function harness({first='a',second='b',queueStatus='NONE',queueItems,queryError=false,post,quality=[],reviews=[],personReviewRequired=true,candidates=[fixture('a'),fixture('b')],extraAssets=[],cancelInitial='none',submissionInitial='none',requestId='',queueRequestId,freshQueue,queueTaskIds=['a','b'],queueId='queue-1',storageInitial={}}={}){
 let calls=[],buttons=[],effects=[],queryCount=0;const storage=new Map(Object.entries(storageInitial));let slots=[first,second,false,'',submissionInitial,cancelInitial,requestId],index=0;
 const fakeReact={...React,useState:init=>{let i=index++;return [slots[i]===undefined?(typeof init==='function'?init():init):slots[i],v=>{slots[i]=v}];},useRef:init=>({current:init}),useEffect:fn=>{effects.push(fn)}};
 const tasks=candidates.map(x=>x.task),assets=[...candidates.map(x=>x.asset),...extraAssets];
 const queue={status:queueStatus,queue_id:queueId,request_id:queueRequestId,message:'已登记',task_ids:queueTaskIds,items:queueItems || [{task_id:'a',person_asset_id:'p-a',status:'WAITING_REVIEW'},{task_id:'b',person_asset_id:'p-b',status:'WAITING_TURN'}]};
 const query={data:queryError?undefined:queue,isError:queryError,isFetching:false,refetch:async()=>{queryCount++;return {data:queryError?undefined:(freshQueue || queue),isError:queryError}}};
 class ApiRequestError extends Error{constructor(status,message){super(message);this.status=status}}
 const request=async(url,options)=>{calls.push({url,options});return post?await post(url,options,ApiRequestError):{accepted:true,queue_id:'q',task_ids:['a','b'],status:'ACTIVE',message:'已开始'};};
 const mocks={'react':fakeReact,'@tanstack/react-query':{useQuery:()=>query},'@/components/factory-ui':{Panel:p=>React.createElement('section',null,p.title,p.description,p.children)},
  '@/components/ui/button':{Button:p=>{buttons.push(p);return React.createElement('button',{disabled:p.disabled},p.children)}},'@/lib/api':{ApiRequestError,request}};
 const filename=path.join(__dirname,'../src/components/person-serial-queue.tsx');const src=fs.readFileSync(filename,'utf8');
 const code=ts.transpileModule(src,{fileName:filename,compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText;
 const mod={exports:{}};new Function('require','module','exports','window',code)(name=>Object.hasOwn(mocks,name)?mocks[name]:require(name),mod,mod.exports,{crypto:{randomUUID:()=> '016bb114-6ea0-4f89-849b-640548855d2d'},sessionStorage:{setItem:(k,v)=>storage.set(k,v),getItem:k=>storage.get(k),removeItem:k=>storage.delete(k)}});
 const html=renderToStaticMarkup(React.createElement(mod.exports.PersonSerialQueue,{task:tasks[0],tasks,assets,reviews,qualities:quality,personReviewRequired}));
 return {html,calls,buttons,effects,storage,slots,queryCount:()=>queryCount,mod:mod.exports,tasks,assets,button:name=>buttons.find(x=>x.children===name)};
}
test('只允许已登记的当前通过人像，READY 和旧回执不能冒充通过',()=>{
 const h=harness();let [a,b]=[fixture('a','FAILED'),fixture('b')];a.task.context.production.ai_person_handoff.run_id='old';
 let c=h.mod.serialPersonCandidates([a.task,b.task],[a.asset,b.asset],[],[],true);
 assert.equal(c[0].verified,false);assert.equal(c[1].verified,true);assert.match(c[0].reason,/尚无/);
 b.task.context.production.current_person_asset_id='different';assert.equal(h.mod.serialPersonCandidates([b.task],[b.asset],[],[],true).length,0);
});
test('普通人物仅在已审批或策略无需人工审核且质量通过时可选；拒绝不被覆盖',()=>{
 const h=harness();const x=fixture('x');x.task.context.ai_cutout_jobs=[];delete x.task.context.production.ai_person_handoff;
 const q=[{task_id:'x',asset_id:'p-x',status:'PASS'}];
 assert.equal(h.mod.serialPersonCandidates([x.task],[x.asset],[],q,true)[0].verified,false);
 assert.equal(h.mod.serialPersonCandidates([x.task],[x.asset],[],q,false)[0].verified,true);
 assert.equal(h.mod.serialPersonCandidates([x.task],[x.asset],[{task_id:'x',asset_id:'p-x',status:'rejected'}],q,false)[0].verified,false);
});
test('历史 AI 失败但当前人物人工审核通过可选；旧人物、拒绝和无效交接不可冒充',()=>{
 const h=harness();const x=fixture('x','FAILED');delete x.task.context.production.ai_person_handoff;
 const approved={id:'r-20260101000000',task_id:'x',asset_id:'p-x',status:'approved'};
 assert.equal(h.mod.serialPersonCandidates([x.task],[x.asset],[approved],[],true)[0].verified,true);
 assert.equal(h.mod.serialPersonCandidates([x.task],[x.asset],[{...approved,asset_id:'old'}],[],true)[0].verified,false);
 assert.equal(h.mod.serialPersonCandidates([x.task],[x.asset],[approved,{...approved,id:'r-20260102000000',status:'rejected'}],[],true)[0].verified,false);
 x.task.context.production.ai_person_handoff={status:'FAILED',run_id:'old',person_asset_id:'p-x'};
 assert.equal(h.mod.serialPersonCandidates([x.task],[x.asset],[approved],[],true)[0].verified,false);
 delete x.task.context.production.ai_person_handoff;x.task.context.production.rejected_review={asset_id:'p-x'};
 assert.equal(h.mod.serialPersonCandidates([x.task],[x.asset],[approved],[],true)[0].verified,false);
});
test('历史失败的人物经过当前人工审核后可以通过真实按钮提交',async()=>{
 const a=fixture('a','FAILED');delete a.task.context.production.ai_person_handoff;
 const h=harness({candidates:[a,fixture('b')],reviews:[{id:'r-20260101000000',task_id:'a',asset_id:'p-a',status:'approved'}]});
 assert.match(h.html,/人物审核已记录通过/);assert.equal(Boolean(h.button('开始串行生产').disabled),false);
 await h.button('开始串行生产').onClick();assert.deepEqual(JSON.parse(h.calls[0].options.body).task_ids,['a','b']);
});
test('旧失败 marker 保留时仅绑定当前人物及正确版本的人工采纳可以真实提交',async()=>{
 const a=fixture('a','FAILED');a.task.status='FAILED';a.asset.status='approved';a.asset.sha256='person-hash';
 a.asset.legacy_reference={source_asset_id:'source-a',source_sha256:'source-hash',alpha_sha256:'alpha-hash',manifest_sha256:'manifest-hash'};
 const record={review_id:'review-20260101000000',person_asset_id:'p-a',person_sha256:'person-hash',source_asset_id:'source-a',source_sha256:'source-hash',alpha_sha256:'alpha-hash',manifest_sha256:'manifest-hash'};
 a.task.context.production.manual_person_review=record;
 const source={id:'source-a',task_id:'a',type:'source',registry_status:'registered',sha256:'source-hash'};
 const review={id:record.review_id,task_id:'a',asset_id:'p-a',status:'approved'};
 const h=harness({candidates:[a,fixture('b')],extraAssets:[source],reviews:[review]});
 assert.match(h.html,/当前人物已人工采纳（不代表 AI 通过）/);assert.match(h.html,/原片水印未确认时不能自动生产/);
 assert.equal(Boolean(h.button('开始串行生产').disabled),false);await h.button('开始串行生产').onClick();
 assert.deepEqual(JSON.parse(h.calls[0].options.body).task_ids,['a','b']);
 for(const altered of [{...record,review_id:'other'},{...record,person_sha256:'other'},{...record,alpha_sha256:'other'},{...record,source_sha256:'other'}]){
  a.task.context.production.manual_person_review=altered;
  assert.equal(h.mod.serialPersonCandidates([a.task],[a.asset,source],[review],[],true)[0].verified,false);
 }
 a.task.context.production.manual_person_review=record;
 assert.equal(h.mod.serialPersonCandidates([a.task],[a.asset,source],[review,{...review,id:'review-20260102000000',status:'rejected'}],[],true)[0].verified,false);
});
test('真实按钮按选择顺序提交一次，保留 BG01 审核和串行说明',async()=>{
 const h=harness();const b=h.button('开始串行生产');assert.equal(!!b.disabled,false);await b.onClick();
 assert.equal(h.calls.length,1);assert.equal(h.calls[0].url,'/api/production/person-serial-queue');
 assert.deepEqual(JSON.parse(h.calls[0].options.body),{task_ids:['a','b'],request_id:'016bb114-6ea0-4f89-849b-640548855d2d'});assert.match(h.html,/第一条完成 20 个背景及合成后/);assert.match(h.html,/首条成片仍需人工审核/);
});
test('重复选择、活动队列、查询失败和未知结果时禁止提交',()=>{
 for(const input of [{first:'a',second:'a'},{queueStatus:'ACTIVE'},{queryError:true}]) {const h=harness(input);assert.equal(!!h.button('开始串行生产').disabled,true);}
});
test('并发点击不会重复请求，未知网络结果存储锁并不自动重发',async()=>{
 let reject;const h=harness({post:()=>new Promise((_,r)=>{reject=r})});const b=h.button('开始串行生产');let p=b.onClick();b.onClick();await Promise.resolve();await Promise.resolve();assert.equal(h.calls.length,1);
 reject(new Error('connection lost'));await p;assert.equal(h.storage.get('factory-person-serial-unknown:a:b'),'unknown:016bb114-6ea0-4f89-849b-640548855d2d');assert.match(h.slots[3],/未确认/);
});
test('明确 409 错误显示原因，不当作已开始',async()=>{
 const h=harness({post:async(_u,_o,Err)=>{throw new Err(409,'原片审核待处理')}});await h.button('开始串行生产').onClick();
 assert.match(h.slots[3],/原片审核待处理/);assert.equal(h.storage.size,0);
});
test('队列展示先等待审核和第二条等待，禁止提早显示已完成',()=>{
 const h=harness({queueStatus:'ACTIVE'});assert.match(h.html,/等待审核/);assert.match(h.html,/等待上一条完成/);assert.doesNotMatch(h.html,/20 条已完成/);
});

test('真实取消按钮只请求指定队列，保留任务和素材',async()=>{
 const h=harness({queueStatus:'ACTIVE',post:async()=>({accepted:true,status:'CANCELLED',queue_id:'queue-1',message:'已取消，素材保留'})});
 const button=h.button('取消串行队列');assert.ok(button);assert.equal(Boolean(button.disabled),false);await button.onClick();
 assert.equal(h.calls.length,1);assert.equal(h.calls[0].url,'/api/production/person-serial-queue/queue-1/cancel');
 assert.equal(h.calls[0].options.method,'POST');assert.equal(h.calls[0].options.body,undefined);
 assert.equal(h.slots[3],'已取消，素材保留');assert.equal(h.storage.get('factory-person-serial-cancel:queue-1'),'accepted');
});
test('取消遇到正在运行或未知请求的 409，显示具体原因，不重发',async()=>{
 for(const reason of ['存在运行中任务','存在未知外部请求']){
  const h=harness({queueStatus:'ACTIVE',post:async(_u,_o,Err)=>{throw new Err(409,reason)}});
  await h.button('取消串行队列').onClick();assert.equal(h.calls.length,1);assert.match(h.slots[3],new RegExp(reason));assert.equal(h.storage.size,0);
 }
});
test('取消并发点击只提交一次，网络结果未知时持久锁并提示',async()=>{
 let reject;const h=harness({queueStatus:'ACTIVE',post:()=>new Promise((_,r)=>{reject=r})});const button=h.button('取消串行队列');
 const p=button.onClick();button.onClick();await Promise.resolve();await Promise.resolve();assert.equal(h.calls.length,1);
 reject(new Error('connection lost'));await p;assert.equal(h.storage.get('factory-person-serial-cancel:queue-1'),'unknown');assert.match(h.slots[3],/取消结果未确认/);
});
test('取消后的队列明确显示素材保留且不提供再次取消按钮',()=>{
 const h=harness({queueStatus:'CANCELLED',queueItems:[{task_id:'a',person_asset_id:'p-a',status:'COMPLETED'},{task_id:'b',person_asset_id:'p-b',status:'WAITING_TURN'}]});assert.match(h.html,/串行队列已取消，已生成的素材和任务保留/);assert.match(h.html,/已完成，素材保留/);assert.match(h.html,/队列已取消（素材保留）/);assert.equal(h.button('取消串行队列'),undefined);
});
test('取消超时后用户核对，已取消不重复发送，仍活动时安全重试同一队列',async()=>{
 const done=harness({queueStatus:'ACTIVE',cancelInitial:'unknown',freshQueue:{status:'CANCELLED',queue_id:'queue-1',message:'已取消'}});
 await done.button('核对并重试取消').onClick();assert.equal(done.calls.length,0);assert.match(done.slots[3],/已取消/);
 const retry=harness({queueStatus:'ACTIVE',cancelInitial:'unknown',post:async()=>({accepted:true,status:'CANCELLED',queue_id:'queue-1',message:'已取消'})});
 await retry.button('核对并重试取消').onClick();assert.equal(retry.calls.length,1);assert.match(retry.calls[0].url,/queue-1\/cancel$/);
});
test('创建超时后手动重试复用相同请求 ID，不论服务端已有队列或此前尚未提交',async()=>{
 for(const queueStatus of ['ACTIVE','NONE']) {
  const requestId='0cd9b150-f3f4-4f30-ad61-7139a5573954';
  const h=harness({queueStatus,submissionInitial:'unknown',requestId,post:async()=>({accepted:true,queue_id:'same',status:'ACTIVE',message:'已登记'})});
  await h.button('核对并重试创建').onClick();assert.equal(h.calls.length,1);
  assert.deepEqual(JSON.parse(h.calls[0].options.body),{task_ids:['a','b'],request_id:requestId});
  assert.equal(h.storage.get('factory-person-serial-unknown:a:b'),`accepted:${requestId}`);
 }
});
test('旧已取消队列不能清除同人物新请求锁，只有相同 request_id 的取消状态可释放',()=>{
 for(const [queueRequestId,shouldClear] of [['old-request',false],['new-request',true]]){
  const h=harness({queueStatus:'CANCELLED',submissionInitial:'accepted',requestId:'new-request',queueRequestId});
  h.storage.set('factory-person-serial-unknown:a:b','accepted:new-request');h.effects.forEach(fn=>fn());
  assert.equal(h.storage.has('factory-person-serial-unknown:a:b'),!shouldClear);
 }
});

test('后台核对到同请求及有序两人时自动清除未知，绝不重新提交',()=>{
 const key='factory-person-serial-unknown:a:b', id='11111111-1111-4111-8111-111111111111';
 const h=harness({queueStatus:'ACTIVE',submissionInitial:'unknown',requestId:id,queueRequestId:id,storageInitial:{[key]:`unknown:${id}`}});
 h.effects.forEach(fn=>fn());
 assert.equal(h.storage.get(key),`accepted:${id}`);assert.equal(h.slots[4],'accepted');assert.match(h.slots[3],/已核对原请求/);assert.equal(h.calls.length,0);
});
test('请求 ID、顺序、队列 ID 或本地记录不符时仍保持未知且不提交',()=>{
 const key='factory-person-serial-unknown:a:b',id='11111111-1111-4111-8111-111111111111';
 for(const input of [{queueRequestId:'other'},{queueTaskIds:['b','a']},{queueId:null},{storageInitial:{[key]:'unknown:other'}}]){
  const h=harness({queueStatus:'ACTIVE',submissionInitial:'unknown',requestId:id,queueRequestId:id,storageInitial:{[key]:`unknown:${id}`},...input});
  h.effects.forEach(fn=>fn());assert.notEqual(h.storage.get(key),`accepted:${id}`);assert.equal(h.slots[4],'unknown');assert.equal(h.calls.length,0);
 }
});
