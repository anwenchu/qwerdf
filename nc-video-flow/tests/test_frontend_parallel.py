"""Check project concurrency controls and per-segment activity in the real dashboard scripts."""
import json
import shutil
import subprocess
import unittest

from frontend_source import dashboard_scripts


@unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute dashboard code')
class ParallelDashboardTests(unittest.TestCase):
    def dashboard(self, checks):
        script = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
const nodes={},node=id=>nodes[id]??={value:'',dataset:{},querySelector:node,querySelectorAll:()=>[],focus(){}};
const ctx=vm.createContext({document:{querySelector:node,querySelectorAll:()=>[]}});
for(const [name,source] of JSON.parse(require('node:fs').readFileSync(0,'utf8')))
 vm.runInContext(source,ctx,{filename:name});
const p={id:'p1',name:'<测试>',state:'制作中',events:[],jobs:[],shots:[],assets:[],
 segments:[1,2,3,4].map(position=>({id:'s'+position,title:'<标题>',position,stage:'首帧',paused:position===4})),
 segment_concurrency:3,parallel:{phase:'parallel',active:['s2','s1'],waiting:['s3','s4'],limit:3,reason:'<等待>'},
 video_model:'video-a',video_resolution:'720p',codex_model:'gpt-default'};
ctx.snapshot=p;
vm.runInContext(`project=snapshot;appConfig={
 default_segment_concurrency:3,max_segment_concurrency:6,
 codex_models:['gpt-default'],default_codex_model:'gpt-default',
 video_models:['video-a'],default_video_model:'video-a',
 video_resolutions:['720p'],default_video_resolution:'720p',duration_modes:['dynamic','fixed']}`,ctx);
let form,save;
const writes=[],opens=[],toasts=[],field=node('#segment-concurrency');
ctx.showModal=(html,handler)=>{node('#modal').open=true;form=html;save=handler};
ctx.api=async(path,body)=>{writes.push([path,JSON.parse(JSON.stringify(body))]);return {ok:true,id:'p2'}};
ctx.openProject=async(...args)=>opens.push(args);
ctx.toast=text=>toasts.push(text);
(async()=>{
""" + checks + r"""
})().catch(err=>{console.error(err);process.exitCode=1});
"""
        result = subprocess.run(['node', '-e', script], input=json.dumps(dashboard_scripts()),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_creation_uses_configured_default_and_preserves_timing(self):
        self.dashboard(r"""
ctx.newProject();
const choices=form.match(/<select id="segment-concurrency".*?<\/select>/s)[0];
assert.equal((choices.match(/<option /g)||[]).length,6);
assert.match(choices,/value="1">1 段 · 顺序制作/);
assert.match(choices,/value="3" selected>3 段 · 默认/);
node('#duration-mode').value='fixed';
node('#duration').value='10';
field.value='5';
await save();
assert.equal(writes[0][0],'/api/projects');
assert.equal(writes[0][1].segment_concurrency,5);
assert.equal(writes[0][1].api_seconds,'10');
assert.deepEqual(opens,[['p2','script']]);
""")

    def test_live_change_including_paused_project(self):
        self.dashboard(r"""
p.paused=true;
assert.match(ctx.projectHeaderHTML(p),/data-edit-concurrency.*3 段/);
ctx.showConcurrencySettings(p);
assert.match(form,/&lt;测试&gt;/);
assert.match(form,/下一轮调度/);
assert.match(form,/value="3" selected/);
for(const invalid of ['', '0','1.5','7']){
 field.value=invalid;
 await assert.rejects(save,/段落并发数/);
}
field.value='3';
await save();
field.value='1';
await ctx.refresh();
assert.equal(writes.length,0);
await save();
assert.deepEqual(writes,[['/api/projects/p1/segment-concurrency',{segment_concurrency:1,expected:3}]]);
assert.deepEqual(opens,[['p1']]);
assert.match(toasts[0],/下一轮调度生效/);
assert.match(ctx.activityText({kind:'segment_concurrency_changed',payload:'{"segment_concurrency":1}'},p),/1 段/);
assert.match(ctx.activityText({kind:'parallel_batch',payload:'{"segment_ids":["s1","s2"]}'},p),/安排 2 段进入并行队列/);
assert.match(ctx.activityText({kind:'boundary_review',payload:'{"left":"s1","right":"s2"}'},p),/拍前跨段设计审查 · 第 1 段 → 第 2 段/);
const pair={previous:{engine_id:'S1'},current:{engine_id:'S2'}};
assert.match(ctx.activityText({kind:'action_match',payload:JSON.stringify({pair})},p),/接动作核对 · S1 末帧 → S2 首帧/);
""")

    def test_conflicts_leave_the_edit_open_and_stale_callbacks_do_nothing(self):
        self.dashboard(r"""
