"""Exercise actual SQLite scheduling and request gates with inert local files."""
import json
import unittest
import test_action_match
import test_parallel_context
from video_flow import parallel, scheduler, shot_schedule, task_context
from video_flow.store import Conflict


class ShotScheduleTests(unittest.TestCase):
    def fixture(self, kind):
        case = kind()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def film(self):
        film = self.fixture(test_parallel_context.ParallelContextTests)
        film.split_middle()
        for shot in film.shots:
            shot['first_frame'] = 'assets/' + shot['id'] + '.png'
            (film.root / shot['first_frame']).write_bytes(shot['id'].encode())
        film.save('shots',dict(shots=film.shots))
        film.action_plan()
        with film.store.connect(film.path,True) as db:
            db.execute("UPDATE segments SET stage='视频',status='pending'")
        parallel.adopt(film.store,film.pid)
        return film

    def test_root_gets_only_its_own_design_images_and_no_reversed_dependency(self):
        film = self.film()
        project = film.store.get(film.pid)
        shots = project['parallel']['video_shots']
        self.assertEqual([s['state'] for s in shots],['design']+['waiting']*4)
        self.assertEqual([s['previous'] for s in shots],[None,'S1','S2','S2mid','S2end'])
        task = task_context.Task()
        self.addCleanup(task.cleanup)
        shot_schedule.brief(film.store,project,task,[dict(id=film.a,target=True),dict(id=film.b,target=False)])
        self.assertIn('无前镜原片依赖',task.prompt)
        self.assertIn('S1 → S2',task.prompt)
        self.assertNotIn('S2end',task.prompt)
        edge = film.summary()['edges'][0]
        self.assertEqual([x['design'] for x in task.manifest],[edge['fingerprint']]*2)
        self.assertFalse(any('match' in x for x in task.manifest))
        self.assertEqual(film.summary()['edges'][0]['state'],'pending')
        film.record(edge)
        p = film.store.get(film.pid)
        self.assertEqual(p['parallel']['video_shots'][0]['state'],'ready')
        self.assertEqual(p['parallel']['edges'][1]['state'],'pending')
        self.assertEqual(p['parallel']['edges'][0]['action_match']['state'],'waiting')
        with film.store.connect(film.path) as db:
            self.assertEqual(scheduler.ready_segments(film.store,db),[film.a])
            parallel.require_payment(db,film.path,p,film.b,'key-in')
            with self.assertRaises(Conflict):
                parallel.require_payment(db,film.path,p,film.b,'key-end')
        with self.assertRaisesRegex(Conflict,'等待前镜'):
            film.store.start_job(film.pid,dict(kind='video',segment_id=film.b,shot_id='key-in',request_key='receiver'))

    def test_design_receipt_invalidated_when_either_selected_image_changes(self):
        film = self.film()
        film.record(film.summary()['edges'][0])
        project = film.store.get(film.pid)
        with film.store.connect(film.path) as db:
            parallel.require_payment(db,film.path,project,film.a,'S1')
            (film.root / film.shots[1]['first_frame']).write_bytes(b'changed receiver')
            with self.assertRaises(Conflict):
                parallel.require_payment(db,film.path,project,film.a,'S1')

    def test_pending_sibling_does_not_hide_new_target_or_duplicate_existing_scope(self):
        f = self.fixture(test_action_match.ActionMatchTests)
        with f.store.connect(f.path,True) as db:
            p = db.execute('SELECT * FROM project').fetchone()
            for batch in (['c'],['a','c'],['a','c']):
                self.assertTrue(scheduler._enqueue_targets(f.store,db,p,f.worker,batch,{}))
            results = [json.loads(r[0]) for r in db.execute(
                "SELECT payload FROM events WHERE kind='local_continuation' ORDER BY rowid")]
            self.assertEqual([d['segment_ids'] for d in results],[['c'],['a']])
            self.assertEqual(results[1]['segment_versions'],{'a':3})

    def test_wait_for_provider_can_wake_independent_sibling_in_same_segment(self):
        f = self.fixture(test_action_match.ActionMatchTests)
        with f.store.connect(f.path,True) as db:
            db.execute("UPDATE shots SET segment_id='a',position=CASE engine_id WHEN 'B' THEN 2 ELSE 3 END WHERE id!='ha'")
            db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,created,updated)
                          VALUES('prior','a','ha','video','submitted','v',3,'now','now')""")
            p = db.execute('SELECT * FROM project').fetchone()
            decision = dict(outcome='waiting_provider',segment_id='a',evidence_ids=['prior'])
            self.assertTrue(scheduler._queue_ready(f.store,db,p,dict(id=f.worker),decision,{}))
            row = db.execute("SELECT payload FROM events WHERE kind='local_continuation'").fetchone()
            self.assertEqual(json.loads(row[0])['segment_ids'],['a'])
            self.assertEqual(scheduler._action_links(f.store,db)[0],{'hb'})

    def test_no_source_in_paused_or_blocked_segment_does_not_wake_receiver(self):
        f = self.fixture(test_action_match.ActionMatchTests)
        with f.store.connect(f.path,True) as db:
            db.execute("UPDATE segments SET status='blocked' WHERE id='a'")
            self.assertEqual(scheduler.ready_segments(f.store,db),['c'])
            db.execute("UPDATE segments SET paused=1,status='pending' WHERE id='a'")
            self.assertEqual(scheduler.ready_segments(f.store,db),['c'])
