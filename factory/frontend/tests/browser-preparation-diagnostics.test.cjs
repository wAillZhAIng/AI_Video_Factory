// Unit contracts supplement, not replace, the real browser restoration evidence.
const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const ts=require('typescript');
const React=require('react');
const {renderToStaticMarkup}=require('react-dom/server');

function harness({result,checks=[{name:'TikTok',status:'MISSING'}],error}={}) {
 const calls=[];const state=['browser-unit',false];let cursor=0;
 const wrap=p=>React.createElement('div',null,p.children);
 const empty=()=>null;
 const mocks={
  react:{...React,useEffect:()=>{},useRef:()=>({current:''}),useState:initial=>{const index=cursor++;return [state[index]??initial,value=>{state[index]=value;}];}},
  '@tanstack/react-query':{useQuery:()=>({data:result,isError:!!error,error})},
  'lucide-react':{Check:empty,FileText:empty,RefreshCw:empty,X:empty},
  '@/components/ui/button':{Button:p=>React.createElement('button',{disabled:p.disabled},p.children)},
  '@/components/ui/dialog':Object.fromEntries(['Dialog','DialogContent','DialogDescription','DialogHeader','DialogTitle'].map(k=>[k,wrap])),
  '@/components/factory-ui':{Panel:wrap,ProgressBar:empty,StatusBadge:empty},
  '@/lib/api':{useProductionReadiness:()=>({data:{ready:checks.every(c=>c.status==='READY'),checks},check:()=>{}}),
   request:async(url,options)=>{calls.push({url,options});return {operation_id:'browser-unit-next'};}},
  '@/components/providers':{useNotice:()=>()=>{}},
  '@/lib/types':{timeLabel:()=>''},
 };
 const file=path.join(__dirname,'../src/components/production-ui.tsx');
 const code=ts.transpileModule(fs.readFileSync(file,'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX}}).outputText;
 const module={exports:{}};
 new Function('require','module','exports',code)(name=>Object.hasOwn(mocks,name)?mocks[name]:require(name),module,module.exports);
 const tree=module.exports.ProductionReadinessPanel({stage:'collector'});
 const rows=[];
 function visit(value){if(Array.isArray(value))value.forEach(visit);else if(React.isValidElement(value)){rows.push(value);visit(value.props.children);}}
 visit(tree);
 return {html:renderToStaticMarkup(tree),button:rows.find(r=>r.props.children==='恢复采集环境'),calls,state};
}

test('failed recovery exposes code, phase, exact missing path and recovery hint',()=>{
 const h=harness({result:{status:'FAILED',message:'采集程序目录不存在',error_code:'COLLECTOR_ROOT_MISSING',phase:'preflight',missing_path:'/Users/previous/TikTok_Auto',recovery_hint:'修正路径后再次恢复'}});
 for(const text of ['COLLECTOR_ROOT_MISSING','preflight','/Users/previous/TikTok_Auto','修正路径后再次恢复'])assert.ok(h.html.includes(text));
 assert.equal(h.button.props.disabled,false);
});

test('VidBee-only outage still offers the real restore action',async()=>{
 const h=harness({checks:[{name:'TikTok',status:'READY'},{name:'VidBee',status:'MISSING'}]});
 assert.ok(h.button);
 await h.button.props.onClick();
 assert.deepEqual(h.calls,[{url:'/api/production/prepare-tiktok',options:{method:'POST'}}]);
 assert.equal(h.state[0],'browser-unit-next');
});

test('successful receipt remains visible after all readiness checks turn READY',()=>{
 const h=harness({result:{status:'READY',message:'真实页面检查通过'},checks:[{name:'TikTok',status:'READY'},{name:'VidBee',status:'READY'}]});
 assert.ok(h.html.includes('真实页面检查通过'));
});

test('active operation disables duplicate clicks and transport errors are visible',()=>{
 const h=harness({result:{status:'RUNNING'}});
 assert.equal(h.button.props.disabled,true);
 const failed=harness({result:{status:'RUNNING'},error:new Error('本机服务暂不可达')});
 assert.equal(failed.button.props.disabled,false,'stale RUNNING data cannot permanently disable recovery after a transport failure');
 assert.ok(failed.html.includes('恢复结果读取失败'));
 assert.ok(failed.html.includes('本机服务暂不可达'));
});
