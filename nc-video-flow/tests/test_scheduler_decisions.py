"""Cross-stage regressions. No external calls, rendering, or genuine agent process."""
import hashlib
import json
import os
import subprocess
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import test_art_bind
import test_frame_candidates
import test_run_control
import test_creative_write
from test_store import to_video
from video_flow import engine_review, video_dispatch, worker, single_run, visual_observation as vis
from video_flow.engine import ENGINE, python_binary
from video_flow.store import Conflict


class SchedulerTests(unittest.TestCase):
    def begin(self, single=False):
        c = self.c = test_run_control.RunControlTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        c.begin(single)
        self.s,self.p=c.s,c.pid
        with c.s.connect(c.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_sync_pending'")

    def segment(self,i,n=2):
        a=self.s.add_segment(self.p,dict(position=i,title='段'+str(i),start=(i-1)*10/n,end=i*10/n))
        shot=self.s.add_shot(self.p,a,dict(position=1,title='动作',engine_id='S00'+str(i)))
        return a,shot

    def claim(self):
        c=self.c
        claim=c.s.claim_rollback(c.pid)
        self.assertIsNotNone(claim)
        c.job=c.contract['job_id']=claim['job_id']
        c.s.begin_codex_launch(c.pid,c.job,contract=c.contract)
        return claim

    def finish(self,outcome,ids,stage='视频',**fields):
        c=self.c
        c.s.update_job(c.pid,c.job,'completed',result=c.result(outcome,stage=stage,evidence_ids=ids,**fields),process_exit=0)
        return c.s.event_by_id(c.pid,'result-'+c.job)['state']

    def test_real_engine_review_is_a_result_once(self):
        t=test_creative_write.CreativeWriteTests()
        t.setUp()
        self.addCleanup(t.tearDown)
        t.write()
        s,p=t.store,t.pid
        single_run.configure(s,p,'1.00')
        j=s.claim_event(p,'confirm')['job_id']
        contract=dict(job_id=j,run_id=s.get(p)['single_run']['run_id'],script_id=t.script)
        s.begin_codex_launch(p,j,contract=contract)
        binding=subprocess.run([python_binary(),str(ENGINE/'skills/nc-drama/scripts/quality.py'),'binding',str(t.root),
                                '--stage','script'],capture_output=True,text=True,check=True).stdout.strip()
        report=t.script_report(binding)
        event=engine_review.apply(s,p,t.script,'script','离线审查夹具','review-only',report=report)
        receipt=dict(**contract,segment_id=None,segment_version=None,stage='剧本',outcome='done',reason='审查记录完成',evidence_ids=[event['id']])
        for i in range(2):
            s.update_job(p,j,'completed',process_exit=0,result=receipt)
        self.assertEqual(s.event_by_id(p,'result-'+j)['state'],'done')
        self.assertIsNone(s.get(p)['single_run']['terminal'])
        self.assertEqual(len(s.events(p,'local_continuation','pending')),1)

    def test_previous_reference_and_unrelated_progress_cannot_prove_edit(self):
        self.begin(True)
        (self.c.path/'assets'/'file').touch()
        aid=self.s.add_asset(self.p,dict(kind='reference',path='assets/file',script_id=self.c.sid))
        self.assertEqual(self.finish('done',[aid],'首帧'),'done')
        self.claim()
        self.segment(1,1)
        self.assertEqual(self.finish('done',[aid],'剪辑'),'unknown')

    def test_prior_reference_not_revalidated_by_unrelated_segment_same_stage(self):
        self.begin(True)
        (self.c.path/'assets'/'file').touch()
        aid=self.s.add_asset(self.p,dict(kind='reference',path='assets/file',script_id=self.c.sid))
        self.assertEqual(self.finish('done',[aid],'首帧'),'done')
        self.claim()
        self.segment(1,1)
        self.assertEqual(self.finish('done',[aid],'首帧'),'unknown')

    def test_incorrect_stage_rejected_even_when_the_asset_is_new(self):
        self.begin()
        (self.c.path/'assets'/'file').touch()
        aid=self.s.add_asset(self.p,dict(kind='reference',path='assets/file',script_id=self.c.sid))
        self.assertEqual(self.finish('done',[aid],'剪辑'),'unknown')

    def completed(self,single):
        self.begin(single)
        a,sh=self.segment(1,1)
        to_video(self.s,self.p,a)
        j=self.s.start_job(self.p,dict(kind='video',segment_id=a,shot_id=sh,request_key='film'))
        with self.s.connect(self.c.path,True) as db:
            db.execute("UPDATE jobs SET state='completed',engine_take='T',acceptance='accepted',remote_id='R' WHERE id=?",(j,))
            job=db.execute('SELECT * FROM jobs WHERE id=?',(j,)).fetchone()
            self.s.video_result_event(db,job,'completed',self.c.path)
        self.assertEqual(self.finish('waiting_provider',[j]),'waiting_provider')
        self.claim()
        return j

    def test_consumed_callback_cannot_satisfy_another_wait_in_single(self):
        j=self.completed(True)
        self.assertNotEqual(self.finish('waiting_provider',[j]),'waiting_provider')
        self.s.recover_after_restart()
        self.assertIsNotNone(self.s.get(self.p)['single_run']['terminal'])
        self.assertIsNone(self.s.claim_rollback(self.p))

    def test_consumed_callback_resumes_ordinary_local_review_only(self):
        j=self.completed(False)
        self.assertNotEqual(self.finish('waiting_provider',[j]),'waiting_provider')
        self.assertEqual(len(self.s.events(self.p,'local_continuation','pending')),1)
        self.assertFalse(self.s.events(self.p,'video_dispatch','pending'))
        self.claim()
        from video_flow import scheduler
        with self.assertRaises(PermissionError):
            scheduler.require_submission_scope(self.s,self.p)
        self.assertNotEqual(self.finish('waiting_provider',[j]),'waiting_provider')
        scheduler.require_submission_scope(self.s,self.p)
        self.assertFalse(self.s.events(self.p,'local_continuation','pending'))

    def test_waiting_for_a_schedules_b_only(self):
        self.begin()
        a,sh=self.segment(1)
        b,_=self.segment(2)
        to_video(self.s,self.p,a)
        j=self.s.start_job(self.p,dict(kind='video',segment_id=a,shot_id=sh,request_key='film'))
        video_dispatch.enqueue(self.s,self.p,j)
        self.assertEqual(self.finish('waiting_provider',[j],segment_id=a,segment_version=3),'waiting_provider')
        pending=self.s.events(self.p,'local_continuation','pending')
        self.assertEqual([json.loads(e['payload'])['segment_ids'] for e in pending],[[b]])
        self.claim()
        self.assertIsNone(self.s.claim_rollback(self.p))

    def test_visual_wait_and_in_flight_segment_leave_only_independent_work(self):
        self.begin()
        a,sh=self.segment(1,3)
        b,_=self.segment(2,3)
        c,other=self.segment(3,3)
        with self.s.connect(self.c.path,True) as db:
            for sid,shot in ((a,sh),(c,other)):
                self.s.event(db,'visual_request',dict(request=dict(segment_id=sid,shot_id=shot,
                    version=1,script_id=self.c.sid)),'running','observe-'+sid)
        self.assertEqual(self.finish('waiting_visual_review',['observe-'+a],'首帧'),'waiting_visual_review')
        pending=self.s.events(self.p,'local_continuation','pending')
        self.assertEqual([json.loads(e['payload'])['segment_ids'] for e in pending],[[b]])
        self.claim()
        self.assertEqual(self.finish('waiting_visual_review',['observe-'+a],'首帧'),'waiting_visual_review')
        self.assertIsNone(self.s.claim_rollback(self.p))

    def test_blocked_segment_still_allows_an_unrelated_segment(self):
        self.begin()
        a,_=self.segment(1)
        b,_=self.segment(2)
        self.assertEqual(self.finish('blocked',[],'剧本',segment_id=a,segment_version=1),'blocked')
        pending=self.s.events(self.p,'local_continuation','pending')
        self.assertEqual([json.loads(e['payload'])['segment_ids'] for e in pending],[[b]])
        self.claim()

    def test_work_is_revalidated_at_claim(self):
        self.begin()
        a,sh=self.segment(1)
        b,_=self.segment(2)
        to_video(self.s,self.p,a)
        j=self.s.start_job(self.p,dict(kind='video',segment_id=a,shot_id=sh,request_key='film'))
        video_dispatch.enqueue(self.s,self.p,j)
        self.assertEqual(self.finish('waiting_provider',[j]),'waiting_provider')
        with self.s.connect(self.c.path,True) as db:
            db.execute("UPDATE segments SET status='blocked' WHERE id=?",(b,))
        self.assertIsNone(self.s.claim_rollback(self.p))
        self.assertFalse(self.s.events(self.p,'local_continuation','pending'))

    def test_provisional_preview_does_not_retire_unfinished_segments(self):
        self.begin()
        ids=[self.segment(i)[0] for i in (1,2)]
        edit=self.s.start_job(self.p,dict(kind='edit',request_key='cut'))
        self.s.begin_local_job(self.p,edit,'edit')
        output=self.c.path/'outputs'/'cut.txt'
        output.write_text('provisional fixture')
        rows=[dict(shot='S00'+str(i),take=None,duration=5,frame_count=125,placeholder=True,
                   placeholder_kind='missing',padding=[],risks=['placeholder'],issues=['尚无视频'],**{'in':0,'out':5}) for i in (1,2)]
        output.with_suffix('.json').write_text(json.dumps(dict(preview=True,manifest_version=2,preview_job_id=edit,
            output_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),fps=25,frame_count=250,timeline_duration=10,clips=rows)))
        aid=self.s.finish_preview(self.p,edit,preview=dict(path='outputs/cut.txt',script_id=self.c.sid,issues='占位'))
        self.assertEqual(self.finish('done',[aid],'剪辑'),'done')
        pending=self.s.events(self.p,'local_continuation','pending')
        self.assertEqual([json.loads(e['payload'])['segment_ids'] for e in pending],[ids])
        self.claim()

    def test_warm_unchanged_supervisor_does_not_load_project_or_take_write_lock(self):
        self.begin()
        self.s.attach_codex_supervisor(self.p,self.c.job,4321)
        live=SimpleNamespace(returncode=0,stdout='video_flow.supervisor '+self.c.job)
        with patch.object(worker.subprocess,'run',return_value=live) as ps:
            worker.reconcile(self.s,self.p,self.c.job)
            ps.reset_mock()
            with patch.object(self.s,'get',side_effect=AssertionError('full project read')), \
                 patch.object(self.s,'restore_live_codex_progress',side_effect=AssertionError('write')):
                self.assertFalse(worker.reconcile(self.s,self.p,self.c.job))
                ps.assert_not_called()


