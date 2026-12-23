"""Exercise in-page segment edits on synthetic projects, without a backend."""
import json
import shutil
import subprocess
import unittest

from frontend_source import dashboard_scripts


@unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute dashboard code')
class SegmentRollbackTests(unittest.TestCase):
    def dashboard(self, assertions):
        setup = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
const nodes=new Map();
function node(key){
 if(!nodes.has(key))nodes.set(key,{dataset:{},querySelectorAll:()=>[],querySelector:()=>null,
  addEventListener(){},close(){this.open=false}});
 return nodes.get(key);
}
const ctx=vm.createContext({document:{querySelector:node,querySelectorAll:()=>[]}});
for(const [name,source] of JSON.parse(require('node:fs').readFileSync(0,'utf8')))
 vm.runInContext(source,ctx,{filename:name});
const s={id:'s',title:'<开场>',stage:'视频',position:3,version:4,script_id:'v'};
const p={id:'p',segments:[s],jobs:[],assets:[],shots:[],events:[],reviews:[]};
ctx.snapshot=p;
vm.runInContext('project=snapshot',ctx);
const calls=[],opened=[],messages=[];
let dialog;
ctx.showModal=(html,submit)=>{node('#modal').open=true;dialog={html,submit}};
ctx.toast=msg=>messages.push(msg);
ctx.api=async (path,data)=>{calls.push([path,JSON.parse(JSON.stringify(data))])};
ctx.openProject=async (...args)=>opened.push(args);
(async()=>{
"""
        run = subprocess.run(['node', '-e', setup + assertions + """
})().catch(err=>{console.error(err);process.exitCode=1});
"""], input=json.dumps(dashboard_scripts()), capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_overview_and_detail_use_only_earlier_stages(self):
        self.dashboard(r"""
for(const render of [ctx.segmentCard,ctx.segmentHeaderHTML]){
 const html=render(p,s);
 assert.match(html,/回退修改/);
 assert.doesNotMatch(html,/复制指令|id="ask"/);
 assert.deepEqual([...html.matchAll(/<option value="(.+?)">/g)].map(m=>m[1]),['首帧','分镜','剧本']);
 for(const guard of [{legacy:true},{allowed_actions:{rollback:false}},{single_run:{terminal:{}}}])
  assert.doesNotMatch(render({...p,...guard},s),/data-rollback/);
 assert.doesNotMatch(render(p,{...s,stage:'剧本'}),/data-rollback/);
}
ctx.rollback('s','视频');ctx.rollback('s','剪辑');
assert.equal(dialog,undefined);
p.legacy=true;
ctx.rollback('s','剧本');
assert.equal(dialog,undefined);
assert.equal(calls.length,0);
""")

    def test_racing_video_needs_another_click_and_keeps_detail_and_feedback(self):
        self.dashboard(r"""
vm.runInContext('segment=project.segments[0]',ctx);
node('.sd-page').dataset={selected:'h',tab:'reviews'};
ctx.wireSegmentDetails(p,s);
const select={value:'分镜',dataset:{rollback:'s'}};
node('#detail-rollback').onchange({target:select});
assert.equal(select.selectedIndex,0);
assert.match(dialog.html,/回退到分镜/);
assert.match(dialog.html,/付费重拍仍需另行确认/);
assert.doesNotMatch(dialog.html,/<开场>/);
assert.equal(calls.length,0);
const message='看向对方 <停顿> & 收回手';
node('#note').value=message;
const save=ctx.api;
ctx.api=async (...args)=>{
 await save(...args);
 throw Object.assign(Error('视频正在生成且无法撤回，请确认后回退'),{status:409});
};
await dialog.submit();
assert.equal(calls.length,1);
assert.equal(calls[0][1].confirm,false);
assert.match(dialog.html,/可能继续生成并产生费用/);
assert.match(dialog.html,/确认回退/);
assert.match(dialog.html,/看向对方 &lt;停顿&gt; &amp; 收回手/);
ctx.api=save;
await dialog.submit();
assert.deepEqual(calls[1],['/api/projects/p/segments/s/rollback',
 {stage:'分镜',version:4,note:message,confirm:true}]);
assert.deepEqual(opened,[['p','overview','s','h','reviews']]);
assert.match(messages.at(-1),/已回退到分镜/);
""")

    def test_pending_rollback_explains_next_step_without_auto_start(self):
        self.dashboard(r"""
p.automation_enabled=false;p.paused=true;
p.events.push({kind:'rollback_requested',state:'pending',payload:JSON.stringify({segment_id:'s',version:4})});
assert.match(ctx.segmentStatus(p,s),/已回退到视频，等待继续项目、开启自动制作/);
assert.doesNotMatch(ctx.segmentStatus(p,{...s,version:5}),/已回退/);
p.jobs.push({segment_id:'s',kind:'video_retake',state:'unknown'});
ctx.rollback('s','首帧');
assert.match(dialog.html,/确认后才回退/);
assert.match(dialog.html,/继续项目、开启自动制作/);
vm.runInContext('navigationEpoch++',ctx);
await dialog.submit();
assert.deepEqual(calls,[]);
""")

    def test_segment_switches_are_independent_and_never_resume_the_project(self):
        self.dashboard(r"""
