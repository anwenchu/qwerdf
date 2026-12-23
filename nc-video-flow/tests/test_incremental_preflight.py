"""Real planning and direction checks, without recording reviews, creating media or submitting."""
import copy
import json
import subprocess
import sys
import unittest

import test_api_seconds
from test_production_script import sha
from video_flow import (context_write, creative_write, paper_cut, production_plan,
                        production_script, scoped_preflight, segment_control, storyboard_write, work_context)
from video_flow.engine import ENGINE
from video_flow.store import Conflict


class IncrementalPreflight(unittest.TestCase):
    def setUp(self):
        fixture = test_api_seconds.ApiSecondsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        scripts = str(ENGINE/'skills/nc-drama/scripts')
        sys.path.insert(0, scripts)
        self.addCleanup(sys.path.remove, scripts)
        self.store = store = fixture.store
        text = ('第一章 打烊\n店员听见敲门声。\n\n他握住最后一杯咖啡。\n'
                '第二章 赠饮\n店员把咖啡推向客人。\n\n店员：“拿着吧，算我的。”')
        self.pid, self.version, self.root, paper = fixture.project(text, dynamic=True)
        pid, version, root = self.pid, self.version, self.root
        self.path = store.path_for(pid)
        paper['segments'][0].update(title='打烊', shots=[
            dict(action='听见敲门声', cut='转身', seconds=2),
            dict(action='看向柜台', cut='视线切', seconds=2),
            dict(action='握住咖啡', cut='接手势', seconds=2.5)])
        paper['segments'][1].update(title='赠饮', shots=[
            dict(action='推杯说请客', cut='留反应', seconds=4.5)])
        paper['review'] = dict(performance='他先犹豫才请客', pace='握杯停一拍再推杯')
        first, second = paper_cut.apply(store, pid, version, paper)['segments']
        self.held, self.open = first['id'], second['id']
        segment_control.change(store, pid, self.held, 'pause', store.get(pid)['version'])
        cast = dict(id='C001', name='店员', voice='轻声短句')
        context_write.apply(store, pid, version, sha(root/'project.json'),
                            dict(characters=[cast]), '统一店员声线', 'cast')
        marker = production_script.describe(store, pid, version)
        self.scopes = marker['manifest']
        story = dict(audience='短剧观众', language='普通话', viewing_promise='最后一杯给谁',
                     expectation='来晚了，店员会拒绝', effect='意外的暖意', premise='雨夜打烊',
                     opening_hook='门外传来敲门声', escalation='只剩一杯', climax='店员推杯',
                     payoff='店员请客', emotional_arc='从犹豫到释然',
                     arc=dict(hook='B001', turn='B003', payoff='B004'))
        actor = dict(cast, want='帮助客人', fear='自己挨冻', contradiction='只剩一杯',
                     relationship='街坊', speech_pattern='短句')
        actions = ['听敲门声', '握住咖啡', '推杯', '请客']
        beats = [dict(id=beat, scene='雨夜门口', objective='招待客人', opposition='已经打烊',
                      action=action, turn='放弃关门', consequence='客人留下')
                 for beat, action in zip(marker['required_beats'], actions)]
        creative = dict(version=1, script_sha256=marker['sha256'], story=story, characters=[actor], beats=beats)
        creative_write.apply(store, pid, version, 'missing', creative, '全片因果', 'creative')
        self.metadata = dict(required_beats=marker['required_beats'], script_sha256=marker['sha256'])

    def write(self, segment, shots):
        rows = self.store.add_shots(self.pid, segment, dict(version=1, script_id=self.version,
            shots=[dict(position=i, title=sid, engine_id=sid) for i, sid in enumerate(shots, 1)]))
        storyboard_write.apply(self.store, self.pid, segment, 1, self.version, sha(self.root/'shots.json'),
                               shots, '按段登记', 'write-'+segment, metadata=self.metadata)
        return rows[0]['id']

    def test_planning_one_chapter_does_not_require_directing_the_other(self):
        from check import validate as validate_full
        from quality import validate as validate_creative
        store, pid, root = self.store, self.pid, self.root
        held = {}
        for i, (start, end) in enumerate([('关门', '抬头'), ('抬头', '看杯'), ('看杯', '手握杯沿')], 1):
            shot = dict(seconds=4, edit={'in':.5, 'out':2.5 if i < 3 else 3},
                        beat_refs=['B001' if i < 3 else 'B002'], characters=['C001'],
                        start_state=start, end_state=end)
            if i < 3:
                shot['beat_part'] = dict(index=i, count=2)
            held[f'S00{i}'] = shot
        first = self.write(self.held, held)
        active = dict(seconds=6, edit={'in':.25, 'out':4.75}, beat_refs=['B003','B004'],
                      characters=['C001'], start_state='手握杯沿', end_state='杯到客人面前',
                      purpose='揭示善意', visual='柜台上的咖啡', action='递出咖啡', camera='中近景',
                      prompt='店员在柜台手握杯沿，把咖啡推向客人，轻声说“拿着吧，算我的。”',
                      dialogue=[dict(speaker='C001', text='拿着吧，算我的。', delivery='on_screen',
                                     at=2, until=4, addressee='客人', intent='安慰', delivery_notes='轻声',
                                     listener_reaction='接过杯子')],
                      performance=[dict(character='C001', intent='请客', subtext='我也挨过冻',
                                        emotion_from='犹豫', emotion_to='释然', trigger='客人发抖',
                                        behavior='把咖啡推向客人')],
                      cinema=dict(scene='雨夜门口', dramatic_change='递出最后一杯', staging='柜台两边',
                                  focus='柜台', reveal=dict(turn='推向客人', payoff='算我的'),
                                  camera_motivation='看清递杯', cut_motivation='等反应', reaction_time='半秒',
                                  screen_treatment='无屏幕'),
                      sound=dict(ambience='雨声', foreground='人声', music='无', silence='开场', bridge='雨声'),
                      execution=dict(risk='low', strategy='固定机位', fallback='缩短递杯', capability_evidence='单人',
                                     cues=[dict(at=.5, until=2, cue='把咖啡推向客人')]))
        last = self.write(self.open, {'S004':active})
        edges = [{'from':f'S00{i}', 'to':f'S00{i+1}', 'type':'continuous', 'match':match,
                  'action_props':'接动作，'+match, 'character_eyeline':'望向柜台', 'time_space':'同一雨夜',
                  'visual_bridge':match, 'sound_bridge':'雨声', 'orientation_cue':'店员居左'}
                 for i, match in enumerate(('抬头','看杯','手握杯沿'), 1)]
        brief = dict(format='竖屏', audience='青年', promise='最后一杯给谁', dramatic_engine='误会',
                     review_route='全剧', must_have=['推杯'], forbidden=['旁白'])
        result = production_plan.apply(store, pid, self.version, dict(brief=brief, handoffs=edges),
                                       sha(root/'shots.json'), 'plan')
        self.assertEqual(result['state'], 'completed')
        frozen = json.loads(store.event_by_id(pid, result['id'])['payload'])
        self.assertEqual(frozen['shared_cast'], {f'S00{i}':['C001'] for i in range(1,5)})
        self.assertTrue(work_context.read(store, pid)['production_scope']['plan_registered'])
        registry = production_script.describe(store, pid, self.version)['registered_shots']
        self.assertEqual(registry[self.open], [dict(position=1, engine_id='S004')])
        self.assertEqual([s['engine_id'] for s in registry[self.held]], list(held))
        # Exercise the very commands given to the director on the same partial board.
        tool = str(ENGINE/'skills/nc-drama/scripts/quality.py')
        for command, flags in [('validate',['--stage','director']), ('audit-prompts',[])]:
            result = subprocess.run([sys.executable, '-B', tool, command, str(root), *flags, '--shots','S004'],
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
        audit = json.loads(result.stdout)
        self.assertEqual(audit['scope'], {'shots':['S004'], 'diagnostic_only':True})
        self.assertEqual([s['id'] for s in audit['shots']], ['S004'])
        self.assertEqual([(c['from'],c['to']) for c in audit['cuts']], [('S003','S004')])
        self.assertEqual(audit['cuts'][0]['end_state'], '手握杯沿')
        cfg = json.loads((root/'project.json').read_bytes())
        board = json.loads((root/'shots.json').read_bytes())
        self.assertEqual(board['shots'][:3], [dict(shot, id=sid) for sid,shot in held.items()])
        self.assertEqual(cfg['target_seconds'], 11)
        validate_creative(root, cfg, board, 'script')
        self.assertIn('S001.prompt 为空', validate_full(root, cfg, board))
        with store.connect(self.path) as db:
            project = db.execute('SELECT * FROM project').fetchone()
            paused, current = db.execute('SELECT * FROM segments ORDER BY position').fetchall()
            self.assertEqual((paused['paused'], current['paused']), (1, 0))
            store.require_automatic_storyboard_inputs(db, self.path, project, current)
            store.require_engine_direction(db, self.path, project, current)
            with self.assertRaisesRegex(Conflict, '缺少分镜'):
                store.require_automatic_storyboard_inputs(db, self.path, project, paused)
            with self.assertRaisesRegex(Conflict, 'performance'):
                store.require_engine_direction(db, self.path, project, paused)
        scoped_preflight.validate(root, cfg, board, ['S004'], self.scopes[1])
        with self.assertRaisesRegex(ValueError, 'prompt|performance'):
            scoped_preflight.validate(root, cfg, board, list(held), self.scopes[0])
        broken = copy.deepcopy(board)
        broken['shots'][-1]['dialogue'][0]['until'] = 5
        with self.assertRaisesRegex(ValueError, '截断'):
            scoped_preflight.validate(root, cfg, broken, ['S004'], self.scopes[1])
        broken = copy.deepcopy(board)
        broken['shots'][-1]['start_state'] = '双手插兜'
        with self.assertRaisesRegex(ValueError, 'S003→S004'):
            scoped_preflight.validate(root, cfg, broken, ['S004'], self.scopes[1])
        for sid, shot, reason in [(self.held, first, '暂停'), (self.open, last, '等待前镜 S003')]:
            with self.assertRaisesRegex(Conflict, reason):
                store.start_job(pid, dict(kind='video', segment_id=sid, shot_id=shot, request_key='video-'+sid,
                                          script_id=self.version, segment_version=1), require_version=True)
        status = store.get(pid)
        self.assertFalse(status['jobs'] or status['assets'] or status['reviews'])
        self.assertEqual(json.loads((root/'tasks.json').read_bytes())['takes'], [])
