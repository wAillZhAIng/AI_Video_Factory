const assert=require('node:assert/strict');const fs=require('node:fs');
let loaded=false,scrolls=0,marked=false;
const img={naturalWidth:1080,naturalHeight:1920,currentSrc:'blob:original',setAttribute(){marked=true},removeAttribute(){marked=false}};
const root={scrollIntoView(o){assert.equal(o.block,'center');scrolls++;loaded=true}};
function turn(text,key){return {textContent:text,getAttribute(){return key},querySelectorAll(q){if(q.includes('generated-image-gallery')&&!q.includes(' img'))return [root];if(q.includes(' img'))return loaded?[img]:[];return []}}}
let original=turn('Exact saved original prompt','original'),other=turn('Unrelated old prompt','old'),turns=[other,original];
global.document={querySelectorAll(q){if(q==='[data-turn-key]')return turns;if(q==='[role="dialog"]')return [];if(q.includes('data-factory-background-image'))return marked?[img]:[];return []}};
const bind=eval('('+JSON.parse(fs.readFileSync(0,'utf8'))+')');
let result=JSON.parse(bind(null,JSON.stringify({instruction:'Exact saved original prompt'})));assert.equal(result.prompt_count,1);assert.equal(result.prompt_matches,true);assert.equal(result.count,0);assert.equal(scrolls,1);
result=JSON.parse(bind(null,JSON.stringify({instruction:'Exact saved original prompt'})));assert.equal(result.count,1);assert.equal(result.src,'blob:original');assert.equal(marked,true);
turns.push(turn('Exact saved original prompt','duplicate'));result=JSON.parse(bind(null,JSON.stringify({instruction:'Exact saved original prompt'})));assert.equal(result.prompt_count,2);assert.equal(result.prompt_matches,false);assert.equal(result.count,0);assert.equal(scrolls,1);
console.log('PASS: exact lazy gallery scrolls once, loads bound natural pixels, rejects duplicate prompts');
