"""Interrupted local work. No real programs, media creation, services or network."""
from legacy_handoff import confirm_legacy
import json
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_flow import executor, single_run, worker
from video_flow.store import Store, Conflict


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for context in (patch('video_flow.settings.ROOT',self.root),
                        patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'1'}),
                        patch('video_flow.executor.environment',return_value={}),
                        patch('video_flow.executor.ENGINE',self.root/'engine'),
                        patch('subprocess.run',side_effect=AssertionError('no child processes')),
                        patch('subprocess.Popen',side_effect=AssertionError('no child processes'))):
            context.start()
            self.addCleanup(context.stop)
        self.s = Store(self.root)
        p = self.s.create('恢复测试',10,'9:16',0)
        self.pid,self.path = p['id'],Path(p['path'])
        self.sid = self.s.save_draft(self.pid,'收银员接过钥匙。')
        self.s.confirm_script(self.pid,self.sid,'first')

    def segments(self):
        self.seg = self.s.add_segment(self.pid,dict(position=1,title='开场',start=0,end=10))
        self.shot = self.s.add_shot(self.pid,self.seg,dict(position=1,title='开场',engine_id='S001'))

    def job(self,jid):
        return next(x for x in self.s.get(self.pid)['jobs'] if x['id']==jid)

    def start_codex(self):
        self.owner = self.s.claim_event(self.pid,'first')['job_id']
        with self.s.connect(self.path) as db:
            run_id = (single_run.policy(db) or {}).get('run_id',self.sid)
        self.contract = dict(job_id=self.owner,script_id=self.sid,run_id=run_id)
        self.s.begin_codex_launch(self.pid,self.owner,contract=self.contract)
        self.segments()
        self.receipt = self.path/'drafts'/('codex-'+self.owner+'.result.json')

    def restart(self):
        self.s = Store(self.root)
        self.s.recover_after_restart()

    def new_handoff(self):
        sid = self.s.save_draft(self.pid,'第二稿。')
        confirm_legacy(self.s,self.pid,sid,'second')
        self.assertTrue(self.s.claim_event(self.pid,'second')['queued'])

    def test_exited_unverified_result_releases_only_codex(self):
        self.start_codex()
        video = self.s.start_job(self.pid,dict(kind='video',segment_id=self.seg,shot_id=self.shot,request_key='video'))
        self.s.update_job(self.pid,video,'unknown')
        self.new_handoff()
        self.receipt.write_text(json.dumps(dict(job_id=self.owner,started=True,exit_code=0,result=None)))
        # An already superseded script must never stop the new one.
        worker.reconcile(self.s,self.pid,self.owner)
        self.assertEqual(self.job(self.owner)['state'],'cancelled')
        self.assertIsNotNone(self.s.claim_waiting_handoff(self.pid))
        self.assertIsNone(self.s.claim_waiting_handoff(self.pid))
        self.assertEqual(self.job(video)['state'],'unknown')

    def test_missing_result_with_exit_no_longer_freezes_following_script(self):
        self.start_codex()
        self.receipt.write_text(json.dumps(dict(job_id=self.owner,started=True,exit_code=0,result=None)))
        worker.reconcile(self.s,self.pid,self.owner)
        self.assertEqual(self.job(self.owner)['state'],'failed')
        self.assertIn('待核实',self.job(self.owner)['detail'])
        self.assertEqual(self.s.event_by_id(self.pid,'result-'+self.owner)['state'],'unknown')
        self.assertTrue(self.s.events(self.pid,'codex_exit'))
        self.restart()
        sid = self.s.save_draft(self.pid,'新剧本。')
        self.s.confirm_script(self.pid,sid,'second')
        self.assertIn('job_id',self.s.claim_event(self.pid,'second'))
        self.assertFalse(self.s.events(self.pid,'local_continuation','pending'))

    def test_old_unknown_preserves_effects_and_late_exit_releases_once(self):
        self.start_codex()
        video = self.s.start_job(self.pid,dict(kind='video',segment_id=self.seg,shot_id=self.shot,request_key='video'))
        self.s.update_job(self.pid,video,'unknown')
        self.s.update_job(self.pid,self.owner,'completed',result=None)
        self.new_handoff()
        self.receipt.write_text('{')
        self.restart()
        self.assertIsNone(self.s.claim_waiting_handoff(self.pid))
        self.assertEqual(worker.reconcile_job(self.s,self.pid,self.owner)['state'],'unknown')
        self.receipt.write_text(json.dumps(dict(job_id='other',started=True,exit_code=0)))
        self.assertEqual(worker.reconcile_job(self.s,self.pid,self.owner)['state'],'unknown')
        self.receipt.write_text(json.dumps(dict(job_id=self.owner,started=True,exit_code=0)))
        for _ in range(2):
            self.assertEqual(worker.reconcile_job(self.s,self.pid,self.owner)['state'],'failed')
        self.assertEqual(len(self.s.events(self.pid,'codex_exit')),1)
        self.assertEqual(self.job(video)['state'],'unknown')
        self.assertFalse(self.s.events(self.pid,'video_dispatch'))
        self.assertIsNotNone(self.s.claim_waiting_handoff(self.pid))
        self.assertIsNone(self.s.claim_waiting_handoff(self.pid))

    def test_bad_exit_is_not_permission_to_continue_or_reconcile_a_video(self):
        self.start_codex()
        video = self.s.start_job(self.pid,dict(kind='video',segment_id=self.seg,shot_id=self.shot,request_key='video'))
        self.s.update_job(self.pid,video,'unknown')
        self.receipt.write_text(json.dumps(dict(job_id=self.owner,started=True,exit_code=False)))
        self.assertEqual(worker.reconcile_job(self.s,self.pid,self.owner)['state'],'unknown')
        self.new_handoff()
        self.assertIsNone(self.s.claim_waiting_handoff(self.pid))
        with self.assertRaises(Conflict):
            worker.reconcile_job(self.s,self.pid,video)
        self.assertEqual(self.job(video)['state'],'unknown')

    def test_single_run_exit_evidence_never_reopens_terminal(self):
        single_run.configure(self.s,self.pid,1)
        self.start_codex()
        self.receipt.write_text(json.dumps(dict(job_id=self.owner,started=True,exit_code=0,result=None)))
        worker.reconcile(self.s,self.pid,self.owner)
        self.restart()
        self.assertIn('已确认 Codex 进程退出',worker.reconcile_job(self.s,self.pid,self.owner)['reason'])
        self.assertEqual(self.s.get(self.pid)['single_run']['terminal']['outcome'],'unknown')
        self.assertTrue(self.s.get(self.pid)['paused'])
        self.assertEqual(len(self.s.events(self.pid,'run_outcome')),1)
        with self.assertRaises(Conflict):
            self.s.set_paused(self.pid,False)

    def test_superseded_owner_closes_progress_with_version_and_last_detail(self):
        self.start_codex()
        def child(suffix):
            return self.s.start_job(self.pid,dict(kind='art',segment_id=self.seg,segment_version=1,
                  script_id=self.sid,request_key='progress:'+self.owner+':'+suffix),require_version=True)
        running,queued,finished = [child(k) for k in ('running','queued','finished')]
        self.s.update_job(self.pid,running,'running',detail='正在核对道具')
        self.s.update_job(self.pid,finished,'completed')
        self.s.revise_script(self.pid,content='第二稿',note='调整',affected=[self.seg],**self.s.revision_context(self.pid))
        self.s.update_job(self.pid,self.owner,'completed',result=None)
        self.assertEqual(self.job(self.owner)['state'],'cancelled')
        for job in [running,queued]:
            self.assertEqual(self.job(job)['state'],'unknown')
            self.assertIn('v1',self.job(job)['detail'])
        self.assertIn('正在核对道具',self.job(running)['detail'])
        self.assertEqual(self.job(finished)['state'],'completed')
        self.restart()
        self.assertEqual(self.job(running)['state'],'unknown')

    def test_restart_reads_preexisting_exit_and_updates_child_evidence_once(self):
        self.start_codex()
        child=self.s.start_job(self.pid,dict(kind='art',segment_id=self.seg,segment_version=1,
             script_id=self.sid,request_key='progress:'+self.owner+':art'),require_version=True)
        self.s.update_job(self.pid,child,'running',detail='正在核对道具')
        self.receipt.write_text(json.dumps(dict(job_id=self.owner,started=True,exit_code=0,result=None)))
        self.restart()
        self.assertEqual(self.job(self.owner)['state'],'failed')
        detail=self.job(child)['detail']
        self.assertIn('所属 Codex 已结束',detail)
        self.assertIn('正在核对道具',detail)
        self.assertNotIn('所属 Codex 待核实',detail)
        self.restart()
        self.assertEqual(self.job(child)['detail'],detail)
        self.assertEqual(len(self.s.events(self.pid,'codex_exit')),1)

    def prepare_edit(self):
        self.segments()
        editor = self.root/'engine/skills/nc-drama/scripts/edit.py'
        editor.parent.mkdir(parents=True)
        editor.touch()
        self.prod = self.path/'production'
        (self.prod/'outputs').mkdir(parents=True)
        for k,v in {'shots':{'shots':[{'id':'S001','seconds':10}]},'tasks':{'takes':[]},
                    'project':{'audio_mode':'external'}}.items():
            (self.prod/(k+'.json')).write_text(json.dumps(v))
        self.edit = self.s.start_job(self.pid,dict(kind='edit',request_key='edit'))
        self.output = self.prod/'outputs'/('preview-'+self.edit+'.mp4')

    def interrupt(self, *, status=0, missing=False, during=None):
        self.prepare_edit()
        def boundary(*args,**kwargs):
            from video_flow import preview_runner
            if during:during()
            if not missing:
                self.output.write_bytes(b'plain text fixture - no video')
                self.output.with_suffix('.json').write_text(json.dumps(dict(preview=True,preview_job_id=self.edit,
                    output_sha256=hashlib.sha256(self.output.read_bytes()).hexdigest(),
                    manifest_version=2,frame_count=240,timeline_duration=10,fps=24,
                    clips=[dict(shot='S001',placeholder=True,seconds=10,duration=10,frame_count=240,
                                risks=[],issues=[],padding=[],review='uninspected')])))
            preview_runner.record_exit(self.edit,self.prod,self.path/'drafts',status)
            raise SystemExit('simulated loss of service after editor exit')
        with patch('subprocess.run',side_effect=boundary),self.assertRaises(SystemExit):
            executor.render_preview(self.s,self.pid,self.edit)

    def test_recover_one_bound_preview_exactly_once(self):
        self.interrupt()
        self.restart()
        self.restart()
        self.assertEqual(self.job(self.edit)['state'],'completed')
        self.assertEqual(len(self.s.events(self.pid,'preview_ready')),1)
        self.assertEqual([a['path'] for a in self.s.get(self.pid)['assets'] if a['kind']=='preview'],
                         [str(self.output.relative_to(self.path))])

    def test_held_editor_never_relaunched_while_service_is_recovering(self):
        def during():
            self.restart()
            self.assertEqual(self.job(self.edit)['state'],'unknown')
            with self.assertRaises(Conflict):
                self.s.start_job(self.pid,dict(kind='edit',request_key='again'))
        self.interrupt(during=during)
        self.assertEqual(worker.reconcile_job(self.s,self.pid,self.edit)['state'],'completed')

    def test_exited_editor_without_output_allows_local_rebuild(self):
        self.interrupt(status=1,missing=True)
        self.restart()
        self.assertEqual(self.job(self.edit)['state'],'failed')
        self.assertEqual(len(self.s.events(self.pid,'preview_failed','pending')),1)
        self.assertTrue(self.s.start_job(self.pid,dict(kind='edit',request_key='retry')))
        self.assertFalse(self.s.events(self.pid,'video_dispatch'))

    def test_recovery_detects_changed_output_and_never_adopts_other_files(self):
        self.interrupt()
        self.output.write_bytes(b'changed')
        (self.prod/'outputs/preview-other.mp4').write_bytes(b'unrelated')
        self.restart()
        self.assertEqual(self.job(self.edit)['state'],'failed')
        self.assertFalse(self.s.events(self.pid,'preview_ready'))
        self.assertFalse(self.s.get(self.pid)['assets'])

    def test_changed_manifest_after_receipt_is_not_accepted_as_history(self):
        self.interrupt()
        manifest=self.output.with_suffix('.json')
        data=json.loads(manifest.read_text())
        data['clips'][0]['shot']='S999'
        manifest.write_text(json.dumps(data))
        self.restart()
        self.assertEqual(self.job(self.edit)['state'],'failed')
        self.assertIn('摘要不匹配',self.job(self.edit)['detail'])
        self.assertFalse(self.s.get(self.pid)['assets'])

    def test_legacy_edit_without_lease_or_exit_remains_unknown(self):
        self.prepare_edit()
        self.s.begin_local_job(self.pid,self.edit,'edit')
        self.restart()
        self.assertEqual(worker.reconcile_job(self.s,self.pid,self.edit)['state'],'unknown')
        with self.assertRaises(Conflict):
            self.s.start_job(self.pid,dict(kind='edit',request_key='retry'))


