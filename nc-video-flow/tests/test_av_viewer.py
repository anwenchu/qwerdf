"""Offline HTML review, with inert text files and a fake native player."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from urllib.parse import quote

from video_flow.av_viewer import render_html


class OfflineReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.video = root / '原片 #%?.txt'
        self.candidate = root / '同镜 " &.txt'
        self.video.write_text('source')
        self.candidate.write_text('alternate')
        self.output = root / '核对' / '审片.html'
        self.shots = [dict(shot=f'S{i+25:03d}', start=i*2, end=i*2+2,
                           status='uninspected', issues=[]) for i in range(8)]
        cuts = [dict(from_shot=a['shot'], to_shot=b['shot'], time=a['end'],
                     seek=a['end']-1, end=a['end']+1, issues=[])
                for a, b in zip(self.shots, self.shots[1:])]
        self.report = dict(title='钥匙', clips=self.shots, cuts=cuts,
                           decisions=[dict(start=0, end=1, note='刪掉停顿')],
                           alternatives=[dict(shot='S025', path=str(self.candidate),
                                              start=0, end=7, note='听句末')])

    def render(self):
        path = render_html(self.report, self.video, self.output)
        self.assertEqual(path, self.output)
        return path.read_text(encoding='utf-8')

    def test_seven_cuts_shots_placeholders_and_zero(self):
        self.report['summary'] = dict(shots=8, cuts=7, issues=21, unverified=12)
        self.shots[0].update(transcript='转写的台词', mouth_note='嘴部被遮挡',
            dialogue=[dict(start=0, end=.8, text='等我', speaker='甲', delivery='on_screen')],
            issues=[dict(time=0, level='warning', message='请核对句尾')])
        self.shots[1].update(placeholder=True, status='inspected')
        content = self.render()
        self.assertEqual(content.count('data-target="cut-'), 7)
        self.assertEqual(content.count('0.5× 慢放复播'), 7)
        self.assertEqual(content.count('播放本镜'), 8)
        for value in ['<h1>钥匙</h1>', '<b>21</b>问题', '<b>12</b>待核实', '含占位 · 待核实',
                      '转写的台词', '嘴部被遮挡', '等我', '请核对句尾', 'data-at="0.0"',
                      'data-from="0.0" data-to="0.8"', 'data-skip="0.0" data-until="1.0"',
                      '不能据此确认逐帧剪辑效果', '候选试播 · 7 秒', '原镜回看', '返回原片']:
            self.assertIn(value, content)
        self.assertEqual(content.count('<video '), 1)
        self.assertEqual(self.video.read_text(), 'source')
        self.assertEqual(self.candidate.read_text(), 'alternate')
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])

    def test_editor_marks_and_plans_have_distinct_playback_labels(self):
        self.shots[0]['dialogue'] = [dict(start=.1, end=.5, timing_source='marked'),
                                     dict(start=.7, end=1.6, timing_source='planned')]
        self.report['cuts'][0]['pause_seconds'] = .6
        content = self.render()
        for label in ('剪辑标注', '计划时段', '对白时窗间隔'):
            self.assertIn(label, content)

    def test_escaped_fields_no_absolute_paths_or_remote_resources(self):
        payload = '</script><img src="https://example.org/" onerror="bad()">'
        self.report.update(title=payload, note=payload)
        self.report['decisions'][0]['note'] = payload
        self.report['alternatives'][0].update(note=payload, shot=payload)
        self.shots[0].update(shot=payload, transcript=payload, mouth_note=payload,
            dialogue=[dict(speaker=payload, text=payload)], issues=[dict(message=payload)])
        page = self.render()
        self.assertIn('&lt;/script&gt;', page)
        self.assertNotIn('<img', page)
        self.assertEqual(page.count('</script>'), 1)
        self.assertNotIn(str(self.video.parent), page)
        self.assertIn('src="../' + quote(self.video.name) + '"', page)
        self.assertIn('data-video="../' + quote(self.candidate.name) + '"', page)
        self.assertNotIn('src="http', page)

    def test_single_shot_no_edits_and_unknown_dialogue_time(self):
        self.report = dict(clips=[dict(shot='S1', start=0, end=10,
                                       dialogue=[dict(start=None, end=None, text='未知时间')])])
        page = self.render()
        self.assertIn('data-panel="cuts" hidden', page)
        self.assertIn('data-tab="clips" aria-pressed="true"', page)
        self.assertIn('data-mode="trial" aria-pressed="false" disabled', page)
        self.assertIn('未知时间', page)
        self.assertNotIn('候选试播', page)

    def test_candidate_lead_in_stays_within_previous_shot(self):
        self.assertNotIn('>接前镜试播</button>', self.render())
        self.report['alternatives'][0]['shot'] = 'S026'
        page = self.render()
        self.assertIn('data-lead="0.5" data-cut="2.0"', page)
        self.assertIn('>接前镜试播</button>', page)
        self.assertIn('浏览器换源可能短暂停顿，不能据此判断精确声画同步', page)
        self.shots[0]['start'] = 1.6
        self.assertIn('data-lead="1.6" data-cut="2.0"', self.render())

    def test_reject_overwriting_any_input(self):
        self.output.parent.mkdir()
        for source in [self.video, self.candidate]:
            with self.subTest(file=source.name):
                os.link(source, self.output)
                with self.assertRaises(ValueError):
                    self.render()
                self.output.unlink()
        with self.assertRaises(ValueError):
            render_html(self.report, self.video, self.video)
        self.assertEqual(self.video.read_text(), 'source')
        self.assertEqual(self.candidate.read_text(), 'alternate')

    def test_invalid_times_or_unknown_candidate_never_write_output(self):
        for value in [float('inf'), float('nan'), -1, 1, False, '0']:
            self.report['decisions'][0]['start'] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.render()
        self.report['decisions'] = []
        self.report['alternatives'][0]['shot'] = 'unknown'
        with self.assertRaises(ValueError):
            self.render()
        self.assertFalse(self.output.exists())

    def test_script_replay_skip_pause_and_compare(self):
        self.run_js(_PLAYER_SETUP+_PLAYER_TEST)

    def test_reframe_only_enables_trial_and_validates_bounds_and_overlaps(self):
        crop = dict(start=5, end=6, x=.18, y=.14, size=.54, note='<取景>')
        self.report.update(decisions=[], reframes=[dict(crop,start=6,end=7),crop])
        page = self.render()
        self.assertIn('data-mode="trial" aria-pressed="false">试剪', page)
        self.assertIn('放大会损失清晰度', page)
        self.assertIn('&lt;取景&gt;', page)
        self.assertIn('data-crop="5.0" data-end="6.0"', page)
        self.assertLess(page.index('data-crop="5.0"'),page.index('data-crop="6.0"'))
        self.assertEqual(page.count('<video '),1)
        self.run_js(_PLAYER_SETUP+_CROP_TEST)
        for bad in [dict(x=-.1),dict(y=.9),dict(x=.9),dict(size=0),dict(x=True),
                    dict(y=float('nan')),dict(start=6),dict(end=16.2)]:
            self.report['reframes']=[dict(crop,**bad)]
            with self.subTest(bad=bad),self.assertRaises(ValueError):
                self.render()
        self.report['reframes']=[crop,dict(crop,start=5.999,end=7)]
        with self.assertRaises(ValueError):
            self.render()

    def run_js(self, source):
        node = shutil.which('node') or Path.home()/'.cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node'
        if not Path(node).is_file():
            self.skipTest('Node.js unavailable')
        script = re.search(r'<script>(.*?)</script>', self.render(), re.S).group(1)
        result = subprocess.run([str(node), '-e', source], input=script,
            text=True, capture_output=True, timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)


_PLAYER_SETUP = """
const vm = require('vm'), assert = require('node:assert/strict');
const handlers={}, events={};
let src='original%20clip';
const player={readyState:1,duration:16,paused:true,currentTime:0,ended:false,playbackRate:1,
  addEventListener(k,fn){handlers[k]=fn;},
  getAttribute(k){return src;}, setAttribute(k,v){src=v;},
  load(){this.currentTime=0;this.readyState=0;this.duration=NaN;},
  pause(){this.paused=true;handlers.pause();},
  play(){this.paused=false;handlers.play();return Promise.resolve();}
};
const dom={screen:player,position:{},message:{},back:{},version:{}};
const skips=[[0,1],[3,4],[3.5,5],[15,17]].map(([skip,until])=>({dataset:{skip,until}}));
const document={getElementById(k){return dom[k];},
  querySelectorAll(sel){return sel==='[data-skip]'?skips:[];},
  addEventListener(k,fn){events[k]=fn;}};
