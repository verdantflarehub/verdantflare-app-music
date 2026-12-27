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
 const ctx={$:get,readTrackBlob:api,URL:{createObjectURL:()=>"blob:track",revokeObjectURL(){}},isPageActive:true,currentDetailTask:{stems:[stem]},activeStemIdx:0,window:{},document:{querySelectorAll:()=>[]}};
 vm.createContext(ctx);vm.runInContext(src.slice(src.indexOf('let audioRevision ='),src.indexOf('async function hydrateRefAudioPreviews')),ctx);ctx.selectAudioStem(stem);
 return {ctx,audio,get,stem};
}
test('play loads once, then plays; changing stem rejects a late response',async()=>{
 let calls=0,finish;const {ctx,audio,stem}=setup(()=>{calls++;return new Promise(r=>finish=r)});
 const first=ctx.toggleAudioPlayback();await ctx.toggleAudioPlayback();assert.equal(calls,1);finish(new Blob(['a']));await first;assert.equal(audio.paused,false);
 ctx.selectAudioStem({...stem,artifact_id:'b'});ctx.currentDetailTask.stems[0]={...stem,artifact_id:'b'};
 const pending=ctx.toggleAudioPlayback();ctx.selectAudioStem({...stem,artifact_id:'c'});finish(new Blob(['b']));await pending;assert.equal(audio.src,'');assert.equal(audio.paused,true);
});
test('detail coalesces the original, rechecks each reuse and drops denied bytes',async()=>{
 let reads=0, checks=0, denied=false
 const {ctx,stem}=setup(async()=>{reads++;return new Blob(['a'])})
 const task=ctx.currentDetailTask
 ctx.checkTrackAccess=async(t,s)=>{
   assert.equal(t,task);assert.equal(s,stem);checks++
   if(denied)throw Error('denied')
 }
 const [first,second]=await Promise.all([ctx.detailTrack(task,stem),ctx.detailTrack(task,stem)])
 assert.equal(first,second)
 assert.equal(reads,1);assert.equal(checks,1)
 denied=true
 await assert.rejects(ctx.detailTrack(task,stem),/denied/)
 assert.equal(checks,2)
 denied=false
 await ctx.detailTrack(task,stem)
 assert.equal(reads,2)
 ctx.isPageActive=false
 await assert.rejects(ctx.detailTrack(task,stem))
 assert.equal(reads,2)
})
test('failed preview stays failed and retry can recover',async()=>{
 let fail=true;const {ctx,audio,get}=setup(async()=>{if(fail)throw Error('offline');return new Blob(['a'])});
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

test('fixed Music reads require the task, project, same-origin handle and exact bytes',async()=>{
 const fixed='vfa1_00000000-0000-7000-8000-000000000001'
 const task={id:'task_0123456789ab',project:'00000000-0000-7000-8000-000000000002'}
 const stem={artifact_id:fixed,media_type:'audio/wav',size:3,
   sha256:'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad'}
 const handle='00000000-0000-4000-8000-000000000003'
 const path='/studio/dashboards/'+handle+'/content/'+handle
 const receipt={status:'hit',artifact_id:fixed,mime:stem.media_type,size:3,sha256:stem.sha256,content_path:path}
 let transfers=0, bytes='abc'
 const ctx={crypto:globalThis.crypto, sdk:{capabilities:{call:async(name,args)=>{
   assert.equal(name,'artifact.read')
   assert.deepEqual({...args},{mode:'download',project_id:task.project,music_task_id:task.id,artifact_id:fixed})
   return receipt
 }}},fetch:async(url,opts)=>{
   assert.equal(url,path)
   assert.equal(opts.redirect,'error')
   assert.equal(opts.mode,'same-origin')
   transfers++
   return new Response(bytes,{headers:{'Content-Type':'audio/wav'}})
 }}
 vm.createContext(ctx)
 vm.runInContext(src.slice(src.indexOf('async function readTrackBlob'),src.indexOf('let audioRevision =')),ctx)
 assert.equal((await ctx.readTrackBlob(task,stem)).size,3)
 await assert.rejects(ctx.readTrackBlob(task,{...stem,artifact_id:'art_'+'0'.repeat(32)}))
 receipt.content_path='https://example.invalid/sound'
 await assert.rejects(ctx.readTrackBlob(task,stem))
 assert.equal(transfers,1)
 receipt.content_path=path
 bytes='bad'
 await assert.rejects(ctx.readTrackBlob(task,stem),/校验/)
})
