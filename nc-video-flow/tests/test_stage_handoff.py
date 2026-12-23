"""A verified stage change, a new production owner, and no media submission."""
import json
import unittest
from unittest.mock import patch

import test_run_control
from test_store import to_video
from video_flow import scheduler,stage_handoff,task_context
from video_flow.production_prompt import guide,task_scope


class StageHandoffTests(unittest.TestCase):
    def setUp(self):
        c=self.c=test_run_control.RunControlTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        c.begin(False)
        self.s=c.s
        self.segment=c.s.add_segment(c.pid,dict(position=1,title='开门',start=0,end=10))
        self.shot=c.s.add_shot(c.pid,self.segment,dict(position=1,title='近景',engine_id='S001'))
        self.version=to_video(c.s,c.pid,self.segment)
        self.advance=f'advance-{self.segment}-v{self.version}'
        self.decision=c.result('done',stage='首帧',segment_id=self.segment,segment_version=self.version,evidence_ids=[self.advance])
        self.original=dict(reason='首帧观察已完成',reuse_only=True,segment_ids=[self.segment])
        with c.s.connect(c.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind IN ('script_confirmed','script_sync_pending')")
            self.p=db.execute("SELECT * FROM project").fetchone()
            self.job=db.execute("SELECT * FROM jobs WHERE id=?",(c.job,)).fetchone()

    def bridge(self,db,**kwargs):
        return stage_handoff.handoff_advanced(self.s,db,self.c.path,self.p,self.job,self.original,self.decision,**kwargs)

    def test_production_is_separate_scoped_and_exactly_once(self):
        with self.s.connect(self.c.path,True) as db:
            self.assertTrue(self.bridge(db))
            self.assertTrue(self.bridge(db))
            row,=db.execute("SELECT * FROM events WHERE kind='local_continuation' AND state='pending'").fetchall()
            data=json.loads(row['payload'])
            self.assertEqual(data['advance_id'],self.advance)
            self.assertNotIn('reuse_only',data)
            self.assertEqual(data['segment_versions'],{self.segment:self.version})
            self.assertFalse(db.execute("SELECT id FROM jobs WHERE kind LIKE 'video%'").fetchall())
        self.assertEqual(task_scope(self.s.get(self.c.pid),'local_continuation',data)[0],'视频')
        self.assertIn('禁止重做',task_context._continuation(self.s,self.c.pid,data))
        self.assertIn('video:SID:V:SHOT',guide(self.c.pid,'视频'))
        self.assertNotIn('video:SID:V:SHOT',guide(self.c.pid,'剪辑'))

    def test_advance_survives_lost_final_message(self):
        self.decision=None
        with self.s.connect(self.c.path,True) as db:
            self.assertFalse(self.bridge(db))
            self.assertTrue(self.bridge(db,disconnected=True))

    def test_explicit_stop_blocks_followup_even_if_advanced(self):
        self.original['review_stop']=True
        with self.s.connect(self.c.path,True) as db:
            self.assertFalse(self.bridge(db))
            self.assertFalse(self.bridge(db,disconnected=True))

    def test_receipt_must_belong_to_this_job_and_current_version(self):
        with self.s.connect(self.c.path,True) as db:
            real=self.job
            self.job=dict(real,id='other')
            self.assertFalse(self.bridge(db))
            self.job=real
            db.execute('UPDATE segments SET version=version+1')
            self.assertFalse(self.bridge(db))

    def test_pending_or_uncertain_video_is_not_submitted_again(self):
        with self.s.connect(self.c.path,True) as db:
            db.execute("""INSERT INTO jobs(id,kind,segment_id,shot_id,state,script_id,segment_version,created,updated)
                     VALUES('provider','video',?,?,'queued',?,?, 'now','now')""",
                     (self.segment,self.shot,self.c.sid,self.version))
            for state in ('queued','submitted','unknown','running','submitting'):
                db.execute("UPDATE jobs SET state=? WHERE id='provider'",(state,))
                self.assertFalse(self.bridge(db))
            self.assertFalse(db.execute("SELECT 1 FROM events WHERE kind='local_continuation'").fetchone())

    def test_recovered_segment_only_cannot_skip_shot_evidence(self):
        with self.s.connect(self.c.path,True) as db:
            db.execute("UPDATE segments SET version=2,stage='首帧'")
        details=dict(segment_id=self.segment,version=2,segment_script_id=self.c.sid,script_id=self.c.sid)
        project=self.s.get(self.c.pid)
        with patch.object(self.s,'frame_visual_evidence_problem',return_value='缺图'):
            with self.assertRaises(task_context.VisualInputsChanged):
                task_context._finish_frame_reviews(self.s,project,self.job,'engine',details)
        with patch.object(self.s,'frame_visual_evidence_problem',return_value=''):
            task=task_context._finish_frame_reviews(self.s,project,self.job,'engine',details)
            self.assertFalse(task.images)
            self.assertIn('不能改素材',task.prompt)
            self.assertIn('frame-evidence',task.prompt)
            self.assertIn('advance',task.prompt)


    def editing(self,db):
        sid=self.segment
        v=self.version+1
        eid=f'advance-{sid}-v{v}'
        db.execute("UPDATE segments SET stage='剪辑',version=?",(v,))
        db.execute("UPDATE jobs SET state='completed' WHERE id=?",(self.job['id'],))
        db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,
                       state,created,effective_version) VALUES('take',?,?,'video','take.mp4',?,?,'candidate','now',?)""",
                   (sid,self.shot,self.c.sid,v-1,v))
        self.s.event(db,'stage_advanced',dict(id=eid,job_id=self.job['id'],segment_id=sid,
                     script_id=self.c.sid,segment_script_id=self.c.sid,from_stage='视频',
                     from_version=v-1,stage='剪辑',version=v),'completed',eid)
        self.decision=self.c.result('done',stage='视频',segment_id=sid,segment_version=v,evidence_ids=[eid])
        self.original={}

    def test_obsolete_preview_and_results_do_not_swallow_last_edit(self):
        from video_flow import local_claim
        with self.s.connect(self.c.path,True) as db:
            self.editing(db)
            db.execute("""INSERT INTO assets(id,kind,path,script_id,state,created)
                       VALUES('placeholder','preview','placeholder.mp4',?,'historical','now')""",(self.c.sid,))
            self.s.event(db,'local_continuation',dict(script_id=self.c.sid,reason='预览对白需核对',
                         preview_asset_id='placeholder'),'pending','old-audio')
            self.s.event(db,'video_result',dict(segment_id=self.segment,version=self.version,
                         script_id=self.c.sid),'pending','old-result')
            for _ in range(2):
                scheduler.on_exit(self.s,db,self.c.path,self.job,'completed',self.decision,False,False,None,'')
            claims=[local_claim.claim(self.s,db,self.c.path,self.c.pid) for _ in range(4)]
            self.assertEqual([x['edit']['kind'] for x in claims if x],['edit'])
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE state='superseded' AND id LIKE 'old-%'").fetchone()[0],2)
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE kind LIKE 'video%'").fetchone())

    def test_assembly_requires_current_videos_and_correct_transition(self):
        with self.s.connect(self.c.path,True) as db:
            self.editing(db)
            db.execute('UPDATE assets SET effective_version=NULL')
            self.assertFalse(self.bridge(db))
            db.execute('UPDATE assets SET effective_version=?',(self.version+1,))
            self.assertFalse(stage_handoff.queue_edit_stage(self.s,db,self.p,dict(self.job,id='unrelated')))
            self.assertTrue(self.bridge(db,disconnected=True))

    def test_edit_claim_rechecks_timeline(self):
        from video_flow import local_claim
        with self.s.connect(self.c.path,True) as db:
            self.editing(db)
            self.assertTrue(self.bridge(db))
            db.execute("UPDATE assets SET path='changed.mp4'")
            self.assertIsNone(local_claim.claim(self.s,db,self.c.path,self.c.pid))
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE kind='edit'").fetchone())
