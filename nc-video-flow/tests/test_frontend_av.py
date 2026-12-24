"""Preview report and one-shot media controls, using only a local JS runtime."""
import shutil
import subprocess
import unittest
from frontend_source import dashboard_source


BOOTSTRAP = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync(0,'utf8');
const frames=new Map();let key=0;
const media=[],view={querySelectorAll:()=>media,querySelector:s=>null};
const events={};
const document={querySelector:s=>s==='#view'?view:{},addEventListener:(k,fn)=>{events[k]=fn}};
const context={document,requestAnimationFrame:f=>{frames.set(++key,f);return key},cancelAnimationFrame:i=>frames.delete(i)};
vm.createContext(context);vm.runInContext(source,context);
function tick(){for(const [id,fn] of [...frames]){frames.delete(id);fn()}}
function player(){
 const handlers={};
 const v={currentTime:0,duration:15,readyState:1,paused:true,isConnected:true,
 addEventListener:(k,fn)=>{(handlers[k]??=new Set()).add(fn)},
 removeEventListener:(k,fn)=>handlers[k]?.delete(fn),
 emit:k=>{for(const fn of [...(handlers[k]||[])])fn()},
 count:()=>Object.values(handlers).reduce((n,row)=>n+row.size,0),
 load(){this.loaded=true},matches:()=>true,
 play(){this.paused=false;events.play({target:this});return Promise.resolve()},
 pause(){if(!this.paused){this.paused=true;this.emit('pause')}}};
 media.push(v);return v;
}
function button(data={}){
 return {dataset:data,setAttribute(k,v){this[k]=v},closest(){return this}};
}
const report={
 summary:{shots:2,cuts:1,issues:3,unverified:2},note:'来源 <清单>，待听原声',
 cuts:[{from_shot:'甲',to_shot:'乙',time:5.25,seek:4.25,end:6.25,status:'partial',placeholder:true,
  issues:[{code:'continuity',level:'blocker',message:'动作跳变 <script>',time:5.25}],
  handoff:{type:'硬切',orientation_cue:'门外',action_props:'换手',character_eyeline:'向左',time_space:'次日',visual_bridge:'车灯',sound_bridge:'雨声'}}],
 clips:[{shot:'乙',start:5.25,end:9.75,source_in:1,source_out:5.5,take:'T2',status:'uninspected',
  issues:[{level:'warning',message:'口型待核对',time:6},{level:'info',message:'对白节奏偏快',time:7}],
  dialogue:[{speaker:'A',text:'<左边>',delivery:'迟疑',start:6.125,end:7.75,timing_source:'planned'},
            {speaker:'B',text:'另一句',start:8,end:9,timing_source:'unknown'}]}]};
'''


@unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute dashboard code')
class FrontendAvTests(unittest.TestCase):
    def test_music_summary_describes_only_the_bound_export(self):
        self.execute(r'''
const label=(status,verified=true)=>context.scoreLabel({delivery:{score_status:status,verified}});
assert.strictEqual(context.scoreLabel(null),'');
assert.strictEqual(label('mixed',false),'');
assert.strictEqual(label('<script>'),'');
assert.strictEqual(label(undefined),'');
assert(label('mixed').includes('已混入'));
assert(label('none').includes('未加入'));
assert(label('muted').includes('为零'));
assert(label('outside').includes('所选片段'));
assert(label('external').includes('外部混音'));
''')

    def execute(self, body):
        done=subprocess.run(['node','-e',BOOTSTRAP+body],input=dashboard_source(),capture_output=True,text=True,timeout=10)
        self.assertEqual(done.returncode,0,done.stderr)

    def test_unavailable_preview_is_readable_without_playback_and_shot_list_is_complete(self):
        self.execute(r'''