for(const extra of [{legacy:true},{single_run:{terminal:false}},{segment_concurrency:undefined}]){
 const restricted={...p,...extra};
 assert.doesNotMatch(ctx.projectHeaderHTML(restricted),/data-edit-concurrency/);
 assert.equal(ctx.parallelStatusHTML(restricted),'');
 ctx.showConcurrencySettings(restricted);
 assert.equal(form,undefined);
}
ctx.showConcurrencySettings(p);
field.value='6';
let attempts=0;
ctx.api=async()=>{attempts++;throw Object.assign(Error('并发数已更改'),{status:409})};
await assert.rejects(save,/并发数已更改/);
assert.equal(field.value,'6');
vm.runInContext('navigationEpoch++',ctx);
await save();
assert.equal(attempts,1);
assert.deepEqual(opens,[]);
assert.deepEqual(toasts,[]);
""")

    def test_overview_distinguishes_preparation_waiting_paused_and_inflight_work(self):
        self.dashboard(r"""
const html=ctx.parallelStatusHTML(p);
assert.match(html,/2 段进行中 · 上限 3 段/);
assert.match(html,/进行中.*data-locate-segment="s1".*data-locate-segment="s2".*等待中.*data-locate-segment="s3"/s);
assert.doesNotMatch(html,/data-locate-segment="s4"|<标题>|<等待>/);
assert.match(html,/&lt;标题&gt;/);
assert.match(html,/&lt;等待&gt;/);
assert.match(ctx.segmentStatus(p,p.segments[0]),/本段制作中/);
assert.match(ctx.segmentStatus(p,p.segments[2]),/等待调度/);
assert.equal(ctx.segmentStatus(p,p.segments[3]),'本段已暂停');
assert.match(ctx.parallelStatusHTML({...p,segment_concurrency:1}),/现有任务继续执行/);
assert.match(ctx.parallelStatusHTML({...p,segment_concurrency:2}),/已达并发上限/);
assert.match(ctx.parallelStatusHTML({...p,paused:true}),/项目已暂停/);
assert.match(ctx.parallelStatusHTML({...p,automation_enabled:false}),/自动制作已关闭/);
p.parallel={active:[],waiting:['s1','s2'],phase:'preparing',reason:'需要全片计划'};
assert.match(ctx.parallelStatusHTML(p),/全片准备中.*需要全片计划/s);
p.parallel.phase='exclusive';
assert.match(ctx.parallelStatusHTML(p),/统一处理全片任务/);
p.segments=Array.from({length:8},(_,i)=>({id:'w'+i,position:i+1,title:'<待制作>',stage:'视频'}));
p.parallel.waiting=p.segments.map(s=>s.id);
const queue=ctx.parallelStatusHTML(p);
assert.match(queue,/另有 2 段.*<option value="w7">第 8 段 · 视频 · &lt;待制作&gt;/s);
""")

    def test_simultaneous_codex_jobs_have_independent_log_links(self):
        self.dashboard(r"""
