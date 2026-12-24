"""Offline. A completed review of unchanged references is progress, never a frame pass."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_flow import codex_runtime, run_control, task_context, visual_attachments
from video_flow.store import Store
from video_flow.visual_observation import CHECK_NAMES, _queue_observation_followup


class ReferenceReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {'VIDEO_FLOW_SIMULATION':'1', 'VIDEO_FLOW_SIMULATION_ATTACH_OBSERVATION':'1'})
        env.start()
        self.addCleanup(env.stop)
        self.s = Store(temp.name)
        p = self.s.create('沿用共享素材', 5, '16:9', 0)
        self.pid, self.path = p['id'], Path(p['path'])
        self.root = self.path / 'production'
        self.root.mkdir()
        self.script = self.s.save_draft(self.pid, '从窗户看向阳台。')
        self.s.confirm_script(self.pid, self.script, 'confirm')
        self.s.update_job(self.pid, self.s.claim_event(self.pid, 'confirm')['job_id'], 'cancelled')
        self.seg = self.s.add_segment(self.pid, dict(position=1, title='开场', start=0, end=5))
        (self.root/'script.md').write_text('剧本')
        (self.root/'project.json').write_text('{}')
        # One unrelated asset is still undecided. Only this callback's images matter.
        self.items = [dict(id='P01',kind='prop',candidates=[])]
        self.ids = []
        self.images = {}
        self.manifest = []
        self.old = self.progress('old', '上一轮复核')

    def progress(self, owner, detail, key='art', kind='art', state='completed', **scope):
        job = self.s.start_job(self.pid,dict(kind=kind,script_id=self.script,
                               request_key=f'progress:{owner}:{key}',**scope))
        self.s.update_job(self.pid,job,state,detail=detail)
        return job

    def begin(self, count=1, *, critical=False, status='unknown', accepted=True):
        def sha(name):
            return hashlib.sha256((self.root/name).read_bytes()).hexdigest()
        for i in range(count):
            aid, cid = f'L0{i+1}', f'A{i+1}'
            filename = cid+'.png'
            (self.root/filename).write_bytes(cid.encode())
            candidate = dict(id=cid,file=filename,sha256=sha(filename),status='approved')
            self.items.append(dict(id=aid,kind='location',selected=cid,candidates=[candidate]))
            self.images[aid] = dict(asset_id=aid,candidate_id=cid,sha256=sha(filename),
                                    image_path='production/'+filename)
        (self.root/'assets.json').write_text(json.dumps(dict(items=self.items)))
        for i,(aid,image) in enumerate(self.images.items()):
            cid = image['candidate_id']
            board = self.s.add_asset(self.pid,dict(kind='reference',script_id=self.script,path=image['image_path']))
            oid = 'visual-observation-'+str(i)
            checks = [dict(name=name,status=status if name=='reference_match' else 'ok',
                           critical=critical and name=='reference_match',evidence='窗台遮住盆底') for name in CHECK_NAMES]
            data = dict(scope='reference',segment_id=None,script_id=self.script,shot_id='reference:'+aid,
                        candidate=dict(engine_asset_id=aid,candidate_id=cid),result='observation_only',
                        sha256=image['sha256'],image_path=image['image_path'],version=0,
                        library_sha256=sha('assets.json'),project_sha256=sha('project.json'),script_sha256=sha('script.md'),
                        references=[self.images['L01']] if i else [],checks=checks)
            with self.s.connect(self.path,True) as db:
                if accepted:
                    self.s.event(db,'art_reference',dict(engine_asset_id=aid,script_id=self.script,
                        candidate_id=cid,asset_sha256=image['sha256'],asset_record_id=board,
                        asset_path=image['image_path']),'completed')
                self.s.event(db,'visual_observation',data,'completed',oid)
                _queue_observation_followup(self.s,db,self.pid,self.script,None,oid,True)
            self.ids.append(oid)
        claim = self.s.claim_rollback(self.pid)
        self.job = claim['job_id']
        self.origin = claim['event_id']
        self.contract = dict(job_id=self.job,script_id=self.script,run_id=self.script)
        self.s.begin_codex_launch(self.pid,self.job,contract=self.contract)
        task = task_context.Task()
        self.addCleanup(task.cleanup)
        self.prompt = task_context._observation(self.s,self.s.get(self.pid),self.root,self.job,
            json.loads(self.s.event_by_id(self.pid,self.origin)['payload']),task)
        self.manifest = task.manifest
        self.attest()
        self.detail = ' '.join(f'{oid} {im["candidate_id"]} 盆底遮挡，不影响地点辨认'
                               for oid,im in zip(self.ids,self.images.values()))
        self.art = self.progress(self.job,self.detail)
        self.receipt = dict(self.contract,stage='参考图',segment_id=None,segment_version=None,
                            evidence_ids=[self.art],outcome='done',reason='本批复核通过，沿用原图')

    def attest(self):
        for suffix,info in [('spec',dict(visual_attachment_manifest=self.manifest)),
                            ('attachments',dict(manifest_sha256=visual_attachments.manifest_digest(self.manifest)))]:
            (self.path/'drafts'/f'codex-{self.job}.{suffix}.json').write_text(json.dumps(dict(info,job_id=self.job)))

    def check(self, **changes):
        with self.s.connect(self.path) as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?',(self.job,)).fetchone()
            return run_control.validate_result(self.s,db,job,dict(self.receipt,**changes))['outcome']

    def test_verified_reuse_completes_without_material_change_or_advancing(self):
        self.begin(2)
        with self.s.connect(self.path) as db:
            launch = json.loads(self.s.event_by_id(self.pid,'launch-'+self.job)['payload'])
            self.assertEqual(launch['fingerprint'],self.s.production_fingerprint(db))
        self.assertEqual(self.check(stage='首帧'),'done')
        for _ in range(2):
            self.s.update_job(self.pid,self.job,'completed',result=self.receipt,process_exit=0)
        self.assertEqual(self.s.job_status(self.pid,self.job)['state'],'completed')
        event = self.s.event_by_id(self.pid,'result-'+self.job)
        self.assertEqual(event['state'],'done')
        self.assertEqual(json.loads(event['payload'])['reference_observations'],self.ids)
        self.assertFalse(self.s.events(self.pid,'coordination_required'))
        pending = self.s.events(self.pid,'local_continuation','pending')
        self.assertEqual(len(pending),1)
        self.assertEqual(json.loads(pending[0]['payload'])['attempt'],1)
        p = self.s.get(self.pid)
        self.assertEqual(p['segments'][0]['stage'],'分镜')
        self.assertFalse(p['reviews'])
        self.assertEqual([a['kind'] for a in p['assets']],['reference','reference'])
        self.assertFalse(any(j['kind'].startswith('video') for j in p['jobs']))

    def test_existing_handoff_is_kept_without_a_second_launch(self):
        self.begin()
        with self.s.connect(self.path,True) as db:
            self.s.event(db,'local_continuation',dict(script_id=self.script,project_id=self.pid,
                         reason='仅继续未阻断段落',action='continue_ready',segment_ids=[self.seg]),
                         'pending','already-queued')
        self.s.update_job(self.pid,self.job,'completed',result=self.receipt)
        pending = self.s.events(self.pid,'local_continuation','pending')
        self.assertEqual([e['id'] for e in pending],['already-queued'])
        self.assertFalse(self.s.events(self.pid,'coordination_required'))

    def test_paused_project_closes_review_without_resuming(self):
        self.begin()
        self.s.set_paused(self.pid,True)
        self.s.update_job(self.pid,self.job,'completed',result=self.receipt)
        self.assertEqual(self.s.job_status(self.pid,self.job)['state'],'completed')
        self.assertTrue(self.s.get(self.pid)['paused'])
        self.assertFalse(self.s.events(self.pid,'local_continuation','pending'))

    def test_only_completed_current_project_art_with_exact_ids(self):
        self.begin(2)
        partial = self.progress(self.job,'visual-observation-0 A1 已核对',key='first')
        other = self.progress(self.job,'visual-observation-1 A2 已核对',key='second')
        self.assertEqual(self.check(evidence_ids=[partial,other]),'done')
        for eid in (self.old,partial,self.ids[0],self.progress(self.job,'已通过',key='bare'),
                    self.progress(self.job,self.detail,key='kind',kind='review'),
                    self.progress(self.job,self.detail,key='open',state='running'),
                    self.progress(self.job,self.detail,key='seg',segment_id=self.seg,segment_version=1),
                    self.progress(self.job,self.detail.replace('A2','A20'),key='prefix')):
            with self.subTest(eid=eid):
                self.assertEqual(self.check(evidence_ids=[eid]),'unknown')
        self.assertEqual(self.check(evidence_ids=[self.art,self.old]),'unknown')
        self.assertEqual(self.check(segment_id=self.seg,segment_version=1),'unknown')
        self.assertEqual(self.check(stage='视频'),'unknown')

    def test_minor_issue_and_real_block_have_different_outcomes(self):
        self.begin(status='issue')
        self.assertEqual(self.check(),'done')
        for state in ('blocked','unknown','failed'):
            self.assertEqual(self.check(outcome=state),state)
        self.s.update_job(self.pid,self.job,'completed',result=dict(self.receipt,outcome='blocked',reason='重要道具错误'))
        self.assertTrue(self.s.events(self.pid,'coordination_required','pending'))

    def test_critical_unknown_never_passes(self):
        self.begin(critical=True)
        self.assertEqual(self.check(),'unknown')

    def test_critical_issue_never_passes(self):
        self.begin(critical=True,status='issue')
        self.assertEqual(self.check(),'unknown')

    def test_unaccepted_never_passes(self):
        self.begin(accepted=False)
        self.assertEqual(self.check(),'unknown')

    def test_partial_or_missing_attachment_never_passes(self):
        self.begin(2)
        self.manifest.pop()
        self.attest()
        self.assertEqual(self.check(),'unknown')
        (self.path/'drafts'/f'codex-{self.job}.attachments.json').unlink()
        self.assertEqual(self.check(),'unknown')

    def test_replaced_or_changed_input_never_passes(self):
        self.begin()
        for file in ('script.md','A1.png','assets.json','project.json'):
            f = self.root/file
            data = f.read_bytes()
            f.write_bytes(data+b' ')
            self.assertEqual(self.check(),'unknown')
            f.write_bytes(data)
        with self.s.connect(self.path,True) as db:
            self.s.event(db,'art_reference',dict(engine_asset_id='L01',script_id=self.script,candidate_id='replacement'),'completed')
        self.assertEqual(self.check(),'unknown')

    def test_no_claim_or_replayed_review(self):
        self.begin()
        with self.s.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='superseded' WHERE id=?",(self.origin,))
        self.assertEqual(self.check(),'unknown')
        with self.s.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='claimed' WHERE id=?",(self.origin,))
            self.s.event(db,'codex_result',dict(reference_observations=self.ids,script_id=self.script),'done')
        self.assertEqual(self.check(),'unknown')

    def test_prompt_explains_success_without_a_new_frame(self):
        self.begin()
        text = codex_runtime.result_prompt(self.contract,self.path,None,self.s.get(self.pid))
        self.assertIn('沿用',text)
        self.assertIn('evidence_ids',self.prompt)
        self.assertIn('done',self.prompt)
        self.assertIn('progress:'+self.job+':',self.prompt)
        self.assertIn('"candidate_id": "A1"',self.prompt)
