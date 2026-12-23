"""Exercise the real dashboard functions with a previous failed frame and a new review."""
import shutil
import subprocess
import unittest

from frontend_source import dashboard_source


@unittest.skipUnless(shutil.which('node'), 'Node.js is required to exercise the dashboard')
class RepairUI(unittest.TestCase):
    def test_current_work_has_priority_over_the_previous_verdict(self):
        script = r"""
const vm=require('node:vm'),assert=require('node:assert/strict');
const summary={textContent:'本段受阻，查看原因'},issue={},stage={};
const warning={open:true,querySelector:()=>summary};
const nodes={'#view':{querySelector:()=>null},'#segment-warning':warning,'#segment-issue':issue,'#segment-stage':stage};
const ctx=vm.createContext({document:{querySelector:id=>nodes[id],querySelectorAll:()=>[]}});
vm.runInContext(require('fs').readFileSync(0,'utf8'),ctx);
const s={id:'s',script_id:'v',version:1,position:1,title:'白板',start:0,end:6,stage:'首帧',status:'blocked',
         issue:'白板太低 <img>',chapter:1};
const shot={segment_id:'s',id:'a',engine_id:'R001',title:'抬头'},other={...shot,id:'b',engine_id:'R002'};
const review={shot_id:'a',segment_id:'s',stage:'首帧',segment_version:1,script_id:'v',verdict:'fail',evidence:s.issue};
const p={segments:[s],jobs:[],shots:[shot,other],events:[],assets:[],reviews:[review],
         visual_requests:[{state:'failed',request:{shot_id:'a',segment_id:'s',script_id:'v',version:1}}]};
assert.match(ctx.shotStatus(p,shot),/审查未通过/);
assert.match(ctx.segmentHeaderHTML(p,s),/本段受阻/);
s.repair_shot_id='a';
p.jobs.push({kind:'art',state:'failed',segment_id:'s',segment_version:1,script_id:'v',shot_id:'a'});
for(const status of ['阻断问题修复中','新候选图复审中','等待新图复审','正在复审']){
 s.repair_status=status;
 p.progress={waiting:'有段落受阻，请查看卡片中的原因',jobs:[]};
 const progress=ctx.boardProgress(p);
 assert.ok(progress.includes('段落 01 · R001 · '+status));
 assert.match(progress,/上次审查/);
 assert.doesNotMatch(progress,/有段落受阻|等待修复|最近审查/);
 assert.equal(ctx.segmentStatus(p,s),status);
 assert.equal(ctx.shotStatus(p,shot),status);
 assert.notEqual(ctx.shotStatus(p,other),status);
 for(const html of [ctx.segmentCard(p,s),ctx.segmentCard(p,s,true),ctx.chapterGroup(p,[s]),ctx.segmentHeaderHTML(p,s)]){
  assert.ok(html.includes(status));
  assert.match(html,/上次未通过原因/);
  assert.match(html,/白板太低 &lt;img&gt;/);
  assert.doesNotMatch(html,/本段受阻|段异常|审查未通过|segment-state bad|图片观察失败/);
 }
}
ctx.refreshSegment(p,s.id);
assert.equal(warning.open,false);
assert.equal(summary.textContent,'上次未通过原因');
assert.equal(issue.textContent,s.issue);
assert.equal(stage.textContent,'首帧 · 正在复审');
warning.open=true;
ctx.refreshSegment(p,s.id);
assert.equal(warning.open,true); // Preserve explicit user expansion during a poll.
assert.match(ctx.detailReviews(p,s,shot),/未通过/);
p.visual_requests.push({state:'failed',request:{shot_id:'b',segment_id:'s',script_id:'v',version:1}});
assert.match(ctx.segmentStatus(p,s),/图片观察失败 1 个/);
p.jobs[0].state='unknown';
assert.match(ctx.shotStatus(p,shot),/状态不明/);
assert.match(ctx.segmentStatus(p,s),/状态待核实/);
assert.doesNotMatch(ctx.segmentStatus(p,{...s,paused:1}),/正在复审/);
warning.open=false;
delete s.repair_status;
ctx.refreshSegment(p,s.id);
assert.equal(warning.open,true);
assert.match(summary.textContent,/本段受阻/);
// The first-frame review is intentionally bound to the previous stage's version.
Object.assign(s,{version:2,stage:'视频',status:'pending',issue:'',media:{passed_images:1}});
p.assets=[{kind:'image',shot_id:'a',segment_id:'s',segment_version:1,effective_version:2,script_id:'v',
 current:true,usable:true,bound:true,state:'candidate',plan_id:'plan',candidate_id:'replacement',file_present:true}];
p.frame_candidates=[{shot_id:'a',plan_id:'plan',candidate_id:'replacement',current_binding:true,file_present:true,sha256:'verified'}];
p.reviews.unshift({...review,verdict:'pass',visual_evidence:{image_sha256:'verified'}});
assert.equal(ctx.shotStatus(p,shot),'首帧复审通过');
p.frame_candidates[0].sha256='different';
assert.equal(ctx.shotStatus(p,shot),'首帧已登记 · 待检查');
p.frame_candidates[0].sha256='verified';
p.frame_candidates[0].current_binding=false;
assert.equal(ctx.shotStatus(p,shot),'首帧已登记 · 待检查');
"""
        subprocess.run(['node', '-e', script], input=dashboard_source(), text=True, check=True)
