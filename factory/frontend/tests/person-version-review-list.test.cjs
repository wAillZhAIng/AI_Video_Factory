// UNIT_ONLY rendering and identity contracts; never calls models, servers or production media.
/* eslint-disable @typescript-eslint/no-require-imports -- Node loads transpiled TSX in the existing test style. */
const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const path=require("node:path");
const ts=require("typescript");
const React=require("react");
const {renderToStaticMarkup}=require("react-dom/server");

const task={id:"unit-task",keyword:"UNIT_ONLY",execution_mode:"integration",context:{production:{current_person_asset_id:"supplement"}}};
const person=id=>({id,task_id:task.id,type:"person",registry_status:"registered",status:"READY",name:"RGB.mkv",created_at:"2026-11-06T01:00:00Z",legacy_reference:{alpha_path:"/UNIT_ONLY/Alpha.mkv"}});
const assets=[person("original"),person("reconstruction"),person("supplement")];
function render(options={}){
  const previews=[],actions=[];
  const mocks={
    "next/link":props=>React.createElement("a",{href:props.href},props.children),
    "@/components/production-ui":{AssetPreview:props=>{previews.push(props);return React.createElement("video",{"data-preview-id":props.asset.id});}},
    "@/components/person-version-actions":{PersonVersionActions:props=>{actions.push(props);return null;}},
    "@/components/factory-ui":{StatusBadge:props=>React.createElement("span",null,props.status)},
    "@/lib/types":{timeLabel:value=>value},
  };
  const source=fs.readFileSync(path.join(__dirname,"../src/components/person-version-review-list.tsx"),"utf8");
  const code=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText;
  const loaded={exports:{}};
  new Function("require","module","exports",code)(name=>Object.hasOwn(mocks,name)?mocks[name]:require(name),loaded,loaded.exports);
  const html=renderToStaticMarkup(React.createElement(loaded.exports.PersonVersionReviewList,{tasks:[task],assets,reviews:[],...options}));
  return {html,actions,previews};
}

test("all three saved person versions get independent review windows despite zero Review rows",()=>{
  const h=render();
  assert.equal(h.previews.length,3);
  assert.deepEqual(h.actions.map(row=>row.asset.id),["original","reconstruction","supplement"]);
  assert.equal((h.html.match(/data-person-version-id=/g)||[]).length,3);
  assert.equal((h.html.match(/尚无已保存的审核记录/g)||[]).length,3);
  assert.match(h.html,/当前版本/);
  assert.match(h.html,/保留版本/);
  assert.equal(h.actions.every(row=>row.review===undefined),true,"must not fabricate Review IDs or approvals");
});

test("decisions and task-scoped filters stay attached to the exact version",()=>{
  const reviews=[{id:"approved-original",task_id:task.id,asset_id:"original",status:"approved"},
    {id:"rejected-reconstruction",task_id:task.id,asset_id:"reconstruction",status:"rejected"}];
  assert.deepEqual(render({reviews}).actions.map(row=>row.asset.id),["supplement"]);
  const approved=render({reviews,filter:"approved",taskId:task.id});
  assert.equal(approved.actions[0].review.id,"approved-original");
  assert.equal(approved.actions[0].asset.id,"original");
  assert.deepEqual(render({reviews,filter:"rejected"}).actions.map(row=>row.asset.id),["reconstruction"]);
  assert.equal(render({taskId:"different-task"}).html,"");
  assert.equal(render({reviews,filter:"all"}).actions.length,3);
});

test("technical, deleted, superseded and unregistered persons never become adoption candidates",()=>{
  const invalid=[{...person("technical"),legacy_reference:{execution_scope:"TECHNICAL_VALIDATION"}},
    {...person("superseded"),legacy_reference:{superseded_by_person_asset_id:"supplement"}},
    {...person("missing"),registry_status:"missing"},{...person("deleted"),status:"MEDIA_DELETED"},
    {...person("failed"),status:"FAILED"},{...person("source"),type:"source"}];
  assert.deepEqual(render({assets:[...assets,...invalid]}).actions.map(row=>row.asset.id),["original","reconstruction","supplement"]);
});

test("active task runs disable all version decisions without hiding saved output",()=>{
  const h=render({runs:[{id:"unit-active",task_id:task.id,status:"verifying"}]});
  assert.equal(h.previews.length,3);
  assert.equal(h.actions.every(row=>row.disabled),true);
  assert.equal(h.actions.every(row=>row.task.id===task.id),true);
});
