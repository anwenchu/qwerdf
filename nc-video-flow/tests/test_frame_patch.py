"""Unshot frame repair from a real attached action pair, plus completion fences."""
import json
import os
import unittest
from unittest.mock import patch

import test_action_match
import test_frame_patch_reviews
import test_shot_schedule
from video_flow import action_match, frame_patch, parallel, scheduler, shot_schedule, stage_repair, task_context
from video_flow.store import Conflict


class FramePatchTests(unittest.TestCase):
    def setUp(self):
        f=self.f=test_action_match.ActionMatchTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.shots[1]['art_refs']=['F_B']
        f.save('shots',shots=f.shots)
        f.save('assets',items=[dict(id='F_B',kind='frame',candidates=[])])
        f.register_take()
        f.attach()
        f.receipt(f.task.manifest)
        self.data=dict(job_id=f.worker,project_script_id='v',script_id='v',version=3,stage='首帧',
                       shot_id='hb',review_id='problem',reason='前镜左手按门把，后镜手和眼神方向均发生反转')
        with f.store.connect(f.path,True) as db:
            f.store.event(db,'codex_launch',dict(job_id=f.worker,script_id='v',run_id='v',
                          evidence_start=dict(reviews=0)),'recorded','launch-'+f.worker)
            db.execute("""INSERT INTO reviews(id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created)
                VALUES('problem','b','hb','视频','uninspected',?,'v',3,'now')""",(self.data['reason'],))
        for m in (patch.dict(os.environ,VIDEO_FLOW_ENABLE_AUTOMATION='1',VIDEO_FLOW_SIMULATION='0'),
                  patch.object(f.store,'storyboard_review_problem',return_value=''),
                  patch.object(f.store,'completed_frame_review_problem',return_value='')):
            m.start()
            self.addCleanup(m.stop)

    def request(self,**changes):
        return stage_repair.apply(self.f.store,self.f.pid,'b',dict(self.data,**changes))

    def test_anchored_repair_is_idempotent_and_does_not_rewind(self):
        f=self.f
        first=self.request()
        self.assertEqual(first['id'],self.request()['id'])
        with f.store.connect(f.path,True) as db:
            seg=db.execute("SELECT * FROM segments WHERE id='b'").fetchone()
            self.assertEqual((seg['stage'],seg['version'],seg['status']),('视频',3,'blocked'))
            self.assertEqual(frame_patch.review_versions(db,seg),{'hb'})
            self.assertEqual(frame_patch.active(db,'b')['source']['out'],3.75)
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE kind='local_continuation'").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT state FROM jobs WHERE id='prior'").fetchone()[0],'completed')
            self.assertEqual(db.execute("SELECT state FROM assets WHERE id='asset-a'").fetchone()[0],'candidate')
            self.assertEqual(scheduler.ready_segments(f.store,db),['c'])
            with self.assertRaises(Conflict):
                parallel.require_payment(db,f.path,db.execute('select * from project').fetchone(),'b','hb')
            with self.assertRaises(Conflict):
                frame_patch.require_target(db,f.path,'b','hc',3,'v')
            f.movie.write_bytes(b'new version')
            with self.assertRaises(Conflict):
                frame_patch.require_target(db,f.path,'b','hb',3,'v')

    def test_result_must_have_reviewed_this_exact_source_and_pair(self):
        f=self.f
        with f.store.connect(f.path,True) as db:
            f.store.event(db,'video_result',dict(job_id='prior'),'claimed','video-result')
            db.execute("UPDATE jobs SET request_key='local:video-result' WHERE id=?",(f.worker,))
            db.execute("UPDATE reviews SET rowid=3 WHERE id='problem'")
            db.execute("""INSERT INTO reviews(rowid,id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created)
                VALUES(2,'first','a','ha','视频','uninspected','前镜原片已抽样，声音仍须核实','v',3,'now')""")
        with self.assertRaises(Conflict):self.request()
        with f.store.connect(f.path,True) as db:
            f.store.event(db,'review_video_samples',dict(review_id='first',job_id=f.worker,video_job_id='prior',
                video_sha256=action_match.sha(f.movie),
                manifest_sha256=action_match.visual_attachments.manifest_digest(f.task.manifest)),'recorded','samples')
            db.execute("UPDATE events SET payload=json_set(payload,'$.job_id','different') WHERE id='video-result'")
        with self.assertRaises(Conflict):self.request()
        with f.store.connect(f.path,True) as db:
            db.execute("UPDATE events SET payload=json_set(payload,'$.job_id','prior') WHERE id='video-result'")
        self.request()
        with f.store.connect(f.path) as db:
            self.assertEqual(frame_patch.active(db,'b')['video_sample_review_id'],'first')

    def test_no_text_only_or_outdated_repair(self):
        f=self.f
        for data in (dict(review_id='unknown'),dict(shot_id='ha'),dict(stage='分镜'),dict(version=9)):
            with self.subTest(data=data),self.assertRaises(Conflict):
                self.request(**data)
        f.receipt(f.task.manifest[1:])
        with self.assertRaises(Conflict):self.request()
        f.receipt(f.task.manifest)
        with f.store.connect(f.path,True) as db:
            db.execute("UPDATE events SET payload=json_set(payload,'$.evidence_start.reviews',1) WHERE kind='codex_launch'")
        with self.assertRaises(Conflict):self.request()

    def test_every_video_history_and_shared_reference_is_protected(self):
        f=self.f
        for state in ('queued','submitting','submitted','running','unknown','completed','failed','cancelled'):
            with f.store.connect(f.path,True) as db:
                db.execute("""INSERT OR REPLACE INTO jobs(id,kind,state,shot_id,segment_id,segment_version,script_id,created,updated)
                           VALUES('other','video',?,'hb','b',3,'v','now','now')""",(state,))
            with self.subTest(state=state),self.assertRaises(Conflict):self.request()
        with f.store.connect(f.path,True) as db:db.execute("DELETE FROM jobs WHERE id='other'")
        f.shots[2]['art_refs']=['F_B']
        f.save('shots',shots=f.shots)
        with self.assertRaises(Conflict):self.request()

    def test_failure_never_queues_a_video_or_repeats_the_same_patch(self):
        f=self.f
        self.request()
        with f.store.connect(f.path,True) as db:
            data=json.loads(db.execute("SELECT payload FROM events WHERE kind='local_continuation'").fetchone()[0])
            p=db.execute('SELECT * FROM project').fetchone()
            frame_patch.on_exit(f.store,db,f.path,p,dict(id='child'),data,dict(outcome='done'),'completed','')
            self.assertEqual(db.execute("SELECT state FROM events WHERE kind='frame_patch'").fetchone()[0],'failed')
            self.assertFalse(db.execute("select 1 from jobs where shot_id='hb'").fetchone())
            with self.assertRaises(Conflict):frame_patch.require_clear(db,'b')
        with self.assertRaises(Conflict):self.request()


