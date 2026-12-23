"""Contract-level tests. No command here invokes Codex, a bot or a provider."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from video_flow import codex_runtime, run_control, single_run, supervisor, video_dispatch, worker
from video_flow.child_environment import environment
from video_flow.store import Store, Conflict
from video_flow.visual_observation import _queue_observation_followup


class RunControlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for item in (patch('video_flow.settings.ROOT',self.root),patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'1'})):
            item.start()
            self.addCleanup(item.stop)
        self.s = Store(self.root)
        p = self.s.create('只做一次',10,'9:16',0)
        self.pid, self.path = p['id'], Path(p['path'])
        self.sid = self.s.save_draft(self.pid,'店员把钥匙放在台面上。')
        self.s.confirm_script(self.pid,self.sid,'confirmed')

    def begin(self,single=True):
        if single:
            self.s = single_run.ScopedStore(self.root,self.pid)
            single_run.configure(self.s,self.pid,'1.00')
        self.job = self.s.claim_event(self.pid,'confirmed')['job_id']
        with self.s.connect(self.path) as db:
            run = run_control.run_id(db,self.sid)
        self.contract = dict(job_id=self.job,script_id=self.sid,run_id=run)
        self.s.begin_codex_launch(self.pid,self.job,contract=self.contract)

    def result(self,outcome,**extra):
        return {**self.contract,'segment_id':None,'segment_version':None,'stage':'首帧',
                'outcome':outcome,'reason':'隔离检查','evidence_ids':[],**extra}

    def state(self):
        return self.s.get(self.pid)

    def complete(self,result):
        self.s.update_job(self.pid,self.job,'completed',result=result)
        return self.s.event_by_id(self.pid,'result-'+self.job)['state']

    def test_same_visual_observation_queues_exactly_one_successor(self):
        self.begin()
        with self.s.connect(self.path,True) as db:
            self.s.event(db,'visual_observation',dict(scope='reference',script_id=self.sid),'completed','obs')
            for _ in range(2):
                _queue_observation_followup(self.s,db,self.pid,self.sid,None,'obs',True)
        outcome='waiting_visual_review'
        self.assertEqual(self.complete(self.result(outcome,evidence_ids=['obs'])),outcome)
        self.assertFalse(self.state()['paused'])
        self.assertEqual(len(self.s.events(self.pid,'local_continuation','pending')),1)
        self.s.recover_after_restart()
        # The fixture holds no real images. Isolate this test's scheduler contract;
        # live attachment checks are exercised with actual files in test_art_bind.
        with patch('video_flow.visual_observation.observation_inputs_current', return_value=True):
            self.assertIsNotNone(self.s.claim_rollback(self.pid))
            self.assertIsNone(self.s.claim_rollback(self.pid))

    def test_partial_or_forged_outcomes_never_advance(self):
        self.begin()
        for bad in (None,[],{},self.result('not-known'),self.result('done',job_id='old'),
                    self.result('blocked',run_id='wrong'),self.result('done',evidence_ids=['unknown']),
                    self.result('done',segment_id='old',segment_version=1),self.result('done',unexpected='x'),
                    self.result('waiting_provider',evidence_ids=['fake']),self.result('waiting_visual_review')):
            with self.subTest(bad=bad),self.s.connect(self.path) as db:
                job=db.execute('SELECT * FROM jobs WHERE id=?',(self.job,)).fetchone()
                self.assertEqual(run_control.validate_result(self.s,db,job,bad)['outcome'],'unknown')
        self.assertEqual(self.complete(None),'unknown')
        self.assertIsNone(self.s.claim_rollback(self.pid))
        self.assertEqual(self.state()['single_run']['terminal']['outcome'],'unknown')

    def test_exit_zero_explicit_block_is_terminal_even_after_restart(self):
        self.begin()
        result = self.result('blocked',reason='分镜缺少动作依据')
        drafts=self.path/'drafts'
        file=drafts/('codex-'+self.job+'.final.json')
        code='import pathlib,sys;sys.stdin.read();pathlib.Path(sys.argv[1]).write_text(sys.argv[2])'
        spec=drafts/('codex-'+self.job+'.spec.json')
        spec.write_text(json.dumps(dict(command=[sys.executable,'-c',code,str(file),json.dumps(result)],
            contract=self.contract,job_id=self.job,cwd=str(drafts),prompt='fixture')))
        with patch.object(sys,'argv',['supervisor',self.job,str(spec)]):supervisor.main()
        self.assertFalse(file.exists())
        self.assertTrue(worker.reconcile(self.s,self.pid,self.job))
        self.s=Store(self.root)
        self.s.recover_after_restart()
        self.assertTrue(worker.reconcile(self.s,self.pid,self.job))
        self.assertIsNone(self.s.claim_rollback(self.pid))
        self.assertIsNone(self.s.claim_waiting_handoff(self.pid))
        self.assertEqual(self.state()['single_run']['terminal']['outcome'],'blocked')
        self.assertEqual(self.state()['jobs'][0]['state'],'failed')
        self.assertIn('分镜缺少动作依据',(self.path/'项目状态.md').read_text())
        version=self.state()['version']
        for _ in range(3): self.s.set_paused(self.pid,True)
        self.assertEqual(self.state()['version'],version)
        self.assertEqual(len(self.s.events(self.pid,'paused')),1)
        with self.assertRaises(Conflict):self.s.set_paused(self.pid,False)

    def test_bad_receipt_cannot_disappear_or_relaunch(self):
        self.begin()
        (self.path/'drafts'/('codex-'+self.job+'.result.json')).write_text('{')
        for _ in range(2): self.assertTrue(worker.reconcile(self.s,self.pid,self.job))
        self.assertEqual(len(self.s.events(self.pid,'run_outcome')),1)
        self.assertEqual(self.state()['jobs'][0]['state'],'unknown')
        self.assertIsNone(self.s.claim_rollback(self.pid))

    def test_done_checks_current_files_and_forward_progress(self):
        self.begin()
        asset=self.path/'assets'/'photo.png'
        asset.write_bytes(b'fixture')
        aid=self.s.add_asset(self.pid,dict(path='assets/photo.png',kind='reference',script_id=self.sid))
        self.assertEqual(self.complete(self.result('done',evidence_ids=[aid])),'done')
        self.job=self.s.claim_rollback(self.pid)['job_id']
        self.contract['job_id']=self.job
        self.s.begin_codex_launch(self.pid,self.job,contract=self.contract)
        self.assertEqual(self.complete(self.result('done',evidence_ids=[aid])),'unknown')
        self.assertIsNone(self.s.claim_rollback(self.pid))

    def test_dispatch_preflight_failure_never_queues_a_repair_in_single_mode(self):
        self.begin()
        seg=self.s.add_segment(self.pid,dict(position=1,title='段',start=0,end=10))
        shot=self.s.add_shot(self.pid,seg,dict(position=1,title='镜头'))
        job=self.s.start_job(self.pid,dict(kind='video',segment_id=seg,shot_id=shot,request_key='film'))
        wait=self.result('waiting_provider',evidence_ids=[job])
        with self.s.connect(self.path) as db:
            owner=db.execute('SELECT * FROM jobs WHERE id=?',(self.job,)).fetchone()
            self.assertEqual(run_control.validate_result(self.s,db,owner,wait)['outcome'],'unknown')
        video_dispatch.enqueue(self.s,self.pid,job)
        self.assertEqual(self.complete(wait),'waiting_provider')
        work=video_dispatch.claim(self.s,self.pid)
        for _ in range(2): video_dispatch.finish(self.s,self.pid,**work)
        self.assertEqual(self.state()['single_run']['terminal']['outcome'],'failed')
        self.assertFalse(self.s.events(self.pid,'local_continuation','pending'))
        self.assertIsNone(video_dispatch.claim(self.s,self.pid))
        self.assertIsNone(self.s.claim_rollback(self.pid))

    def test_definite_prelaunch_failure_is_not_returned_to_queue(self):
        single_run.configure(self.s,self.pid,1)
        job=self.s.claim_event(self.pid,'confirmed')['job_id']
        self.assertEqual(self.s.defer_codex_launch(self.pid,job,'无法准备'),'failed')
        self.assertEqual(self.s.event_by_id(self.pid,'confirmed')['state'],'failed')
        self.assertIsNone(self.s.claim_waiting_handoff(self.pid))

    def test_old_rejection_is_retired_even_on_legacy_state(self):
        with self.s.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='delivery_rejected' WHERE id='confirmed'")
            self.assertTrue(run_control.current_handoff(db))
        sid=self.s.save_draft(self.pid,'第二稿')
        self.assertEqual(self.s.event_by_id(self.pid,'confirmed')['state'],'superseded')
        self.s.confirm_script(self.pid,sid,'confirm2')
        self.s.claim_event(self.pid,'confirm2')
        with self.s.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='delivery_rejected' WHERE id='confirmed'")
            self.assertFalse(run_control.current_handoff(db))

    def test_old_script_receipt_does_not_pause_new_script(self):
        self.begin(False)
        self.s.save_draft(self.pid,'新内容')
        self.assertEqual(self.complete(self.result('blocked')),'superseded')
        self.assertFalse(self.state()['paused'])
        self.assertFalse(self.s.events(self.pid,'coordination_required','pending'))

    def test_progress_parses_both_selector_orders_without_revealing_path(self):
        for selectors in ('--port 18765 --project-dir "/private path"', "--project-dir='/private path' --port=8765"):
            text=worker.command_progress("cd work && python3 -m video_flow.cli "+selectors+" production-script p1")
            self.assertIn('核对制作稿',text)
            self.assertNotIn('private',text)

    def test_stale_segment_does_not_stop_a_new_revision(self):
        self.begin()
        seg=self.s.add_segment(self.pid,dict(position=1,title='旧段',start=0,end=10))
        with self.s.connect(self.path,True) as db:
            db.execute('UPDATE segments SET version=version+1 WHERE id=?',(seg,))
        self.assertEqual(self.complete(self.result('blocked',segment_id=seg,segment_version=1)),'superseded')
        self.assertIsNone(self.state()['single_run']['terminal'])
        self.assertFalse(self.state()['paused'])

    def test_unreadable_observation_becomes_unknown_once(self):
        self.begin()
        with self.s.connect(self.path,True) as db:
            self.s.event(db,'visual_request',{},'running','damaged')
        self.assertEqual(self.complete(self.result('waiting_visual_review',evidence_ids=['damaged'])),'unknown')
        self.assertEqual(len(self.s.events(self.pid,'codex_result')),1)
        self.assertTrue(self.state()['paused'])

    def test_production_prompt_uses_actual_policy_only(self):
        from video_flow.production_prompt import build
        self.begin()
        project=self.state()
        job=next(x for x in project['jobs'] if x['id']==self.job)
        scoped=build(project,job,self.path/'production',self.root/'engine')
        normal=build(dict(project,single_run=None),job,self.path/'production',self.root/'engine')
        self.assertIn('禁止申请视频重做',scoped)
        self.assertIn('waiting_provider',scoped)
        self.assertNotIn('用户已在本项目配置视频重做预算',scoped)
        self.assertIn('video_retake',normal)
        self.assertNotIn('本次只做一段一镜',normal)

    def test_runtime_settings_and_environment_are_separate(self):
        (self.root/'.env').write_text('VIDEO_FLOW_CODEX_MODEL=test-model\nVIDEO_FLOW_CODEX_EFFORT=high\nXAI_API_KEY=fixture\n')
        with patch.dict(os.environ,{'UNLISTED_KEY':'fake','VIDEO_FLOW_INSTANCE':'test','VIDEO_FLOW_CODEX_VISION_EFFORT':'low'},clear=True):
            config=codex_runtime.settings()
            self.assertEqual(config,dict(requested_model='test-model',requested_effort='high'))
            self.assertEqual(codex_runtime.settings(True)['requested_effort'],'low')
            args=codex_runtime.flags(config,{})
            self.assertNotIn('--approve-for-me',args)
            self.assertIn('permissions.video-flow.network.enabled=false',args)
            self.assertNotIn('UNLISTED_KEY',environment(codex=True))
            self.assertNotIn('VIDEO_FLOW_INSTANCE',environment())
            self.assertEqual(environment(codex=True)['VIDEO_FLOW_INSTANCE'],'test')
