"""Segment pause regressions on local metadata. No worker or media process is launched."""
import json
import tempfile
import unittest
from pathlib import Path

from video_flow import local_claim, production_prompt, scheduler, segment_control, worker
from video_flow.store import Conflict, Store


class SegmentSchedulerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        project = self.store.create('段落续作',10,'9:16',0)
        self.pid = project['id']
        self.path = Path(project['path'])
        self.script = self.store.save_draft(self.pid,'他伸手。\n她摇头。')
        self.store.confirm_script(self.pid,self.script,'confirmed')
        self.a, self.b = [self.store.add_segment(self.pid, dict(
            position=i,title='段'+str(i),start=5*(i-1),end=5*i)) for i in (1,2)]
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind IN ('script_confirmed','script_sync_pending')")
            db.execute("UPDATE segments SET paused=1 WHERE id=?", (self.a,))

    def event(self, db, kind='local_continuation', **details):
        return self.store.event(db,kind,dict(project_id=self.pid,script_id=self.script,**details),'pending')

    def test_paused_event_does_not_obscure_an_active_result(self):
        with self.store.connect(self.path,True) as db:
            paused = self.event(db,'video_result',segment_id=self.a,version=1,job_id='previous')
            preview = self.event(db,action='assembly_preview')
            active = self.event(db,'video_result',segment_id=self.b,version=1,job_id='current')
            self.assertEqual(scheduler.ready_segments(self.store,db), [])
        self.assertEqual(self.store.next_local_event_id(self.pid), active)
        claim = worker.claim_next_continuation(self.store,self.pid)
        self.assertEqual(claim['event_id'], active)
        self.assertEqual(self.store.event_by_id(self.pid, paused)['state'], 'pending')
        self.assertEqual(self.store.event_by_id(self.pid, preview)['state'], 'pending')
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE jobs SET state='completed' WHERE id=?", (claim['job_id'],))
        self.assertIsNone(self.store.next_local_event_id(self.pid))
        segment_control.change(self.store,self.pid,self.a,'resume',self.store.get(self.pid)['version'])
        self.assertEqual(self.store.claim_rollback(self.pid)['event_id'], paused)

    def test_partial_batch_keeps_paused_versions_and_observations_together(self):
        with self.store.connect(self.path,True) as db:
            observations = [self.store.event(db,'visual_observation',dict(segment_id=sid),
                                             'completed') for sid in (self.a,self.b)]
            payload = dict(segment_ids=[self.a,self.b], segment_versions={self.a:1,self.b:1},
                           observation_ids=observations, reuse_only=True)
            active, deferred = local_claim._split(db,payload,{self.a})
            for part, sid, oid in zip((deferred,active),(self.a,self.b),observations):
                self.assertEqual(part, dict(segment_ids=[sid],segment_versions={sid:1},
                                           observation_ids=[oid],reuse_only=True))

    def test_continue_ready_drains_only_active_segments_and_retains_deferred_work(self):
        with self.store.connect(self.path,True) as db:
            self.event(db,reason='仅继续未阻断段落',action='continue_ready',
                       segment_ids=[self.a,self.b],segment_versions={self.a:1,self.b:1})
            self.assertEqual(scheduler.ready_segments(self.store,db),[self.b])
        job = self.store.claim_rollback(self.pid)
        with self.store.connect(self.path) as db:
            rows = {r['state']:json.loads(r['payload']) for r in db.execute(
                "SELECT * FROM events WHERE kind='local_continuation'")}
            self.assertEqual(rows['claimed']['segment_ids'],[self.b])
            self.assertEqual(rows['pending']['segment_ids'],[self.a])
            self.assertFalse(local_claim.next_event(db, ready=False))
        segment_control.change(self.store,self.pid,self.b,'pause',self.store.get(self.pid)['version'])
        with self.assertRaises(Conflict):
            self.store.begin_codex_launch(self.pid,job['job_id'])
        self.assertTrue(self.store.return_unstarted_codex(self.pid, job['job_id']))
        self.assertIsNone(worker.claim_next_continuation(self.store,self.pid))
        self.assertEqual(self.store.event_by_id(self.pid,job['event_id'])['state'],'pending')

    def test_launch_rechecks_active_snapshot_even_for_generic_work(self):
        with self.store.connect(self.path,True) as db:
            self.event(db)
        job = self.store.claim_rollback(self.pid)
        contract = dict(run_id=self.script, script_id=self.script, job_id=job['job_id'], paused_segments=[self.a])
        segment_control.change(self.store,self.pid,self.a,'resume',self.store.get(self.pid)['version'])
        with self.assertRaises(Conflict):
            self.store.begin_codex_launch(self.pid,job['job_id'],contract=contract)
        self.assertTrue(self.store.return_unstarted_codex(self.pid,job['job_id']))

    def test_partial_run_stops_in_editing_and_does_not_start_a_full_preview(self):
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET stage='剪辑' WHERE id=?", (self.b,))
            project = db.execute('SELECT * FROM project').fetchone()
            for action in scheduler.PREVIEW_REASONS:
                self.assertFalse(scheduler.preview_needed(self.store,db,project,action))
            job = dict(id='owner',script_id=self.script,request_key='local:claim')
            decision = dict(outcome='done',stage='视频',segment_id=self.b,evidence_ids=[])
            scheduler.on_exit(self.store,db,self.path,job,'completed',decision,None,False,None,'')
            self.assertFalse(db.execute("SELECT 1 FROM events WHERE kind='local_continuation'").fetchone())
            self.event(db,action='assembly_preview')
            self.event(db,reason='用户恢复项目')
            self.assertIsNone(local_claim.next_event(db))

    def test_pause_during_a_worker_does_not_record_a_production_failure(self):
        with self.store.connect(self.path,True) as db:
            self.event(db,action='continue_ready',segment_ids=[self.a])
            job = dict(id='owner',script_id=self.script,request_key='local:claim')
            decision = dict(outcome='blocked',stage='分镜',segment_id=self.a,evidence_ids=[])
            scheduler.on_exit(self.store,db,self.path,job,'completed',decision,None,False,None,'')
            self.assertFalse(db.execute("SELECT 1 FROM segments WHERE status='blocked'").fetchone())
            self.assertEqual(json.loads(local_claim.next_event(db)['payload'])['segment_ids'],[self.b])

    def test_disconnect_during_pause_preserves_original_callback_for_resumption(self):
        with self.store.connect(self.path,True) as db:
            event = self.event(db,'video_result',segment_id=self.b,version=1,job_id='current')
            db.execute("UPDATE events SET state='claimed' WHERE id=?", (event,))
            db.execute("UPDATE segments SET paused=1")
            job = dict(id='owner',script_id=self.script,request_key='local:'+event)
            scheduler.on_exit(self.store,db,self.path,job,'failed',None,None,False,'stream_disconnected','')
            self.assertIsNone(local_claim.next_event(db,ready=False))
            db.execute("UPDATE segments SET paused=0 WHERE id=?", (self.b,))
            retry = local_claim.next_event(db, ready=False)
            self.assertEqual(retry['kind'],'video_result')
            self.assertEqual(json.loads(retry['payload'])['job_id'],'current')

    def test_paused_neighbour_is_context_not_a_target(self):
        project = self.store.get(self.pid)
        stage, focus = production_prompt.task_scope(project)
        self.assertEqual([f['id'] for f in focus if f['target']], [self.b])
        self.assertTrue(next(f['paused'] for f in focus if f['id']==self.a))
        prompt = production_prompt.build(project,dict(id='owner',script_id=self.script),
                                         'engine','skills',stage=stage,focus=focus)
        self.assertIn('当前仅开放段落序号 [2]',prompt)
        self.assertIn('不自动剪整片',prompt)
        self.assertIn('接动作依赖暂停段尚缺的实拍前镜时',prompt)
