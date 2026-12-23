"""Exercise paper-cut, raw-clip and preview labels in the shipped dashboard."""
import json
import shutil
import subprocess
import unittest

from frontend_source import dashboard_scripts


@unittest.skipUnless(shutil.which('node'), 'Node.js is needed to execute dashboard code')
class CutTimingDashboardTests(unittest.TestCase):
    def test_duration_labels_require_corresponding_evidence(self):
        source = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
const ctx=vm.createContext({document:{querySelector:()=>({})}});
for(const [name,source] of JSON.parse(require('node:fs').readFileSync(0,'utf8')))
 vm.runInContext(source,ctx,{filename:name});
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
"""
        result = subprocess.run(['node', '-e', source], input=json.dumps(dashboard_scripts()),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
