import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import fs from 'node:fs';
const src=fs.readFileSync(new URL('../verdantflare_music_mcp/dashboard_src/dashboard.mjs',import.meta.url),'utf8');
function setup(api){
 const audio={src:'',paused:true,removeAttribute(){this.src=''},pause(){this.paused=true},async play(){this.paused=false}};
 const nodes=new Map([['#audioElement',audio]]);
 const get=id=>{if(!nodes.has(id))nodes.set(id,{textContent:'',style:{},dataset:{},disabled:false});return nodes.get(id)};
 const stem={artifact_id:'a',name:'audio.wav',media_type:'audio/wav'};
 const ctx={$:get,apiRequest:api,previewCache:new Map(),isPageActive:true,currentDetailTask:{stems:[stem]},activeStemIdx:0,window:{},document:{querySelectorAll:()=>[]}};
 vm.createContext(ctx);vm.runInContext(src.slice(src.indexOf('let audioRevision ='),src.indexOf('async function hydrateRefAudioPreviews')),ctx);ctx.selectAudioStem(stem);
 return {ctx,audio,get,stem};
}
test('play loads once, then plays; changing stem rejects a late response',async()=>{
 let calls=0,finish;const {ctx,audio,stem}=setup(()=>{calls++;return new Promise(r=>finish=r)});
 const first=ctx.toggleAudioPlayback();await ctx.toggleAudioPlayback();assert.equal(calls,1);finish({data_url:'data:audio/wav;base64,AA=='});await first;assert.equal(audio.paused,false);
 ctx.selectAudioStem({...stem,artifact_id:'b'});ctx.currentDetailTask.stems[0]={...stem,artifact_id:'b'};
 const pending=ctx.toggleAudioPlayback();ctx.selectAudioStem({...stem,artifact_id:'c'});finish({data_url:'data:audio/wav;base64,AQ=='});await pending;assert.equal(audio.src,'');assert.equal(audio.paused,true);
});
test('failed preview stays failed and retry can recover',async()=>{
 let fail=true;const {ctx,audio,get}=setup(async()=>{if(fail)throw Error('offline');return {data_url:'data:audio/wav;base64,AA=='}});
 await ctx.toggleAudioPlayback();assert.match(get('#playerStatusText').textContent,/加载失败.*offline/);assert.equal(audio.src,'');fail=false;await ctx.toggleAudioPlayback();assert.equal(audio.paused,false);
});
test('model cards render open-operator button only for 5 local operators and omit stable-whisper & Pedalboard',async()=>{
 const calls=[];
 let clickHandler=null;
 const nodes=new Map();
 const get=id=>{if(!nodes.has(id))nodes.set(id,{innerHTML:'',textContent:'',value:'',hidden:false,style:{},dataset:{},addEventListener(){}});return nodes.get(id)};
 const ctx={
  // Only dashboard.mjs is loaded here. The assembled bundle also includes the creation panel.
  createSongStudio:()=>({show(){},hide(){}}),
  window:{$wujie:{props:{appSDK:{capabilities:{call:async(cap,payload)=>{calls.push({cap,payload})}},app:{request:async()=>({})}},dashboardHost:{ready(){},resize(){}}}},addEventListener(){},matchMedia:()=>({matches:false})},
  document:{
   documentElement:{dataset:{},scrollHeight:500},
   body:{dataset:{},scrollHeight:500},
   visibilityState:'visible',
   querySelector:get,
   querySelectorAll:()=>[],
   addEventListener(ev,fn){if(ev==='click')clickHandler=fn;}
  },
  location:{hash:'#models'},
  setInterval:()=>1,
  clearInterval(){},
  setTimeout:()=>1,
  requestAnimationFrame:fn=>fn(),
 };
 vm.createContext(ctx);
 vm.runInContext(src.slice(0,src.indexOf('// Initialize'))+'\nglobalThis.__renderModels=renderModelsSection;',ctx);
 // Supply the catalog fixture in place of the startup request.
 vm.runInContext('models = DEFAULT_MODELS.map(enrichModel)',ctx);
 ctx.__renderModels();
 const html=get('#modelChannelSections').innerHTML;
 const buttons=[...html.matchAll(/data-open-operator="([^"]+)"/g)].map(m=>m[1]);
 assert.deepEqual(buttons,['music-minimax-music3','music-ace-step','music-yue2','music-uvr5','music-rvc']);
 assert.match(html,/data-model-id="local-whisper-small"[\s\S]*?<\/article>/);
 const whisperCard=html.match(/<article[^>]*data-model-id="local-whisper-small"[\s\S]*?<\/article>/)[0];
 const pedalCard=html.match(/<article[^>]*data-model-id="local-pedalboard-mixer"[\s\S]*?<\/article>/)[0];
 assert.ok(!whisperCard.includes('data-open-operator'),'stable-whisper must NOT render open-operator button');
 assert.ok(!pedalCard.includes('data-open-operator'),'Pedalboard + Production DSP must NOT render open-operator button');
 assert.ok(!/\bpod\b/i.test(html),'zero pod metrics allowed on page');
 for(const appId of buttons){
  const prev=calls.length;
  await clickHandler({preventDefault(){},stopPropagation(){},target:{closest:sel=>sel==='[data-open-operator]'?{dataset:{openOperator:appId}}:null}});
  assert.equal(calls.length,prev+1);
  assert.equal(calls[calls.length-1].cap,'navigation.openApp');
  assert.equal(JSON.stringify(calls[calls.length-1].payload),JSON.stringify({appId,path:'/'}));
 }
});