const preview={id:'edit',script_id:'v',state:'candidate',kind:'preview',file_present:false};
const failed=Array.from({length:10},(_,i)=>'S'+i);
const p={id:'p',script_id:'v',assets:[preview],events:[],jobs:[],segments:[{id:'s'}],
 shots:failed.map(engine_id=>({engine_id,segment_id:'s'})),
 release_review:{state:'failed',asset_id:'edit',failed,label:'未通过',
  screening:{state:'observed',dimensions:[{label:'表演',evidence:'表情僵硬',at:2}]}}};
context.p=p;
vm.runInContext('project=p',context);
const html=context.projectPreviewHTML(p);
assert(html.includes('预览文件缺失')&&html.includes('表情僵硬'));
assert(!html.includes('<video')&&!html.includes('单独播放')&&!html.includes('data-av-start'));
assert(!html.includes('id="preview-cuts"')&&!html.includes('id="av-review"'));
assert(html.includes('data-review-shot="S9"'));
preview.file_present=null;
assert(context.projectPreviewHTML(p).includes('预览文件状态待核实'));
p.shots.push(p.shots[9]);
assert(!context.releaseNotice(p,preview).includes('data-review-shot="S9"'));
preview.file_present=true;
assert(context.projectPreviewHTML(p).includes('id="preview-cuts"'));
''')

    def test_keep_cut_displays_original_concern_and_separate_evidence(self):
        self.execute(r'''
const preview={id:'edit',script_id:'v',state:'candidate'};
const question={label:'首看疑点待复核 · 动作',at:1.25,evidence:'门后露出 <影子>'};
const check={retained:false,form:{revision:'rev',action:'retain_cut',asset_id:'edit',script_id:'v',observations:{rough:question}}};
const r={asset_id:'edit',cut_check:check,screening:{state:'observed',
 dimensions:[{label:'动作',at:1.25,score:3,blocker:true,evidence:'没见人走近'}]}};
const p={id:'proj',script_id:'v',release_review:r};
const pending=context.releaseNotice(p,preview);
assert(pending.includes('data-cut-check="rev"')&&!pending.includes('video_flow.cli'));
for(const blocked of [{legacy:true},{single_run:{}},{release_review:{...r,failed:['S1']}}]){
 assert(!context.releaseNotice({...p,...blocked},preview).includes('data-cut-check'));
}
assert(!context.releaseNotice(p,{...preview,file_present:false}).includes('data-cut-check'));
check.retained=true;
const note=context.releaseNotice(p,preview),look=context.firstLook(p,preview);
assert(note.includes('1.25 秒')&&note.includes('&lt;影子&gt;')&&!note.includes('待复核'));
assert(!note.includes('data-cut-check'));
assert(look.includes('首看疑点已复核')&&look.includes('没见人走近')&&look.includes('3/10'));
assert.strictEqual(context.releaseNotice(p,{...preview,state:'historical'}),'');
''')

    def test_keep_cut_modal_requires_timed_evidence_and_never_changes_fixed_times(self):
        self.execute(r'''
