"""Exercise project-specific model settings in the actual dashboard scripts."""
import json
import shutil
import subprocess
import unittest

from frontend_source import dashboard_scripts


@unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute dashboard code')
class ProjectModelDashboardTests(unittest.TestCase):
    def dashboard(self, checks):
        script = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
const nodes={},node=id=>nodes[id]??={value:'',dataset:{},querySelector:node,focus(){}};
const ctx=vm.createContext({document:{querySelector:node}});
for(const [name,source] of JSON.parse(require('node:fs').readFileSync(0,'utf8')))
 vm.runInContext(source,ctx,{filename:name});
const p={id:'p1',name:'<测试>',state:'制作中',jobs:[{kind:'codex',state:'running'}],
 segments:[],shots:[],video_model:'video-a',video_resolution:'720p',codex_model:'gpt-default',codex_model_override:null};
ctx.snapshot=p;
vm.runInContext(`project=snapshot;appConfig={
 codex_capabilities:{'gpt-b':{efforts:['high','max'],speeds:['standard','fast']}},codex_models:['gpt-default','gpt-b'],default_codex_model:'gpt-default',
 video_models:['video-a','video-b'],default_video_model:'video-a',
 video_resolutions:['720p','1080p'],default_video_resolution:'720p',duration_modes:['dynamic','fixed']}`,ctx);
let form,save;
const writes=[],opens=[],toasts=[];
ctx.showModal=(html,handler)=>{node('#modal').open=true;form=html;save=handler};
ctx.api=async(path,body)=>{writes.push([path,JSON.parse(JSON.stringify(body))]);return {ok:true,id:'p2'}};
ctx.openProject=async(...args)=>opens.push(args);
ctx.toast=text=>toasts.push(text);
const gpt=node('#codex-model'),video=node('#settings-model'),resolution=node('#settings-resolution');
video.value=p.video_model;resolution.value=p.video_resolution;
(async()=>{
""" + checks + r"""
})().catch(err=>{console.error(err);process.exitCode=1});
"""
        result = subprocess.run(['node', '-e', script], input=json.dumps(dashboard_scripts()),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_creation_custom_and_default(self):
        self.dashboard(r"""
ctx.newProject();
assert.match(form,/option value="" selected>gpt-default · 跟随默认/);
assert.match(form,/option value="gpt-b"/);
assert.match(form,/查询 Grok 账号模型/);
node('#duration-mode').value='dynamic';
node('#video-model').value='video-b';
node('#video-resolution').value='1080p';
gpt.value='@custom';node('#codex-custom').value=' gpt-new.custom ';
await ctx.refreshHomeConfig();
assert.equal(writes.length,0);
await save();
assert.equal(writes[0][0],'/api/projects');
assert.equal(writes[0][1].codex_model,'gpt-new.custom');
assert.equal(writes[0][1].video_model,'video-b');
assert.equal(writes[0][1].video_resolution,'1080p');
assert(!('budget' in writes[0][1]));
assert.doesNotMatch(form,/预算|报价|估价/);
assert.deepEqual(opens,[['p2','script']]);
node('#codex-default').onclick();
await save();
assert.equal(writes[1][1].codex_model,'');
""")

    def test_seedance_settings_follow_provider_limits_and_ignore_stale_grok_lookup(self):
        self.dashboard(r"""
const grok='grok-imagine-video-1.5-lite',seed='doubao-seedance-2-0-260128',fast='doubao-seedance-2-0-fast-260128';
const all=['480p','720p','1080p'];
Object.assign(vm.runInContext('appConfig',ctx),{
 video_models:[grok,seed,fast],default_video_model:grok,video_resolutions:all,
 video_model_resolutions:{[grok]:all,[seed]:all,[fast]:all.slice(0,2)},
 video_model_min_seconds:{[grok]:1,[seed]:4,[fast]:4},
 video_model_keys:{[grok]:true,[seed]:false,[fast]:false}
});
const model=node('#video-model'),quality=node('#video-resolution'),check=node('#model-check'),note=node('#model-check-result');
model.value=grok;quality.value='1080p';
ctx.newProject();
assert.match(form,/Grok 1.5 Lite/);
assert.match(form,/Seedance 2.0 Fast/);
assert.equal(check.hidden,false);
const post=ctx.api;
let resolve;
ctx.api=path=>{assert.equal(path,'/api/model-availability');return new Promise(r=>{resolve=r})};
const checking=check.onclick();
model.value=fast;model.onchange();
assert.match(quality.innerHTML,/value="720p" selected/);
assert.doesNotMatch(quality.innerHTML,/1080p/);
assert.equal(check.hidden,true);
assert.equal(node('#duration').min,4);
resolve({models:{[grok]:true}});
await checking;
assert.match(note.textContent,/ARK_API_KEY.*未配置/);
assert.match(note.textContent,/至少 4 秒/);
ctx.api=post;
quality.value='720p';node('#duration-mode').value='dynamic';
await save();
assert.equal(writes[0][1].video_model,fast);
assert.equal(writes[0][1].video_resolution,'720p');
model.value=grok;model.onchange();
assert.equal(node('#duration').min,1);
assert.equal(check.hidden,false);
video.value=grok;resolution.value='1080p';
ctx.showVideoSettings({...p,video_model:grok,video_resolution:'1080p'});
assert.match(form,/原服务商处理/);
video.value=fast;video.onchange();
assert.doesNotMatch(resolution.innerHTML,/1080p/);
await assert.rejects(save,/分辨率/);
resolution.value='720p';
await save();
assert.deepEqual(writes[1],['/api/projects/p1/model-settings',{video_model:fast,video_resolution:'720p',
 expected:{codex_effort:'',codex_speed:'standard',codex_model:'',video_model:grok,video_resolution:'1080p'}}]);
