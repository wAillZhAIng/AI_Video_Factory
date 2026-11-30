/* eslint-disable @typescript-eslint/no-require-imports -- standalone TypeScript unit harness */
const test=require('node:test');const assert=require('node:assert/strict');const fs=require('node:fs');const path=require('node:path');const ts=require('typescript');
function load(){const filename=path.join(__dirname,'../src/lib/issue-segments.ts');const code=ts.transpileModule(fs.readFileSync(filename,'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText;const loaded={exports:{}};new Function('require','module','exports',code)(require,loaded,loaded.exports);return loaded.exports;}
test('inclusive frame 880 resolves exactly one frame using a known FPS',()=>{const {resolveIssueSegment}=load();const x=resolveIssueSegment({start_frame:880,end_frame:880},25);assert.equal(x.start,35.2);assert.equal(x.end,35.24);assert.deepEqual(x.frameRange,{start_frame:880,end_frame_exclusive:881});assert.doesNotMatch(x.label,/NaN/);});
test('missing FPS shows actual frame numbers, not guessed times',()=>{const {resolveIssueSegment}=load();const x=resolveIssueSegment({start_frame:880,end_frame:880},0);assert.equal(x.start,null);assert.equal(x.end,null);assert.match(x.label,/880/);assert.doesNotMatch(x.label,/NaN/);});
test('valid seconds remain usable and invalid ranges never produce NaN',()=>{const {resolveIssueSegment}=load();const ok=resolveIssueSegment({start:1.25,end:2.5},25);assert.equal(ok.start,1.25);assert.equal(ok.end,2.5);const bad=resolveIssueSegment({start:NaN,end:3,start_frame:-1,end_frame:4},NaN);assert.equal(bad.start,null);assert.equal(bad.end,null);assert.doesNotMatch(bad.label,/NaN/);});
function loadTimeline() {
  const React=require('react');
  const filename=path.join(__dirname,'../src/components/real-workbench.tsx');
  const code=ts.transpileModule(fs.readFileSync(filename,'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022,jsx:ts.JsxEmit.ReactJSX,esModuleInterop:true}}).outputText;
  const mocks={'@/lib/issue-segments':load(),'@/lib/types':{durationLabel:v=>String(v)}};
  const loaded={exports:{}};const get=name=>Object.hasOwn(mocks,name)?mocks[name]:name.startsWith('@/')?{}:require(name);
  new Function('require','module','exports',code)(get,loaded,loaded.exports);
  return {React,IssueTimeline:loaded.exports.IssueTimeline};
}
function buttons(React,node){if(Array.isArray(node))return node.flatMap(item=>buttons(React,item));if(!React.isValidElement(node))return [];return [...(node.type==='button'?[node]:[]),...buttons(React,node.props.children)];}
test('unknown issue location is disabled and never seeks or opens repair',()=>{
  const {React,IssueTimeline}=loadTimeline();let seeks=0,selected=0;
  const nodes=buttons(React,IssueTimeline({segments:[{issue:'UNKNOWN'}],duration:60,fps:0,onSeek:()=>seeks++,onSelect:()=>selected++}));
  assert.equal(nodes.length,1);assert.equal(nodes[0].props.disabled,true);nodes[0].props.onClick();assert.equal(seeks,0);assert.equal(selected,0);
});
test('valid frame range without FPS remains selectable without guessing seek time',()=>{
  const {React,IssueTimeline}=loadTimeline();let seeks=0,selected=0;
  const nodes=buttons(React,IssueTimeline({segments:[{start_frame:880,end_frame:880}],duration:60,fps:0,onSeek:()=>seeks++,onSelect:()=>selected++}));
  assert.equal(nodes.length,1);assert.equal(!!nodes[0].props.disabled,false);nodes[0].props.onClick();assert.equal(seeks,0);assert.equal(selected,1);
});
