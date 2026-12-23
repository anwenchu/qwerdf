"""Offline billing contract. All projects, prices, transport and credentials are synthetic."""
import copy
from contextlib import ExitStack
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import unittest
from offline_video_transport import current_permit, isolated_authorization
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from test_store import to_video
from offline_video_transport import owned_service
from video_flow import executor, payment, pricing, single_run
from video_flow.store import Store, Conflict, DB_NAME


class _PaymentFixture(unittest.TestCase):
    single = True

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.model = 'grok-imagine-video-1.5-lite'
        for item in (patch('video_flow.settings.ROOT', root),
                     patch('video_flow.worker.redaction_environment', return_value={}),
                     patch.dict(os.environ, {'VIDEO_FLOW_ENABLE_AUTOMATION':'0','VIDEO_FLOW_SIMULATION':'0'}),
                     patch.dict(pricing.RATES[self.model], {'480p':'.099'}),
                     patch.object(pricing, 'VERIFIED_AT', datetime.now(timezone.utc).date().isoformat()),
                     patch.object(pricing, 'fetch_official', side_effect=AssertionError('offline only')),
                     patch.object(executor, 'environment', return_value={})):
            item.start()
            self.addCleanup(item.stop)
        self.store = store = Store(root)
        project = store.create('授权测试', 10, '9:16', 0, self.model, '480p')
        self.pid = pid = project['id']
        self.owner = ExitStack()
        self.addCleanup(self.owner.close)
        self.owner.enter_context(owned_service(store, pid if self.single else None))
        self.path = Path(project['path'])
        script = store.save_draft(pid, 'B001 合成测试')
        store.confirm_script(pid, script, 'test')
        segment = store.add_segment(pid, {'position':1,'title':'段','start':0,'end':10})
        shot = store.add_shot(pid, segment, {'position':1,'title':'镜','engine_id':'S001'})
        self.production = self.path / 'production'
        self.production.mkdir()
        (self.production / 'shots.json').write_text('{"shots":[{"id":"S001"}]}')
        self.tasks = self.production / 'tasks.json'
        self.tasks.write_text('{"takes":[]}')
        to_video(store, pid, segment, strict=True)
        if self.single:
            single_run.configure(store, pid, '1')
        self.job_data = {'kind':'video', 'segment_id':segment, 'shot_id':shot, 'request_key':'initial'}
        self.job = store.start_job(pid, self.job_data)
        self.owner.enter_context(isolated_authorization(store))
        self.config = {**payment.TARGET, 'model':self.model, 'resolution':'480p'}
        self.body = {'model':self.model, 'resolution':'480p', 'duration':10, 'aspect_ratio':'9:16', 'prompt':'private text',
                     'generate_audio':True, 'image':{'url':'data:image/png;base64,private-bytes'}}
        self.fingerprint = 'a'*64
        self.evidence = payment.request_evidence(self.config, self.body, self.fingerprint)

    def plan(self):
        return {**self.body, '_managed_request':self.evidence}, pricing.quote(*payment.spec(self.body))

    def authorize(self):
        _, quote = self.plan()
        job = self.store.begin_video_submission(self.pid, self.job, require_storyboard=False, single_run_quote=quote)
        manifest = payment.authorize(self.store, self.pid, job, self.evidence, quote)
        return {'job_id':self.job, 'authorization':manifest, 'shot_id':'S001', 'retake':False, 'issue_key':None}

    def take(self, permit):
        return dict(id='T01', managed_job_id=self.job, request_sha256=payment.digest(permit['authorization']),
                    provider=self.config, fingerprint=self.fingerprint, shot_id='S001',
                    remote_id='remote-1', status='submitted')

    def verify(self, permit, config=None, body=None, fingerprint=None):
        return payment.verify_final(self.path / DB_NAME, permit, config or self.config,
                                    body or self.body, fingerprint or self.fingerprint)

    def status(self):
        return next(job for job in self.store.get(self.pid)['jobs'] if job['id']==self.job)