(async()=>{
 const form={revision:'r1',action:'retain_cut',asset_id:'edit',script_id:'v',duration:10,
  manifest_sha256:'bound',observations:{rough:{at:null,label:'剪点',evidence:''},
  'screening:acting':{at:0,label:'表演',evidence:''}}};
 const p={id:'p',script_id:'v',assets:[{id:'edit',kind:'preview',script_id:'v',file_revision:'file1'}],
  release_review:{asset_id:'edit',cut_check:{form,retained:false},
   screening:{dimensions:[{key:'acting',evidence:'<镜头跳变>'}]}}};
 context.p=p;vm.runInContext('project=p',context);
 const video=player(),feedback={},time={valueAsNumber:10,setCustomValidity(s){this.error=s},
  reportValidity(){return !this.error&&Number.isFinite(this.valueAsNumber)}};
 const inputs=['门响后人物转身，视线移向门框。',''].map(value=>({value,reportValidity(){return !!this.value}}));
 const buttons=[button(),button()];
 const rows=inputs.map((input,i)=>({querySelector:name=>({'input':i?null:time,textarea:input,'[data-replay]':buttons[i]})[name]}));
 Object.assign(vm.runInContext('modalBody',context),{querySelectorAll:()=>rows,querySelector:s=>s==='video'?video:feedback});
 let close,dialog,submit;
 vm.runInContext('modal',context).addEventListener=(_,fn)=>close=fn;
 const calls=[],opens=[],notes=[];
 context.showModal=(html,fn)=>{dialog=html;submit=fn};
 context.api=async (...args)=>{calls.push(args);return {note:'已记录'}};
 context.openProject=async (...args)=>opens.push(args);
 context.toast=msg=>notes.push(msg);
 context.openCutCheck(p,'old');
 assert(!dialog);
 context.openCutCheck(p,'r1');
 assert(dialog.includes('首看时码 · 0 秒')&&dialog.includes('&lt;镜头跳变&gt;')&&!dialog.includes('<镜头跳变>'));
 assert.equal(dialog.match(/type="number"/g).length,1);
 assert.equal(dialog.match(/<textarea[^>]*><\/textarea>/g).length,2);
 assert.equal(calls.length,0);
 buttons[1].onclick();assert(!video.paused&&video.currentTime===0);
 video.currentTime=1.1;tick();assert(video.paused);
 assert.equal(await submit(),false);assert(time.error);
 time.valueAsNumber=4.5;
 assert.equal(await submit(),false);assert.equal(calls.length,0);
 inputs[1].value='人物眨眼后才迟疑着伸出手。';
 form.revision='r2';await assert.rejects(submit(),/变化/);assert.equal(calls.length,0);
 form.revision='r1';
 await submit();
 assert.equal(calls.length,1);
 assert.equal(calls[0][0],'/api/projects/p/assets/edit/av-review');
 const record=calls[0][1];
 assert.equal(record.revision,'r1');assert.equal(record.manifest_sha256,'bound');
 assert.equal(record.observations.rough.at,4.5);
 assert.equal(record.observations['screening:acting'].at,0);
 assert.equal(record.observations['screening:acting'].evidence,inputs[1].value);
 assert.equal(form.observations.rough.at,null);
 assert.equal(form.observations.rough.evidence,'');
 assert.deepStrictEqual(opens,[['p','review']]);
 close();assert(video.paused);
})().catch(e=>{console.error(e);process.exitCode=1});
''')

    def test_review_points_to_next_step_or_a_specific_failed_segment(self):
        self.execute(r'''
const p={id:'p',assets:[],events:[],jobs:[],script_id:'v',segments:[{position:2,id:'s2'}]};
assert(context.projectPreviewHTML({...p,state:'讨论'}).includes('data-tab="script"'));
assert(context.projectPreviewHTML({...p,state:'制作中'}).includes('data-tab="overview"'));
p.assets=[{kind:'preview',id:'e',script_id:'v'}];
p.shots=[{engine_id:'S002',segment_id:'s2'}];
p.release_review={asset_id:'e',failed:['第 2 段剪辑','第 3 段剪辑','S002 含占位或补帧','视听审查']};
const html=context.releaseNotice(p,p.assets[0]);
assert(html.includes('data-review-segment="s2"'));
assert.equal(html.match(/data-review-segment=/g).length,1);
assert(html.includes('data-review-shot="S002"')&&html.includes('S002 含占位或补帧'));
assert(html.includes('data-review-section="av"'));
''')

    def test_first_look_has_version_scope_and_escapes_observations(self):
        self.execute(r'''
const p={script_id:'v',release_review:{asset_id:'p',screening:{state:'observed',
 continue_watching:false,leave_at:0,reason:'<script>',understanding:'<b>',ending:'看不清',priority:'<i>',
 dimensions:[{score:4,label:'表演',at:0,blocker:true,evidence:'<img>'},{score:null,label:'动作',evidence:'未知'}]}}};
