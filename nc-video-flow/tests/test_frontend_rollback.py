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