assert.equal(ctx.takeLabel({take_info:{model:grok,resolution:'1080p'}}),'Grok 1.5 Lite · 1080p');
assert.equal(ctx.takeLabel({take_info:{model:seed,resolution:'720p'}}),'Seedance 2.0 · 720p');
""")

    def test_new_project_performance_options_and_default_reset(self):
        self.dashboard(r"""
ctx.newProject();
assert.match(form,/select id="codex-effort"/);
assert.match(form,/select id="codex-speed"/);
node('#duration-mode').value='dynamic';
gpt.value='gpt-b';gpt.onchange();
node('#codex-effort').value='max';
node('#codex-speed').value='fast';node('#codex-speed').onchange();
assert.match(node('#codex-model-note').textContent,/加速可能增加用量/);
await save();
assert.equal(writes[0][1].codex_effort,'max');
assert.equal(writes[0][1].codex_speed,'fast');
node('#codex-default').onclick();
await save();
assert.equal(writes[1][1].codex_effort,'');
assert.equal(writes[1][1].codex_speed,'standard');
""")

    def test_live_change_is_atomic_and_modal_survives_refresh(self):
        self.dashboard(r"""
for(const paused of [false,true]){
 const html=ctx.projectHeaderHTML({...p,paused});
 assert.match(html,/gpt-default · 默认/);
 assert.match(html,/video-a · 720p/);
 assert.match(html,/id="video-settings"[^>]*>.*GPT 与视频模型/);
 assert.doesNotMatch(html,/id="video-settings"[^>]*(disabled|hidden)/);
}
ctx.showVideoSettings(p);
assert.match(form,/下一次调用生效/);
assert.match(form,/不会自动重拍/);
assert.match(form,/&lt;测试&gt;/);
await save();
assert.equal(writes.length,0);
gpt.value='bad model';
await assert.rejects(save,/GPT 模型 ID/);
assert.equal(writes.length,0);
gpt.value='gpt-b';gpt.onchange();
assert.match(node('#codex-speed').innerHTML,/快速/);
assert.doesNotMatch(node('#codex-effort').innerHTML,/ultra/);
node('#codex-effort').value='max';node('#codex-speed').value='fast';video.value='video-b';resolution.value='1080p';
await ctx.refresh();
assert.equal(writes.length,0);
await save();
assert.deepEqual(writes,[['/api/projects/p1/model-settings',{
 codex_model:'gpt-b',codex_effort:'max',codex_speed:'fast',video_model:'video-b',video_resolution:'1080p',
 expected:{codex_effort:'',codex_speed:'standard',codex_model:'',video_model:'video-a',video_resolution:'720p'}
}]]);
assert.deepEqual(opens,[['p1']]);
assert.match(toasts[0],/下次调用生效/);
assert.match(ctx.activityText({kind:'codex_model_changed',payload:'{"model":"gpt-b"}'},p),/gpt-b/);
const pending=ctx.projectHeaderHTML({...p,events:[{kind:'video_settings_next',state:'pending'}]});
assert.match(pending,/正在提交的请求沿用原设置/);
""")

    def test_conflicting_edit_does_not_switch_projects_or_discard_input(self):
        self.dashboard(r"""
ctx.showVideoSettings(p);
resolution.value='1080p';
ctx.api=async(path,body)=>{
 assert.deepEqual(JSON.parse(JSON.stringify(body)),{video_resolution:'1080p',
  expected:{codex_effort:'',codex_speed:'standard',codex_model:'',video_model:'video-a',video_resolution:'720p'}});
 throw Object.assign(Error('项目模型已在其他窗口修改'),{status:409});
};
await assert.rejects(save,/已在其他窗口修改/);
assert.deepEqual(opens,[]);
assert.deepEqual(toasts,[]);
assert.equal(resolution.value,'1080p');
vm.runInContext('navigationEpoch++',ctx);
await save();
assert.deepEqual(opens,[]);
""")

    def test_changes_are_scoped_and_respect_single_run(self):
        self.dashboard(r"""
const override={...p,codex_model:'gpt-c',codex_model_override:'gpt-c'};
ctx.showVideoSettings(override);
assert.match(form,/option value="gpt-c" selected/);
gpt.value='gpt-c';
video.value='video-b';
await save();
assert.deepEqual(writes[0][1],{video_model:'video-b',
 expected:{codex_effort:'',codex_speed:'standard',codex_model:'gpt-c',video_model:'video-a',video_resolution:'720p'}});
ctx.showVideoSettings({...override,single_run:{max_submissions:1}});
assert.match(form,/id="settings-model" disabled/);
assert.match(form,/id="settings-resolution" disabled/);
assert.doesNotMatch(form,/id="codex-model"[^>]*disabled/);
node('#codex-default').onclick();
await save();
assert.deepEqual(writes[1][1],{codex_model:'',
 expected:{codex_effort:'',codex_speed:'standard',codex_model:'gpt-c',video_model:'video-a',video_resolution:'720p'}});
assert.match(ctx.projectHeaderHTML({...p,legacy:true}),/id="video-settings"[^>]*disabled/);
""")
