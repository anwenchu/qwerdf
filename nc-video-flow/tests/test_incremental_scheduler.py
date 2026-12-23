"""Incremental production wake-ups. Only isolated queue and segment metadata."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow import action_match, local_claim, scheduler, segment_control, worker
from video_flow.task_context import Task
from video_flow.store import Store


class IncrementalSchedulerTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(root.name)
        project = self.store.create('分段制作',15,'9:16',0)
        self.pid, self.path = project['id'], Path(project['path'])
        self.script = self.store.save_draft(self.pid,'敲门。\n犹豫。\n转身。')
        self.store.confirm_script(self.pid,self.script,'confirm')
        self.a,self.b,self.c = [self.store.add_segment(self.pid,dict(
            position=i,title=f'段落{i}',start=5*(i-1),end=5*i)) for i in range(1,4)]
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind IN ('script_confirmed','script_sync_pending')")
            db.execute("UPDATE segments SET paused=1 WHERE id=?", (self.c,))

    def queue(self, db, sid, **extra):
        return self.store.event(db,'local_continuation',dict(project_id=self.pid,script_id=self.script,
            reason='仅继续未阻断段落',action='continue_ready',segment_ids=[sid],segment_versions={sid:1},**extra),'pending')

    def change(self, sid, action):
        segment_control.change(self.store,self.pid,sid,action,self.store.get(self.pid)['version'])

    def test_scope_change_after_claim_wakes_other_work_and_keeps_original_event(self):
        with self.store.connect(self.path,True) as db:
            target = self.queue(db,self.a)
        claim = self.store.claim_rollback(self.pid)
        self.change(self.a,'pause')
        with patch('video_flow.engine.prepare',side_effect=AssertionError('must not prepare a paused claim')):
            worker.start(self.store,self.pid,claim['job_id'])
        self.assertEqual(self.store.event_by_id(self.pid,target)['state'],'pending')
        with self.store.connect(self.path) as db:
            ready = local_claim.next_event(db)
            self.assertEqual(json.loads(ready['payload'])['reason'],'段落制作范围变更')
            self.assertEqual(scheduler.ready_segments(self.store,db),[self.b])
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE state!='cancelled'").fetchone())

    def test_finished_target_wakes_new_segment_without_preparing_paused_shots(self):
        with self.store.connect(self.path,True) as db:
            db.execute('UPDATE segments SET paused=1 WHERE id=?',(self.b,))
            target = self.queue(db,self.a)
        claim = self.store.claim_rollback(self.pid)
        self.change(self.b,'resume')
        with self.store.connect(self.path,True) as db:
            job=db.execute('SELECT * FROM jobs WHERE id=?',(claim['job_id'],)).fetchone()
            db.execute("UPDATE jobs SET state='completed' WHERE id=?",(job['id'],))
            db.execute("UPDATE segments SET stage='剪辑', version=version+1 WHERE id=?", (self.a,))
            result=dict(stage='视频',outcome='done',segment_id=self.a,evidence_ids=[])
            scheduler.on_exit(self.store,db,self.path,job,'completed',result,None,False,None,'')
            event=local_claim.next_event(db)
            self.assertNotEqual(event['id'],target)
            self.assertEqual(json.loads(event['payload'])['segment_versions'],{self.b:1})
            self.assertEqual(db.execute('SELECT count(*) FROM shots').fetchone()[0],0)
        self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],event['id'])

    def test_obsolete_claim_cannot_reopen_its_old_scope_or_hide_new_work(self):
        with self.store.connect(self.path,True) as db:
            stale = self.queue(db,self.a)
            db.execute('UPDATE segments SET version=version+1 WHERE id=?',(self.a,))
        claim=worker.claim_next_continuation(self.store,self.pid)
        self.assertEqual(self.store.event_by_id(self.pid,stale)['state'],'superseded')
        payload=json.loads(self.store.event_by_id(self.pid,claim['event_id'])['payload'])
        self.assertEqual(payload['segment_ids'],[self.b])
        self.assertEqual(payload['segment_versions'],{self.b:1})

    def test_stale_pending_event_is_not_a_valid_handoff(self):
        with self.store.connect(self.path,True) as db:
            self.queue(db,self.b)
            db.execute("UPDATE segments SET version=version+1 WHERE id=?", (self.b,))
            db.execute("UPDATE segments SET stage='剪辑' WHERE id=?", (self.a,))
            p = db.execute('SELECT * FROM project').fetchone()
            for _ in range(2):
                self.assertTrue(scheduler._queue_ready(self.store,db,p,dict(id='job'),dict(outcome='done'),{}))
            versions=[json.loads(row[0])['segment_versions'] for row in db.execute(
                "SELECT payload FROM events WHERE kind='local_continuation' AND state='pending' ORDER BY rowid")]
            self.assertEqual(versions,[{self.b:1},{self.b:2}])

    def test_disconnect_while_switching_targets_defers_only_the_original_retry(self):
        with self.store.connect(self.path,True) as db:
            original=self.queue(db,self.a)
        claim=self.store.claim_rollback(self.pid)
        self.change(self.a,'pause')
        with self.store.connect(self.path,True) as db:
            job=db.execute('SELECT * FROM jobs WHERE id=?',(claim['job_id'],)).fetchone()
            db.execute("UPDATE jobs SET state='failed' WHERE id=?",(job['id'],))
            scheduler.on_exit(self.store,db,self.path,job,'failed',None,None,False,'stream_disconnected','')
            ready=local_claim.next_event(db)
            self.assertEqual(json.loads(ready['payload'])['reason'],'段落制作范围变更')
            retry=db.execute('SELECT * FROM events WHERE id=?',('resume-disconnect-'+job['id'],)).fetchone()
            self.assertEqual(json.loads(retry['payload'])['segment_ids'],[self.a])
            self.assertNotEqual(retry['id'],original)
            self.assertGreater(retry['next_attempt'],0)

    def action_scene(self):
        root=self.path/'production'
        root.mkdir(exist_ok=True)
        plan=dict(handoffs=[{'from':'A','to':'B','type':'continuous','action_props':'接动作，继续敲门'}])
        (root/'workflow.json').write_text(json.dumps(dict(plan=plan)))
        for sid, name in zip((self.a,self.b,self.c),'ABC'):
            self.store.add_shot(self.pid,sid,dict(position=1,title=name,engine_id=name))
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET stage='视频',paused=(id=?)",(self.a,))
            db.execute("""INSERT INTO jobs(id,kind,state,segment_id,shot_id,script_id,segment_version,created,updated)
                SELECT 'prior','video','running',segment_id,id,?,1,'1','1' FROM shots WHERE engine_id='A'""",
                (self.script,))

    def test_verified_paused_take_wakes_only_its_active_action_follower(self):
        self.action_scene()
        with self.store.connect(self.path,True) as db:
            self.assertEqual(scheduler.ready_segments(self.store,db),[self.c])
            db.execute("UPDATE jobs SET state='completed' WHERE id='prior'")
            self.store.event(db,'video_download_verified',dict(job_id='prior'),'recorded','video-download-prior')
            prior=db.execute("SELECT * FROM jobs WHERE id='prior'").fetchone()
            self.store.video_result_event(db,prior,'completed')
            event=local_claim.next_event(db)
            self.assertEqual(json.loads(event['payload'])['segment_ids'],[self.b])
            self.assertEqual(db.execute("SELECT state FROM events WHERE kind='video_result'").fetchone()[0],'pending')
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0],1)
        self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],event['id'])

    def test_held_action_target_never_attaches_or_wakes(self):
        self.action_scene()
        with self.store.connect(self.path,True) as db:
            db.execute('UPDATE segments SET paused=1 WHERE id=?',(self.b,))
            db.execute("UPDATE jobs SET state='completed' WHERE id='prior'")
            self.store.event(db,'video_download_verified',dict(job_id='prior'),'recorded','video-download-prior')
            prior=db.execute("SELECT * FROM jobs WHERE id='prior'").fetchone()
            self.store.video_result_event(db,prior,'completed')
            self.assertIsNone(local_claim.next_event(db))
        with patch.object(action_match,'_pair',side_effect=AssertionError('paused target')):
            action_match.attach(self.store,self.store.get(self.pid),Task(),[])

    def test_unverified_download_cannot_wake_a_follower(self):
        self.action_scene()
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE jobs SET state='completed' WHERE id='prior'")
            prior=db.execute("SELECT * FROM jobs WHERE id='prior'").fetchone()
            self.store.video_result_event(db,prior,'completed')
            self.assertIsNone(local_claim.next_event(db))

    def test_all_open_work_completed_does_not_schedule_a_placeholder_or_another_worker(self):
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET stage='剪辑' WHERE paused=0")
            result=dict(stage='视频',outcome='done',segment_id=self.a,evidence_ids=[])
            job=dict(id='job',script_id=self.script,request_key='local:old')
            scheduler.on_exit(self.store,db,self.path,job,'completed',result,None,False,None,'')
            self.assertFalse(db.execute("SELECT 1 FROM events WHERE kind='local_continuation'").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM jobs").fetchone())
