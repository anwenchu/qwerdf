"""Exercise the documented script order and local routes without starting a server."""
import json
import shutil
import subprocess
from types import SimpleNamespace
import unittest

from frontend_source import dashboard_scripts
from video_flow.server import Handler, STATIC, STATIC_ROUTES


class DashboardModulesTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'),'Node.js is needed to execute dashboard code')
    def test_project_links_refresh_and_history_only_read_the_selected_project(self):
        script=r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
const scripts=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const id='p'+'1'.repeat(32),link='#/project/'+id;
async function start(hash){
 const location={hash,pathname:'/',search:'?local=1'},changes=[],calls=[],nodes=new Map(),listeners={};
 const node=key=>{
  if(!nodes.has(key))nodes.set(key,{querySelectorAll:()=>[],querySelector:()=>null,addEventListener(){},dataset:{},
    classList:{add(){},remove(){}},close(){this.open=false}});
  return nodes.get(key);
 };
 const history={};
 for(const method of ['pushState','replaceState'])history[method]=(_state,_title,url)=>{
  changes.push([method,url]);location.hash=new URL(url,'http://localhost/').hash;
 };
 const ctx=vm.createContext({location,history,document:{querySelector:node,querySelectorAll:()=>[]},
  setInterval(){return 1},clearInterval(){},setTimeout(){},
  window:{addEventListener(name,handler){listeners[name]=handler}},
  async fetch(path,options){
   assert(!options.method);calls.push(path);
   const data=path==='/api/config'?{scope:'workspace'}:path==='/api/projects'?{projects:[]}:
    path==='/api/projects/'+id?{id,name:'样例',duration:10,budget:0,segments:[],scripts:[],shots:[],jobs:[],assets:[],reviews:[],events:[]}:null;
   return {ok:!!data,status:data?200:404,json:async()=>data||{error:'项目不存在'}};
  }});
 for(const [name,source] of scripts)await vm.runInContext(source,ctx,{filename:name});
 return {location,calls,changes,ctx,node,project:()=>vm.runInContext('project?.id',ctx),
  async traverse(hash){location.hash=hash;await listeners.hashchange()}};
}
(async()=>{
 const page=await start('');
 await page.ctx.openProject(id);
 assert.equal(page.location.hash,link);
 await page.ctx.openProject(id);
 assert.deepEqual(page.changes,[['pushState','/?local=1'+link]]);
 const fresh=await start(page.location.hash);
 assert.equal(fresh.project(),id);
 assert.deepEqual(fresh.calls.sort(),['/api/config','/api/projects/'+id]);
 assert.equal(fresh.changes.length,0);
 assert.equal(fresh.node('#toast').textContent,undefined);
 await fresh.node('#back').onclick();
 assert.equal(fresh.location.hash,'');
 assert.equal(fresh.project(),undefined);
 assert.equal((await start(fresh.location.hash)).project(),undefined);
 await fresh.traverse(link);
 assert.equal(fresh.project(),id);
 fresh.node('#modal').open=true;
 await fresh.traverse('');
 assert.equal(fresh.node('#modal').open,false);
 assert.equal(fresh.project(),undefined);
 assert.deepEqual(fresh.changes,[['pushState','/?local=1']]);
 for(const tab of ['script','media','review','activity']){
  const deep=await start(link+'/'+tab);
  assert.equal(deep.node('#view').dataset.tab,tab);
  assert.equal(deep.changes.length,0);
  await deep.traverse(link);
  assert.equal(deep.node('#view').dataset.tab,'overview');
 }
 const interrupted=await start(link+'/review');
 const fetchOnline=interrupted.ctx.fetch;
 interrupted.ctx.fetch=async()=>{throw Error('offline')};
 await interrupted.traverse(link+'/media');
 assert.equal(interrupted.project(),undefined);
 assert(interrupted.node('#view').innerHTML.includes('重新读取'));
 interrupted.ctx.fetch=fetchOnline;
 await interrupted.node('#retry-read').onclick();
 assert.equal(interrupted.project(),id);
 assert.equal(interrupted.node('#view').dataset.tab,'media');
 const missingSegment=await start(link+'/segment/s1/h1?tab=plan');
 assert.equal(missingSegment.project(),id);
 assert.equal(missingSegment.location.hash,link);
 assert.deepEqual(missingSegment.changes,[['replaceState','/?local=1'+link]]);
 const gone=await start('#/project/p'+'2'.repeat(32));
 assert.equal(gone.project(),undefined);
 assert.deepEqual(gone.changes,[['replaceState','/?local=1']]);
 assert(gone.node('#toast').textContent.includes('项目不存在'));
 const invalid=await start('#/project/..%2Fdemo');
 assert.deepEqual(invalid.calls.sort(),['/api/config','/api/projects']);
 assert.equal(invalid.location.hash,'');
})().catch(err=>{console.error(err);process.exitCode=1});
"""
        run=subprocess.run(['node','-e',script],input=json.dumps(dashboard_scripts(boot=True)),text=True,
                           capture_output=True,timeout=10)
        self.assertEqual(run.returncode,0,run.stderr)

    def test_each_script_has_exactly_one_static_route(self):
        names=[name for name,_ in dashboard_scripts()]
        self.assertEqual(names[-1],'app.js')
        self.assertEqual(len(names),len(set(names)))
        self.assertEqual({'/'+name for name in names},{url for url in STATIC_ROUTES if url.endswith('.js')})
        handler=Handler.__new__(Handler)
        handler.command='GET'
        handler.server=SimpleNamespace(store=None)
        handler.file=lambda file:file
        for name in names:
            handler.path='/'+name
            self.assertEqual(handler.dispatch(),STATIC/name)
        for path in ('/unknown.js','/../store.py','/static/board.js'):
            handler.path=path
            with self.assertRaises(FileNotFoundError):handler.dispatch()

    @unittest.skipUnless(shutil.which('node'),'Node.js is needed to execute dashboard code')
    def test_separate_script_execution_and_project_and_segment_views(self):
        script=r"""
const assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');
const scripts=JSON.parse(fs.readFileSync(0,'utf8'));
const nodes=new Map();
function node(sel){
 if(!nodes.has(sel))nodes.set(sel,{innerHTML:'',dataset:{},remove(){},addEventListener(){},querySelectorAll:()=>[],querySelector:()=>null});
 return nodes.get(sel);
}
const ctx={document:{querySelector:node,querySelectorAll:()=>[],addEventListener(){}}};
vm.createContext(ctx);
for (const [name,source] of scripts){
 vm.runInContext(source,ctx,{filename:name});
}
ctx.renderHomeProjects([{id:'duplicate',state:'停止',name:'<冲突>',path:'a&b',identity_conflict:true}]);
const card=node('#home-projects').innerHTML;
assert(card.includes('已停止执行')&&card.includes('&lt;冲突&gt;')&&card.includes('a&amp;b'));
assert(!card.includes('data-id='));
const p={id:'p',name:'<项目>',path:'folder',budget:1,script_id:'v',
 scripts:[{id:'v',content:'定稿'},{id:'d',state:'conflict',base_script:'base',content:'<旧草稿>'}],
 segments:[{id:'s',title:'进门',position:1,version:2,stage:'首帧',start:0,end:10,script_id:'v',
   media:{registered_images:1,images:0,videos:0,reviewed_images:0,generation_check:'生成前需绑定首帧'}}],
 assets:[{id:'image',kind:'image',shot_id:'h',segment_id:'s',state:'candidate',file_present:true,current:true,bound:false}],
 shots:[{id:'h',title:'镜头',segment_id:'s'}],jobs:[],reviews:[],events:[],duration:10};
assert.equal(ctx.scriptBase(p).base_script,'v');
assert.equal(ctx.scriptBase({...p,script_id:null}).base_script,null);
assert(ctx.shotStatus(p,p.shots[0]).includes('尚未绑定首帧'));
ctx.snapshot=p;
vm.runInContext('project=snapshot;renderProject()',ctx);
const overview=node('#view').innerHTML;
for (const text of ['&lt;旧草稿&gt;','已登记镜头图 1/1','已绑定首帧 0/1','已审首帧 0/1','生成前需绑定首帧',
 '整片预览','段落进度','最近活动'])assert(overview.includes(text),text);
assert(!overview.includes('<旧草稿>'));
assert.doesNotMatch(overview,/预算|重做占用|budget-edit/);
ctx.openSegment('s');
const detail=node('#view').innerHTML;
for (const text of ['本段剧本原文','定稿','镜头与状态','图片与视频','尚未绑定首帧'])assert(detail.includes(text),text);
assert(!detail.includes('旧草稿'));
const segment=p.segments[0],shot=p.shots[0],image=p.assets[0];
assert(!ctx.shotGallery(p,segment).includes('<img'),'unbound image');
image.bound=true;
assert(ctx.shotGallery(p,segment).includes('/assets/image'));
for(const field of ['usable','current','file_present']){
 image[field]=false;
 assert(!ctx.shotGallery(p,segment).includes('<img'),field);
 image[field]=true;
}
shot.engine_id='S001';
p.release_review={asset_id:'preview',failed:['S001'],pending:[]};
assert(ctx.shotGallery(p,segment).includes('首帧已登记'),'a previous cut cannot mask the current shot status');
p.assets.push({...image,id:'video',kind:'video',review:'uninspected'});
assert(ctx.shotGallery(p,segment).includes('原片未通过'));
assert(ctx.shotReviewHTML(p,shot).includes('本版剪辑 · 原片未通过'));
assert(ctx.shotGallery(p,segment).includes('data-play-clip="video"'));
const video=p.assets[1];
video.script_id='v';video.segment_version=1;
p.reviews=[{stage:'视频',segment_id:'s',shot_id:'h',script_id:'v',segment_version:1,verdict:'fail',
 evidence:'任务 j1，源 SHA256 '+'a'.repeat(64)+'。<镜头>跳轴'}];
const seen=ctx.detailReviews(p,segment,shot);
assert(seen.includes('原片来源版本')&&seen.includes('&lt;镜头&gt;跳轴')&&seen.includes('校验值'));
assert(!seen.includes('暂无独立审查'));
video.current=false;
assert(!ctx.shotGallery(p,segment).includes('data-play-clip'));
assert(!ctx.detailReviews(p,segment,shot).includes('原片来源版本'));
video.current=true;video.script_id='old-script';
assert(!ctx.detailReviews(p,segment,shot).includes('原片来源版本'));
const list=ctx.segmentCard(p,segment);
assert(list.includes('value="分镜"'));
assert(!list.includes('value="视频"'));
assert(!list.includes('value="首帧"'));
assert(!ctx.segmentCard({...p,legacy:true},segment).includes('data-rollback'));
const script=ctx.scriptText('# 标题\n## B001\nD01 人物：<img src=x>');
assert(script.includes('<h3>标题</h3>')&&script.includes('class="dialogue"'));
assert(script.includes('&lt;img src=x&gt;')&&!script.includes('<img'));
"""
        run=subprocess.run(['node','-e',script],input=json.dumps(dashboard_scripts()),text=True,
                           capture_output=True,timeout=10)
        self.assertEqual(run.returncode,0,run.stderr)
