"""Exercise paper-cut, raw-clip and preview labels in the shipped dashboard."""
import json
import shutil
import subprocess
import unittest

from frontend_source import dashboard_scripts


@unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute dashboard code')
class CutTimingDashboardTests(unittest.TestCase):
    def run_dashboard(self, assertions):
        source = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
const nodes={},node=id=>nodes[id]??={value:'',dataset:{},querySelector:()=>null,querySelectorAll:()=>[],addEventListener(){},remove(){}};
node('#modal-body').querySelector=node;
const ctx=vm.createContext({document:{querySelector:node,querySelectorAll:()=>[]}});
for(const [name,source] of JSON.parse(require('node:fs').readFileSync(0,'utf8')))
 vm.runInContext(source,ctx,{filename:name});
""" + assertions
        result = subprocess.run(['node', '-e', source], input=json.dumps(dashboard_scripts()),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_duration_labels_require_corresponding_evidence(self):
        self.run_dashboard(r"""
const p={api_seconds:10,script_id:'v',duration:280,aspect:'9:16',video_resolution:'480p'};
assert.equal(ctx.projectTime(p),'原片 10 秒/条');
const s={id:'s1',position:1,title:'场面一',start:270,end:280,version:1,stage:'分镜',status:'pending'};
Object.assign(p,{shots:[],segments:[s],events:[],assets:[],jobs:[],reviews:[]});
assert.match(ctx.projectSpecs(p),/待分镜估时/);
assert.doesNotMatch(ctx.projectSpecs(p)+ctx.segmentBoardHTML(p)+ctx.segmentHeaderHTML(p,s),/280/);
p.paper_cut={script_id:'old',shot_count:4};
assert.doesNotMatch(ctx.projectSpecs(p),/280|4 镜/);
s.start=0;s.end=p.duration=12.3;
p.paper_cut.script_id='v';
assert.match(ctx.projectSpecs(p),/预剪 12.3 秒/);
assert.match(ctx.segmentTime(p,s),/预剪 0–12.3 秒/);
const paper=ctx.paperShotsHTML({...s,paper_shots:[{action:'亮出证件',cut:'切听者',seconds:2.25},{action:'<抬头>',cut:'落下',seconds:1.75}]});
assert.match(paper,/预剪 2.25–4 秒/);
assert.match(paper,/切听者/);
assert.doesNotMatch(paper,/<抬头>/);
const acting=ctx.paperShotsHTML({...s,paper_shots:[{seconds:4,action:'听懂了',cut:'门外',dialogue:[
 {speaker:'C02',delivery:'offscreen_in_scene',text:'你那屋，昨儿刚换的床单。',delivery_notes:'平声',caption_reveal:{word:'昨儿',after:0.9}}],
 performance:[{trigger:'听到昨儿',behavior:'<收住>'}],sound:{music:'门边退净',music_cue:{at:0.3,duration:1}}}]});
for(const note of ['画外','平声','听到昨儿','0.9 秒','门边退净','0.3 秒'])assert.ok(acting.includes(note),note);
assert.doesNotMatch(acting,/<收住>/);
assert.equal(ctx.paperShotsHTML(s),'');
const chapter=ctx.chapterGroup(p,[{...s,chapter:2,start:10}]);
assert.match(chapter,/本章预剪 2.3 秒/);
assert.match(chapter,/待登记原片计划/);
assert.doesNotMatch(chapter,/尚无分镜/);
p.shots=[{id:'h1',engine_id:'S001',segment_id:s.id}];
p.release_review={timeline_duration:12.29166667};
const specs=ctx.projectSpecs(p);
for(const expected of ['预剪 12.3 秒','预览 12.292 秒','1 个故事段','分镜 4 镜','原片计划 1 条'])
 assert(specs.includes(expected),expected);
assert.equal(ctx.shotCutText(p,{seconds:10,edit:{in:1.1,out:3.3}}),'原片 10 秒 · 预剪 1.1–3.3 秒 · 剪入 2.2 秒');
assert.match(ctx.shotCutText(p,{seconds:10,edit:{in:1}}),/待核对/);
p.api_seconds=null;
assert.equal(ctx.projectTime(p),'12.3 秒');
assert.equal(ctx.segmentTime(p,s),'0–12.3 秒');
""")

    def test_dynamic_creation_and_fixed_fallback(self):
        self.run_dashboard(r"""
