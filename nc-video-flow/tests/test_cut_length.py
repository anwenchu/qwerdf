"""Only temporary SQLite projects and simulated edit receipts, without media calls."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow import executor, paper_cut, preview_recovery, preview_runner, production_script
from video_flow.store import Conflict, Store


def clip(index, start, stop, *, placeholder=False):
    duration = stop - start
    return {'shot': f'S{index:03d}', 'in': start, 'out': stop, 'duration': duration,
            'frame_count': round(duration * 24), 'placeholder': placeholder, 'padding': [],
            'take': None if placeholder else f'T{index}', 'source_path': f'video{index}.mp4',
            'source_sha256': 'a' * 64, 'issues': [], 'risks': []}


class CutLengthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        # Keep a pre-existing, registered project as the recovery fixture.
        p = self.store.create('离线选剪', 16, '9:16', 0)
        self.pid, self.path = p['id'], Path(p['path'])
        script = self.store.save_draft(self.pid, '亮证件。\n\n弹幕催结拜。')
        self.store.confirm_script(self.pid, script, '确认')
        for i, (a, b) in enumerate([(0, 10), (10, 16)], 1):
            sid = self.store.add_segment(self.pid, dict(position=i, title='直播', start=a, end=b))
            self.store.add_shot(self.pid, sid, dict(position=1, title='直播', engine_id=f'S{i:03d}'))
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE project SET api_seconds=10")
            db.execute("UPDATE segments SET stage='剪辑'")
            db.execute("UPDATE events SET state='completed' WHERE kind='script_sync_pending'")
        self.root = self.path / 'production'
        (self.root / 'outputs').mkdir(parents=True)
        for name, data in [('project', dict(api_seconds=10, fps=24, target_seconds=16)),
                           ('shots', dict(shots=[dict(id='S001', seconds=10),
                                                 dict(id='S002', seconds=10, edit={'out':6})])),
                           ('tasks', dict(takes=[]))]:
            (self.root / (name + '.json')).write_text(json.dumps(data))

    def bind(self, clips):
        return self.store.start_job(self.pid, dict(kind='edit', request_key='cut',
                                                  cut_decisions=dict(version=1, clips=clips)))

    def test_project_detail_shows_director_count_before_raw_clips_are_registered(self):
        pid = self.store.create('预剪', None, '9:16', 0, api_seconds=10)['id']
        source = '看证件，沉默，转身。'
        script = self.store.save_draft(pid, source)
        self.store.confirm_script(pid, script, '确认')
        self.assertNotIn('paper_cut', self.store.get(pid))
        plan = dict(script_sha256=production_script.compile_script(source, script)[1]['sha256'],
                    review=dict(performance='试读后留出沉默', pace='再切转身'),
                    segments=[dict(title='证件', first='B001', last='B001',
                                   shots=[dict(action='看证件', cut='切反应', seconds=2.5),
                                          dict(action='沉默', cut='转身离开', seconds=1.25)])])
        paper_cut.apply(self.store, pid, script, plan)
        p = self.store.get(pid)
        self.assertEqual((p['duration'], p['shots']), (3.75, []))
        self.assertEqual(p['paper_cut'], dict(script_id=script, shot_count=2))
        status = Path(p['path']) / '项目状态.md'
        self.assertIn('1 个故事段｜分镜 2 镜｜预剪 3.75 秒｜已登记原片计划 0 条', status.read_text())
        self.assertIn('预剪 0–3.75秒', status.read_text())
        self.store.confirm_script(pid, self.store.save_draft(pid, '低头看表。'), '确认新版')
        self.assertNotIn('paper_cut', self.store.get(pid))
        self.assertNotIn('预剪 3.75 秒', status.read_text())

    def test_status_hides_unbound_legacy_slots_without_modifying_them(self):
        p = self.store.create('旧版时间格', 280, '9:16', 0)
        pid, path = p['id'], Path(p['path'])
        script = self.store.save_draft(pid, '人群回头。')
        self.store.confirm_script(pid, script, '确认')
        with self.store.connect(path, True) as db:
            db.execute("UPDATE project SET api_seconds=10, paused=1")
            db.executemany("""INSERT INTO segments(id,position,title,start,end,stage,status,script_id)
                              VALUES(?,?,'转身',?,?,'分镜','pending',?)""",
                           [(f's{i}',i,(i-1)*10,i*10,script) for i in range(1,29)])
        self.store.snapshot(path)
        status = (path / '项目状态.md').read_text()
        self.assertIn('原片 10 秒/条｜待分镜估时', status)
        self.assertNotRegex(status, r'280\s*秒')
        current = self.store.get(pid)
        self.assertEqual((current['paused'], current['duration'], len(current['segments'])), (1, 280, 28))
        self.assertFalse(current['jobs'])

    def test_wrong_windows_rejected_before_enqueue_even_at_correct_total(self):
        for clips in [[clip(1, 0, 6), clip(2, 0, 10)], [clip(1, 1, 11), clip(2, 0, 6)],
                      [clip(1, 0, 10), clip(2, 5, 11)], [clip(1, 0, 10), clip(2, 0, 5)]]:
            with self.subTest(clips=clips), self.assertRaisesRegex(Conflict, '剪入'):
                self.bind(clips)
        self.assertFalse(self.store.get(self.pid)['jobs'])
        self.assertTrue(self.bind([clip(1, 0, 10), clip(2, 4, 10)]))

    def test_empty_story_segment_rejected_even_if_flat_order_is_unchanged(self):
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE shots SET segment_id=(SELECT id FROM segments WHERE position=1),position=2 WHERE engine_id='S002'")
        with self.assertRaisesRegex(Conflict, '覆盖'):
            self.bind([clip(1, 0, 10), clip(2, 0, 6)])

    def split_first(self, *durations):
        shots = [dict(id='S001', seconds=10, edit={'out':durations[0]})]
        with self.store.connect(self.path, True) as db:
            for index, length in enumerate(durations[1:], 2):
                sid = f'S{index+1:03d}'
                db.execute("""INSERT INTO shots(id,segment_id,position,title,engine_id)
                              SELECT ?,segment_id,?,'反应',? FROM shots WHERE engine_id='S001'""", (sid,index,sid))
                shots.append(dict(id=sid, seconds=10, edit={'in':1, 'out':1+length}))
        shots.append(dict(id='S002', seconds=10, edit={'out':6}))
        (self.root / 'shots.json').write_text(json.dumps(dict(shots=shots)))

    def test_multi_shot_segment_allows_moving_each_window_but_not_borrowing_frames(self):
        self.split_first(8, 2)
        with self.assertRaisesRegex(Conflict, 'S001'):
            self.bind([clip(1,0,9),clip(3,0,1),clip(2,2,8)])
        with self.assertRaisesRegex(Conflict, '顺序'):
            self.bind([clip(3,0,2),clip(1,0,8),clip(2,2,8)])
        self.assertTrue(self.bind([clip(1,1,9),clip(3,3,5),clip(2,2,8)]))

    def test_shifted_storyboard_never_launches_renderer(self):
        (self.root / 'shots.json').write_text(json.dumps(dict(shots=[
            dict(id='S001', seconds=10, edit={'out':6}), dict(id='S002', seconds=10)])))
        key = self.store.start_job(self.pid, dict(kind='edit', request_key='shift'))
        with patch.object(preview_recovery, 'launch') as launch:
            executor.render_preview(self.store, self.pid, key)
        launch.assert_not_called()
        job = self.store.get(self.pid)['jobs'][0]
        self.assertEqual(job['state'], 'failed')
        self.assertIn('S001', job['detail'])

    def recover(self, clips):
        store, pid = self.store, self.pid
        key = store.start_job(pid, dict(kind='edit', request_key='rough'))
        job = store.begin_local_job(pid, key, 'edit', managed_preview=True)
        order = [s['id'] for s in json.loads((self.root / 'shots.json').read_text())['shots']]
        inputs = dict(order=order, media={}, review=list(store.video_review_integrity_snapshot(pid)),
                      engine={p.name:preview_runner.sha(p) for p in self.root.glob('*.json')})
        with preview_recovery.launch(store, pid, job, self.root, inputs):
            out = preview_runner.output_path(self.root, key)
            out.write_bytes(b'offline-preview')
            out.with_suffix('.json').write_text(json.dumps(dict(
                preview=True, preview_job_id=key, output_sha256=preview_runner.sha(out),
                manifest_version=2, cut_mode='rough', fps=24, clips=clips,
                timeline_duration=sum(c['duration'] for c in clips),
                frame_count=sum(c['frame_count'] for c in clips))))
            preview_runner.record_exit(key, self.root, self.path/'drafts', 0)
        with store.connect(self.path, True) as db:
            db.execute("UPDATE jobs SET state='unknown' WHERE id=?", (key,))
        preview_recovery.reconcile_preview(store, pid, key)
        return store.get(pid)

    def test_restart_will_not_publish_swapped_lengths(self):
        p = self.recover([clip(1, 0, 6), clip(2, 0, 10)])
        self.assertEqual(p['jobs'][0]['state'], 'failed')
        self.assertIn('S001', p['jobs'][0]['detail'])
        self.assertEqual(p['assets'][0]['state'], 'historical')
        self.assertFalse(p['assets'][0]['delivery']['verified'])
        self.assertFalse(self.store.events(self.pid, 'preview_ready'))

    def test_restart_rejects_borrowed_frames_inside_one_segment(self):
        self.split_first(8, 2)
        p = self.recover([clip(1,0,8+1/24),clip(3,0,2-1/24),clip(2,0,6)])
        self.assertEqual(p['jobs'][0]['state'], 'failed')
        self.assertIn('S001', p['jobs'][0]['detail'])

    def test_restart_rejects_extended_last_frame(self):
        p = self.recover([dict(clip(1,0,10), padding=[dict(start=9,end=10)]),clip(2,0,6)])
        self.assertEqual(p['jobs'][0]['state'], 'failed')
        self.assertIn('补时', p['jobs'][0]['detail'])

    def test_restart_rejects_mismatched_frame_rate(self):
        (self.root / 'project.json').write_text(json.dumps(dict(api_seconds=10, fps=25, target_seconds=16)))
        p = self.recover([clip(1,0,10),clip(2,0,6)])
        self.assertEqual(p['jobs'][0]['state'], 'failed')
        self.assertIn('帧率', p['jobs'][0]['detail'])

    def test_restart_keeps_exact_frames_per_shot_even_if_total_loses_two_frames(self):
        self.split_first(7.03, 1.03, 1.94)
        p = self.recover([clip(1,0,7),clip(3,3,4),clip(4,0,46/24),clip(2,0,6)])
        self.assertEqual(p['jobs'][0]['state'], 'completed', p['jobs'][0]['detail'])
        self.assertAlmostEqual(p['release_review']['timeline_duration'], 16-2/24)
        self.assertFalse(executor.preview_timeline_issues(p,p['release_review']))
        self.assertIn('预览 15.917 秒', (self.path / '项目状态.md').read_text())

    def test_placeholder_and_tail_survive_recovery(self):
        p = self.recover([clip(1, 0, 10, placeholder=True), clip(2, 2, 8)])
        self.assertEqual(p['jobs'][0]['state'], 'completed')
        self.assertEqual(p['assets'][0]['state'], 'candidate')
        self.assertTrue(p['assets'][0]['delivery']['verified'])

    def test_unconfigured_projects_keep_variable_windows(self):
        with self.store.connect(self.path, True) as db:
            db.execute('UPDATE project SET api_seconds=NULL')
        p = self.recover([clip(1, 0, 6), clip(2, 0, 10)])
        self.assertEqual(p['jobs'][0]['state'], 'completed')
        self.assertEqual(p['assets'][0]['state'], 'candidate')