class DynamicPaymentTests(_PaymentFixture):
    single = False

    def setUp(self):
        super().setUp()
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE project SET duration_mode='dynamic',api_seconds=15")
        (self.production/'project.json').write_text('{"duration_mode":"dynamic","api_seconds":15,"max_shot_seconds":15}')
        self.shot = {'id':'S001', 'seconds':12, 'edit':{'in':1,'out':11}, 'first_frame':'frame.png'}
        self.board(self.shot)
        self.body['duration'] = 12
        self.evidence = payment.request_evidence(self.config, self.body, self.fingerprint)

    def board(self, *shots):
        (self.production / 'shots.json').write_text(json.dumps({'shots':shots}))

    def test_authorization_uses_raw_seconds_and_actual_image_input(self):
        permit = self.authorize()
        self.assertEqual(payment.quoted_spec(permit['authorization']['quote']), (self.model,'480p',12,1))
        self.assertEqual(self.verify(permit)[0], Decimal('1.198'))
        for shots in ([], [self.shot,self.shot], [dict(self.shot, seconds=13)],
                      [dict(self.shot, first_frame='')], [dict(self.shot, seconds=11.5)]):
            self.board(*shots)
            with self.subTest(shots=shots), self.assertRaises(Conflict):
                self.verify(permit)
        self.assertEqual(len(self.store.events(self.pid, 'video_authorization')), 1)

    def test_duration_cap_edit_length_and_wrong_input_cannot_be_quoted(self):
        job = self.store.begin_video_submission(self.pid, self.job, require_storyboard=False)
        for seconds, images in ((15,1), (10,1), (12,0)):
            quote = pricing.quote(self.model, '480p', seconds, images)
            with self.subTest(seconds=seconds,images=images), self.assertRaisesRegex(Conflict, '原片秒数'):
                payment.authorize(self.store, self.pid, job, self.evidence, quote)
        self.assertFalse(self.store.events(self.pid, 'video_authorization'))

    def test_text_request_does_not_add_an_image_fee(self):
        self.shot.pop('first_frame')
        self.board(self.shot)
        self.body.pop('image')
        self.evidence = payment.request_evidence(self.config, self.body, self.fingerprint)
        self.assertEqual(self.verify(self.authorize())[0], Decimal('1.188'))

    def test_retry_rechecks_dynamic_spec_before_showing_or_reserving_quote(self):
        self.store.begin_video_submission(self.pid, self.job, require_storyboard=False)
        self.store.video_receipt(self.pid, self.job, 'submitted', 'T0', 'remote-0')
        self.store.update_job(self.pid, self.job, 'failed', detail='fixture')
        self.tasks.write_text('{"takes":[{"id":"T0","shot_id":"S001","status":"failed","remote_id":"remote-0"}]}')
        with patch.object(self.store, 'storyboard_review_problem', return_value=''), \
                patch.object(executor, '_managed_plan', return_value=self.plan()):
            plan = executor.retry_plan(self.store, self.pid, self.job)
            self.assertEqual((plan['kind'], plan['duration'], plan['image_count']), ('video_retake',12,1))
            self.board(dict(self.shot, seconds=13))
            with self.assertRaisesRegex(Conflict, '重新确认'):
                executor.retry_plan(self.store, self.pid, self.job)
            with self.assertRaisesRegex(Conflict, '重新确认'):
                self.store.start_job(self.pid, dict(plan, request_key='manual', retry_of=self.job,
                                                    confirmation_source='board'), require_version=True)
        self.assertFalse(self.store.events(self.pid, 'video_authorization'))

    def test_single_run_never_locks_the_dynamic_cap_as_duration(self):
        with self.assertRaisesRegex(Conflict, '固定时长'):
            single_run.configure(self.store, self.pid, '2')
        self.assertFalse(self.store.events(self.pid, 'single_run_policy'))