const preview={id:'p',state:'candidate',script_id:'v'};
const html=context.firstLook(p,preview);
for(const t of ['0 秒想划走','4/10','data-av-start="0" data-av-end="1"','首看疑点待复核','待核','&lt;img&gt;','&lt;script&gt;','无声抽帧'])assert(html.includes(t),t);
assert(!html.includes('阻断')&&!html.includes('审查未通过'));
assert(!html.includes('<script>')&&!html.includes('<img>'));
assert.strictEqual(context.firstLook(p,{...preview,id:'old'}),'');
assert.strictEqual(context.firstLook(p,{...preview,state:'historical'}),'');
''')

    def test_report_preserves_source_issues_and_only_uses_known_ranges(self):
        self.execute(r'''
report.clips[0].replays=[{start:7.3,end:8.45,label:'收声与反应'}];
const html=context.avReviewHTML(report);
assert(html.includes('收声与反应')&&html.includes('data-av-start="7.3" data-av-end="8.45"'));
for(const text of ['切点与衔接','镜头与对白','部分核实','含占位','<strong>阻断','5.25 秒','动作跳变 &lt;script&gt;',
 '来源 &lt;清单&gt;','口型待核对','对白节奏偏快','雨声','方位线索','向左','&lt;左边&gt;','迟疑',
 '计划时段，实际发声待核实','素材 T2','原素材 1 秒 至 5.5 秒','回看范围待核实'])assert(html.includes(text),text);
assert(html.includes('data-av-start="6.125" data-av-end="7.75"'));
assert(html.includes('data-av-start="4.25" data-av-end="6.25"'));
assert(!html.includes('▶ 切前'));
const split=context.avReviewHTML({...report,cuts:[{...report.cuts[0],placeholder:false}]});
assert(split.includes('▶ 切前')&&split.includes('data-av-start="4.25" data-av-end="5.25"'));
assert(split.includes('▶ 切后')&&split.includes('data-av-start="5.25" data-av-end="6.25"'));
for(const time of [null,NaN,4.25,6.25,7]){
 const bad=context.avReviewHTML({...report,cuts:[{...report.cuts[0],placeholder:false,time}]});
 assert(!bad.includes('▶ 切前')&&!bad.includes('▶ 切后'));
}
assert(!html.includes('data-av-start="8"')&&!html.includes('<script>')&&!html.includes('审查通过'));
const marked=context.avReviewHTML({...report,clips:[{...report.clips[0],dialogue:[
 {start:8,end:9,timing_source:'marked'}, {start:9,end:10,timing_source:'marked'}]}]});
assert(marked.includes('剪辑标注，需回听核实')&&marked.includes('data-av-start="8" data-av-end="9"'));
assert(!marked.includes('data-av-start="9"'));
const single=context.avReviewHTML({...report,cuts:[]});
assert(single.includes('data-av-tab="clips" aria-pressed="true"'));
assert(!single.includes('自动识别文字'));
const clues=context.avReviewHTML({...report,clips:[{...report.clips[0],transcript:'hello <all>',mouth_note:'口部运动 <候选>'}]});
assert(clues.includes('自动识别文字')&&clues.includes('hello &lt;all&gt;')&&clues.includes('口部运动 &lt;候选&gt;'));
assert(clues.includes('口型同步仍需核实')&&!clues.includes('口型通过'));
for(const [a,b] of [[null,1],[1,1],[2,1],[0,NaN],[-1,2],[0,Infinity]])assert(!context.avRangeButton(a,b,'回看').includes('button'));
''')

    def test_range_seeks_and_pauses_once_with_no_obsolete_listener_or_other_audio(self):
        self.execute(r'''
