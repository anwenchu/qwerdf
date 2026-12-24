"""Exercise the paired editor with inert text fixtures, intercepting every encoder invocation."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from video_flow import compatibility, delivery, production_prompt
from video_flow.engine import ENGINE
from video_flow.store import Conflict

SCRIPTS = ENGINE / 'skills/nc-drama/scripts'


class CompatibilityTests(unittest.TestCase):
    def test_missing_feature_stops_start_even_with_auto_script(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {'VIDEO_FLOW_ENGINE':td}):
            root = Path(td) / 'skills/nc-drama'
            (root / 'scripts').mkdir(parents=True)
            for name in compatibility.ENTRYPOINTS:
                (root / 'scripts' / name).touch()
            with self.assertRaises(Conflict):
                compatibility.require_compatible()
            legacy = sorted(compatibility.REQUIRED - {'verified_delivery'})
            (root / 'engine_capabilities.json').write_text(json.dumps(dict(features=legacy, protocol=compatibility.WORKBENCH_PROTOCOL)))
            with self.assertRaisesRegex(Conflict, 'verified_delivery'):
                compatibility.require_compatible()
            features = sorted(compatibility.REQUIRED - {'explicit_takes'})
            (root / 'engine_capabilities.json').write_text(json.dumps(dict(features=features, protocol=compatibility.WORKBENCH_PROTOCOL)))
            with self.assertRaisesRegex(Conflict, 'explicit_takes'):
                compatibility.require_compatible()
            (root / 'engine_capabilities.json').write_text(json.dumps(dict(features=features, protocol=2)))
            with self.assertRaisesRegex(Conflict, '协议'):
                compatibility.require_compatible()
            for extra in ([], ['music_cues_v1']):
                (root / 'engine_capabilities.json').write_text(json.dumps(dict(
                    features=sorted(compatibility.REQUIRED)+extra, protocol=compatibility.WORKBENCH_PROTOCOL)))
                if extra:
                    with self.assertRaisesRegex(Conflict, 'music.py'):
                        compatibility.require_compatible()
                    (root / 'scripts/music.py').touch()
                compatibility.require_compatible()

    def test_scoped_prompt_has_neighbours_without_unrelated_stage_instructions(self):
        segments = [dict(position=i,id='s'+str(i),version=4,stage='剪辑',script_id='x') for i in range(6)]
        project = dict(segments=segments,id='p',path='/fixture')
        job = dict(id='j',script_id='x')
        stage, focus = production_prompt.task_scope(project, 'video_result', {'segment_id':'s3'})
        self.assertEqual(stage, '视频')
        self.assertEqual([s['id'] for s in focus], ['s2','s3','s4'])
        self.assertEqual([s['target'] for s in focus], [False, True, False])
        text = production_prompt.build(project, job, '/tmp', 'engine', stage=stage, focus=focus)
        self.assertIn('av-review', text)
        self.assertIn('guide p', text)
        self.assertNotIn('art-ref-plan', text)
        self.assertIn('art-ref-plan', production_prompt.guide('p','首帧'))
        self.assertLess(len(text), 9000)

    def test_simulation_guidance_not_enabled_by_scenario_alone(self):
        from video_flow.simulation_prompts import guidance
        with patch.dict(os.environ, {'VIDEO_FLOW_SIMULATION':'0'}), self.assertRaises(ValueError):
            guidance({}, 'preview_failed', '', [])


@unittest.skipUnless((SCRIPTS/'edit.py').is_file(), 'Requires the linked AutoDrama engine')
class PairedEditorTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(sys,'path',[str(SCRIPTS),*sys.path]))
        import edit, workflow
        self.edit, self.workflow = edit, workflow
        self.root = root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        (root/'outputs').mkdir()
        self.config = dict(auto_flow=dict(version=1,authorized=True),width=720,height=1280,fps=25,audio_mode='native')
        self.shot = dict(id='S001',seconds=6,edit={'in':1,'out':4},selected_take='old')
        self.job = 'j'+'a'*32
        self.takes = []
        for k in ('old','new'):
            (root/k).write_text('inert '+k)
            self.takes.append(dict(id=k,file=k,shot_id='S001',status='downloaded',
                                   sha256=delivery.sha(root/k),fingerprint='same'))
        self.commands = []
        self.duration = 7
        self.frames = 75
        self.unreadable = set()
        def intercept(command, **kwargs):
            if command[-1] == '-':
                if Path(command[command.index('-i')+1]).name in self.unreadable:
                    raise ValueError('decode failed')
                return ''
            self.commands.append(command)
            Path(command[-1]).write_bytes(b'no encoded media')
            return ''
        for key, value in dict(run=intercept,binary=lambda *_:'intercepted',
                               inputs=lambda *_:'same',probe=lambda *_:dict(duration=self.duration,audio=True),
                               frame_count=lambda *_:self.frames,compile_graphics=lambda *_:None).items():
            stack.enter_context(patch.object(edit,key,value))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(patch('subprocess.Popen', side_effect=AssertionError('unexpected encoder')))

    def render(self, explicit=False):
        (self.root/'tasks.json').write_text(json.dumps(dict(takes=self.takes)))
        out = self.edit.render(self.root,self.config,{'shots':[self.shot]},preview=True,
                               preflight_shots=['S001'] if explicit else None,preview_job_id=self.job)
        self.assertEqual(out.name, 'preview-'+self.job+'.mp4')
        manifest = delivery.capture(self.root,str(out.relative_to(self.root)),self.job)
        self.assertTrue(manifest['verified'],manifest)
        return manifest['clips'][0]

    def test_choice_beats_newer_and_cannot_overwrite(self):
        self.assertTrue(compatibility.status(ENGINE)['compatible'])
        clip = self.render(True)
        self.assertEqual((clip['take'],clip['source_path'],clip['in'],clip['out']),('old','old',1,4))
        with self.assertRaisesRegex(ValueError, '禁止覆盖'):
            self.render(True)

    def test_explicit_unavailable_never_falls_back(self):
        self.unreadable.add('old')
        with self.assertRaisesRegex(ValueError,'指定候选不可用'):
            self.render(True)
        self.assertFalse(self.commands)

    def test_duplicate_take_is_ambiguous(self):
        self.takes.append(dict(self.takes[0]))
        with self.assertRaisesRegex(ValueError, '不唯一'):
            self.render(True)

    def test_default_and_failed_newer_keep_real_duration(self):
        self.assertEqual(self.render()['take'], 'new')
        self.job = 'j'+'b'*32
        self.unreadable.add('new')
        fallback = self.render()
        self.assertEqual(fallback['take'], 'old')
        self.assertIn('decode_failure',fallback['risks'])
        self.assertEqual(fallback['duration'],3)

    def test_missing_and_frame_placeholders_share_frame_floor_with_video(self):
        self.shot['edit']['out'] = 4.021
        self.assertEqual(self.render()['duration'],3)
        self.takes.clear()
        self.job = 'j'+'b'*32
        self.assertEqual(self.render()['placeholder_kind'],'missing')
        self.job = 'j'+'c'*32
        self.shot['first_frame'] = 'old'
        self.assertEqual(self.render()['placeholder_kind'],'first_frame')
        self.assertEqual([float(cmd[cmd.index('-t')+1]) for cmd in self.commands if '-t' in cmd],[3,3,3])

    def test_padding_is_a_relative_interval_and_stale_is_separate(self):
        self.duration = 3.5
        self.takes[-1]['fingerprint'] = 'previous'
        clip = self.render()
        self.assertEqual(clip['padding'],[{'start':2.5,'end':3}])
        self.assertEqual(set(clip['risks']),{'padded','stale_input'})

    def test_actual_frame_mismatch_never_publishes(self):
        self.frames = 74
        with self.assertRaisesRegex(ValueError, '实际帧数'):
            self.render()
        self.assertEqual(list((self.root/'outputs').iterdir()), [])

    def test_explicit_sequence_records_exact_cut_without_switching_project_selection(self):
        workflow = self.workflow
        self.shot['selected_take'] = 'new'
        state = {'cuts':[]}
        (self.root/'tasks.json').write_text(json.dumps(dict(takes=self.takes)))
        def intercept(command):
            Path(command[-1]).write_bytes(b'fixture for cut binding')
        with patch.object(workflow,'ready',return_value=state), patch.object(workflow,'state',return_value=state), \
             patch.object(workflow,'take_binding',return_value='binding'), patch.object(workflow,'cut_binding',return_value='cut'), \
             patch.object(workflow,'run',side_effect=intercept):
            cut = workflow.assemble(self.root,self.config,{'shots':[self.shot]},'sequence',['S001'],['old'])
        self.assertEqual(cut['clips'][0]['take'],'old')
        self.assertEqual(cut['clips'][0]['duration'],3)
        self.assertEqual(self.shot['selected_take'],'new')