p.jobs=['running','queued','completed'].map((state,i)=>({id:'j'+i,kind:'codex',state,segment_id:'s'+(i+1)}));
p.progress={jobs:p.jobs};
const html=ctx.codexJobsHTML(p,p.jobs[0]);
assert.match(html,/当前 Codex 任务.*2 项/s);
assert.match(html,/data-codex-log="j0".*第 01 段.*data-codex-log="j1".*第 02 段/s);
assert.equal((html.match(/data-codex-log=/g)||[]).length,3);
assert.match(ctx.boardProgress(p),/段落 01 · Codex · 进行中.*段落 02 · Codex · 排队中/s);
""")

    def test_boundary_review_shows_unresolved_cuts_with_links_and_prioritizes_blocks(self):
        self.dashboard(r"""
p.parallel.edges=['reviewed','pending','waiting','paused','blocked'].map((state,i)=>({
 left:'s'+(i+1),right:'s'+(i+2),left_position:i+1,right_position:i+2,state,reason:'<'+state+'>'
}));
const html=ctx.parallelStatusHTML(p);
assert.match(html,/跨段设计审查（拍前） · 已复核 1\/5 处/);
assert.match(html,/1 处受阻.*1 处待复核.*1 处已暂停.*1 处等待中/s);
assert.match(html,/data-locate-segment="s5">第 5 段.*data-locate-segment="s6">第 6 段/s);
assert.match(html,/&lt;blocked&gt;.*&lt;pending&gt;.*&lt;waiting&gt;/s);
assert.doesNotMatch(html,/&lt;reviewed&gt;|<blocked>|<pending>/);
assert.equal(p.parallel.edges[0].state,'reviewed');
p.parallel.edges.length=1;
const accepted=ctx.parallelStatusHTML(p);
assert.match(accepted,/已复核 1\/1 处/);
assert.doesNotMatch(accepted,/<details/);
""")

    def test_approved_design_stays_approved_while_action_match_waits_for_returned_take(self):
        self.dashboard(r"""
const cut={left:'s1',right:'s2',left_position:1,right_position:2,state:'reviewed',reason:''};
const match={from_shot:'S01',to_shot:'S02',state:'waiting',reason:'等待前镜 S01 的同版原片'};
p.parallel.edges=[{...cut,action_match:match},{...cut,left:'s2',right:'s3',action_match:null}];
const waiting=ctx.parallelStatusHTML(p);
assert.match(waiting,/跨段设计审查（拍前） · 已复核 2\/2 处/);
assert.match(waiting,/接动作核对（回片后） · 已核对 0\/1 处/);
assert.match(waiting,/1 处等待素材/);
assert.match(waiting,/无需等待原片.*两镜回片后还要审查声画衔接/s);
assert.match(waiting,/S01 末帧 → S02 首帧.*等待前镜 S01 的同版原片/s);
assert.doesNotMatch(waiting,/受阻|失败|未通过|badge bad|badge warn/);
match.state='pending';match.reason='<核对方向>';
assert.match(ctx.parallelStatusHTML(p),/待核对.*&lt;核对方向&gt;/s);
match.state='recorded';match.reason='';
const recorded=ctx.parallelStatusHTML(p);
assert.match(recorded,/已核对 1\/1 处.*已核对.*S01 末帧 → S02 首帧/s);
assert.doesNotMatch(recorded,/原片通过|成片通过|视频已生成/);
match.state='stale';
assert.match(ctx.parallelStatusHTML(p),/已核对 0\/1 处.*需重新核对/s);
""")

    def test_first_shoot_schedule_keeps_independent_shots_ready_and_links_to_details(self):
        self.dashboard(r"""
