"""Actual supervisor receipts and project transactions, never production or provider calls."""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_art_bind
from video_flow import scheduler, worker, visual_observation, task_context
from video_flow.store import Store
from video_flow.visual_attachments import manifest_digest


def disconnect(store,pid,job,*,terminal=None,code=1,started=True):
    drafts=store.path_for(pid)/'drafts'
    f=drafts/f'codex-{job}.jsonl'
    failure=dict(type='turn.failed',error=dict(message='stream disconnected before completion: error sending request'))
    f.write_text(json.dumps(dict(type='error',message='Reconnecting... 5/5 (stream disconnected)'))+'\n'+
                 json.dumps(terminal or failure)+'\n')
    (drafts/f'codex-{job}.result.json').write_text(json.dumps(dict(job_id=job,started=started,exit_code=code)))
    worker.reconcile(store,pid,job)


class DisconnectTests(unittest.TestCase):
    def setUp(self):
        guard=patch('subprocess.Popen',side_effect=AssertionError('no live jobs'))
        guard.start();self.addCleanup(guard.stop)
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.s=Store(temp.name)
        self.pid=self.s.create('隔离恢复',10,'9:16',0)['id']
        self.script=self.s.save_draft(self.pid,'伞落在地上。')
        self.s.confirm_script(self.pid,self.script,'test')
        self.job=self.s.claim_event(self.pid,'test')['job_id']
        self.s.begin_codex_launch(self.pid,self.job)

    def test_resumes_once_per_exit_then_stops_after_two_recoveries(self):
        job=self.job
        for i,delay in enumerate((15,60),1):
            before=time.time()
            disconnect(self.s,self.pid,job)
            worker.reconcile(self.s,self.pid,job)
            event,=self.s.events(self.pid,'local_continuation','pending')
            self.assertEqual(json.loads(event['payload'])['disconnect_attempt'],i)
            self.assertGreaterEqual(event['next_attempt'],before+delay)
            self.assertIsNone(self.s.claim_rollback(self.pid))
            with patch('time.time',return_value=before+delay+30):
                job=self.s.claim_rollback(self.pid)['job_id']
            self.s.begin_codex_launch(self.pid,job)
        disconnect(self.s,self.pid,job)
        self.assertFalse(self.s.events(self.pid,'local_continuation','pending'))
        notice,=self.s.events(self.pid,'coordination_required','pending')
        self.assertIn('已恢复两次',notice['payload'])

    def test_ambiguous_exit_does_not_resume(self):
        disconnect(self.s,self.pid,self.job,code=None)
        self.assertFalse(self.s.events(self.pid,'local_continuation','pending'))
        self.assertFalse(self.s.events(self.pid,'codex_disconnect'))

    def test_retry_warning_does_not_prove_disconnect(self):
        disconnect(self.s,self.pid,self.job,terminal={'type':'turn.failed','error':{'message':'other error'}})
        self.assertFalse(self.s.events(self.pid,'codex_disconnect'))

    def test_unknown_video_is_not_replayed(self):
        with self.s.connect(self.s.path_for(self.pid),True) as db:
            db.execute("insert into jobs(id,kind,state,script_id,cost,created,updated,request_key) values('v','video','unknown',?,'0','test','test','fixture')",(self.script,))
        disconnect(self.s,self.pid,self.job)
        self.assertFalse(self.s.events(self.pid,'local_continuation','pending'))
        self.assertTrue(self.s.events(self.pid,'coordination_required','pending'))
        self.assertFalse(self.s.events(self.pid,'video_dispatch'))

    def test_paused_project_remains_stopped(self):
        self.s.set_paused(self.pid,True)
        disconnect(self.s,self.pid,self.job)
        self.assertFalse(self.s.events(self.pid,'local_continuation','pending'))