class ManagedPaymentTests(_PaymentFixture):
    def test_mode_change_cannot_reopen_or_reserve_a_fixed_policy(self):
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE project SET duration_mode='dynamic',api_seconds=15")
        with self.assertRaisesRegex(Conflict, '固定时长'):
            single_run.configure(self.store, self.pid, '1')
        with self.assertRaisesRegex(Conflict, '固定时长'):
            self.authorize()
        self.assertFalse(self.store.events(self.pid, 'single_run_reservation'))

    def test_over_limit_blocks_before_reservation_or_transport(self):
        with patch.dict(pricing.RATES[self.model], {'480p':'.10'}), \
                patch.object(executor, '_managed_plan', return_value=self.plan()), \
                patch.object(executor.subprocess, 'run') as transport:
            self.assertEqual(Decimal(self.plan()[1]['amount']), Decimal('1.01'))
            with self.assertRaisesRegex(Conflict, '上限'):
                executor.submit(self.store, self.pid, self.job)
            transport.assert_not_called()
        self.assertFalse(self.store.events(self.pid, 'single_run_reservation'))
        self.assertFalse(self.store.events(self.pid, 'video_authorization'))

    def test_exact_limit_concurrent_claims_allow_one_send_only(self):
        barrier = threading.Barrier(2)
        def plan(*args):
            barrier.wait(timeout=5)
            return self.plan()
        def send(cmd, **kwargs):
            self.assertEqual(cmd[2], 'submit')
            permit = current_permit(self.production)
            value, digest = self.verify(permit)
            self.assertEqual(value, Decimal('1.00'))
            self.assertEqual(digest, self.take(permit)['request_sha256'])
            self.tasks.write_text(json.dumps({'takes':[self.take(permit)]}))
            return subprocess.CompletedProcess(cmd, 0, '', '')
        def competing(_):
            try:
                executor.submit(self.store, self.pid, self.job)
                return 'accepted'
            except Conflict:
                return 'refused'
        with patch.object(executor, '_managed_plan', side_effect=plan), \
                patch.object(self.store, 'first_frame_problem', return_value=''), \
                patch.object(executor.subprocess, 'run', side_effect=send) as transport, \
                ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(competing, [1,2])), ['accepted','refused'])
            self.assertEqual(transport.call_count, 1)
        self.assertEqual(self.status()['state'], 'submitted')
        self.assertEqual(Decimal(self.status()['cost']), Decimal('1'))
        self.assertEqual(len(self.store.events(self.pid, 'single_run_reservation')), 1)
        self.assertEqual(len(self.store.events(self.pid, 'video_authorization')), 1)
        with self.assertRaises(Conflict):
            executor.submit(self.store, self.pid, self.job)
        with self.assertRaises(Conflict):
            self.store.start_job(self.pid, {**self.job_data,'request_key':'duplicate'})

    def test_changed_request_target_amount_or_price_rejected(self):
        permit = self.authorize()
        self.assertEqual(self.verify(permit)[0], Decimal(1))
        self.assertNotIn('private', json.dumps(permit))
        for field, value in [('prompt','new text'), ('duration',9), ('generate_audio',False),
                             ('image',{'url':'different image'}), ('resolution','720p')]:
            with self.subTest(field=field), self.assertRaises(Conflict):
                self.verify(permit, body={**self.body,field:value})
        for field, value in [('submit_url','https://invalid.example/v1/videos/generations'),
                             ('submit_url','http://api.x.ai/v1/videos/generations'),
                             ('poll_url','https://api.x.ai/v1/other/{task_id}'),
                             ('kind','other'), ('api_key_env','ALTERNATE'), ('model','other')]:
            with self.subTest(field=field), self.assertRaises(Conflict):
                self.verify(permit, config={**self.config,field:value})
        with self.assertRaises(Conflict):
            self.verify(permit, fingerprint='b'*64)
        with patch.dict(pricing.RATES[self.model], {'480p':'.10'}), self.assertRaises(Conflict):
            self.verify(permit)
        for field in ('run_id','script_id','max_amount','segment_version','issued_at'):
            changed = copy.deepcopy(permit)
            changed['authorization'][field] = '2'
            with self.subTest(field=field), self.assertRaises(Conflict):
                self.verify(changed)
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE jobs SET cost='0.99' WHERE id=?", (self.job,))
        with self.assertRaises(Conflict):
            self.verify(permit)

    def test_single_attempt_never_gets_a_manual_retry_even_after_explicit_refusal(self):
        self.authorize()
        self.store.video_receipt(self.pid, self.job, 'failed', detail='explicit refusal')
        with patch.object(executor.subprocess, 'run') as transport:
            with self.assertRaises(Conflict):
                executor.retry(self.store, self.pid, self.job, 'again')
            with self.assertRaises(Conflict):
                self.store.start_job(self.pid,{**self.job_data,'request_key':'other','retry_of':self.job})
            transport.assert_not_called()

    def test_recovery_needs_a_unique_correlated_remote_id(self):
        permit = self.authorize()
        take = self.take(permit)
        variants = [[], [dict(take,remote_id='')], [dict(take,managed_job_id='other')],
                    [dict(take,request_sha256='wrong')], [dict(take,shot_id='S099')],
                    [dict(take,fingerprint='changed')], [dict(take,status='submission_unknown')],
                    [take, dict(take,id='T02',remote_id='other')],
                    [take, dict(take,id='T02',managed_job_id='other')],
                    [take, dict(take,remote_id='other',managed_job_id='other')]]
        self.store.recover_after_restart()
        with patch.object(executor.subprocess, 'run') as remote:
            for trial in variants:
                self.tasks.write_text(json.dumps({'takes':trial}))
                payment.recover(self.store)
                self.assertEqual(self.status()['state'],'unknown',trial)
            self.tasks.write_text(json.dumps({'takes':[take]}))
            payment.recover(self.store)
            payment.recover(self.store)
            remote.assert_not_called()
        self.assertEqual((self.status()['state'],self.status()['remote_id']),('submitted','remote-1'))
        self.assertEqual(len(self.store.events(self.pid,'video_receipt_recovered')),1)
        with self.assertRaises(Conflict):
            self.store.start_job(self.pid, {**self.job_data,'request_key':'retry'})


    def test_old_permit_cannot_outlive_the_owner_or_move_to_a_different_scope(self):
        permit = self.authorize()
        self.owner.close()
        with self.assertRaises(ValueError):
            self.verify(permit)
        with owned_service(self.store):
            with self.assertRaises(Conflict):
                self.verify(permit)
        with owned_service(self.store, 'different-project'):
            with self.assertRaises(Conflict):
                self.verify(permit)

    def test_single_run_keeps_the_authorized_project_and_request_spec(self):
        permit = self.authorize()
        for field, value in (('duration',9), ('video_model','grok-imagine-video-1.5'),
                             ('video_resolution','720p'), ('aspect','1:1')):
            with self.store.connect(self.path, True) as db:
                original = db.execute('SELECT '+field+' FROM project').fetchone()[0]
                db.execute('UPDATE project SET '+field+'=?', (value,))
            with self.subTest(field=field), self.assertRaises(Conflict):
                self.verify(permit)
            with self.store.connect(self.path, True) as db:
                db.execute('UPDATE project SET '+field+'=?', (original,))
        self.assertEqual(self.verify(permit)[0], Decimal('1.00'))

    def test_shorter_cheaper_plan_still_does_not_match_authorized_duration(self):
        self.body['duration'] = 9
        self.evidence = payment.request_evidence(self.config, self.body, self.fingerprint)
        with self.assertRaisesRegex(Conflict, '规格'):
            self.authorize()

    def test_delayed_receipt_after_startup_is_recovered_only_for_polling(self):
        permit = self.authorize()
        self.store.mark_submitting_unknown(self.pid,self.job)
        self.store.recover_after_restart()
        payment.recover(self.store)
        self.assertEqual(self.status()['state'],'unknown')
        self.assertTrue(self.store.get(self.pid)['paused'])
        self.tasks.write_text(json.dumps({'takes':[self.take(permit)]}))
        with patch.object(executor, 'poll') as poll, patch.object(executor, 'submit') as submit:
            executor._poll_project(self.store,self.pid)
            poll.assert_called_once_with(self.store,self.pid,self.job)
            submit.assert_not_called()
        self.assertEqual(self.status()['state'],'submitted')
        self.assertTrue(self.store.get(self.pid)['paused'])
        self.assertEqual(len(self.store.events(self.pid,'video_receipt_recovered')),1)

    def test_managed_engine_load_never_looks_up_project_or_cwd_credentials(self):
        spec = importlib.util.spec_from_file_location('managed_common_test',
               executor.ENGINE/'skills/nc-drama/scripts/common.py')
        common = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(common)
        isolated = self.path/'detached'
        isolated.mkdir()
        for directory in (self.path, self.production, isolated):
            (directory/'provider.json').write_text(json.dumps({'api_key_env':'XAI_API_KEY'}))
            (directory/'project.json').write_text('{}')
            (directory/'shots.json').write_text('{}')
            (directory/'.env').write_text('XAI_API_KEY=fixture-only')
        with patch.dict(os.environ, {}, clear=True), patch.object(common.Path,'cwd',return_value=self.path):
            common.load(self.path)
            common.load(self.production)
            self.assertNotIn('XAI_API_KEY',os.environ)
            os.environ['VIDEO_FLOW_MANAGED_ENGINE']='1'
            common.load(isolated)
            self.assertNotIn('XAI_API_KEY',os.environ)
            os.environ['XAI_API_KEY']='service-only'
            common.load(self.production)
            self.assertEqual(os.environ['XAI_API_KEY'],'service-only')
            os.environ.clear()
            common.load(isolated)
            self.assertEqual(os.environ['XAI_API_KEY'],'fixture-only')