class LocalSupervisorTests(unittest.TestCase):
    def test_real_runner_inherits_lease_and_collects_only_a_text_fixture(self):
        # This calls Python with a fake editor that has no media libraries.
        import fcntl
        import subprocess
        import sys
        from video_flow import preview_runner
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp).resolve()
            (root/'outputs').mkdir()
            job='j'+'a'*32
            editor=root/'fake.py'
            editor.write_text("""
import fcntl,json,sys
from pathlib import Path
root=Path(sys.argv[1])
assert sys.argv[2:4]==['--preview','--preview-job-id']
with (root/'lock').open() as stream:
    try:fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:pass
    else:raise RuntimeError('missing inherited lease')
out=root/'outputs'/('preview-'+sys.argv[4]+'.mp4')
out.write_text('inert text')
out.with_suffix('.json').write_text('{}')
""")
            with (root/'lock').open('w') as stream:
                fcntl.flock(stream,fcntl.LOCK_EX)
                child=subprocess.Popen([sys.executable,'-I','-B',str(Path(preview_runner.__file__).resolve()),
                    job,str(root),str(root),str(editor),str(stream.fileno())],env={},cwd=root,
                    pass_fds=(stream.fileno(),),start_new_session=True)
            self.assertEqual(child.wait(timeout=12),0)
            proof=json.loads((root/('edit-'+job+'.result.json')).read_text())
            self.assertEqual(proof['exit_code'],0)
            self.assertEqual(proof['output_sha256'],hashlib.sha256(b'inert text').hexdigest())