p.reviews=[];
const segment=p.segments[0];segment.stage='视频';segment.version=2;segment.script_id='v';
p.parallel.video_shots=['ready','waiting','inflight','design','match','blocked','done'].map((state,i)=>({
 state,position:1,segment_id:'s1',shot_id:'h'+i,engine_id:'S'+i,previous:i===1?'S0':i===4?'S3':null,reason:'<依据>'
}));
p.shots=p.parallel.video_shots.map(item=>({id:item.shot_id,segment_id:item.segment_id,engine_id:item.engine_id}));
const html=ctx.parallelStatusHTML(p);
for(const label of ['就绪 · 待预检','等待前镜','排队或在途','待拍前设计审查','待核对接动作','受阻','已有原片']){
 assert(html.includes(label+' 1 镜'),label);
}
assert.match(html,/独立镜通过预检后可并行首拍/);
assert.match(html,/data-open-shot="h1" data-segment="s1".*S1（等 S0）/s);
assert.match(html,/&lt;依据&gt;/);
assert.doesNotMatch(html,/<依据>|预检通过|首拍已提交/);
const [,shotId,segmentId]=html.match(/data-open-shot="(h1)" data-segment="([^"]+)"/);
const button={dataset:{openShot:shotId,segment:segmentId}};
ctx.document.querySelectorAll=sel=>sel==='[data-open-shot]'?[button]:[];
ctx.openSegment=(...args)=>opens.push(args);
ctx.wireSegmentCards(p);
button.onclick();
assert.deepEqual(opens,[['s1','h1']]);
const [ready,waiting,inflight,design,match]=p.shots;
assert.match(ctx.shotStatus(p,ready),/就绪 · 待预检/);
assert.match(ctx.shotStatus(p,design),/待拍前设计审查/);
assert.match(ctx.shotStatus(p,match),/待核对 S3 末帧与本镜首帧/);
assert.match(ctx.shotStatus(p,inflight),/在途/);
p.release_review={failed:['S1']};
assert.match(ctx.activeShotStatus(p,waiting),/等待前镜 S0.*&lt;依据&gt;/);
p.parallel.video_shots[1].reason='等待前镜 S0 的同版原片';
assert.equal(ctx.activeShotStatus(p,waiting),'等待前镜 S0 的同版原片');
assert.doesNotMatch(ctx.activeShotStatus(p,waiting),/失败|未通过/);
const gallery=ctx.shotGallery(p,segment,[waiting]);
assert.match(gallery,/tile-state neutral.*等待前镜 S0/s);
assert.doesNotMatch(gallery,/tile-state bad|失败|未通过/);
p.jobs.push({kind:'video',shot_id:'h2',segment_id:'s1',script_id:'v',segment_version:2,state:'running'});
assert.match(ctx.shotStatus(p,inflight),/视频生成中/);
p.jobs[0].state='failed';
assert.match(ctx.shotStatus(p,inflight),/失败/);
assert.deepEqual(writes,[]);
""")

    def test_review_details_stay_open_on_refresh_only_for_the_same_project(self):
        self.dashboard(r"""
const view=node('#view'),fold={open:true},list={closest:()=>fold,scrollTop:51};
view.className='workbench';
view.dataset.project=p.id;
view.querySelector=selector=>selector.startsWith('.parallel-review')?list:null;
const saved=ctx.readBoardState();
fold.open=false;
list.scrollTop=0;
ctx.restoreBoardState({...p,id:'other'},saved);
assert(!fold.open);
assert.equal(list.scrollTop,0);
ctx.restoreBoardState(p,saved);
assert(fold.open);
assert.equal(list.scrollTop,51);
""")

    def test_waiting_dependency_receipt_is_neutral_even_without_provider_jobs(self):
        self.dashboard(r"""
const job={kind:'codex',id:'j',script_id:'v',state:'completed',detail:'待 S01 回片'};
const receipt={kind:'codex_result',id:'result-j',state:'waiting_dependency',payload:'{"reason":"待 S01 回片"}'};
p.jobs=[job];p.events=[receipt];p.script_id='v';
assert.match(ctx.activityText(receipt,p),/等待前镜素材/);
assert.equal(ctx.runStatus(p,job).label,'等待前镜素材');
assert.equal(ctx.runStatus(p,job).tone,'neutral');
assert.match(ctx.runProgress(p),/等待前镜素材.*待 S01 回片/);
assert.doesNotMatch(ctx.runProgress(p),/失败|阻断|waiting_dependency|run-progress issue/);
""")
