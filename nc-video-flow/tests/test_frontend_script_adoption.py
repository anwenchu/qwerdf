"""Check the script reader and the explicit transition out of discussion."""
import json
import shutil
import subprocess
import unittest

from frontend_source import dashboard_scripts


@unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute dashboard code')
class ScriptAdoptionUITests(unittest.TestCase):
    def dashboard(self, assertions):
        setup = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
const scripts=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const ctx=vm.createContext({document:{querySelector:()=>({})}});
for(const [name,source] of scripts)vm.runInContext(source,ctx,{filename:name});
const old={id:'one',content:'初稿',state:'draft',created:'2026-12-01 01:00:00'};
const latest={...old,id:'two',content:'第二版 <img onerror=x>'};
const p={id:'pid',name:'试片',version:3,state:'讨论',automation_enabled:true,
 scripts:[old,latest],video_model:'video',video_resolution:'720p'};
const calls=[],opens=[],messages=[];
let dialog;
ctx.showModal=(html,submit)=>{dialog={html,submit}};
ctx.api=async (path,payload)=>{calls.push([path,JSON.parse(JSON.stringify(payload))])};
ctx.openProject=async (id,tab)=>opens.push([id,tab]);
ctx.toast=message=>messages.push(message);
(async()=>{
"""
        run = subprocess.run(['node', '-e', setup + assertions + """
})().catch(e=>{ console.error(e); process.exitCode=1 });
"""], input=json.dumps(dashboard_scripts()), capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_reader_prioritizes_current_draft_and_keeps_history_read_only(self):
        self.dashboard(r"""
const empty=ctx.scriptPane({...p,scripts:[]});
assert.match(empty,/剧本讨论/);
assert.match(empty,/粘贴或手写剧本/);
assert.doesNotMatch(empty,/adopt-script/);
assert.doesNotMatch(empty,/复制|请让 Codex/);
assert.match(ctx.scriptNextStep(p),/查看并采纳剧本/);
const reader=ctx.scriptPane(p);
assert.match(reader,/最新讨论稿/);
assert.match(reader,/&lt;img/);
assert.doesNotMatch(reader,/copy-project-info|<img/);
assert.equal(reader.match(/id="adopt-script"/g).length,1);
assert.doesNotMatch(reader,/初稿/);
assert.match(reader,/历史版本 \(1\)/);
const current={...old,state:'confirmed'};
const revision={...p,script_id:current.id,scripts:[current,{...latest,base_script:current.id},
 {...latest,id:'conflict',state:'conflict',content:'冲突版'}]};
const right=ctx.scriptPane(revision);
assert.match(right,/最新修订稿/);
assert.match(right,/第二版/);
assert.match(right,/历史版本 \(2\)/);
assert.doesNotMatch(right,/冲突版/);
for(const changes of [{state:'剧本确定',script_id:latest.id},{legacy:true},{single_run:{id:'r'}},
 {scripts:[{...old,state:'conflict'}]},{script_id:'prior'}]){
 const blocked={...p,...changes};
 assert.doesNotMatch(ctx.scriptPane(blocked),/adopt-script/);
 ctx.adoptScript(blocked);
 assert.equal(dialog,undefined);
}
""")

    def test_local_discussion_is_separate_from_adoption_and_untrusted_text_is_escaped(self):
        self.dashboard(r"""
const user='<script>test()</script>';
const room={running:null,turns:[{id:'t',message:user,reply:'<video autoplay>',draft_id:'two'}]};
const html=ctx.conversationHTML(p,room);
assert.match(html,/查看当前稿/);
assert.match(html,/&lt;script&gt;/);
assert.doesNotMatch(html,/<script>|<video |adopt-script/);
assert.match(ctx.conversationHTML(p,{...room,running:'t'}),/正在回复/);
assert.match(ctx.conversationHTML(p,{turns:[{message:user,error:'已停止'}]}),/重新编辑/);
assert.match(ctx.conversationHTML(p,{turns:[{message:user,reply:'ok',proposal:'旧基线'}]}),/查看建议稿/);
assert.equal(ctx.scriptBase(p).source_id,'two');
for(const lock of [{legacy:true},{single_run:{}}]){
 assert.doesNotMatch(ctx.scriptPane({...p,...lock}),/data-send-chat|data-edit-script|adopt-script/);
}
ctx.editScript({...p,state:'制作中',script_id:'two'},user,'编辑剧本');
assert.match(dialog.html,/保存并回到讨论/);
assert.doesNotMatch(dialog.html,/<script>/);
assert.equal(calls.length,0);
""")

    def test_dialog_flags_auto_submission_and_only_submits_viewed_version_on_acceptance(self):
        self.dashboard(r"""
ctx.adoptScript(p);
assert.match(dialog.html,/采纳并开始制作/);
assert.match(dialog.html,/可能提交首拍并计费/);
assert.match(dialog.html,/720p/);
assert.match(dialog.html,/data-cancel/);
assert.equal(calls.length,0);
await dialog.submit();
assert.deepEqual(calls,[['/api/projects/pid/adopt-script',{script_id:'two',version:3,automation_enabled:true}]]);
assert.deepEqual(opens,[['pid','overview']]);
ctx.adoptScript({...p,paused:true});
assert.match(dialog.html,/仍暂停/);
assert.doesNotMatch(dialog.html,/采纳并开始制作/);
ctx.adoptScript({...p,automation_enabled:false});
assert.match(dialog.html,/自动制作已关闭/);
assert.doesNotMatch(dialog.html,/采纳并开始制作/);
await dialog.submit();
assert.equal(calls[1][1].automation_enabled,false);
""")

    def test_changed_project_requires_another_review_without_automatic_retry(self):
        self.dashboard(r"""
ctx.api=async path=>{calls.push(path);throw Object.assign(Error('已修改'),{status:409})};
ctx.adoptScript(p);
await dialog.submit();
assert.deepEqual(opens,[['pid','script']]);
assert.equal(calls.length,1);
assert.match(messages[0],/已修改/);
ctx.adoptScript(p);
vm.runInContext('navigationEpoch++',ctx);
await dialog.submit();
assert.equal(calls.length,1);
""")