const a=player(),b=player(),f={},one=button(),two=button();
let scrolls=0;
context.innerHeight=800;
a.getBoundingClientRect=()=>({top:-50,bottom:200});a.scrollIntoView=()=>scrolls++;
b.play();context.replayRange(a,4.25,6.25,one,f,()=>true);
assert.equal(scrolls,1);
a.getBoundingClientRect=()=>({top:65,bottom:560});
assert(b.paused&&!a.paused);assert.strictEqual(a.currentTime,4.25);assert.strictEqual(frames.size,1);
const listenerCount=a.count();
context.replayRange(a,6.125,7.75,two,f,()=>true);
assert.equal(scrolls,1);assert.strictEqual(a.currentTime,6.125);assert.strictEqual(frames.size,1);assert.strictEqual(a.count(),listenerCount);
assert.strictEqual(one['aria-pressed'],'false');assert.strictEqual(two['aria-pressed'],'true');
a.currentTime=6.5;tick();assert(!a.paused);
a.currentTime=7.763;tick();assert(a.paused);assert.strictEqual(a.currentTime,7.75);
assert.strictEqual(a.count(),0);assert.strictEqual(frames.size,0);
a.play();a.currentTime=10;a.emit('timeupdate');assert(!a.paused);
context.replayRange(a,11,16,one,f,()=>true);a.currentTime=15;a.emit('timeupdate');
assert(a.paused);assert.strictEqual(a.currentTime,15);
a.readyState=0;context.replayRange(a,1,4,one,f,()=>true);assert(a.loaded&&a.paused);
context.stopAvPlayback();a.emit('loadedmetadata');assert(a.paused&&a.count()===0);
a.readyState=1;context.replayRange(a,1,4,one,f,()=>true);b.play();assert(a.paused&&a.count()===0);
assert(!b.paused);context.pauseOtherMedia();assert(b.paused);
let fresh=true;context.replayRange(a,3,4,two,f,()=>fresh);fresh=false;tick();
assert(a.paused&&a.count()===0&&frames.size===0);
''')

    def test_report_load_is_on_demand_bound_to_current_asset_and_never_submits(self):
        self.execute(r'''
(async()=>{
 const video=player(),feedback={},reload={},body={innerHTML:'',querySelectorAll:()=>[]};
 const source='/api/projects/project-1/assets/asset-1';
 video.getAttribute=()=>source+'?v=read-version';
 const node={dataset:{asset:'asset-1'},isConnected:true,open:false,
  querySelector:s=>({'.av-body':body,'.av-feedback':feedback,'[data-av-refresh]':reload})[s]};
 view.querySelector=s=>s==='#av-review'?node:s==='#project-preview video'?video:null;
 let release,requests=0;
 context.api=(...args)=>{assert.strictEqual(args.length,1);assert.strictEqual(args[0],source+'/av-review');requests++;return new Promise(r=>release=r)};
 const p=vm.runInContext("project={id:'project-1',assets:[{id:'asset-1',file_revision:'read-version'}]}",context);
 context.installAvReview(p);context.installAvReview(p);assert.strictEqual(requests,0);
 node.open=true;node.ontoggle();node.ontoggle();assert.strictEqual(requests,1);
 release(report);await new Promise(setImmediate);
 assert(body.innerHTML.includes('回看切点'));assert(!reload.disabled);
 node.open=false;node.ontoggle();node.open=true;node.ontoggle();assert.strictEqual(requests,1);
 const start=button({avStart:'4.25',avEnd:'6.25'});
 body.onclick({target:start});assert(!video.paused&&video.currentTime===4.25);
 node.open=false;node.ontoggle();assert(video.paused&&video.count()===0);
 node.open=true;reload.onclick();assert.strictEqual(requests,2);
 vm.runInContext('navigationEpoch++',context);
 release({...report,note:'旧请求不得写回'});await new Promise(setImmediate);
 assert(!body.innerHTML.includes('旧请求不得写回'));body.onclick({target:start});assert(video.paused);
})().catch(e=>{console.error(e);process.exitCode=1});
''')


if __name__=='__main__':
    unittest.main()
