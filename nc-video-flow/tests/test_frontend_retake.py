"""Run the actual dashboard retake controls in a Node VM. No HTTP server or media."""
import json
import shutil
import subprocess
import unittest

from frontend_source import dashboard_scripts


@unittest.skipUnless(shutil.which('node'), 'Node.js is needed for dashboard behavior tests')
class ManualRetakeTests(unittest.TestCase):
    def test_history_selection_cancellation_and_single_confirmation(self):
        script=r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const nodes=new Map(),gets=[],posts=[];
function node(sel){
 if(!nodes.has(sel)){
  const handlers=new Map();
  nodes.set(sel,{dataset:{},hidden:true,disabled:false,classList:{add(){},remove(){}},
   set innerHTML(html){
    this.html=html;
    if(sel==='#modal-body'){nodes.delete('[data-submit]');nodes.delete('[data-cancel]')}
   },get innerHTML(){return this.html||''},
   remove(){nodes.delete(sel)},showModal(){this.open=true},close(){this.open=false},
   addEventListener(type,fn){handlers.set(type,fn)},
   querySelector:node,querySelectorAll:()=>[],
   click(target=this){
    if(!this.disabled)return handlers.get('click')?.({currentTarget:this,target,preventDefault(){}});
   }});
 }
 return nodes.get(sel);
}
const seg={id:'s',version:12,script_id:'script-new',stage:'视频',position:1};
const shot={id:'h',segment_id:'s',engine_id:'S007',position:7};
const asset=(id,version)=>({id,kind:'video',shot_id:'h',segment_id:'s',state:'historical',
 segment_version:version,script_id:'script-old',current_reason:'段落内容已变化',file_present:true});
const p={id:'project',script_id:'script-new',state:'剧本确定',paused:false,automation_enabled:true,
 shots:[shot],segments:[seg],jobs:[],events:[],assets:[asset('oldtake1',3),asset('oldtake2',5)]};
const reply=(v,ok=true)=>({ok,json:async()=>v});
let releasePost,releaseQuote,holdQuote=false,nonce=0,reloads=0,reject=false;
const ctx={p,document:{querySelector:node,querySelectorAll:()=>[],addEventListener(){}},
 crypto:{randomUUID:()=>String(++nonce)},setTimeout:()=>0,clearTimeout(){},
 async fetch(url,options){
  const base='/api/projects/project/assets/';
  if(options.method==='POST'){
   posts.push({url,data:JSON.parse(options.body)});
   if(reject)return reply({error:'重试规格或报价已变化，请刷新后重新确认'},false);
   return new Promise(resolve=>{releasePost=()=>resolve(reply({id:'queued-once'}))});
  }
  assert(url.startsWith(base)&&url.endsWith('/retake-plan'),url);
  const original=p.assets.find(a=>url===base+a.id+'/retake-plan');assert(original);
  gets.push(url);
  if(holdQuote&&original.id==='oldtake1')await new Promise(resolve=>{releaseQuote=resolve});
  return reply({kind:'video_retake',model:'grok-imagine-video-1.5-lite',engine_id:'S007',
   resolution:'480p',duration:8,image_count:1,segment_id:'s',shot_id:'h',script_id:'script-new',
   segment_version:12,asset:{...original,sha256:'a'.repeat(64)},pricing:{amount:'0.37'},
   plan_id:'quote-'+original.id});
 }};
vm.createContext(ctx);
for(const [name,code] of JSON.parse(fs.readFileSync(0,'utf8'))){
 vm.runInContext(code,ctx,{filename:name});
}
ctx.openProject=async pid=>{assert.equal(pid,p.id);reloads++};
vm.runInContext('project=p;segment=project.segments[0];wireSegmentDetails(project,segment)',ctx);
const html=(extra={},section=seg)=>ctx.mediaGroups(p.assets,p.shots,{...p,...extra},section);
assert(html().includes('data-retake="oldtake1"')&&html().includes('data-retake="oldtake2"'));
assert(!html({single_run:{}}).includes('data-retake'));
assert(!html({legacy:true}).includes('data-retake'));
assert(!html({},{...seg,stage:'首帧'}).includes('data-retake'));
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const requestQuote=id=>{
 const button={dataset:{retake:id},closest:s=>s==='[data-retake]'?button:null};
 node('#segment-media').click(button);
};
const choose=async id=>{
 requestQuote(id);
 await tick();
 assert(node('#modal').open,'missing retake quote dialog');
 return node('#modal-body').innerHTML.replace(/<[^>]*>/g,' ');
};
(async()=>{
 const cancelled=await choose('oldtake1');
 await node('[data-cancel]').click();
 assert(!node('#modal').open);assert.equal(posts.length,0);
 const confirmed=await choose('oldtake2');
 assert.deepEqual(gets,['/api/projects/project/assets/oldtake1/retake-plan','/api/projects/project/assets/oldtake2/retake-plan']);
 assert.equal(posts.length,0);
 for(const term of ['S007','grok-imagine-video-1.5-lite','480p','8 秒','1 张','$0.37','重做预算','确认重做一次'])
  assert(confirmed.includes(term),term);
 const button=node('[data-submit]');
 const a=button.click(),b=button.click();
 await tick();
 // Record the observable facts together so a failure distinguishes double POST from double payment.
 assert.deepEqual({source1:cancelled.includes('oldtake1')&&/版本\s*3/.test(cancelled),
                   source2:confirmed.includes('oldtake2')&&/版本\s*5/.test(confirmed),
                   target:/版本\s*12/.test(confirmed),posts:posts.length},
                  {source1:true,source2:true,target:true,posts:1});
 assert.equal(posts[0].url,'/api/projects/project/assets/oldtake2/retake');
 assert.deepEqual(posts[0].data,{plan_id:'quote-oldtake2',request_key:'manual-2'});
 releasePost();await Promise.all([a,b]);
 assert.equal(reloads,1);assert(!node('#modal').open);
 reject=true;
 await choose('oldtake1');
 await node('[data-submit]').click();await tick();
 assert(!node('#modal').open);assert.equal(posts.length,2);assert.equal(reloads,1);
 assert(node('#toast').textContent.includes('刷新后重新确认'));
 assert.equal(posts[1].data.plan_id,'quote-oldtake1');
 // The old quote must not reopen a paid confirmation after the newer choice was cancelled.
 holdQuote=true;
 requestQuote('oldtake1');await tick();
 assert(!node('#modal').open);
 assert((await choose('oldtake2')).includes('oldtake2'));
 await node('[data-cancel]').click();
 releaseQuote();await tick();
 assert(!node('#modal').open,'stale quote reopened a cancelled confirmation');
 // A different shot in this same segment must also invalidate the open quote.
 requestQuote('oldtake1');await tick();
 p.scripts=[];p.reviews=[];
 p.shots.push({...shot,id:'other',engine_id:'S008'});
 ctx.openSegment(seg.id,'other');
 releaseQuote();await tick();
 assert(!node('#modal').open,'quote for the previous shot reopened after switching shots');
 assert.equal(posts.length,2);
})().then(()=>process.stdout.write('verified')).catch(err=>{console.error(err);process.exitCode=1});
"""
        result=subprocess.run(['node','-e',script],input=json.dumps(dashboard_scripts()),
                              text=True,capture_output=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(result.stdout,'verified')
