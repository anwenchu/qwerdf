"""Exercise real workbench reads/writes on a disposable paper edit, no generation."""
import json
import unittest

import test_api_seconds
from test_production_script import sha
from video_flow import paper_cut, production_prompt, segment_control, storyboard_write, work_context
from video_flow.engine import ENGINE
from video_flow.store import Conflict


class IncrementalWorkflow(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = test_api_seconds.ApiSecondsTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.store = fixture.store
        self.pid, self.script, self.root, plan = fixture.project(dynamic=True)
        paper = paper_cut.apply(self.store, self.pid, self.script, plan)
        self.first, self.last = [s['id'] for s in paper['segments']]
        self.change('pause')

    def change(self, action):
        segment_control.change(self.store, self.pid, self.last, action, self.store.get(self.pid)['version'])

    def prompt(self):
        return production_prompt.build(self.store.get(self.pid), {'id':'job', 'script_id':self.script},
                                       self.root, ENGINE)

    def test_reuse_matching_edit_and_recheck_changed_creative(self):
        before = work_context.read(self.store, self.pid)['production_scope']
        self.assertEqual(before, dict(mode='incremental', target=self.first, neighbors=[self.last],
                                      active_positions=[1], paused_positions=[2], paper_ready=True,
                                      creative_ready=False, plan_registered=False))
        first = self.prompt()
        self.assertIn('直接复用本版已审', first)
        self.assertNotIn('paper-cut ' + self.pid, first)
        self.fixture.handoff(self.pid, self.script)
        self.assertTrue(work_context.read(self.store, self.pid)['production_scope']['creative_ready'])
        director = self.prompt()
        self.assertIn('本轮操作清单（分镜）', director)
        self.assertIn('--stage director --shots', director)
        self.assertIn('audit-prompts <引擎项目目录> --shots', director)
        self.assertLess(director.index('production-plan '+self.pid), director.index('--stage director --shots'))
        (self.root/'creative.json').write_text('{}')
        self.assertFalse(work_context.read(self.store, self.pid)['production_scope']['creative_ready'])
        self.assertIn('本轮操作清单（剧本）', self.prompt())
        (self.root/'script.md').write_text('剧本已变化')
        changed = work_context.read(self.store, self.pid)
        self.assertFalse(changed['production_scope']['paper_ready'])
        self.assertNotIn('paper_cut', changed)

    def test_art_and_settings_writes_do_not_replace_the_creative_handoff(self):
        self.fixture.handoff(self.pid, self.script)
        def record(target):
            with self.store.connect(self.store.path_for(self.pid), True) as db:
                self.store.event(db, 'creative_write', dict(script_id=self.script, target=target,
                                 after_sha256='other'), 'completed')
        for target in ('assets.json','project.json'):
            record(target)
            self.assertTrue(work_context.read(self.store, self.pid)['production_scope']['creative_ready'])
            self.assertTrue(self.store.get(self.pid)['creative_ready'])
        record('creative.json')
        self.assertFalse(work_context.read(self.store, self.pid)['production_scope']['creative_ready'])

    def test_resume_targets_unfinished_segment_before_edit(self):
        with self.store.connect(self.store.path_for(self.pid), True) as db:
            db.execute("UPDATE segments SET stage='剪辑' WHERE id=?", (self.first,))
            before = self.store.production_fingerprint(db)
        self.change('resume')
        with self.store.connect(self.store.path_for(self.pid)) as db:
            self.assertNotEqual(before, self.store.production_fingerprint(db))
        ctx = work_context.read(self.store, self.pid)
        self.assertEqual(ctx['target'], self.last)
        self.assertEqual(ctx['production_scope']['mode'], 'full')
        self.assertEqual(production_prompt.task_scope(self.store.get(self.pid))[0], '分镜')

    def test_structure_is_neither_direction_nor_review(self):
        self.fixture.handoff(self.pid, self.script)
        shot = self.store.add_shot(self.pid, self.last, dict(position=1, title='收手', engine_id='R002'))
        board = self.root/'shots.json'
        structure = dict(characters=[], beat_refs=['B003','B004'], seconds=6, edit={'in':0.5,'out':5})
        def apply(key, **fields):
            storyboard_write.apply(self.store, self.pid, self.last, 1, self.script, sha(board),
                                   {'R002':dict(structure, **fields)}, '核对节拍与剪点', key)
        initial = sha(board)
        for index, fields in enumerate([dict(prompt='不要越界'),dict(dialogue=[]),dict(action='关门'),
                                        dict(beat_refs=['B004']),dict(characters=['unknown'])]):
            with self.subTest(fields=fields), self.assertRaises(Conflict):
                apply('bad'+str(index), **fields)
        self.assertEqual(sha(board), initial)
        apply('structure')
        self.assertEqual(json.loads(board.read_text())['shots'], [dict(structure, id='R002')])
        with self.assertRaisesRegex(Conflict, '覆盖'):
            apply('replace', start_state='手在门前')
        def review():
            self.store.review(self.pid, self.last, '分镜', 'pass', '只有骨架时不能通过',
                              shot, 1, self.script, require_engine=True)
        with self.assertRaises(segment_control.SegmentPaused):
            review()
        self.change('resume')
        with self.assertRaises(Conflict):
            review()
        status = self.store.get(self.pid)
        self.assertFalse(status['reviews'] or status['assets'] or status['jobs'])
        self.assertEqual(status['segments'][1]['stage'], '分镜')

    def test_only_segment_binding_changes_when_neighbor_is_refined(self):
        # Model an existing set of recorded reviews in an isolated legacy timeline.
        from video_flow.engine import project_engine_dir
        store = self.store
        pid = store.create('接切测试', 9, '9:16', 0)['id']
        version = store.save_draft(pid, '开门。过门。关门。')
        store.confirm_script(pid, version, 'fixture')
        board = project_engine_dir(store.get(pid))/'shots.json'
        board.parent.mkdir(exist_ok=True)
        data = {'shots':[]}
        for i in range(1, 4):
            sid = store.add_segment(pid, dict(position=i,title=str(i),start=3*i-3,end=3*i))
            shot = store.add_shot(pid, sid, dict(position=1, title='镜头',engine_id=f'S00{i}'))
            data['shots'].append(dict(id=f'S00{i}',seconds=3,action='开门'))
            if i == 1:
                target, key = sid, shot
        board.write_text(json.dumps(data))
        for shot_id in (key, None):
            store.review(pid, target, '分镜', 'pass', '隔离测试中已核对门的方向和动作',
                         shot_id, 1, version, require_engine=True)
        def bindings():
            return {r['shot_id']:r['binding_current'] for r in work_context.read(store,pid,target)['reviews']}
        self.assertEqual(bindings(), {key:True, None:True})
        data['shots'][2]['action'] = '关门'
        board.write_text(json.dumps(data))
        self.assertEqual(bindings(), {key:True, None:True})
        data['shots'][1]['action'] = '推门'
        board.write_text(json.dumps(data))
        self.assertEqual(bindings(), {key:True, None:False})

    def test_paused_neighbor_stays_between_nonconsecutive_targets(self):
        segments = [dict(id=str(i), position=i, stage='分镜', paused=i==2) for i in (1,2,3)]
        stage, window = production_prompt.task_scope(dict(segments=segments), 'local_continuation',
                                                      dict(segment_ids=['1','2','3']))
        self.assertEqual(stage, '分镜')
        self.assertEqual([(s['position'], s['target']) for s in window], [(1,True),(2,False),(3,True)])
