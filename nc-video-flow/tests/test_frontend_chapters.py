"""Exercise chapter progress and navigation in the actual dashboard scripts."""
import json
import shutil
import subprocess
import unittest

from frontend_source import dashboard_scripts


@unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute dashboard code')
class ChapterDashboardTests(unittest.TestCase):
    def dashboard(self, assertions):
        setup = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
const scripts=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const nodes=new Map();
function node(key){
 if(!nodes.has(key))nodes.set(key,{dataset:{},addEventListener(){},querySelectorAll:()=>[],querySelector:()=>null});
 return nodes.get(key);
}
const view=node('#view'),ctx=vm.createContext({document:{querySelector:node,querySelectorAll:()=>[]}});
for(const [name,source] of scripts)vm.runInContext(source,ctx,{filename:name});
const segments=[1,1,2,3].map((chapter,index)=>({
 id:'s'+index,chapter,chapter_title:['','<入局>','转折','归来'][chapter],position:index+1,title:'段'+index,
 start:index*5,end:index*5+5,version:2,script_id:'v',stage:['剪辑','视频','首帧','完成'][index],
 status:index===2?'blocked':'pending',media:{images:index===2?0:1,videos:index===0||index===3?1:0}
}));
const shots=segments.map(s=>({id:'h'+s.position,segment_id:s.id,title:'镜'+s.position}));
const p={id:'p',name:'小说',duration:20,script_id:'v',budget:1,scripts:[],assets:[],reviews:[],events:[],segments,shots,
 jobs:[{segment_id:'s1',segment_version:2,script_id:'v',state:'submitted',kind:'video'},
       {segment_id:'s3',segment_version:1,script_id:'v',state:'failed',kind:'director'}]};
"""
        run = subprocess.run(['node', '-e', setup + assertions], input=json.dumps(dashboard_scripts()),
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_one_global_timeline_and_current_chapter_metrics(self):
        self.dashboard(r"""
ctx.snapshot=p;
vm.runInContext('project=snapshot;renderProject()',ctx);
assert.equal(view.innerHTML.match(/id="project-preview"/g).length,1);
const list=ctx.segmentBoardHTML(p);
assert(list.includes('共 3 章，按全剧段落顺序统一剪辑'));
assert.deepEqual([...list.matchAll(/data-id="(s\d+)"/g)].map(m=>m[1]),['s0','s1','s2','s3']);
const groups=list.split('<details class="chapter-group"').slice(1).map(s=>s.split('</summary>')[0]);
assert.equal(groups.length,3);
for(const text of ['第 1 章 · &lt;入局&gt;','首帧 2/2','视频 1/2','进入剪辑 1/2 段','视频进行中'])
 assert(groups[0].includes(text),text);
assert(groups[1].includes('1 段异常'));
assert(groups[2].includes('段落已完成'));
const partial={...p,chapters:[segments[0],segments[2],segments[3]],segments:[]};
assert.equal(ctx.segmentBoardHTML(partial).match(/待拆段/g).length,3);
partial.segments=segments.map((s,i)=>i===2?{...s,chapter:null}:s);
assert.deepEqual([...ctx.segmentBoardHTML(partial).matchAll(/data-id="(s\d+)"/g)].map(m=>m[1]),['s0','s1','s2','s3']);
assert(!groups[2].includes('异常'));
assert(!list.includes('<入局>'));
segments[2].status='待检查';
assert(ctx.segmentBoardHTML(p).includes('1 段待核'));
const header=ctx.segmentHeaderHTML(p,segments[2]);
assert(header.includes('第 2 章 · 转折')&&header.includes('段落 03'));
assert(header.includes('data-segment-go="s1"')&&header.includes('data-segment-go="s3"'));
assert(ctx.mediaPane(p).includes('第 2 章 · 转折 · 段落 03'));
const single={...p,segments:segments.slice(0,2)};
assert(!ctx.segmentBoardHTML(single).includes('chapter-group'));
delete segments[0].chapter;
assert(!ctx.segmentHeaderHTML(single,segments[0]).includes('sd-chapter'));
assert(!ctx.mediaPane(single).includes('第 1 章'));
vm.runInContext("segmentMode='board'",ctx);
const board=ctx.segmentBoardHTML(p);
assert(board.includes('第 2 章 · 10–15 秒'));
assert(board.includes('data-rollback="s2"')&&!board.includes('chapter-group'));
""")

    def test_jump_opens_target_and_live_refresh_keeps_user_choice(self):
        self.dashboard(r"""
const chapters=['1','2','3'].map(chapter=>({dataset:{chapter},open:false}));
const jump={value:'s2'},target={dataset:{openSegment:'s2'},closest:()=>chapters[1],
 focus(){assert(chapters[1].open);this.focused=true},scrollIntoView(){this.visible=true}};
view.className='workbench';view.dataset.project='p';
view.querySelector=sel=>sel==='.segment-jump select'?jump:null;
view.querySelectorAll=sel=>({'.segment-jump select':[jump],'.segment-open':[target],'.chapter-group':chapters,
 '.chapter-group[open]':chapters.filter(c=>c.open)})[sel]||[];
ctx.wireSegmentCards(p);
jump.onchange();
assert(target.focused&&target.visible);
assert.deepEqual(chapters.map(c=>c.open),[false,true,false]);
const saved=ctx.readBoardState();
chapters[1].open=false;
ctx.restoreBoardState({...p,id:'other'},saved);
assert(!chapters[1].open);
ctx.restoreBoardState(p,saved);
assert.deepEqual(chapters.map(c=>c.open),[false,true,false]);
""")
