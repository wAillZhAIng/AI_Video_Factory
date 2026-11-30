const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const code = fs.readFileSync(path.join(__dirname, '../cutout/web/cutout.js'), 'utf8');
function harness(status='awaiting_review', candidateId='new') {
 const controls = new Map();
 const current = {id:'entry',job_id:'old',status,repair_candidates:[{job_id:'new',status:'ready'}]};
 const el = id => { if(!controls.has(id)) controls.set(id,{checked:id==='confirmed',disabled:false}); return controls.get(id); };
 const context = vm.createContext({currentEntry:()=>current,review:{id:'entry',job_id:'old'},candidateId,
   el,pending:()=>false,repairing:false,approving:false,unconfirmedAdoptions:new Map(),strokes:[],
   matteOptions:()=>({edge_scale:0,feather:0}),failedExport:()=>false,exportRetryLocked:()=>false,
   preview:(job,mode)=>`/preview/${job}/${mode}`});
 const definitions=code.slice(code.indexOf('const reviewable ='),code.indexOf('const brushVideo ='));
 const controlsCode=code.slice(code.indexOf('function repairControls()'),code.indexOf('function renderRepairs()'));
 vm.runInContext(definitions+'\n'+controlsCode,context);
 return {context,current,el};
}
test('viewing a new candidate cannot approve the old displayed job',()=>{
 const {context,el}=harness();context.repairControls();
 assert.equal(el('confirmed').disabled,true);assert.equal(el('approve').disabled,true);
 assert.equal(el('adopt').disabled,false);
});
test('candidate preview clears an old checked review and selects exact candidate media',()=>{
 const {context,el}=harness();context.showCandidate({job_id:'new'});
 assert.equal(el('confirmed').checked,false);assert.equal(el('candidate-rgb').src,'/preview/new/black');
 assert.equal(el('candidate-alpha').src,'/preview/new/mask');assert.equal(el('approve').disabled,true);
});
test('approved current version can compare and adopt a candidate without approving old version again',()=>{
 const {context,el}=harness('approved');context.showCandidate({job_id:'new'});
 assert.equal(el('adopt').disabled,false);assert.equal(el('approve').disabled,true);
 assert.match(el('adopt-description').textContent,/不会自动批准/);
});
test('approved version can request a fresh fine candidate while brush and approval stay locked',()=>{
 const {context,el}=harness('approved',null);context.repairControls();
 assert.equal(el('fine').disabled,false);assert.equal(el('brush-toggle').disabled,true);
 assert.equal(el('confirmed').disabled,true);assert.equal(el('approve').disabled,true);
});
test('stale approved version cannot start a new fine candidate',()=>{
 const {context,current,el}=harness('approved',null);current.job_id='changed';context.repairControls();
 assert.equal(el('fine').disabled,true);assert.equal(el('brush-toggle').disabled,true);
});
test('current version review remains usable when no different candidate is being previewed',()=>{
 const {context,el}=harness('awaiting_review',null);context.repairControls();
 assert.equal(el('confirmed').disabled,false);assert.equal(el('approve').disabled,false);
});
test('stale current job cannot adopt or approve a candidate',()=>{
 const {context,current,el}=harness();current.job_id='changed';context.repairControls();
 assert.equal(el('adopt').disabled,true);assert.equal(el('approve').disabled,true);
});