class DesignReceiverTests(unittest.TestCase):
    def test_unshot_cross_segment_prop_error_never_requires_a_take_or_grants_one(self):
        fixture=test_shot_schedule.ShotScheduleTests()
        self.addCleanup(fixture.doCleanups)
        f=fixture.film()
        f.save('tasks',dict(takes=[]))
        f.shots[1]['art_refs']=['F2']
        f.save('shots',dict(shots=f.shots))
        f.art['items'].append(dict(kind='frame',id='F2',candidates=[]))
        f.save('assets',f.art)
        task=task_context.Task()
        self.addCleanup(task.cleanup)
        shot_schedule.brief(f.store,f.store.get(f.pid),task,[dict(id=f.a,target=True)])
        self.assertEqual(len(task.manifest),2)
        receiver=task.manifest[1]['design_receiver']
        self.assertEqual(receiver['id'],'key-in')
        self.assertIn('仅后镜 S2',task.prompt)
        f.worker='j'+'f'*32
        reason='后镜首帧伞柄从弯钩变成直柄，与前镜及已定道具不符'
        with f.store.connect(f.path,True) as db:
            db.execute("""INSERT INTO jobs(id,kind,state,script_id,request_key,created,updated)
                       VALUES(?,'codex','running','v1','local:scope','now','now')""",(f.worker,))
            f.store.event(db,'local_continuation',dict(action='continue_ready',segment_ids=[f.a],
                          segment_versions={f.a:receiver['previous']['version']}),'claimed','scope')
            f.store.event(db,'codex_launch',dict(job_id=f.worker,script_id='v1',run_id='v1',
                          evidence_start=dict(reviews=0)),'recorded','launch-'+f.worker)
            db.execute("""INSERT INTO reviews(id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created)
                VALUES('problem',?,'key-in','视频','uninspected',?,'v1',?,'now')""",(f.b,reason,receiver['version']))
        data=dict(job_id=f.worker,project_script_id='v1',script_id='v1',version=receiver['version'],
                  stage='首帧',shot_id='key-in',review_id='problem',reason=reason)
        with patch.dict(os.environ,VIDEO_FLOW_ENABLE_AUTOMATION='1',VIDEO_FLOW_SIMULATION='0'), \
             patch.object(f.store,'storyboard_review_problem',return_value=''), \
             patch.object(f.store,'completed_frame_review_problem',return_value=''):
            for invalid in (task.manifest[:1],[task.manifest[0],dict(task.manifest[1],design_receiver=None)],
                            [task.manifest[0],dict(task.manifest[1],design_receiver=dict(receiver,id='key-mid'))]):
                test_action_match.ActionMatchTests.receipt(f,invalid)
                with self.assertRaises(Conflict):
                    stage_repair.apply(f.store,f.pid,f.b,data)
            test_action_match.ActionMatchTests.receipt(f,task.manifest)
            stage_repair.apply(f.store,f.pid,f.b,data)
        with f.store.connect(f.path,True) as db:
            target=frame_patch.require_target(db,f.path,f.b,'key-in',receiver['version'],'v1')
            self.assertNotIn('source',target)
            self.assertEqual(target['neighbour']['id'],'S1')
            self.assertFalse(db.execute("SELECT 1 FROM events WHERE kind IN ('action_match','boundary_review')").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE kind IN ('video','video_retake')").fetchone())
            db.execute("UPDATE segments SET paused=1 WHERE id=?",(f.a,))
            with self.assertRaises(Conflict):
                frame_patch.require_target(db,f.path,f.b,'key-in',receiver['version'],'v1')


class CompletionTests(unittest.TestCase):
    def test_patch_diagnostics_do_not_authorize_storyboard_writes(self):
        from types import SimpleNamespace
        from video_flow import storyboard_write
        from video_flow.server import Handler
        f=test_frame_patch_reviews.FramePatchReviews()
        f.setUp()
        self.addCleanup(f.doCleanups)
        snapshot=storyboard_write.snapshot(f.store,f.pid,f.sid,5,f.v)
        self.assertEqual(snapshot['shot_ids'],f.ids)
        with f.store.connect(f.path) as db:
            with self.assertRaises(Conflict):
                storyboard_write._context(db,f.path,f.sid,5,f.v)
        handler=Handler.__new__(Handler)
        handler.command='GET'
        handler.server=SimpleNamespace(store=f.store)
        handler.path=f'/api/projects/{f.pid}/segments/{f.sid}/frame-evidence'
        handler.reply=lambda status,body: (status,body)
        self.assertFalse(handler.dispatch()[1]['evidence_current'])
        f.review()
        self.assertTrue(handler.dispatch()[1]['evidence_current'])
        with f.store.connect(f.path,True) as db:
            db.execute("DELETE FROM events WHERE kind='frame_patch'")
        with self.assertRaises(Conflict):
            handler.dispatch()
        with self.assertRaises(Conflict):
            storyboard_write.snapshot(f.store,f.pid,f.sid,5,f.v)

    def test_completed_repair_only_wakes_normal_review(self):
        f=test_frame_patch_reviews.FramePatchReviews()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.review()
        f.review(True)
        with f.store.connect(f.path,True) as db:
            data=dict(action='frame_patch',segment_id=f.sid,version=5,segment_script_id=f.v,
                      shot_id=f.target,frame_patch_id='patch1',script_id=f.v)
            p=db.execute('select * from project').fetchone()
            db.execute("""INSERT INTO reviews(id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created)
                VALUES('sibling-sound',?,?,'视频','uninspected','原片声音待核',?,5,'now')""",(f.sid,f.sibling,f.v))
            f.store.event(db,'engine_review',dict(stage='art',segment_id=f.sid,version=5,script_id=f.v,
                          segment_script_id=f.v),'completed','art-review')
            self.assertTrue(frame_patch.on_exit(f.store,db,f.path,p,dict(id=test_frame_patch_reviews.CURRENT),
                            data,dict(outcome='done'),'completed',''))
            self.assertEqual(db.execute("select state from events where id='patch1'").fetchone()[0],'completed')
            self.assertEqual(f.segment(db)['version'],5)
            self.assertEqual((f.segment(db)['status'],f.segment(db)['issue']),('待检查','原片声音待核'))
            self.assertFalse(db.execute("SELECT 1 FROM jobs WHERE kind IN ('video','video_retake')").fetchone())
            follow=db.execute("SELECT payload FROM events WHERE kind='local_continuation' AND state='pending'").fetchall()
            self.assertTrue(any(f.sid in json.loads(e[0])['segment_ids'] for e in follow))
            frame_patch.require_clear(db,f.sid)
