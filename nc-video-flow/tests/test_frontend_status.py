import shutil
import subprocess
import unittest
from frontend_source import dashboard_source


class SegmentStatusTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute dashboard code')
    def test_automation_wait_is_distinct_from_claim_and_active_work(self):
        script=r"""
const vm=require('node:vm'),assert=require('node:assert/strict');
let press,dialog,closed,reads=0,writes=[];
const local={dataset:{},querySelector:()=>({addEventListener:(event,fn)=>{press=fn}})};
const modal={open:true,addEventListener:(event,fn)=>{closed=fn}};
const ctx=vm.createContext({document:{querySelector:id=>id==='.local'?local:id==='#modal'?modal:null}});
vm.runInContext(require('fs').readFileSync(0,'utf8'),ctx);
const summary={id:'p',state:'制作中',paused:0};
const p={...summary,automation_enabled:false,progress:{waiting:'自动制作未开启',jobs:[]},
 segments:[{paused:0},{paused:1}],jobs:[{kind:'codex',state:'failed'}]};
vm.runInContext('appConfig={automation_enabled:false}',ctx);
const before=ctx.homeSignature([summary]);
assert.equal(ctx.projectLabel(summary),'自动制作已关闭');
assert.equal(ctx.projectLabel(p),'等待开启自动制作');
assert.equal(ctx.stateTone(p),'warn');
assert.match(ctx.automationHint(p),/右上角.*自动制作/);
assert.doesNotMatch(ctx.automationHint(p),/<button|<input|data-enable-automation/);
for(const [patch,label] of [
 [{paused:1},'已暂停'],[{state:'讨论'},'讨论'],[{state:'预览完成'},'待视听核验'],
 [{segments:[{paused:1}]},'全部段落已暂停'],
 [{progress:{waiting:'有段落受阻，请查看卡片中的原因'}},'有段落受阻'],
 [{progress:{jobs:[{state:'unknown'}]}},'任务待核实'],
 [{progress:{jobs:[{state:'submitted'}]}},'制作中'],
 [{automation_enabled:true,progress:{waiting:'等待 Codex 续作'}},'等待 Codex 领取'],
 [{automation_enabled:true,progress:{jobs:[{state:'queued'}]}},'已排队'],
 [{automation_enabled:true,progress:{jobs:[{state:'running'}]}},'制作中']
]){
 const snapshot={...p,...patch};
 assert.equal(ctx.projectLabel(snapshot),label);
 assert.equal(ctx.automationHint(snapshot),'');
}
ctx.showModal=(html,submit)=>{dialog={html,submit}};
ctx.toast=()=>{};
ctx.refreshHomeConfig=()=>{reads++};
ctx.api=async(path,data)=>{if(data)writes.push([path,data.enabled]);return {automation_enabled:true}};
(async()=>{
 ctx.connectionStatus(true);
 assert.match(local.innerHTML,/自动制作 · 关/);
 assert.equal((local.innerHTML.match(/id="automation-toggle"/g)||[]).length,1);
 press();
 assert.match(dialog.html,/首拍可能自动提交并计费/);
 assert.deepEqual(writes,[]);
 await dialog.submit();
 assert.deepEqual(writes,[['/api/automation',true]]);
 assert.match(local.innerHTML,/自动制作 · 开/);
 assert.notEqual(ctx.homeSignature([summary]),before);
 closed();assert.equal(reads,1);
})().catch(error=>{console.error(error);process.exitCode=1});
"""
        subprocess.run(['node','-e',script],input=dashboard_source(),text=True,check=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute dashboard code')
    def test_blocked_frame_shows_local_registration_and_current_review_separately(self):
        script=r"""
process.env.TZ='Asia/Shanghai';
const vm=require('node:vm'),assert=require('node:assert/strict');
const ctx=vm.createContext({document:{querySelector:()=>({})}});
vm.runInContext(require('fs').readFileSync(0,'utf8'),ctx);
const stamp='2026-12-22 14:53:13';
assert.equal(ctx.date(stamp),ctx.date('2026-12-22T14:53:13+00:00'));
assert.equal(ctx.date(stamp),ctx.date('2026-12-22T22:53:13+08:00'));
assert.equal(ctx.date(null),'—');
const seg={id:'s',version:2,script_id:'v',stage:'首帧',status:'blocked',position:1,media:{passed_images:2,shots:3}};
const review={segment_id:'s',shot_id:'h',stage:'首帧',script_id:'v',segment_version:2,verdict:'fail',created:'2026-12-22T15:58:21Z'};
const p={segments:[seg],shots:[{id:'h',engine_id:'S003'}],
 reviews:[{...review,segment_version:1,verdict:'pass'},review],
 progress:{waiting:'有段落受阻，请查看卡片中的原因',latest:{kind:'image',segment_id:'s',shot_id:'h',created:stamp}}};
const text=ctx.boardProgress(p);
assert(text.includes('首帧通过 2/3')&&text.includes('等待修复'));
assert(text.includes('最近审查 · 段落 01 · S003 · 首帧未通过 · 2026/12/22 23:58:21'));
assert(text.includes('最近素材登记 · 段落 01 · S003 · 首帧 · 2026/12/22 22:53:13'));
assert(!text.includes('有段落受阻'));
p.segments[0].version=3;
p.progress.waiting='有任务结果待核实';
const fresh=ctx.boardProgress(p);
assert(!fresh.includes('最近审查')&&fresh.includes('有任务结果待核实'));
"""
        subprocess.run(['node','-e',script],input=dashboard_source(),text=True,check=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute dashboard code')
    def test_codex_log_separates_production_progress_diagnostics_and_history(self):
        script=r"""
const app=require('fs').readFileSync(0,'utf8');
const vm=require('node:vm'),assert=require('node:assert/strict'),nodes=new Map();
let close,refresh,stopped=false;
function element(id){
 if(!nodes.has(id))nodes.set(id,{innerHTML:'',textContent:'',scrollHeight:0,scrollTop:0,clientHeight:0,
  showModal(){},querySelector:element,addEventListener(name,cb){if(name==='close')close=cb}});
 return nodes.get(id);
}
const ctx=vm.createContext({document:{querySelector:element},setInterval(fn,ms){assert.equal(ms,3000);refresh=fn;return 42},clearInterval(n){if(n===42)stopped=true}});
vm.runInContext(app,ctx);
const item=(i,event='item.completed')=>JSON.stringify({type:event,item:i});
const say=text=>item({type:'agent_message',text});
const cmd=(name,exit_code)=>({id:'c',type:'command_execution',command:`/bin/zsh -lc 'cd /tmp && python3 -m video_flow.cli --port 8765 --project-dir "/Users/person/with spaces" ${name} SECRET_ARG'`,exit_code,aggregated_output:'private result '.repeat(800)});
const sample=[say('先核对'),say('镜头 <img> [说明](/Users/person/f) 已调整。'),say('{"job_id":"SECRET","reason":"do not trust this"}'),
 item(cmd('storyboard',0)),item(cmd('review',1)),item(cmd('storyboard',0)),item(cmd('art-bind'),'item.started'),
 '2026-11-02T10:20:22Z ERROR manager: failed to refresh available models: request timed out','{"unfinished"'].join('\n');
const log=ctx.readableLog(sample),html=ctx.runLogHTML(log);
assert.equal(log.action,'绑定首帧');
assert.equal(log.steps.length,2);
assert.equal(log.steps[0].name,'更新分镜');
assert.equal(log.steps[1].state,'未成功');
assert(log.diagnostic.includes('超时')&&!log.problem);
assert(html.includes('&lt;img&gt;')&&!/SECRET|<img>|\/Users|command_execution|private result|先核对|python3|job_id|通过/.test(html));
assert.equal(ctx.logAction('python3 -m video_flow.cli --port 8765 shots p s secret.json'),'批量登记本段镜头');
assert.equal(ctx.logAction('echo "python3 -m video_flow.cli submit secret"'),'');
const job={id:'job1',kind:'codex',state:'running',script_id:'v'};
const seg={id:'one',position:1,stage:'分镜',script_id:'v',version:4,title:'雾江',media:{shots:0}};
const progress={script_id:'v',segments:[seg],jobs:[job]};
const p=ctx.p={id:'demo',name:'样例',jobs:[job],segments:[seg],events:[],progress};
const head=ctx.runOverview(p,job,progress,log);
assert(head.includes('第 01 段 · 分镜')&&head.includes('尚未登记镜头')&&head.includes('正在绑定首帧'));
assert(!ctx.runOverview(p,{...job,state:'completed'},progress,log).includes('雾江'));
assert(!ctx.runOverview(p,{...job,script_id:'old'},progress,log).includes('雾江'));
assert(ctx.runOverview(p,{...job,state:'unknown'},progress,log).includes('尚未核实'));
assert(ctx.runOverview(p,job,progress,ctx.readableLog('{"type":"turn.completed"}')).includes('等待工作台核对'));
vm.runInContext('project=p',ctx);
let round=0;
ctx.api=async(path,...other)=>{
 assert.equal(other.length,0);
 if(path.endsWith('/log')){
  if(!round)throw Error('日志尚未生成');
  return {content:round===1?sample:'{"type":"turn.completed"}',truncated:true};
 }
 if(path.endsWith('/progress'))return round<3?progress:{...progress,jobs:[]};
 assert.equal(path,'/api/projects/demo');
 return {...p,jobs:[{...job,state:'failed'}],events:[{kind:'codex_result',id:'result-job1',state:'blocked',payload:'{"reason":"缺少参考图"}'}]};
};
(async()=>{
 await ctx.showCodexLog('demo','job1');
 assert(element('#log-status').textContent.includes('等待首次输出'));
 round++;await refresh();
 assert(element('#raw-log').textContent.includes('SECRET_ARG'));
 assert(!element('#readable-log').innerHTML.includes('SECRET_ARG'));
 round++;await refresh();
 assert(element('#readable-log').innerHTML.includes('已调整')&&!stopped);
 round++;await refresh();
 assert(stopped&&element('#run-overview').innerHTML.includes('遇到阻断')&&element('#run-overview').innerHTML.includes('缺少参考图'));
 close();
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        subprocess.run(['node','-e',script],input=dashboard_source(),text=True,check=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute dashboard code')
    def test_unbound_frame_candidates_render_with_version_and_safe_image_url(self):
        script=r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
let source=fs.readFileSync(0,'utf8');
let panel=null;
const anchor={insertAdjacentElement:(_,p)=>{panel=p}};
const document={querySelector:s=>s==='#uncertain-art'?anchor:s==='#frame-candidates'?panel:{},
 createElement:()=>({dataset:{},style:{},innerHTML:'',remove(){panel=null}})};
const context={document};vm.createContext(context);vm.runInContext(source,context);
const run={limit:'1',used_submissions:1,max_submissions:1,reserved:'0.21',terminal:{outcome:'blocked',reason:'未完成 <首帧>'}};
const cap=context.runBudget({single_run:run},0);
assert(context.runBudget({single_run:{...run,payable:'0'}},0).includes('当前应付 $0'));
assert(context.rollbackReason({single_run:run}).includes('已结束'));
assert.strictEqual(context.rollbackReason({paused:1,allowed_actions:{rollback:true}}),'');
assert.strictEqual(context.rollbackReason({allowed_actions:{rollback:false,rollback_reason:'本轮已结束'}}),'本轮已结束');
assert(cap.includes('$0.21')&&cap.includes('上限 $1')&&cap.includes('1 / 1')&&!cap.includes('重做占用'));
assert(context.runBudget({budget:'20'},1).includes('重做占用 $1.00 / $20'));
const terminal=context.runProgress({single_run:run});
assert(terminal.includes('阻断')&&terminal.includes('&lt;首帧&gt;')&&terminal.includes('不会自动重启'));
assert(!terminal.includes('<首帧>'));
const log=context.readableLog('2026-11-04T20:44:22.248300Z  WARN codex_skills: fixture warning\n'+JSON.stringify({type:'item.completed',item:{type:'agent_message',text:'正在剪辑'}})+'\n2026-11-04T20:44:22.248300Z ERROR fixture error');
assert.strictEqual(log.message,'正在剪辑');
assert(log.diagnostic.includes('错误')&&!context.runLogHTML(log).includes('fixture warning'));
assert.strictEqual(log.problem,'');
const seg={id:'s',version:2,script_id:'v'},candidate={segment_id:'s',shot_id:'h',version:2,script_id:'v',plan_id:'plan',candidate_id:'C1',status:'downloaded'};
const project={id:'p',shots:[{id:'h',engine_id:'S001'}],frame_candidates:[candidate]};
const references=context.referenceCandidatesHTML({id:'p',script_id:'v',reference_candidates:[{kind:'character',engine_asset_id:'C001',candidate_id:'C1',plan_id:'plan',script_id:'v',status:'downloaded',file_present:true}]});
assert(references.includes('角色')&&references.includes('C001')&&references.includes('/reference-candidates/plan/C1/image')&&references.includes('待审查'));
const ref={kind:'character',engine_asset_id:'C001',candidate_id:'C1',plan_id:'plan',script_id:'v',status:'downloaded',file_present:true};
const req={scope:'reference',script_id:'v',candidate:{engine_asset_id:'C001',candidate_id:'C1',plan_id:'plan'}};
assert(context.referenceCandidateState({visual_requests:[{state:'running',request:req}]},ref).includes('进行中'));
assert(context.referenceCandidateState({visual_requests:[{state:'unknown',request:req}]},ref).includes('待核实'));
assert(context.referenceCandidateState({visual_requests:[{state:'failed',request:req}]},ref).includes('失败'));
assert(context.referenceCandidateState({visual_observations:[{scope:'reference',script_id:'v',candidate:req.candidate,context_state:'matched'}]},ref).includes('已有观察记录'));
assert(context.referenceCandidateState({visual_requests:[{state:'running',request:req}]},{...ref,file_present:false}).includes('文件缺失'));
const countProject={...project,shots:[{id:'h',segment_id:'s'},{id:'other',segment_id:'s'}],
 frame_candidates:[candidate,{...candidate,candidate_id:'C2'},{...candidate,shot_id:'other',version:1}]};
assert.strictEqual(context.currentFrameCandidateCount(countProject,seg),1);
const progressPanel={dataset:{},hidden:true,innerHTML:'',querySelectorAll:()=>[]};
const oldQuery=context.document.querySelector;context.document.querySelector=s=>s==='#segment-codex-progress'?progressPanel:oldQuery(s);
const parent='j'+'a'.repeat(32),progressJob={kind:'director',segment_id:'s',segment_version:2,script_id:'v',state:'running',request_key:'progress:'+parent+':one',updated:'2026-01-01T00:00:00Z',detail:'正在设计 <动作>'};
context.renderSegmentCodexProgress({id:'p',shots:project.shots,jobs:[progressJob,{id:parent,kind:'codex',state:'running'}]},seg);
assert(!progressPanel.hidden&&progressPanel.innerHTML.includes('正在设计 &lt;动作&gt;')&&progressPanel.innerHTML.includes('查看 Codex 过程'));
context.renderSegmentCodexProgress({id:'p',shots:project.shots,jobs:[{...progressJob,segment_version:1}]},seg);
assert(progressPanel.hidden);
context.document.querySelector=oldQuery;
context.renderFrameCandidates(project,seg);
assert(panel.innerHTML.includes('S001')&&panel.innerHTML.includes('当前版本'));
assert(panel.innerHTML.includes('/frame-candidates/plan/C1/image'));
assert(panel.innerHTML.includes('待审查'));
context.renderFrameCandidates({...project,frame_candidates:[{...candidate,file_present:false}]},seg);
assert(panel.innerHTML.includes('候选文件缺失'));
assert(context.segmentStatus({...project,jobs:[],frame_candidates:[{...candidate,file_present:false}]},seg).includes('首帧候选文件缺失 1 个'));
assert(context.observationChecks({checks:[{name:'shot_match',status:'issue',evidence:'颜色不符'}]}).includes('发现问题'));
assert(context.observationChecks({checks:[{name:'reference_match',status:'unknown',evidence:'无参考图'}]}).includes('无法确定'));
assert.strictEqual(context.observationChecks({}), '');
context.renderFrameCandidates(project,{...seg,version:3});assert(panel.innerHTML.includes('历史版本'));
context.renderFrameCandidates({...project,frame_candidates:[]},seg);assert.strictEqual(panel,null);
'''
        subprocess.run(['node','-e',script],input=dashboard_source(),check=True,capture_output=True,text=True)

    @unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute the dashboard status code')
    def test_mixed_task_states_do_not_hide_failures(self):
        script = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
let source=fs.readFileSync(0,'utf8');
const context={document:{querySelector:()=>({})}};vm.createContext(context);vm.runInContext(source,context);
const supported=context.settingsOptions(['current','other'],'current');
assert(supported.includes('value="current" selected')&&!supported.includes('不在支持列表'));
const unsupported=context.settingsOptions(['current','other'],'legacy<model>');
assert(unsupported.includes('value="" selected disabled')&&unsupported.includes('legacy&lt;model&gt;'));
assert(context.settingsOptions(['480p'],'').includes('未设置'));
const seg={id:'s',version:1,script_id:'v',status:'pending'};
const cutProject={script_id:'v',segments:[{id:'s',position:1}],shots:[{engine_id:'S001',segment_id:'s'}],assets:[{id:'cut-preview',kind:'preview',script_id:'v',state:'candidate'}]};
assert.strictEqual(context.cutSegment(cutProject,'S001','cut-preview').id,'s');
assert.strictEqual(context.cutSegment({...cutProject,assets:[{...cutProject.assets[0],state:'historical'}]},'S001','cut-preview'),null);
assert.strictEqual(context.cutSegment({...cutProject,shots:[...cutProject.shots,...cutProject.shots]},'S001','cut-preview'),null);
const job=(id,shot,state)=>({id,shot_id:shot,segment_id:'s',segment_version:1,script_id:'v',kind:'video',state});
const p={legacy:false,segments:[seg],jobs:[job('1','a','running'),job('2','b','failed'),job('3','c','unknown'),job('4','d','queued')]};
assert(context.segmentStatus({...p,events:[{kind:'local_continuation',state:'pending',payload:JSON.stringify({reason:'阶段审查未通过',segment_ids:['s']})}]},seg).includes('等待 Codex 修复审查问题'));
assert(!context.segmentStatus({...p,events:[{kind:'local_continuation',state:'superseded',payload:JSON.stringify({reason:'阶段审查未通过',segment_ids:['s']})}]},seg).includes('等待 Codex 修复审查问题'));
assert(context.activityText({kind:'visual_request',state:'running',payload:JSON.stringify({request:{scope:'reference'}})},{segments:[],shots:[]}).includes('参考图观察'));
assert(context.activityText({kind:'work_deferred',state:'recorded',payload:JSON.stringify({reason:'部分段落没有进展'})},{segments:[],shots:[]}).includes('阻断问题已记录，先继续其他段落'));
const dispatchActivity=context.activityText({kind:'video_dispatch',state:'pending',payload:JSON.stringify({job_id:'1'})},{...p,segments:[{...seg,position:1}],shots:[{id:'a',engine_id:'S001'}]});
assert(dispatchActivity.includes('视频后台提交')&&dispatchActivity.includes('段落 1')&&dispatchActivity.includes('S001')&&dispatchActivity.includes('等待后台提交'));
assert(context.handoffStatus({automation_enabled:false},{state:'pending'}).includes('自动制作未启用'));
assert(context.handoffStatus({paused:true},{state:'pending'}).includes('项目已暂停'));
assert(context.handoffStatus({automation_enabled:true},{state:'sending'}).includes('正在向 Bot 发送'));
assert.strictEqual(context.currentCodexJob([{kind:'codex',state:'queued'},{kind:'codex',state:'running',id:'active'}]).id,'active');
assert.strictEqual(context.currentCodexJob([{kind:'codex',state:'queued'},{kind:'codex',state:'unknown',id:'uncertain'}]).id,'uncertain');
assert.strictEqual(context.currentCodexJob([{kind:'video',state:'running'}]),undefined);
const localHandoff={state:'pending',payload:JSON.stringify({dispatch:'local'})};
assert(context.handoffStatus({automation_enabled:true},localHandoff).includes('本机调度 Codex'));
assert(context.handoffStatus({automation_enabled:false},localHandoff).includes('开启自动制作'));
assert(!context.handoffStatus({automation_enabled:true},{...localHandoff,state:'queued_local'}).includes('Bot'));
assert(context.handoffStatus({automation_enabled:true},{state:'accepted'}).includes('等待 Bot 领取'));
assert(context.handoffStatus({automation_enabled:true},{state:'delivery_unknown'}).includes('不会自动重复发送'));
assert(context.handoffStatus({automation_enabled:true},{state:'queued_local'}).includes('Bot 已领取'));
assert(context.handoffStatus({automation_enabled:true},{state:'queued_local',launch_attempts:0,error:'引擎正在执行其他操作'}).includes('引擎正在执行其他操作'));
assert(context.handoffStatus({automation_enabled:false},{state:'queued_local',launch_attempts:1}).includes('自动制作未启用'));
assert(!context.handoffStatus({automation_enabled:true},{state:'pending'}).includes('尚未验证'));
let status=context.segmentStatus(p,seg);
for(const term of ['视频已提交或生成中 1 个','任务失败 1 个','状态待核实 1 个','排队中 1 个'])assert(status.includes(term),status);
status=context.segmentStatus({...p,jobs:[job('sending','a','submitting'),job('accepted','b','submitted'),{...job('art','c','running'),kind:'art'}]},seg);
for(const term of ['视频提交中 1 个','视频已提交或生成中 1 个','进行中 1 个'])assert(status.includes(term),status);
const workJobs=['director','art','review','script'].map((kind,i)=>({...job('w'+i,'a','running'),kind,detail:'任务'+i}));
const work=context.segmentWork({...p,jobs:workJobs},seg);
assert(work.includes('分镜进行中 · 任务0')&&work.includes('美术进行中 · 任务1')&&work.includes('审查进行中 · 任务2'));
assert(work.includes('另有 1 项进行中'));
assert(context.segmentWork({...p,jobs:workJobs},seg,Infinity).includes('剧本进行中 · 任务3'));
status=context.segmentStatus(p,{...seg,storyboard_review_stale:true,storyboard_review_reason:'分镜待复审'});
assert(status.includes('分镜待复审')&&status.includes('任务失败 1 个'),status);
status=context.segmentStatus({...p,jobs:[job('new','b','completed'),job('old','b','failed')]},seg);
assert(!status.includes('任务失败'),status);
for(const state of ['queued','submitting','submitted','running','unknown','failed','cancelled']){
 status=context.segmentStatus({...p,jobs:[job('retry','b',state),job('old','b','failed')]},seg);
 assert(status.includes('任务失败'),`${state}: ${status}`);
}
status=context.segmentStatus({...p,jobs:[job('new','b','completed'),job('old','b','failed'),job('other','a','failed')]},seg);
assert(status.includes('任务失败 1 个'),status);
const visual={request:{segment_id:'s',version:1,script_id:'v'},state:'failed'};
const isolatedImport={id:'import',kind:'art_import',state:'conflict',payload:JSON.stringify({isolation_safe:true,request:{segment_id:'s',version:1,script_id:'v'}})};
assert(context.isolatedImportConflict(isolatedImport));
assert(context.segmentStatus({...p,events:[isolatedImport]},seg).includes('图片导入待核对 1 个'));
const targeted={id:'continue-other',kind:'local_continuation',state:'pending',payload:JSON.stringify({reason:'仅继续未阻断段落',script_id:'v',segment_ids:['s']})};
const targetSeg={...seg,stage:'分镜'};
assert(context.segmentStatus({...p,script_id:'v',events:[targeted]},targetSeg).includes('等待 Codex 继续此段'));
assert(context.segmentStatus({...p,script_id:'v',events:[targeted],automation_enabled:false},targetSeg).includes('自动制作未启用'));
assert(!context.segmentStatus({...p,script_id:'v',events:[targeted]},{...targetSeg,status:'blocked'}).includes('等待 Codex 继续此段'));
assert(context.segmentStatus({...p,script_id:'v',events:[targeted]},{...targetSeg,stage:'视频',status:'blocked',issue:'视频重做预算不足，其他工作可继续'}).includes('等待 Codex 继续此段'));
const activeTarget={...targeted,state:'claimed'};
assert(context.segmentStatus({...p,script_id:'v',events:[activeTarget],jobs:[{kind:'codex',state:'running',request_key:'local:continue-other'}]},targetSeg).includes('Codex 已领取'));
assert(context.segmentStatus({...p,script_id:'v',events:[activeTarget],jobs:[{kind:'codex',state:'unknown',request_key:'local:continue-other'}]},targetSeg).includes('Codex 任务待核实'));
assert(!context.segmentStatus({...p,script_id:'new',events:[targeted]},targetSeg).includes('等待 Codex 继续此段'));
assert(!context.segmentStatus({...p,events:[isolatedImport]},{...seg,version:2}).includes('图片导入待核对'));
assert(!context.isolatedImportConflict({...isolatedImport,payload:'not json'}));
const candidateProblem={kind:'local_continuation',state:'pending',payload:JSON.stringify({reason:'首帧候选无法观察',candidate:{segment_id:'s',version:1,script_id:'v'}})};
assert(context.segmentStatus({...p,events:[candidateProblem]},seg).includes('首帧候选待排查 1 个'));
assert(!context.segmentStatus({...p,events:[candidateProblem]},{...seg,version:2}).includes('首帧候选待排查'));
assert(context.segmentStatus({...p,visual_requests:[visual]},seg).includes('图片观察失败 1 个'));
assert(context.segmentStatus({...p,visual_requests:[{...visual,state:'running'}]},seg).includes('图片观察进行中 1 个'));
assert(!context.segmentStatus({...p,visual_requests:[{...visual,request:{...visual.request,version:2}}]},seg).includes('图片观察失败'));
assert(context.segmentStatus({...p,visual_requests:[{...visual,state:'unknown'}]},seg).includes('图片观察结果待核实'));
assert(context.segmentStatus(p,{...seg,frame_readiness_issue:'首帧前的创作、分镜或逐镜审查需核对'}).includes('逐镜审查需核对'));
const original={...p,shots:[{id:'a',segment_id:'s',title:'镜头'}],events:[]};
const shotProject={...p,jobs:[],assets:[{shot_id:'a',kind:'video',state:'candidate',file_present:false,segment_version:1,script_id:'v'}],reviews:[]};
const queuedVideo={...job('queued-video','a','queued'),detail:'{}'};
const queuedProject={...shotProject,jobs:[queuedVideo]};
assert(context.shotStatus({...queuedProject,events:[]},{id:'a',segment_id:'s'}).includes('尚未请求提交'));
assert(context.shotStatus({...queuedProject,events:[{id:'video-dispatch-queued-video',state:'pending'}]},{id:'a',segment_id:'s'}).includes('等待后台提交'));
assert(context.shotStatus({...queuedProject,events:[{id:'video-dispatch-queued-video',state:'failed'}]},{id:'a',segment_id:'s'}).includes('提交前检查未通过'));
assert(context.shotStatus({...queuedProject,events:[{id:'video-dispatch-queued-video',state:'conflict'}]},{id:'a',segment_id:'s'}).includes('队列记录损坏待核对'));
assert(context.shotStatus(shotProject,{id:'a',segment_id:'s'}).includes('文件缺失'));
const oldAsset={shot_id:'a',kind:'video',state:'candidate',file_present:true,segment_version:0,script_id:'v'};
assert(context.shotStatus({...shotProject,assets:[oldAsset]},{id:'a',segment_id:'s'}).includes('历史素材'));
assert(!context.currentSegmentAsset(shotProject,seg,oldAsset));
assert(context.currentSegmentAsset(shotProject,seg,{...oldAsset,current:true}));
assert(!context.currentSegmentAsset(shotProject,seg,{...oldAsset,segment_version:1,current:false}));
const continued={...seg,stage:'剪辑',version:4,media:{images:1,videos:1}};
const continuedProject={...shotProject,segments:[continued],assets:[],events:[],shots:[{id:'a',segment_id:'s'}],
 frame_candidates:[{current_binding:true,version:2,segment_id:'s',shot_id:'a',script_id:'v'}],allowed_actions:{rollback:false,rollback_reason:'已结束'}};
const cardHTML=context.segmentCard(continuedProject,continued);
for(const item of ['draggable="false"','视频 1/1','已绑定首帧 1/1','已登记首帧候选 1/1'])assert(cardHTML.includes(item),cardHTML);
assert(context.currentSegmentAsset(shotProject,seg,{...oldAsset,segment_version:1}));
assert(!context.currentSegmentAsset(shotProject,seg,{...oldAsset,segment_version:1,script_id:'other'}));
assert(context.currentSegmentAsset({...shotProject,legacy:true},seg,oldAsset));
vm.runInContext("project={id:'p'}",context);
const history=context.mediaGroups([oldAsset],[{id:'a',position:1}],shotProject,seg);
assert(history.includes('尚无当前素材')&&history.includes('历史候选'));
const oldActive={...job('old-active','a','running'),segment_version:0,detail:'旧视频'};
const currentActive={...job('new-active','a','running'),detail:'当前视频'};
assert(context.shotStatus({...shotProject,jobs:[oldActive,currentActive]},{id:'a',segment_id:'s'}).includes('当前视频'));
const currentArt={...job('new-art','a','running'),kind:'art',detail:'当前首帧'};
assert(context.shotStatus({...shotProject,jobs:[oldActive,currentArt]},{id:'a',segment_id:'s'}).includes('当前首帧'));
assert(context.oldVersionWork({...shotProject,jobs:[oldActive,currentArt]},seg).includes('旧版本仍有 1 个'));
assert(context.shotStatus({...shotProject,jobs:[oldActive],assets:[]},{id:'a',segment_id:'s'}).includes('旧版本'));
assert(context.shotStatus({...shotProject,jobs:[oldActive]},{id:'a',segment_id:'s'}).includes('文件缺失'));
const currentVideo={...oldAsset,segment_version:1,review:'uninspected'};
assert(context.shotStatus({...shotProject,jobs:[oldActive],assets:[currentVideo]},{id:'a',segment_id:'s'}).includes('视频已生成'));
assert(context.oldVersionWork({...shotProject,jobs:[oldActive],assets:[currentVideo]},seg).includes('旧版本仍有 1 个'));
const reviewedSeg={...seg,stage:'首帧'};
const visualReview={shot_id:'a',stage:'首帧',segment_version:1,script_id:'v',verdict:'uninspected',evidence:'待核对',visual_evidence:{job_id:'j',observation_id:'o'}};
assert(context.shotStatus({...shotProject,segments:[reviewedSeg],reviews:[visualReview]},{id:'a',segment_id:'s'}).includes('已记录附图凭据'));
const videoReview={shot_id:'a',stage:'视频',segment_version:1,script_id:'v',verdict:'uninspected',evidence:'未试听 <script>危险</script>'};
const videoHistory=context.videoReviewHistory({...shotProject,segments:[{...seg,stage:'剪辑',version:2}],reviews:[videoReview]},{id:'a'});
assert(videoHistory.includes('段落版本 1')&&videoHistory.includes('未试听')&&videoHistory.includes('待检查'));
assert(!videoHistory.includes('<script>危险</script>')&&videoHistory.includes('&lt;script&gt;'));
assert(context.videoReviewHistory({...shotProject,reviews:[{...videoReview,video_sample_evidence:{job_id:'j'}}]},{id:'a'}).includes('记录时已核对抽样来源'));
assert.strictEqual(context.videoReviewHistory({...shotProject,reviews:[videoReview]},{id:'other'}),'');
assert(context.missingAssetStatus({...shotProject,assets:[{...shotProject.assets[0],segment_id:'s'}]},seg).includes('文件缺失 1 个'));
const recoveryAsset={...shotProject.assets[0],id:'asset1',segment_id:'s',file_present:true};
const pendingRecovery={kind:'asset_file_restored',state:'conflict',payload:JSON.stringify({request:{asset_id:'asset1'}})};
assert(context.missingAssetStatus({...shotProject,assets:[recoveryAsset],events:[pendingRecovery]},seg).includes('素材恢复待核对 1 个'));
assert(!context.assetAvailable({file_present:false}));assert(!context.assetAvailable({file_present:null}));
assert(context.assetAvailable({file_present:true}));
const missingAsset={segment_id:'s',kind:'image',state:'candidate',file_present:false,segment_version:0,script_id:'v'};
assert.strictEqual(context.missingAssetStatus({legacy:false,assets:[missingAsset],events:[]},seg),'');
assert(context.missingAssetStatus({legacy:false,assets:[{...missingAsset,segment_version:1}],events:[]},seg).includes('文件缺失'));
assert.notStrictEqual(context.assetPresenceSignature(shotProject),context.assetPresenceSignature({...shotProject,assets:[{...shotProject.assets[0],file_present:true}]}));
assert(context.activityText({kind:'preview_failed',state:'pending',payload:JSON.stringify({reason:'镜头顺序不一致'})},original).includes('镜头顺序不一致'));
assert(context.activityText({kind:'coordination_required',state:'pending',payload:JSON.stringify({reason:'图片观察相同输入再次失败，需核对已有排查和任务状态'})},original).includes('图片观察相同输入再次失败'));
assert(context.activityText({kind:'coordination_required',state:'pending',payload:JSON.stringify({reason:'系统无法找到引擎操作锁的进程'})},original).includes('无法找到引擎操作锁的进程'));
const sig=context.detailSignature(original,seg);
assert.notStrictEqual(sig,context.detailSignature(original,{...seg,version:2}));
assert.notStrictEqual(sig,context.detailSignature({...original,events:[{id:'write',kind:'storyboard_write',state:'completed',updated:'now'}]},seg));
assert.notStrictEqual(sig,context.detailSignature(original,{...seg,storyboard_review_stale:true}));
assert.notStrictEqual(sig,context.detailSignature({...original,storyboard_content_signature:'changed'},seg));
for(const state of ['historical','历史预览','needs_review'])assert(context.historicalPreview({state,script_id:'v'},seg),state);
assert(context.historicalPreview({state:'candidate',script_id:'old'},seg));
assert(!context.historicalPreview({state:'candidate',script_id:'v'},seg));
const noticePreview={id:'pv',state:'candidate',script_id:'v'},noticeBase={script_id:'v',automation_enabled:true,paused:false,
 segments:[{id:'s',version:2,script_id:'v'}],events:[{kind:'preview_ready',state:'pending',payload:JSON.stringify({asset_id:'pv'})}],
 jobs:[{kind:'video',state:'submitted',segment_id:'s',segment_version:2,script_id:'v'}]};
assert(context.previewNotificationStatus(noticeBase,noticePreview).includes('当前视频仍在处理'));
assert(context.previewNotificationStatus(noticeBase,{...noticePreview,file_present:false}).includes('文件不可用'));
assert(context.previewNotificationStatus({...noticeBase,paused:true},noticePreview).includes('项目暂停'));
assert(context.previewNotificationStatus({...noticeBase,jobs:[{...noticeBase.jobs[0],state:'unknown'}]},noticePreview).includes('等待发送'));
assert(context.previewNotificationStatus({...noticeBase,jobs:[{...noticeBase.jobs[0],segment_version:1}]},noticePreview).includes('等待发送'));
const oldCheck={id:'old-check',kind:'local_continuation',state:'pending',payload:JSON.stringify({reason:'旧视频可替换预览占位',preview_asset_id:'pv'})};
assert(context.previewNotificationStatus({...noticeBase,jobs:[],events:[...noticeBase.events,oldCheck]},noticePreview).includes('通知暂缓'));
assert(context.previewNotificationStatus({...noticeBase,jobs:[{kind:'codex',state:'unknown',request_key:'local:old-check'}],events:[...noticeBase.events,{...oldCheck,state:'claimed'}]},noticePreview).includes('等待发送'));
assert.strictEqual(context.previewNotificationStatus(noticeBase,{...noticePreview,state:'historical'}),'');
assert.strictEqual(context.timelineMismatch({segments:[],duration:60}),'');
assert.strictEqual(context.timelineMismatch({segments:[{end:60.02}],duration:60}),'');
assert(context.timelineMismatch({segments:[{end:55},{end:64}],duration:60}).includes('64 秒'));
assert(context.cinemaFields({cut_motivation:'看到反应后切镜'}).some(([label,value])=>label.includes('切镜动机')&&value==='看到反应后切镜'));
assert(context.cinemaFields(null).every(([,value])=>value===undefined));
const reviewEvent={id:'timing',kind:'local_continuation',state:'pending',payload:JSON.stringify({reason:'预览时间轴需核对',script_id:'v',preview_asset_id:'a'})};
let reviewProject={script_id:'v',automation_enabled:false,events:[reviewEvent],jobs:[]};
assert(context.previewTimingStatus(reviewProject,{id:'a'}).includes('自动制作未启用'));
assert(context.previewTimingStatus({...reviewProject,paused:true},{id:'a'}).includes('项目已暂停'));
assert(context.previewTimingStatus({...reviewProject,engine_hold:{reason:'hold'}},{id:'a'}).includes('引擎停止标记'));
reviewProject={...reviewProject,automation_enabled:true,events:[{...reviewEvent,state:'claimed'}],jobs:[{kind:'codex',state:'running',request_key:'local:timing'}]};
assert(context.previewTimingStatus(reviewProject,{id:'new'}).includes('正在复核'));
assert.strictEqual(context.previewTimingStatus({...reviewProject,jobs:[]},{id:'new'}),'');
const videoEvent={id:'video-review',kind:'local_continuation',state:'pending',payload:JSON.stringify({reason:'视频审查需复核',script_id:'v',preview_asset_id:'a'})};
let videoProject={script_id:'v',automation_enabled:false,events:[videoEvent],jobs:[]};
assert(context.previewVideoReviewStatus(videoProject,{id:'a'}).includes('自动制作未启用'));
assert(context.previewVideoReviewStatus({...videoProject,paused:true},{id:'a'}).includes('项目已暂停'));
assert(context.previewVideoReviewStatus({...videoProject,engine_hold:{reason:'hold'}},{id:'a'}).includes('停止标记'));
assert.strictEqual(context.previewVideoReviewStatus(videoProject,{id:'other'}),'');
videoProject={...videoProject,automation_enabled:true,events:[{...videoEvent,state:'claimed'}],jobs:[{kind:'codex',state:'running',request_key:'local:video-review'}]};
assert(context.previewVideoReviewStatus(videoProject,{id:'a'}).includes('正在复核'));
assert.strictEqual(context.previewVideoReviewStatus(videoProject,{id:'other',issues:''}),'');
assert(!context.previewVideoReviewStatus(videoProject,{id:'a'}).includes('通知暂缓'));
videoProject.jobs[0].state='unknown';
assert(context.previewVideoReviewStatus(videoProject,{id:'a'}).includes('状态待核实'));
const audioEvent={id:'audio-review',kind:'local_continuation',state:'pending',payload:JSON.stringify({reason:'预览对白需核对',script_id:'v',preview_asset_id:'a'})};
let audioProject={script_id:'v',automation_enabled:false,events:[audioEvent],jobs:[]};
assert(context.previewAudioReviewStatus(audioProject,{id:'a'}).includes('自动制作未启用'));
assert(context.previewAudioReviewStatus({...audioProject,paused:true},{id:'a'}).includes('项目已暂停'));
assert.strictEqual(context.previewAudioReviewStatus(audioProject,{id:'other'}),'');
audioProject={...audioProject,automation_enabled:true,events:[{...audioEvent,state:'claimed'}],jobs:[{kind:'codex',state:'running',request_key:'local:audio-review'}]};
assert(context.previewAudioReviewStatus(audioProject,{id:'a'}).includes('正在核对'));
audioProject.jobs[0].state='unknown';assert(context.previewAudioReviewStatus(audioProject,{id:'a'}).includes('状态待核实'));
(async()=>{
 const checkLabel={textContent:''};
 const checkButton={dataset:{checkObservation:'obs 1'},disabled:false,parentElement:{querySelector:()=>checkLabel}};
 context.wireObservationChecks({querySelectorAll:()=>[checkButton]},{id:'project 1'});
 let checkedPath='';context.api=async path=>{checkedPath=path;return {current_version:true,inputs_match:true}};
 await checkButton.onclick();
 assert(checkedPath.includes('project%201/visual-observations/obs%201/check'));
 assert(checkLabel.textContent.includes('不代表审查通过'));assert.strictEqual(checkButton.disabled,false);
 context.api=async()=>({current_version:true,inputs_match:true,binding_state:'different'});await checkButton.onclick();
 assert(checkLabel.textContent.includes('当前绑定的是另一张首帧'));
 context.api=async()=>({current_version:true,inputs_match:true,binding_state:'unavailable'});await checkButton.onclick();
 assert(checkLabel.textContent.includes('当前绑定首帧不可核实'));
 context.api=async()=>({current_version:true,inputs_match:false});await checkButton.onclick();
 assert(checkLabel.textContent.includes('需重新观察'));
 context.api=async()=>({current_version:false,inputs_match:true});await checkButton.onclick();
 assert(checkLabel.textContent.includes('历史版本'));
 context.api=async()=>{throw new Error('连接中断')};await checkButton.onclick();
 assert(checkLabel.textContent.includes('核对失败'));assert.strictEqual(checkButton.disabled,false);
 let rollbackModal='';context.showModal=html=>{rollbackModal=html};
 vm.runInContext("project={legacy:false,segments:[{id:'s',stage:'视频',position:1,title:'测试',version:1}],jobs:[{segment_id:'s',kind:'video',state:'unknown'}]}",context);
 context.rollback('s','分镜');assert(rollbackModal.includes('状态不明'));assert(rollbackModal.includes('确认后才回退'));
 vm.runInContext('project=null',context);
 const old=[{id:'p',name:'故事',paused:0,state:'讨论',duration:60,aspect:'9:16',updated:'old'}];
 const updated=[{...old[0],state:'制作中',updated:'new'}];
 assert.notStrictEqual(context.homeSignature(old),context.homeSignature(updated));
 const card={dataset:{id:'p'}},container={innerHTML:'',querySelectorAll:()=>[card]};
 context.document.querySelector=selector=>selector==='#home-projects'?container:{};
 context.renderHomeProjects(updated);
 assert(container.innerHTML.includes('制作中'));
 assert.strictEqual(typeof card.onclick,'function');
 vm.runInContext('homeProjectSignature='+JSON.stringify(context.homeSignature(old)),context);
 let rendered=null,calls=[];
 context.api=async path=>{calls.push(path);return path==='/api/config'?{}:{projects:updated}};
 context.connectionStatus=()=>{};
 context.renderHomeProjects=projects=>{rendered=projects};
 await context.refreshHomeConfig();
 assert.deepStrictEqual(calls.sort(),['/api/config','/api/projects']);
 assert.strictEqual(rendered,updated);
 let resolveFirst,resolveSecond;
 context.clearInterval=()=>{};context.setInterval=()=>1;
 context.location={pathname:'/',search:'',hash:''};context.history={pushState:()=>{}};
 context.renderProject=()=>{};
 context.api=path=>new Promise(resolve=>{
  if(path.endsWith('/first'))resolveFirst=resolve;
  else if(path.endsWith('/second'))resolveSecond=resolve;
 });
 const first=context.openProject('first'),second=context.openProject('second');
 resolveSecond({id:'second',version:1});await second;
 resolveFirst({id:'first',version:1});await first;
 assert.strictEqual(vm.runInContext('project.id',context),'second');
 let resolveOld,resolveNew;
 context.api=path=>path==='/api/config'?Promise.resolve({}):new Promise(resolve=>{
  if(!resolveOld)resolveOld=resolve;else resolveNew=resolve;
 });
 const slow=context.refresh(),fast=context.refresh();
 resolveNew({id:'second',version:3});await fast;
 resolveOld({id:'second',version:2});await slow;
 assert.strictEqual(vm.runInContext('project.version',context),3);
 let resolveDuringModal;
 context.api=path=>path==='/api/config'?Promise.resolve({}):new Promise(resolve=>{resolveDuringModal=resolve});
 const beforeModal=context.refresh();
 vm.runInContext('modal.open=true',context);
 resolveDuringModal({id:'second',version:4});await beforeModal;
 assert.strictEqual(vm.runInContext('project.version',context),3);
 vm.runInContext('modal.open=false;project.automation_enabled=false',context);
 let rerenders=0;context.renderProject=()=>{rerenders++};
 context.api=async path=>path==='/api/config'?{}:{id:'second',version:3,automation_enabled:true};
 await context.refresh();
 assert.strictEqual(rerenders,1);
 assert.strictEqual(vm.runInContext('project.automation_enabled',context),true);
 const latest={id:'second',version:3,automation_enabled:true,segments:[],assets:[],shots:[],progress:{revision:'one',jobs:[]}};
 vm.runInContext('project='+JSON.stringify(latest),context);
 const paths=[];
 let revision='one';
 context.api=async path=>{
  paths.push(path);
  if(path==='/api/config')return {};
  if(path.endsWith('/progress'))return {revision};
  return {...latest,progress:{revision}};
 };
 await context.refresh();
 assert.deepStrictEqual(paths,['/api/projects/second/progress','/api/config']);
 paths.length=0;revision='two';
 await context.refresh();
 assert.deepStrictEqual(paths,['/api/projects/second/progress','/api/config','/api/projects/second']);
 assert.strictEqual(vm.runInContext('project.progress.revision',context),'two');
 const cue=context.boardProgress({...latest,progress:{waiting:'有任务待核实',jobs:[
  {id:'j-codex',kind:'codex',state:'unknown'},{id:'j-edit',kind:'edit',state:'unknown'},{id:'j-video',kind:'video',state:'unknown'}
 ]}});
 assert(cue.includes('data-reconcile="j-codex"')&&cue.includes('data-reconcile="j-edit"')&&!cue.includes('data-reconcile="j-video"'));
 const film={id:'film',state:'candidate',script_id:'v',issues:'原记录'};
 const screen={script_id:'v',av_review:{asset_id:'film',unverified:1,findings:[{from_shot:'S01',to_shot:'S02',time:2.5,level:'blocker',message:'视线 <错位>'}]}};
 const issues=context.previewIssues(screen,film);
 assert(issues.includes('S01 → S02')&&issues.includes('2.5 秒')&&issues.includes('视线 &lt;错位&gt;')&&issues.includes('原记录'));
 assert(!context.previewIssues(screen,{...film,state:'historical'}).includes('错位'));
 assert(!context.previewIssues(screen,{...film,id:'different'}).includes('错位'));
 let confirmRetry,posted;
 context.crypto={randomUUID:()=>'fixed'};
 context.showModal=(html,handler)=>{assert(html.includes('480p')&&html.includes('$0.11'));confirmRetry=handler};
 context.api=async (url,data)=>{
  if(url.endsWith('/retry-plan'))return {model:'grok',duration:5,resolution:'480p',image_count:1,pricing:{amount:'0.11'},plan_id:'displayed'};
  posted=data;
 };
 context.openProject=async()=>{};
 await context.retryJob('failed');
 await confirmRetry();
 assert.strictEqual(posted.plan_id,'displayed');
 assert.strictEqual(posted.request_key,'manual-fixed');
})().catch(err=>{console.error(err);process.exitCode=1});
'''
        subprocess.run(['node', '-e', script], input=dashboard_source(),check=True, capture_output=True, text=True)
