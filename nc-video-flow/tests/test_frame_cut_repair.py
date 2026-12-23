"""Local-only regressions for blocked first-frame continuity and review-only batches."""
import hashlib
import json
import os
import unittest
from unittest.mock import patch

import test_art_bind
from video_flow import scheduler, single_run, stage_repair
from video_flow.store import Conflict
from video_flow.task_context import prepare_task
from video_flow.visual_attachments import manifest_digest
from video_flow.visual_observation import observe_bound_frame


class FrameCutRepairTests(unittest.TestCase):
    def setUp(self):
        for guard in (patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1'}),
                      patch('subprocess.Popen',side_effect=AssertionError('no external jobs'))):
            guard.start()
            self.addCleanup(guard.stop)
        self.c=c=test_art_bind.ArtBindTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        self.addCleanup(c.tearDown)
        self.old=c.prod/'assets'/'old.png'
        self.old.write_bytes(b'other-frame')
        current=dict(c.candidate,status='approved',source='import')
        old=dict(current,id='candidate-2',file='assets/old.png',status='downloaded',
                 sha256=hashlib.sha256(self.old.read_bytes()).hexdigest())
        with c.store.connect(c.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_confirmed'")
            db.execute("UPDATE events SET payload=json_set(payload,'$.plan.ratio','9:16') WHERE id=?",(c.plan,))
            request=dict(scope='frame',asset_id='F001',plan_id=c.plan,source_sha256=old['sha256'],
                         version=2,segment_id=c.seg,shot_id=c.shot,script_id=c.script)
            c.store.event(db,'art_import',dict(request=request,candidate=old),'completed')
        (c.prod/'assets.json').write_text(json.dumps({'items':[dict(id='F001',kind='frame',
                    selected=current['id'],candidates=[old,current])]}))
        with patch('video_flow.art_bind._approved',return_value=current):c.bind()
        def fake(root,path,sha,**kwargs):
            return dict(image_path=path,sha256=sha,result='observation_only',observations=['一','二'],uncertainties=[])
        obs=observe_bound_frame(c.store,c.pid,c.seg,c.shot,2,c.script,observer=fake)
        self.image=dict(sha256=obs['sha256'],asset_id=obs['asset_id'],observation_id=obs['id'])
        self.candidate=dict(sha256=old['sha256'],asset_id=old['id'],observation_id=None)
        with c.store.connect(c.path,True) as db:
            c.store.event(db,'local_continuation',dict(project_id=c.pid,script_id=c.script,
                reason='首帧观察已完成',segment_ids=[c.seg],observation_ids=[obs['id']]),'pending','original')
        self.job=self.launch()
        self.attest(self.job,[self.image])
        self.rid=c.store.review(c.pid,c.seg,'首帧','fail','手位与上镜冲突，不能接切',c.shot,2,c.script,
                                visual_job_id=self.job,visual_observation_id=obs['id'],job_id=self.job)

    def launch(self):
        c=self.c
        claim=c.store.claim_rollback(c.pid)
        self.assertIsNotNone(claim)
        job=claim['job_id']
        c.store.begin_codex_launch(c.pid,job,contract=dict(job_id=job,run_id=c.script,script_id=c.script))
        return job

    def attest(self,job,items):
        drafts=self.c.path/'drafts'
        (drafts/f'codex-{job}.spec.json').write_text(json.dumps(dict(job_id=job,visual_attachment_manifest=items)))
        (drafts/f'codex-{job}.attachments.json').write_text(json.dumps(dict(job_id=job,manifest_sha256=manifest_digest(items))))

    def finish(self):
        c=self.c
        receipt=dict(job_id=self.job,run_id=c.script,script_id=c.script,segment_id=c.seg,segment_version=2,
                     stage='首帧',outcome='blocked',reason='手位与上镜冲突，不能接切',evidence_ids=[self.rid])
        c.store.update_job(c.pid,self.job,'completed',result=receipt,process_exit=0)
        return [json.loads(e['payload']) for e in c.store.events(c.pid,'local_continuation','pending')]

    def test_requires_both_attachments_and_never_grants_approval(self):
        c=self.c
        details,=self.finish()
        self.assertEqual((details['action'],details['shot_id'],details['review_id']),('frame_cut_repair',c.shot,self.rid))
        job=self.launch()
        with self.assertRaises(PermissionError):scheduler.require_submission_scope(c.store,c.pid)
        data=dict(job_id=job,project_script_id=c.script,script_id=c.script,version=2,stage='分镜',reason='保留手位，重设切点')
        self.attest(job,[self.image])
        with self.assertRaisesRegex(Conflict,'附图凭据'):stage_repair.apply(c.store,c.pid,c.seg,data)
        project=c.store.get(c.pid)
        running=next(j for j in project['jobs'] if j['id']==job)
        task=prepare_task(c.store,project,running,c.prod,c.path)
        self.addCleanup(task.cleanup)
        self.assertEqual([{k:v for k,v in m.items() if k!='path'} for m in task.manifest],[self.image,self.candidate])
        self.assertIn('S001',task.prompt)
        self.assertIn('repair-stage',task.prompt)
        self.attest(job,task.manifest)
        repaired=stage_repair.apply(c.store,c.pid,c.seg,data)
        self.assertEqual(stage_repair.apply(c.store,c.pid,c.seg,data),repaired)
        self.assertEqual((repaired['version'],repaired['stage']),(3,'分镜'))
        self.assertEqual(len(c.store.events(c.pid,'stage_repair')),1)
        self.assertFalse(any(r['verdict']=='pass' and r['stage']=='首帧' for r in c.store.get(c.pid)['reviews']))

    def test_changed_candidate_supersedes_claim(self):
        self.assertEqual(len(self.finish()),1)
        self.old.write_bytes(b'changed')
        self.assertIsNone(self.c.store.claim_rollback(self.c.pid))
        self.assertFalse(self.c.store.events(self.c.pid,'local_continuation','pending'))

    def test_missing_candidate_does_not_schedule(self):
        self.old.unlink()
        self.assertFalse(self.finish())

    def test_candidate_without_import_receipt_does_not_schedule(self):
        c=self.c
        with c.store.connect(c.path,True) as db:db.execute("DELETE FROM events WHERE kind='art_import'")
        self.assertFalse(self.finish())

    def test_missing_original_receipt_does_not_schedule(self):
        self.attest(self.job,[])
        self.assertFalse(self.finish())

    def test_unreviewed_shot_does_not_schedule(self):
        c=self.c
        with c.store.connect(c.path,True) as db:
            db.execute("INSERT INTO shots(id,segment_id,position,title,engine_id) VALUES('other',?,2,'另镜','S002')",(c.seg,))
        self.assertFalse(self.finish())

    def test_paid_task_does_not_schedule(self):
        c=self.c
        with c.store.connect(c.path,True) as db:
            db.execute("""INSERT INTO jobs(id,kind,state,segment_id,shot_id,script_id,segment_version,created,updated)
                          VALUES('paid','video','completed',?,?,?,2,'','')""",(c.seg,c.shot,c.script))
        self.assertFalse(self.finish())

    def test_diagnostic_is_not_repeated_on_blocked_or_crash(self):
        c=self.c
        self.finish()
        job=self.launch()
        self.assertIsNone(c.store.claim_rollback(c.pid))
        with c.store.connect(c.path,True) as db:
            row=db.execute('SELECT * FROM jobs WHERE id=?',(job,)).fetchone()
            scheduler.on_exit(c.store,db,c.path,row,'failed',None,False,False,True,'诊断异常退出')
        self.assertFalse(c.store.events(c.pid,'local_continuation','pending'))
        self.assertEqual(len(c.store.events(c.pid,'coordination_required','pending')),1)
        receipt=dict(job_id=job,run_id=c.script,script_id=c.script,segment_id=c.seg,segment_version=2,
                     stage='首帧',outcome='blocked',reason='候选手型仍不可信，不能接切',evidence_ids=[self.rid])
        c.store.update_job(c.pid,job,'completed',result=receipt,process_exit=0)
        self.assertFalse(c.store.events(c.pid,'local_continuation','pending'))
        self.assertFalse(c.store.events(c.pid,'stage_repair'))

    def test_pause_and_single_run_cannot_claim_diagnostic(self):
        c=self.c
        details,=self.finish()
        with c.store.connect(c.path,True) as db:
            db.execute("UPDATE project SET paused=1")
            self.assertFalse(stage_repair.current_cut_repair(db,c.path,details))
        self.assertIsNone(c.store.claim_rollback(c.pid))
        with c.store.connect(c.path,True) as db:db.execute("UPDATE project SET paused=0")
        single_run.configure(c.store,c.pid,'1')
        with c.store.connect(c.path) as db:
            self.assertFalse(stage_repair.current_cut_repair(db,c.path,details))

    def test_review_only_stops_without_unrestricted_followup(self):
        c=self.c
        with c.store.connect(c.path,True) as db:
            db.execute("""UPDATE events SET payload=json_set(payload,'$.reuse_only',json('true'),
                       '$.review_stop',json('true')) WHERE id='original'""")
            job=db.execute('SELECT * FROM jobs WHERE id=?',(self.job,)).fetchone()
            for decision in (dict(outcome='done'),dict(outcome='waiting_visual_review'),None):
                scheduler.on_exit(c.store,db,c.path,job,'completed' if decision else 'failed',decision,False,False,True,'复审异常')
        self.assertEqual(len(c.store.events(c.pid,'coordination_required','pending')),1)
        self.assertFalse(self.finish())