class ObservationIsolation(unittest.TestCase):
    def test_unrelated_image_after_restart_is_not_same_unknown_observation(self):
        t=test_art_bind.ArtBindTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        self.addCleanup(t.tearDown)
        with patch('video_flow.art_bind._approved',return_value=t.candidate):
            t.bind()
        args=(t.store,t.pid,t.seg,t.shot,2,t.script)
        req=vis.request_observation(*args,'first',launch=lambda cb:None)
        t.store.recover_after_restart()
        self.assertEqual(t.store.event_by_id(t.pid,req['id'])['state'],'unknown')
        with self.assertRaises(Conflict):
            vis.request_observation(*args,'same',launch=lambda cb:None)
        file=t.prod/'assets'/'second.png'
        file.write_bytes(b'another frame')
        candidate={**t.candidate,'status':'downloaded','id':'candidate-2','file':'assets/second.png',
                   'sha256':hashlib.sha256(file.read_bytes()).hexdigest()}
        (t.prod/'assets.json').write_text(json.dumps({'items':[{'id':'F001','kind':'frame','candidates':[candidate]}]}))
        selection=dict(engine_asset_id='F001',candidate_id='candidate-2',plan_id=t.plan)
        with patch('video_flow.visual_observation._candidate_frame',
                   return_value=json.loads(t.store.event_by_id(t.pid,req['id'])['payload'])['input']):
            with self.assertRaises(Conflict):
                vis.request_observation(*args,'same-alias',candidate=selection,launch=lambda cb:None)
        new=vis.request_observation(*args,'second',candidate=selection,launch=lambda cb:None)
        self.assertEqual(new['state'],'running')
        self.assertEqual(t.store.event_by_id(t.pid,req['id'])['state'],'unknown')

    def test_incompatible_engine_does_not_schedule_observation(self):
        t=test_frame_candidates.FrameCandidatesTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        c=t.fixture
        with patch.dict(os.environ,{'VIDEO_FLOW_ENGINE':str(c.path/'absent'),'VIDEO_FLOW_ENABLE_AUTOMATION':'1',
                                    'VIDEO_FLOW_SIMULATION':'0'}),patch('video_flow.visual_observation.threading.Thread') as th:
            self.assertIsNone(vis.schedule_frame_candidate(c.store,c.pid))
            self.assertIsNone(vis.schedule_reference_candidate(c.store,c.pid))
            th.assert_not_called()
            self.assertFalse(c.store.events(c.pid,'visual_request','running'))
