import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from video_flow.store import Store
from video_flow.worker import reconcile


class SupervisorReceiptTests(unittest.TestCase):
    def test_unrecorded_supervisor_marks_unknown_and_recovers_original_receipt(self):
        import os
        from types import SimpleNamespace
        from unittest.mock import patch
        from video_flow.worker import start_claimed
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('进程登记失败',10,'9:16',1);pid=project['id']
            script=store.save_draft(pid,'测试');store.confirm_script(pid,script,'confirm')
            job=store.claim_event(pid,'confirm')['job_id'];production=Path(project['path'])/'production';production.mkdir()
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1'}), \
                 patch('video_flow.engine.prepare',return_value=production), \
                 patch('video_flow.engine.environment',return_value={}), \
                 patch('video_flow.worker.subprocess.Popen',return_value=SimpleNamespace(pid=12345)), \
                 patch.object(store,'attach_codex_supervisor',side_effect=ValueError('registration failed')):
                start_claimed(store,pid,job)
            current=next(j for j in store.get(pid)['jobs'] if j['id']==job)
            self.assertEqual(current['state'],'unknown');self.assertIn('不会重复启动',current['detail'])
            self.assertIsNone(store.claim_waiting_handoff(pid))
            receipt=Path(project['path'])/'drafts'/('codex-'+job+'.result.json')
            receipt.write_text(json.dumps({'job_id':job,'started':True,'exit_code':0,'result':{
                'run_id':script,'job_id':job,'script_id':script,'segment_id':None,'segment_version':None,
                'stage':'剧本','outcome':'blocked','reason':'模拟明确阻断','evidence_ids':[]}}))
            self.assertTrue(reconcile(store,pid,job))
            self.assertEqual(next(j for j in store.get(pid)['jobs'] if j['id']==job)['state'],'failed')
            self.assertEqual(store.event_by_id(pid,'result-'+job)['state'],'blocked')
            self.assertEqual(len([j for j in store.get(pid)['jobs'] if j['kind']=='codex']),1)

    def test_supervisor_redacts_configured_secrets_without_passing_them_to_child(self):
        import os
        with tempfile.TemporaryDirectory() as root:
            store, project, job = self.make_job(root)
            drafts=Path(project['path'])/'drafts';spec=drafts/('codex-'+job+'.spec.json')
            key='fake-webhook-secret-12345';url='https://example.invalid/private-path-123'
            program=('import json,os; print(json.dumps({"key":'+repr(key)+',"url":'+repr(url)+
                     ',"inherited":os.getenv("VIDEO_FLOW_BOT_WEBHOOK_KEY")}))')
            spec.write_text(json.dumps({'job_id':job,'command':[sys.executable,'-c',program],'cwd':root,'prompt':''}))
            env={**os.environ,'VIDEO_FLOW_BOT_WEBHOOK_KEY':key,'VIDEO_FLOW_BOT_WEBHOOK_URL':url,'VIDEO_FLOW_SIMULATION':'1'}
            subprocess.run([sys.executable,'-m','video_flow.supervisor',job,str(spec)],env=env,check=True)
            log=(drafts/('codex-'+job+'.jsonl')).read_text()
            self.assertNotIn(key,log);self.assertNotIn(url,log)
            self.assertIsNone(json.loads(log)['inherited'])
            self.assertIn('[已隐藏]',log)

    def test_redaction_reads_only_relevant_local_config(self):
        from unittest.mock import patch
        from video_flow.worker import redaction_environment,redact
        with tempfile.TemporaryDirectory() as root:
            folder=Path(root);key='arbitrary-sender-key-123';url='https://example.invalid/private-url'
            (folder/'.env').write_text('VIDEO_FLOW_BOT_WEBHOOK_KEY='+key+'\nVIDEO_FLOW_BOT_WEBHOOK_URL='+url+'\nUNRELATED=value\n')
            with patch('video_flow.worker.ROOT',folder),patch.dict('os.environ',{'VIDEO_FLOW_SIMULATION':'0'},clear=True):
                env=redaction_environment();clean=redact(json.dumps({'key':key,'url':url}),env)
            self.assertNotIn(key,clean);self.assertNotIn(url,clean);self.assertNotIn('UNRELATED',env)

    def make_job(self, root):
        store = Store(root)
        project = store.create('启动状态测试', 10, '9:16', 1)
        pid = project['id']
        script = store.save_draft(pid, '测试剧本')
        store.confirm_script(pid, script, 'test-event')
        job = store.claim_event(pid, 'test-event')['job_id']
        store.begin_codex_launch(pid, job)
        return store, project, job

    def test_real_supervisor_reports_definite_failure_when_child_never_started(self):
        with tempfile.TemporaryDirectory() as root:
            store, project, job = self.make_job(root)
            drafts = Path(project['path']) / 'drafts'
            spec = drafts / ('codex-' + job + '.spec.json')
            spec.write_text(json.dumps({'job_id': job, 'command': ['/missing/codex'],
                                        'cwd': root, 'prompt': 'test'}))
            subprocess.run([sys.executable, '-m', 'video_flow.supervisor', job, str(spec)], check=True)
            receipt = json.loads((drafts / ('codex-' + job + '.result.json')).read_text())
            self.assertIs(receipt['started'], False)
            self.assertTrue(reconcile(store, project['id'], job))
            actual = next(j for j in store.get(project['id'])['jobs'] if j['id'] == job)
            self.assertEqual(actual['state'], 'failed')
            self.assertIn('未能启动', actual['detail'])
            self.assertFalse(store.events(project['id'], 'local_continuation', 'pending'))
            self.assertTrue(store.events(project['id'], 'coordination_required', 'pending'))

    def test_changed_attachment_never_launches_child_and_is_cleaned(self):
        import hashlib
        from unittest.mock import patch
        from video_flow.visual_attachments import snapshot
        with tempfile.TemporaryDirectory() as root:
            store,project,job=self.make_job(root)
            image=Path(root)/'frame.png';image.write_bytes(b'original')
            record={'image_path':'frame.png','sha256':hashlib.sha256(b'original').hexdigest(),'references':[]}
            with patch('video_flow.visual_observation.observation_inputs_current',return_value=True):
                directory,images=snapshot(root,root,record)
            Path(images[0]).write_bytes(b'tampered')
            marker=Path(root)/'child-started';program='from pathlib import Path; Path('+repr(str(marker))+').touch()'
            drafts=Path(project['path'])/'drafts';spec=drafts/('codex-'+job+'.spec.json')
            spec.write_text(json.dumps({'job_id':job,'command':[sys.executable,'-c',program,'--image',*images,'-'],
                'cwd':root,'prompt':'','visual_attachment_dirs':[directory],
                'visual_attachment_manifest':[{'path':images[0],'sha256':record['sha256'],'observation_id':'fixture'}]}))
            subprocess.run([sys.executable,'-m','video_flow.supervisor',job,str(spec)],check=True)
            receipt=json.loads((drafts/('codex-'+job+'.result.json')).read_text())
            self.assertIs(receipt['started'],False);self.assertIn('附图已变化',receipt['error'])
            self.assertFalse(marker.exists());self.assertFalse(Path(directory).exists())

    def test_valid_attachment_emits_launch_attestation(self):
        import hashlib
        from unittest.mock import patch
        from video_flow.visual_attachments import snapshot,manifest_digest
        with tempfile.TemporaryDirectory() as root:
            store,project,job=self.make_job(root)
            (Path(root)/'frame.png').write_bytes(b'frame')
            record={'image_path':'frame.png','sha256':hashlib.sha256(b'frame').hexdigest(),'references':[]}
            with patch('video_flow.visual_observation.observation_inputs_current',return_value=True):
                directory,images=snapshot(root,root,record)
            manifest=[{'path':images[0],'sha256':record['sha256'],'observation_id':'fixture','asset_id':None}]
            drafts=Path(project['path'])/'drafts';spec=drafts/('codex-'+job+'.spec.json')
            spec.write_text(json.dumps({'job_id':job,'command':[sys.executable,'-c','print("ok")','--image',*images,'-'],
                'cwd':root,'prompt':'','visual_attachment_dirs':[directory],'visual_attachment_manifest':manifest}))
            subprocess.run([sys.executable,'-m','video_flow.supervisor',job,str(spec)],check=True)
            attestation=json.loads((drafts/('codex-'+job+'.attachments.json')).read_text())
            self.assertEqual(attestation,{'job_id':job,'manifest_sha256':manifest_digest(manifest)})
            self.assertFalse(Path(directory).exists())

    def test_confirmed_nonzero_exits_get_bounded_local_diagnosis(self):
        with tempfile.TemporaryDirectory() as root:
            store, project, job = self.make_job(root)
            pid = project['id']
            for attempt in range(3):
                receipt = {'job_id': job, 'started': True, 'exit_code': 1}
                (Path(project['path']) / 'drafts' / ('codex-' + job + '.result.json')).write_text(json.dumps(receipt))
                self.assertTrue(reconcile(store, pid, job))
                if attempt < 2:
                    events = store.events(pid, 'local_continuation', 'pending')
                    self.assertEqual(len(events), 1)
                    self.assertEqual(json.loads(events[0]['payload'])['reason'], 'Codex 异常退出')
                    self.assertFalse(store.events(pid, 'coordination_required', 'pending'))
                    job = store.claim_rollback(pid)['job_id']
                else:
                    self.assertFalse(store.events(pid, 'local_continuation', 'pending'))
                    self.assertTrue(store.events(pid, 'coordination_required', 'pending'))

    def test_old_or_started_receipt_with_no_exit_code_remains_unknown(self):
        for started in (None, True):
            with self.subTest(started=started), tempfile.TemporaryDirectory() as root:
                store, project, job = self.make_job(root)
                receipt = {'job_id': job, 'exit_code': None, 'error': '未能读取输出'}
                if started is not None:
                    receipt['started'] = started
                (Path(project['path']) / 'drafts' / ('codex-' + job + '.result.json')).write_text(json.dumps(receipt))
                reconcile(store, project['id'], job)
                actual = next(j for j in store.get(project['id'])['jobs'] if j['id'] == job)
                self.assertEqual(actual['state'], 'unknown')

    def test_restart_restores_progress_only_after_confirming_same_supervisor_alive(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root:
            store,project,job=self.make_job(root);pid=project['id']
            segment=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            running=store.start_job(pid,{'kind':'art','segment_id':segment,'request_key':'progress:'+job+':art'})
            queued=store.start_job(pid,{'kind':'review','segment_id':segment,'request_key':'progress:'+job+':review'})
            store.update_job(pid,running,'running',detail='制作首帧')
            store.attach_codex_supervisor(pid,job,12345)
            store.recover_after_restart()
            jobs={j['id']:j for j in store.get(pid)['jobs']}
            self.assertEqual((jobs[job]['state'],jobs[running]['state'],jobs[queued]['state']),('unknown','unknown','unknown'))
            self.assertIn('原说明：制作首帧',jobs[running]['detail'])
            with patch('video_flow.worker.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout='python -m video_flow.supervisor '+job)):
                self.assertFalse(reconcile(store,pid,job))
            jobs={j['id']:j for j in store.get(pid)['jobs']}
            self.assertEqual((jobs[job]['state'],jobs[running]['state'],jobs[queued]['state']),('running','running','queued'))
            self.assertEqual(jobs[running]['detail'],'恢复前最后记录：制作首帧')
            store.update_job(pid,running,'completed',detail='已导入并检查本地候选')
            self.assertEqual(next(j for j in store.get(pid)['jobs'] if j['id']==running)['state'],'completed')

    def test_failed_exit_continues_but_retired_wakeup_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as root:
            store, project, job = self.make_job(root)
            pid = project['id']
            with store.connect(store.path_for(pid), True) as db:
                script_id = db.execute('SELECT script_id FROM project').fetchone()[0]
                db.execute("UPDATE project SET state='预览完成'")
                store.event(db, 'budget_sync_pending', {'script_id': script_id}, 'pending')
                store.event(db, 'local_continuation', {'project_id': pid, 'script_id': script_id,
                            'reason': '预算增加', 'price_event_ids': ['saved-price']}, 'pending')
            receipt = {'job_id': job, 'started': True, 'exit_code': 1}
            (Path(project['path']) / 'drafts' / ('codex-' + job + '.result.json')).write_text(json.dumps(receipt))
            reconcile(store, pid, job)
            events = store.events(pid, 'local_continuation', 'pending')
            self.assertEqual(len(events), 2)
            payloads=[json.loads(e['payload']) for e in events]
            budget=next(x for x in payloads if x['reason']=='预算增加')
            self.assertEqual(budget['price_event_ids'], ['saved-price'])
            recovery=next(x for x in payloads if x['reason']=='Codex 异常退出')
            self.assertEqual(recovery['failed_job_id'], job)
            claim=store.claim_rollback(pid)
            self.assertEqual(json.loads(store.event_by_id(pid,claim['event_id'])['payload'])['reason'],'Codex 异常退出')
            store.update_job(pid,claim['job_id'],'cancelled')
            with store.connect(store.path_for(pid), True) as db:
                db.execute("UPDATE events SET state='completed' WHERE kind='budget_sync_pending'")
            self.assertIsNone(store.claim_rollback(pid))
            self.assertFalse(store.events(pid,'video_dispatch'))
