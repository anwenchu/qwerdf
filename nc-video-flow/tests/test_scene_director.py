"""Use a temporary board, the actual engine bridge and the same art plan as the service."""
import hashlib
import json
import unittest
from unittest.mock import patch

import test_api_seconds
import test_parallel_context
from video_flow import (art_definitions, art_plan, paper_cut, parallel_context,
                        production_prompt, storyboard_write, work_context)


def sha(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


class SceneDirectorTests(unittest.TestCase):
    def setUp(self):
        f = test_api_seconds.ApiSecondsTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.store = f.store
        self.pid, self.v, self.root, plan = f.project(dynamic=True)
        self.first = '室内低机位，门占右半幅，锁舌旁一线走廊光'
        group = plan['segments'][0]
        group.update(direction='观众留在门内。一直等门外人回一句。')
        group['shots'][0].update(visual=self.first, camera='锁舌特写，固定')
        group['shots'][1].update(visual='对着半开的门，空走廊', camera='门内平视，保持不动')
        paper = paper_cut.apply(self.store, self.pid, self.v, plan)
        f.handoff(self.pid, self.v)
        self.sid = paper['segments'][0]['id']
        ctx = work_context.read(self.store, self.pid, self.sid)
        self.assertEqual(ctx['scene_order'][0]['direction'], group['direction'])
        self.assertEqual(self.store.get(self.pid)['segments'][0]['direction'], group['direction'])
        self.assertEqual(ctx['take_list'][self.sid][0]['visual'], self.first)
        self.store.add_shots(self.pid, self.sid, dict(version=1, script_id=self.v, shots=[
            dict(position=n, title=name, engine_id=name) for n,name in enumerate(('A','B'),1)]))
        self.board = self.root/'shots.json'
        self.cfg = self.root/'project.json'
        self.changes = dict(A=dict(beat_refs=['B001'], execution=dict(cues=[
            dict(at=.5,until=1.2,cue='锁舌缩回',land=True)]),
            cinema=dict(cut_motivation='听见第二下才换角度'), sound=dict(ambience='屋内电扇声', music='片尾音乐')),
            B=dict(beat_refs=['B002'], cinema=dict(scene='走廊'),execution=dict(cues=[]), dialogue=[dict(
                speaker='C01', text='谁？', delivery='offscreen_in_scene', at=.3,until=.9,delivery_notes='很轻')]))

    def write(self, changes, key):
        storyboard_write.apply(self.store, self.pid, self.sid, 1, self.v, sha(self.board),
                               changes, '排门内的一场戏', key)
        return json.loads(self.board.read_text())['shots']

    def test_paper_to_bound_prompts_and_editor(self):
        a, b = self.write(self.changes, 'first')
        self.assertEqual((a['visual'],a['camera'],a['edit']['out']), (self.first,'锁舌特写，固定',4.5))
        self.assertNotIn('prompt',self.changes['A'])
        self.assertEqual(b['cinema']['cut_motivation'],'听回应')
        self.assertEqual(a['action'],'推近门锁，敲门')
        self.assertIn('锁舌缩回',a['prompt'])
        self.assertIn('画外',b['prompt'])
        self.assertNotIn('片尾音乐',a['prompt'])
        self.assertNotIn('换角度',a['prompt'])
        info = work_context.read(self.store,self.pid,self.sid)['rehearsal']['shots'][0]
        self.assertEqual(info['frame']['prompt'], self.first)
        self.assertEqual(info['cut']['music'], '片尾音乐')
        self.assertEqual(info['cut']['on'], '听见第二下才换角度')
        items=[dict(kind='frame',id='F_A',references=[],prompt='@director')]
        args=(self.store,self.pid,self.v,sha(self.root/'assets.json'),items,'采用导演构图','frame')
        self.assertEqual(art_definitions.apply(*args),art_definitions.apply(*args))
        self.assertEqual(items[0]['prompt'],'@director')
        frame=art_plan._plan(self.root,'F_A')['prompt']
        self.assertIn(self.first,frame)
        self.assertNotIn('缩回',frame)
        self.assertNotIn('片尾音乐',frame)
        a, b = self.write(dict(B=dict(prompt=b['prompt'],dialogue=[dict(b['dialogue'][0],delivery_notes='压着气')])),'second')
        self.assertIn('压着气',b['prompt'])
        self.assertNotIn('很轻',b['prompt'])

    def test_manual_prompt_stays_manual_and_legacy_is_untouched(self):
        self.changes['A']['prompt']='自己写的镜头'
        a, b = self.write(self.changes,'first')
        self.assertEqual(a['prompt'],'自己写的镜头')
        self.assertTrue(b['directed'])
        self.write(dict(B=dict(prompt='手写对白')),'override')
        a, b = self.write(dict(A=dict(camera='俯拍'),B=dict(camera='平视')),'later')
        self.assertEqual((a['prompt'],b['prompt']),('自己写的镜头','手写对白'))
        self.assertFalse(b.get('directed'))

    def test_previous_projects_keep_existing_authoring(self):
        config = json.loads(self.cfg.read_text())
        config.pop('scene_direction')
        self.cfg.write_text(json.dumps(config))
        a,b = self.write(self.changes,'legacy')
        self.assertNotIn('prompt',a)
        self.assertNotIn('visual',a)
        self.assertNotIn('directed',b)

    def test_scene_choice_shared_before_parallel_shoot(self):
        f = test_parallel_context.ParallelContextTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        original = paper_cut.bound
        def scripted(*args):
            plan=original(*args)
            plan['segments'][0]['direction']='跟着伞尖看人'
            return plan
        with patch.object(paper_cut,'bound',side_effect=scripted):
            first = f.read(parallel_context.context,f.a)
            second = f.read(parallel_context.context,f.b)
        self.assertEqual(first['local']['direction'],'跟着伞尖看人')
        self.assertEqual(second['timeline'][0]['direction'],'跟着伞尖看人')
        self.assertIn('direction',production_prompt._paper_instructions('p','v'))
        self.assertIn('省略 prompt',production_prompt.scene_craft('分镜'))
        self.assertIn('@director',production_prompt.scene_craft('首帧'))