Object.assign(p,{version:66,paused:true,automation_enabled:false});
s.paused=0;
p.segments.push({...s,id:'t',position:4,paused:1});
for(const render of [ctx.segmentCard,ctx.segmentHeaderHTML]){
 const html=render(p,s);
 assert.match(html,/暂停本段/);
 assert.match(render(p,p.segments[1]),/继续本段/);
 assert.doesNotMatch(html,/只制作|全部恢复/);
 for(const guard of [{legacy:true},{single_run:{}},{version:undefined}])
  assert.doesNotMatch(render({...p,...guard},s),/data-toggle-segment|data-cut-segment/);
}
assert.match(ctx.segmentScopeHTML(p),/允许制作第 3 段[\s\S]*继续项目、开启自动制作/);
const changes=[];
ctx.api=async(path,data)=>{
 if(!data){assert.equal(path,'/api/projects/p'); return p}
 changes.push([path,JSON.parse(JSON.stringify(data))]);
 s.paused=data.action==='pause'?1:0;
 p.version++;
};
ctx.renderProject=()=>{};
await ctx.toggleSegment('s');
assert.match(ctx.segmentScopeHTML(p),/全部段落已暂停/);
p.jobs.push({segment_id:s.id,script_id:s.script_id,segment_version:s.version,state:'submitted',kind:'video'});
assert.match(ctx.segmentStatus(p,s),/本段已暂停.*视频已提交/);
assert.match(ctx.rollbackWait(p,s),/继续本段、继续项目、开启自动制作/);
await ctx.toggleSegment('s');
assert.equal(dialog,undefined);
assert.deepEqual(changes,[
 ['/api/projects/p/segment-control',{action:'pause',segment_id:'s',version:66}],
 ['/api/projects/p/segment-control',{action:'resume',segment_id:'s',version:67}]]);
assert(p.paused&&!p.automation_enabled&&p.segments[1].paused);
s.paused=1;p.paused=false;p.automation_enabled=true;
await ctx.toggleSegment('s');
assert.equal(changes.length,2);
assert.match(dialog.html,/首拍并计费/);
assert.doesNotMatch(dialog.html,/<开场>/);
await dialog.submit();
assert.equal(changes.length,3);
assert.equal(changes[2][1].action,'resume');
""")

    def test_cut_selection_orders_only_current_ready_segments_and_preserves_paused_work(self):
        self.dashboard(r"""
Object.assign(p,{version:66,paused:true,automation_enabled:false});
Object.assign(s,{paused:1,cut_ready:true});
const first={...s,id:'a',position:1,paused:0},gap={...s,id:'gap',position:2,cut_ready:false,cut_reason:'缺少<视频>'};
p.segments=[first,gap,s];
assert.match(ctx.segmentCard(p,gap),/缺少&lt;视频&gt;/);
assert.match(ctx.segmentControls(p,gap),/disabled/);
assert.doesNotMatch(ctx.segmentControls(p,s),/disabled/);
const check=id=>({dataset:{cutSegment:id},checked:true});
const one=check('a'),two=check('gap'),three=check('s');
ctx.wireSegmentControls({querySelectorAll:sel=>sel==='[data-cut-segment]'?[one,two,three]:[]});
three.onchange();two.onchange();one.onchange();
assert(!two.checked);
assert.match(ctx.cutBar(p),/已选第 1、3 段[\s\S]*剪片（2）/);
assert.match(ctx.segmentBoardHTML(p),/剪片（2）/);
assert.match(ctx.segmentHeaderHTML(p,s),/剪片（2）/);
assert.deepEqual(Array.from(ctx.selectedForCut({...p,segments:[...p.segments].reverse()}),s=>s.id),['a','s']);
vm.runInContext("segmentMode='board'",ctx);
assert.match(ctx.segmentBoardHTML(p),/data-cut-segment="s"[^>]*checked/);
const submit=node('submit'),player=node('video');
node('#modal-body').querySelector=sel=>sel==='video'?player:submit;
const result={id:'cut',url:'/api/projects/p/segment-cut/cut',filename:'cut.mp4',segments:[1,3],duration:9};
const save=ctx.api;
ctx.api=async(...args)=>{await save(...args);return result};
ctx.makeSegmentCut(p);
assert.equal(calls.length,0);
assert.match(dialog.html,/第 1、3 段/);
await dialog.submit();
assert.deepEqual(calls,[['/api/projects/p/segment-cut',{segment_ids:['a','s'],version:66}]]);
assert.match(dialog.html,/最近一次剪片[\s\S]*仅供试看[\s\S]*download="cut.mp4"/);
assert.equal(p.segment_cut,result);
assert(p.paused&&s.paused&&!p.automation_enabled&&!first.paused);
first.version++;
assert.match(ctx.cutBar(p),/剪片（1）/);
s.cut_ready=false;
assert.match(ctx.cutBar(p),/data-make-cut disabled/);
s.cut_ready=true;
assert.equal(ctx.selectedForCut(p).length,0);
ctx.makeSegmentCut(p);
assert.equal(calls.length,1);
""")