const env={document,requestAnimationFrame:()=>1,cancelAnimationFrame:()=>{}};
function setup(){
  vm.createContext(env);
  vm.runInContext(require('fs').readFileSync(0,'utf8'),env);
}
function click(dataset){events.click({target:{closest:()=>({dataset,closest:()=>null})}});}
function metadata(seconds){player.readyState=1;player.duration=seconds;handlers.loadedmetadata();}
function tick(t){player.currentTime=t;handlers.timeupdate();}
"""
_PLAYER_TEST = """
setup();
click({at:'0'});
assert.equal(player.currentTime,0);
assert.equal(player.paused,true);
click({from:'0',to:'2',rate:'.5'});
assert.equal(player.playbackRate,.5);
assert.equal(player.paused,false);
tick(2.3);
assert.equal(player.currentTime,2);
assert.equal(player.paused,true);
assert.equal(player.playbackRate,1);
click({mode:'trial'});
click({whole:''});
assert.equal(player.currentTime,1);
tick(3.1);
assert.equal(player.currentTime,5);
tick(15.1);
assert.equal(player.paused,true);
assert.equal(player.currentTime,16);
click({from:'3',to:'4',rate:'1'});
assert.equal(player.paused,true);
click({at:'6'});
const candidate={video:'candidate%23file',shot:'S025',from:'0',to:'7'};
click(candidate);
assert.equal(src,candidate.video);
assert.equal(dom.back.hidden,false);
metadata(12);
assert.equal(player.currentTime,0);
assert.equal(player.paused,false);
tick(3.1);
assert.equal(player.currentTime,3.1);
tick(7.01);
assert.equal(player.paused,true);
assert.equal(player.currentTime,7);
click({back:''});
assert.equal(src,'original%20clip');
metadata(16);
assert.equal(dom.back.hidden,true);
assert.equal(player.currentTime,6);
assert.equal(player.paused,true);
click(candidate);
metadata(7);
click({original:'',from:'0',to:'2',rate:'1'});
metadata(16);
assert.equal(player.currentTime,0);
assert.equal(player.paused,false);
tick(2.1);
assert.equal(player.paused,true);
assert.equal(player.currentTime,2);
const lead={...candidate,from:'1',to:'6',lead:'0.5',cut:'2'};
click({mode:'trial'});
click(lead);
assert.equal(player.currentTime,.5);
assert.equal(src,'original%20clip');
handlers.pause();  // An old native pause event arriving after play().
handlers.seeking();  // The initial automatic seek must not cancel the join.
tick(1.99);
assert.equal(src,'original%20clip');
tick(2.03);
assert.equal(src,candidate.video);
metadata(9);
assert.equal(player.currentTime,1);
assert.equal(player.paused,false);
tick(6.05);
assert.equal(player.currentTime,6);
assert.equal(player.paused,true);
click({back:''});
metadata(16);
assert.equal(player.currentTime,2);
for(const interrupt of [
  ()=>player.pause(),
  ()=>click({mode:'original'}),
  ()=>click({at:'0'}),
  ()=>click({whole:''}),
  ()=>click({from:'1',to:'4',rate:'.5'}),
  ()=>{player.currentTime=1.8;handlers.seeking();}
]){
  click(lead);
  interrupt();
  player.play();
  tick(2.1);
  assert.equal(src,'original%20clip');
}
"""

_CROP_TEST = """
const draws=[];
Object.assign(player,{videoWidth:500,videoHeight:1000,readyState:2});
Object.assign(dom,{cropView:{hidden:true},cropAction:{},cropFrame:{
  getContext(){return {drawImage:(_, ...args)=>draws.push(args)}}
}});
skips.length=0;
const query=document.querySelectorAll;
document.querySelectorAll=s=>s==='[data-crop]'?[{dataset:{crop:5,end:6,x:.18,y:.14,size:.54}}]:query(s);
setup();
tick(5.1);
assert.equal(draws.length,0);
click({mode:'trial'});
assert.deepEqual(draws.at(-1),[90,140,270,540,0,0,500,1000]);
assert.equal(dom.cropView.hidden,false);
click({toggle:''});
assert.equal(player.paused,false);
click({toggle:''});
assert.equal(player.paused,true);
assert.equal(dom.cropView.hidden,false);
click({mode:'original'});
assert.equal(dom.cropView.hidden,true);
click({preview:'',from:'5',to:'6',rate:'1'});
assert.equal(player.currentTime,5);
assert.equal(dom.cropView.hidden,false);
tick(6);
assert.equal(dom.cropView.hidden,true);
assert.equal(player.paused,true);
click({at:'5.3'});
assert.equal(dom.cropView.hidden,false);
click({video:'other',from:'5',to:'6',shot:'S025'});
assert.equal(dom.cropView.hidden,true);
metadata(7);
player.readyState=2;
handlers.loadeddata();
assert.equal(dom.cropView.hidden,true);
"""
