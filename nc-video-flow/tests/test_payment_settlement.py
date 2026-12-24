"""Temporary SQLite and engine snapshots. No network, video creation or model invocations."""
import hashlib
import json
import unittest
from offline_video_transport import current_permit, isolated_authorization
from types import SimpleNamespace
from unittest.mock import patch

import test_payment
from video_flow import executor, payment, run_control, video_dispatch
from video_flow.store import Conflict


class SettlementTests(unittest.TestCase):
    def setUp(self):
        t = self.t = test_payment.ManagedPaymentTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.dispatch = video_dispatch.enqueue(t.store,t.pid,t.job)['id']
        self.assertIsNotNone(video_dispatch.claim(t.store,t.pid))
        self.take = t.take(t.authorize())
        self.entry = dict(id=self.take['id'], managed_job_id=t.job, request_sha256=self.take['request_sha256'],
                          reserved_usd='1.00', auto_retake=False, state='reserved', kind='video')
        self.save()

    def legacy_receipt(self):
        # A v2 job may still be in flight when upgraded. Keep its ledger checks.
        with self.t.store.connect(self.t.path,True) as db:
            old=payment._record(db,self.t.job)
            old.update(version=2,max_amount='1.00',quote=old.pop('spec'))
            db.execute("UPDATE events SET payload=? WHERE id=?",
                       (json.dumps(old),'video-authorization-'+self.t.job))
            self.take['request_sha256']=self.entry['request_sha256']=payment.digest(old)
        self.save()

    def save(self, takes=None, charges=None):
        self.t.tasks.write_text(json.dumps({'takes': [self.take] if takes is None else takes}))
        (self.t.production/'charges.json').write_text(json.dumps({'entries':[self.entry] if charges is None else charges}))

    def rejected(self):
        self.take.pop('remote_id')
        self.take.update(status='submission_rejected',http_status=429,retryable_after_correction=True)
        self.entry.update(state='rejected',settled_usd='0')
        self.save()

    def accept(self):
        t = self.t
        t.store.video_receipt(t.pid,t.job,'submitted',self.take['id'],self.take['remote_id'])

    def downloaded(self):
        root = self.t.production/'videos'
        root.mkdir()
        file = root/'T01.mp4'
        file.write_bytes(b'not a movie')
        self.take.update(status='downloaded',file='videos/T01.mp4',sha256=hashlib.sha256(file.read_bytes()).hexdigest())
        self.save()
        return file

    def assert_stopped(self, outcome='failed'):
        t = self.t
        state = t.store.get(t.pid)
        self.assertEqual((t.status()['state'],t.status()['acceptance']),('failed','not_accepted'))
        self.assertTrue(state['paused'])
        self.assertEqual(state['single_run']['used_submissions'],1)
        self.assertEqual(state['single_run']['terminal']['outcome'],outcome)
        self.assertEqual(len(t.store.events(t.pid,'run_outcome')),1)
        self.assertFalse(t.store.events(t.pid,'video_result','pending'))
        self.assertFalse(t.store.events(t.pid,'local_continuation','pending'))
        self.assertEqual(t.store.event_by_id(t.pid,self.dispatch)['state'],'failed')
        with self.assertRaises(Conflict):
            t.store.start_job(t.pid,dict(t.job_data,request_key='another'))

    def test_recheck_failure_finalizes_in_same_transaction(self):
        t = self.t
        with patch.object(t.store,'first_frame_problem',return_value='首帧已变化'), patch.object(executor.subprocess,'run') as run:
            self.assertFalse(t.store.validate_video_handoff(t.pid,t.job))
            video_dispatch.finish(t.store,t.pid,self.dispatch,t.job)
            self.assert_stopped()
            run.assert_not_called()

    def test_restart_reconciles_only_unique_correlated_rejection_and_settlement(self):
        t = self.t
        self.legacy_receipt()
        self.rejected()
        t.store.recover_after_restart()
        with patch.object(executor.subprocess,'run') as run:
            for takes, entries in [
                ([dict(self.take,http_status=code)],[self.entry]) for code in (408,500,None)
            ] + [
                ([dict(self.take,status='submission_unknown')],[self.entry]),
                ([dict(self.take,remote_id='remote-2')],[self.entry]),
                ([dict(self.take,request_sha256='foreign')],[self.entry]),
                ([self.take],[]), ([self.take],[self.entry,self.entry]),
                ([self.take],[dict(self.entry,state='reserved')]),
                ([self.take],[dict(self.entry,settled_usd='.01')]),
                ([self.take],[dict(self.entry,managed_job_id='other')]),
                ([self.take],[dict(self.entry,request_sha256='other')]),
                ([self.take],[dict(self.entry,reserved_usd='.50')]),
                ([self.take],[dict(self.entry,auto_retake=True)]),
            ]:
                self.save(takes,entries)
                payment.recover(t.store)
                self.assertEqual(t.status()['state'],'unknown')
                self.assertEqual(t.store.get(t.pid)['single_run']['used_submissions'],1)
            video_dispatch.recover(t.store)
            stopped = t.store.get(t.pid)['single_run']['terminal']
            self.assertEqual(stopped['outcome'],'unknown')
            self.save()
            payment.recover(t.store)
            payment.recover(t.store)
            # The late rejection clears the charge, not the original stop record.
            self.assert_stopped('unknown')
            self.assertEqual(t.store.get(t.pid)['single_run']['terminal'],stopped)
            self.assertEqual(len(t.store.events(t.pid,'video_rejection_recovered')),1)
            run.assert_not_called()

    def test_live_rejection_cannot_release_unsettled_charge(self):
        t = self.t
        self.legacy_receipt()
        self.rejected()
        self.save(charges=[dict(self.entry,state='reserved')])
        with self.assertRaises(Conflict):
            t.store.video_receipt(t.pid,t.job,'failed',self.take['id'],detail='拒收')
        self.assertEqual(t.store.get(t.pid)['single_run']['used_submissions'],1)
        self.save()
        t.store.video_receipt(t.pid,t.job,'failed',self.take['id'],detail='拒收')
        self.assert_stopped()

    def test_mismatch_duplicate_or_replaced_file_never_registered(self):
        t = self.t
        self.accept()
        file = self.downloaded()
        with patch.object(executor.subprocess,'run') as run:
            for key in ('remote_id','shot_id','managed_job_id','request_sha256','fingerprint','sha256','id'):
                self.save(takes=[dict(self.take,**{key:'different'})])
                executor.poll(t.store,t.pid,t.job)
            for duplicate in [dict(self.take,id='T2'),dict(self.take,managed_job_id='other',remote_id='other')]:
                self.save(takes=[self.take,duplicate])
                executor.poll(t.store,t.pid,t.job)
            self.save(takes=[])
            executor.poll(t.store,t.pid,t.job)
            self.save()
            file.write_bytes(b'replaced after download')
            executor.poll(t.store,t.pid,t.job)
            run.assert_not_called()
        with self.assertRaises(Conflict):
            t.store.update_job(t.pid,t.job,'completed','other')
        self.assertEqual((t.status()['state'],t.status()['remote_id']),('submitted','remote-1'))
        self.assertFalse(t.store.get(t.pid)['assets'])

    def test_correct_hash_of_non_video_does_not_suffice(self):
        self.accept()
        self.downloaded()
        t = self.t
        executor.poll(t.store,t.pid,t.job)
        self.assertEqual(t.status()['state'],'submitted')
        self.assertFalse(t.store.get(t.pid)['assets'])

    def test_changed_receipt_after_poll_does_not_start_download(self):
        self.accept()
        t = self.t
        def switch(cmd,**kwargs):
            self.assertEqual(cmd[2],'video_flow.poll_remote')
            self.assertEqual(cmd[-1],payment.digest(self.take))
            self.save(takes=[dict(self.take,remote_id='other',status='remote_succeeded')])
            return SimpleNamespace(returncode=0)
        with patch.object(executor.subprocess,'run',side_effect=switch) as run:
            executor.poll(t.store,t.pid,t.job)
            run.assert_called_once()
        self.assertEqual(t.status()['remote_id'],'remote-1')

    def test_atomic_download_rollback_then_one_verified_publication(self):
        self.accept()
        self.downloaded()
        t = self.t
        with patch.object(payment,'_decodable',return_value=True):
            with patch.object(t.store,'video_result_event',side_effect=RuntimeError('interruption')):
                with self.assertRaises(RuntimeError):
                    executor.poll(t.store,t.pid,t.job)
            self.assertEqual(t.status()['state'],'submitted')
            self.assertFalse(t.store.get(t.pid)['assets'])
            self.assertFalse(t.store.events(t.pid,'video_download_verified'))
            executor.poll(t.store,t.pid,t.job)
            executor.poll(t.store,t.pid,t.job)
        self.assertEqual(t.status()['state'],'completed')
        self.assertEqual(len(t.store.get(t.pid)['assets']),1)
        self.assertEqual(len(t.store.events(t.pid,'video_result')),1)
        with t.store.connect(t.path,True) as db:
            proof = payment.delivery_receipt(db,t.job)
            self.assertEqual(proof['sha256'],self.take['sha256'])
            self.assertEqual(proof['input_sha256'],self.take['fingerprint'])
            self.assertEqual(proof['shot_id'],'S001')
            self.assertEqual(proof['path'],'production/videos/T01.mp4')
            db.execute("UPDATE jobs SET remote_id='different' WHERE id=?", (t.job,))
            self.assertIsNone(payment.delivery_receipt(db,t.job))

    def deliver(self, *, change_digest=False, change_input=False):
        """A real video-result continuation, version advance and receipt. Only decoding is stubbed."""
        t = self.t
        self.accept()
        video_dispatch.finish(t.store,t.pid,self.dispatch,t.job)
        self.downloaded()
        with patch.object(payment,'_decodable',return_value=True):
            executor.poll(t.store,t.pid,t.job)
        job = t.status()
        self.assertEqual(job['state'],'completed')
        with t.store.connect(t.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_sync_pending'")
            run = run_control.run_id(db,job['script_id'])
            proof = payment.delivery_receipt(db,t.job)
        self.assertEqual(proof['sha256'],self.take['sha256'])
        claim = t.store.claim_rollback(t.pid)
        self.assertEqual(t.store.event_by_id(t.pid,claim['event_id'])['kind'],'video_result')
        contract = dict(job_id=claim['job_id'],script_id=job['script_id'],run_id=run)
        t.store.begin_codex_launch(t.pid,claim['job_id'],contract=contract)
        t.store.set_stage(t.pid,job['segment_id'],'剪辑',job['segment_version'])
        with t.store.connect(t.path) as db:
            self.assertEqual(db.execute('SELECT version FROM segments').fetchone()[0],job['segment_version']+1)
            self.assertEqual(payment.delivery_receipt(db,t.job),proof)
        edit = t.store.start_job(t.pid,dict(kind='edit',request_key='cut'))
        t.store.begin_local_job(t.pid,edit,'edit')
        output = t.path/'outputs'/('preview-'+edit+'.mp4')
        output.write_bytes(b'preview fixture')
        sha = self.take['sha256']
        if change_digest:
            sha = ('0' if sha[0]!='0' else '1')+sha[1:]
        clip = dict(shot='S001',take=self.take['id'],source_path=self.take['file'],source_sha256=sha,
                    input_fingerprint='f'*64 if change_input else self.take['fingerprint'],
                    duration=10,frame_count=250,placeholder=False,padding=[],risks=[],issues=[],
                    **{'in':0,'out':10})
        output.with_suffix('.json').write_text(json.dumps(dict(preview=True,manifest_version=2,preview_job_id=edit,
            output_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),fps=25,timeline_duration=10,
            frame_count=250,clips=[clip])))
        aid = t.store.finish_preview(t.pid,edit,preview=dict(path=str(output.relative_to(t.path)),
                                                            script_id=job['script_id'],issues='待听审'))
        receipt = dict(**contract,stage='剪辑',segment_id=None,segment_version=None,
                       outcome='done',reason='已导出预览',evidence_ids=[aid])
        for _ in range(2):
            t.store.update_job(t.pid,claim['job_id'],'completed',result=receipt)
        state = t.store.get(t.pid)
        self.assertTrue(state['paused'])
        self.assertEqual(state['state'],'预览完成')
        self.assertEqual(len(t.store.events(t.pid,'run_outcome')),1)
        self.assertEqual(len(t.store.events(t.pid,'video_download_verified')),1)
        self.assertEqual(len(t.store.events(t.pid,'preview_manifest')),1)
        self.assertIsNone(t.store.claim_rollback(t.pid))
        return state['single_run']['terminal']

    def test_verified_download_to_edit_and_real_receipt(self):
        result = self.deliver()
        self.assertEqual(result['outcome'],'completed',result)
        self.assertIn('待核',result['reason'])

    def test_one_digit_source_digest_difference_blocks_delivery(self):
        result = self.deliver(change_digest=True)
        self.assertEqual(result['outcome'],'blocked',result)
        self.assertIn('原片摘要',result['reason'])

    def test_different_generation_inputs_block_delivery_even_when_source_hash_matches(self):
        result = self.deliver(change_input=True)
        self.assertEqual(result['outcome'],'blocked',result)
        self.assertIn('创作输入',result['reason'])

    def test_stale_source_or_changed_spec_cannot_prove_delivery(self):
        t = self.t
        self.accept()
        self.downloaded()
        with patch.object(payment,'_decodable',return_value=True):
            executor.poll(t.store,t.pid,t.job)
        with t.store.connect(t.path,True) as db:
            self.assertIsNotNone(payment.delivery_receipt(db,t.job))
            for change in (
                "UPDATE jobs SET remote_id='foreign' WHERE kind='video'",
                "UPDATE events SET payload=json_set(payload,'$.spec.image_count',0) WHERE kind='single_run_reservation'",
                "UPDATE events SET payload=json_set(payload,'$.spec.duration',9) WHERE kind='single_run_reservation'",
                "UPDATE project SET video_resolution='720p'",
                "UPDATE assets SET state='historical' WHERE kind='video'",
                "UPDATE segments SET version=version+1",
            ):
                with self.subTest(change=change):
                    db.execute('SAVEPOINT drift')
                    db.execute(change)
                    self.assertIsNone(payment.delivery_receipt(db,t.job))
                    db.execute('ROLLBACK TO drift')
                    db.execute('RELEASE drift')
        job = t.status()
        t.store.rollback(t.pid,job['segment_id'],'分镜',job['segment_version'],confirm=True)
        with t.store.connect(t.path) as db:
            self.assertIsNone(payment.delivery_receipt(db,t.job))
        self.assertTrue(t.store.events(t.pid,'video_download_verified'))


class SubmissionTraceTests(unittest.TestCase):
    def test_engine_submission_in_progress_is_not_an_unsent_receipt(self):
        t = test_payment.ManagedPaymentTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        def interrupt(cmd,**kwargs):
            self.assertEqual(cmd[2],'submit')
            permit = current_permit(t.production)
            record=dict(t.take(permit),status='submitting')
            t.tasks.write_text(json.dumps({'takes':[record]}))
            return SimpleNamespace(returncode=1,stdout='',stderr='interrupted')
        with patch.object(executor,'_managed_plan',return_value=t.plan()), \
                patch.object(t.store,'first_frame_problem',return_value=''), \
                patch.object(executor.subprocess,'run',side_effect=interrupt) as transport:
            executor.submit(t.store,t.pid,t.job)
            transport.assert_called_once()
        self.assertEqual(t.status()['state'],'unknown')
        self.assertEqual(t.store.get(t.pid)['single_run']['used_submissions'],1)
        self.assertEqual(t.store.get(t.pid)['single_run']['terminal']['outcome'],'unknown')