class AttachedDisconnectTests(unittest.TestCase):
    def setUp(self):
        c=self.c=test_art_bind.ArtBindTests()
        c.setUp()
        self.addCleanup(c.doCleanups);self.addCleanup(c.tearDown)
        with patch('video_flow.art_bind._approved',return_value=c.candidate):c.bind()
        def observer(root,path,sha,**kwargs):
            return dict(image_path=path,sha256=sha,result='observation_only',observations=['一','二'],uncertainties=[])
        self.obs=visual_observation.observe_bound_frame(c.store,c.pid,c.seg,c.shot,2,c.script,observer=observer)
        self.oid=self.obs['id']
        with c.store.connect(c.path,True) as db:
            db.execute("UPDATE events SET state='claimed' WHERE kind='script_confirmed'")
            c.store.event(db,'local_continuation',dict(project_id=c.pid,script_id=c.script,segment_ids=[c.seg],
                          reason='首帧观察已完成',observation_ids=[self.oid],reuse_only=True,review_stop=True),
                          'pending','original')
        self.job=self.claim()
        self.manifest=[dict(sha256=self.obs['sha256'],asset_id=self.obs['asset_id'],observation_id=self.oid)]
        drafts=c.path/'drafts'
        (drafts/f'codex-{self.job}.spec.json').write_text(json.dumps(dict(job_id=self.job,visual_attachment_manifest=self.manifest)))
        (drafts/f'codex-{self.job}.attachments.json').write_text(json.dumps(dict(job_id=self.job,manifest_sha256=manifest_digest(self.manifest))))

    def claim(self):
        c=self.c
        with patch('time.time',return_value=time.time()+300):
            job=c.store.claim_rollback(c.pid)['job_id']
        c.store.begin_codex_launch(c.pid,job,contract=dict(job_id=job,script_id=c.script,run_id=c.script))
        return job

    def review(self):
        c=self.c
        return c.store.review(c.pid,c.seg,'首帧','pass','仅凭据校验测试',c.shot,2,c.script,
                             visual_job_id=self.job,visual_observation_id=self.oid,job_id=self.job)

    def problem(self):
        c=self.c
        with c.store.connect(c.path) as db:
            return c.store.frame_visual_evidence_problem(db,c.path,db.execute('select * from project').fetchone(),
                        db.execute("select * from segments where id=?",(c.seg,)).fetchone())

    def test_unreviewed_only_reuses_actual_attachments_and_scope(self):
        c=self.c
        progress=c.store.start_job(c.pid,dict(kind='review',segment_id=c.seg,request_key='progress:'+self.job+':review'))
        c.store.update_job(c.pid,progress,'running',detail='复核')
        disconnect(c.store,c.pid,self.job)
        event,=c.store.events(c.pid,'local_continuation','pending')
        data=json.loads(event['payload'])
        self.assertTrue(data['review_stop'] and data['reuse_only'])
        self.assertEqual(data['observation_ids'],[self.oid])
        job=self.claim()
        with self.assertRaises(PermissionError):scheduler.require_submission_scope(c.store,c.pid)
        p=c.store.get(c.pid)
        self.assertEqual(next(j['state'] for j in p['jobs'] if j['id']==progress),'failed')
        t=task_context.prepare_task(c.store,p,next(j for j in p['jobs'] if j['id']==job),c.prod,c.prod)
        self.addCleanup(t.cleanup)
        self.assertEqual([{k:v for k,v in m.items() if k!='path'} for m in t.manifest],self.manifest)
        self.assertFalse(c.store.events(c.pid,'visual_request'))
        self.assertFalse(c.store.events(c.pid,'video_dispatch'))

    def test_completed_verdict_never_reissued_and_requires_immutable_evidence(self):
        c=self.c
        self.review()
        disconnect(c.store,c.pid,self.job)
        self.assertEqual(self.problem(),'')
        event,=c.store.events(c.pid,'local_continuation','pending')
        payload=json.loads(event['payload'])
        self.assertEqual(payload['action'],'finish_frame_reviews')
        self.assertNotIn('observation_ids',payload)
        self.assertTrue(payload['review_stop'])
        self.assertEqual(next(j['state'] for j in c.store.get(c.pid)['jobs'] if j['id']==self.job),'failed')
        self.claim()
        with self.assertRaises(PermissionError):scheduler.require_submission_scope(c.store,c.pid)
        c.image.write_bytes(b'changed')
        self.assertTrue(self.problem())

    def test_unverified_job_cannot_supply_a_pass(self):
        c=self.c
        self.review()
        disconnect(c.store,c.pid,self.job,terminal={'type':'turn.failed','error':{'message':'unknown'}})
        self.assertIn('附图任务状态不可核实',self.problem())
        self.assertFalse(c.store.events(c.pid,'local_continuation','pending'))

    def test_stale_input_is_rechecked_at_claim(self):
        c=self.c
        disconnect(c.store,c.pid,self.job)
        c.image.write_bytes(b'changed')
        with patch('time.time',return_value=time.time()+30):
            self.assertIsNone(c.store.claim_rollback(c.pid))
        self.assertTrue(c.store.events(c.pid,'coordination_required','pending'))

    def test_other_observations_do_not_merge_into_scoped_retry(self):
        c=self.c
        disconnect(c.store,c.pid,self.job)
        with c.store.connect(c.path,True) as db:
            for oid in (self.oid,'other-observation'):
                visual_observation._queue_observation_followup(c.store,db,c.pid,c.script,c.seg,oid,False)
        pending=[json.loads(e['payload']) for e in c.store.events(c.pid,'local_continuation','pending')]
        self.assertEqual(len(pending),2)
        self.assertEqual(next(x['observation_ids'] for x in pending if x.get('review_stop')),[self.oid])

    def test_failed_review_is_preserved_with_an_explicit_reason(self):
        c=self.c
        c.store.review(c.pid,c.seg,'首帧','fail','手型不符',c.shot,2,c.script,
                       visual_job_id=self.job,visual_observation_id=self.oid,job_id=self.job)
        disconnect(c.store,c.pid,self.job)
        self.assertFalse(c.store.events(c.pid,'local_continuation','pending'))
        notice,=c.store.events(c.pid,'coordination_required','pending')
        self.assertIn('已保留逐镜判定',notice['payload'])
        self.assertEqual(c.store.get(c.pid)['segments'][0]['status'],'blocked')

    def test_recovery_filters_out_only_the_committed_part_of_a_batch(self):
        c=self.c
        self.review()
        with c.store.connect(c.path,True) as db:
            other=dict(self.obs,shot_id='second-shot',engine_shot='S002')
            other.pop('id')
            c.store.event(db,'visual_observation',other,'completed','other-observation')
            db.execute("""UPDATE events SET payload=json_insert(payload,'$.observation_ids[#]','other-observation')
                          WHERE id='original'""")
        disconnect(c.store,c.pid,self.job)
        event,=c.store.events(c.pid,'local_continuation','pending')
        self.assertEqual(json.loads(event['payload'])['observation_ids'],['other-observation'])
        self.assertTrue(json.loads(event['payload'])['review_stop'])

    def test_review_stop_after_advance_never_requeues_or_alerts(self):
        c=self.c
        self.review()
        c.store.review(c.pid,c.seg,'首帧','pass','隔离夹具整段复核',version=2,script_id=c.script,job_id=self.job)
        c.store.set_stage(c.pid,c.seg,'视频',2,job_id=self.job)
        with c.store.connect(c.path,True) as db:
            db.execute("UPDATE events SET payload=json_set(payload,'$.disconnect_attempt',2) WHERE id='original'")
        disconnect(c.store,c.pid,self.job)
        self.assertFalse(c.store.events(c.pid,'local_continuation','pending'))
        self.assertFalse(c.store.events(c.pid,'coordination_required','pending'))
        self.assertFalse(c.store.events(c.pid,'video_dispatch'))