vm.runInContext('appConfig={video_models:[],video_resolutions:[]}',ctx);
let submit,form;
const payloads=[];
ctx.showModal=(html,handler)=>{form=html;submit=handler};
ctx.api=async(path,body)=>{assert.equal(path,'/api/projects');payloads.push(body);return {id:'p'}};
ctx.openProject=async()=>{};
ctx.newProject();
assert.match(form,/value="dynamic" selected/);
assert.match(form,/id="fixed-duration" hidden/);
const mode=node('#duration-mode'),duration=node('#duration');
function select(value){
 mode.value=value;mode.onchange();
 assert.equal(node('#fixed-duration').hidden,value==='dynamic');
 assert.equal(duration.disabled,value==='dynamic');
}
(async()=>{
 select('dynamic');
 await assert.rejects(submit,/不支持动态时长/);
 assert.equal(payloads.length,0);
 vm.runInContext('appConfig.duration_modes=["dynamic","fixed"]',ctx);
 await submit();
 assert.equal(payloads[0].duration_mode,'dynamic');
 assert.equal(payloads[0].api_seconds,15);
 select('fixed');duration.value='7';await submit();
 assert.equal(payloads[1].duration_mode,undefined);
 assert.equal(payloads[1].api_seconds,'7');
 select('dynamic');await submit();
 assert.equal(payloads[2].api_seconds,15);
})().catch(err=>{console.error(err);process.exitCode=1});
""")

    def test_plans_are_distinct_from_registered_shots_and_existing_videos(self):
        self.run_dashboard(r"""
const s={id:'s',position:1,start:0,end:225,version:1,title:'追逐',stage:'分镜',status:'pending'};
const p={duration_mode:'dynamic',api_seconds:15,duration:225,script_id:'v',paper_cut:{script_id:'v',shot_count:64},
 segments:[s],assets:[],shots:[],reviews:[],jobs:[],events:[],aspect:'9:16',video_resolution:'720p'};
assert.match(ctx.projectTime(p),/动态时长 · 预剪 225 秒/);
assert.doesNotMatch(ctx.projectSpecs(p),/15 秒/);
assert.match(ctx.segmentBoardHTML(p),/待规划原片时长/);
const before=ctx.detailSignature(p,s);
const clips=Array.from({length:50},(_,i)=>({
 id:'R'+String(i+1).padStart(3,'0'),title:'<奔跑>',paper_range:'D001–D002',reason:'保留<停顿>',
 seconds:i%2?7:5,edit:{in:0,out:4.5}
}));
const totals={total_seconds:300,kept_seconds:225,count:50,estimated_cost:'9.50'};
const row={...totals,id:s.id,clips};
p.duration_plan={...totals,source:'plan',baseline_cost:'15.50',baseline_seconds:500,segments:[row]};
assert.notEqual(ctx.detailSignature(p,s),before);
assert.match(ctx.projectSpecs(p),/计划 50 条 · 原片分镜已登记 0 条 · 已有视频 0 条/);
const board=ctx.segmentBoardHTML(p);
for(const expected of ['原片计划 · 50 条','规划稿','每条 5–7 秒','计划生成 300 秒','剪入 225 秒','剪辑余量 75 秒',
 '原方案 500 秒','D001–D002','原片 7 秒','剪入 4.5 秒','片尾余量 2.5 秒','视频 0/50','&lt;停顿&gt;']){
 assert(board.includes(expected),expected);
}
assert.equal(board.match(/<b>R\d{3}<\/b>/g).length,50);
assert.doesNotMatch(board,/预计节省|首拍约|核价|\$/);
assert.doesNotMatch(board,/<奔跑>|<停顿>|15 秒\/条|待核对|视频 0\/0/);
assert.match(ctx.segmentHeaderHTML(p,s),/原片计划 50 条 · 300 秒/);
assert.match(ctx.shotsHTML(p,s,[],null),/尚未登记/);
ctx.snapshot={...p,id:'p',scripts:[]};
vm.runInContext('project=snapshot;openSegment("s")',ctx);
assert.match(node('#view').innerHTML,/data-tab="plan"/);
assert.match(node('#view').innerHTML,/本段原片计划[\s\S]*R050/);
for(const seconds of [0,2,4.5,16])assert.match(ctx.shotCutText(p,{seconds,edit:{in:0,out:1}}),/待核对/);
assert.match(ctx.shotCutText(p,{seconds:5}),/待核对/);
assert.match(ctx.shotCutText({...p,duration_mode:'fixed'},clips[0]),/待核对/);
p.duration_plan.source='storyboard';
p.segments.push({...s,id:'s2',position:2});
p.shots.push({id:'h1',engine_id:'S001',segment_id:s.id});
s.media={videos:1};
assert.match(ctx.projectSpecs(p),/已登记 1 条 · 已有视频 1 条/);
assert.match(ctx.durationPlanHTML(p),/按已登记分镜 · 1\/2 段/);
assert.doesNotMatch(ctx.durationPlanHTML(p),/预计节省|原方案/);
assert.doesNotMatch(ctx.durationPlanHTML(p),/核价|\$|NaN/);
""")
