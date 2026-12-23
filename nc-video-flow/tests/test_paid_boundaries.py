"""Payment guards across the board, CLI, scoped worker and restart. No provider or real media."""
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from offline_video_transport import owned_service, isolated_authorization, confirmed_reservations
from test_store import to_video
from video_flow import cli, executor, ipc, payment, pricing, single_run, synchronize, task_context, video_dispatch
from video_flow.server import Handler
from video_flow.store import Conflict, DB_NAME, Store


class PaidBoundaries(unittest.TestCase):
    model = 'grok-imagine-video-1.5-lite'

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for name in ('settings','worker','engine','handoff'):
            stack.enter_context(patch('video_flow.' + name + '.ROOT', root))
        stack.enter_context(patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'0','VIDEO_FLOW_ENABLE_AUTOMATION':'0'}))
        stack.enter_context(patch.object(pricing,'VERIFIED_AT',datetime.now(timezone.utc).date().isoformat()))
        stack.enter_context(patch.object(pricing,'fetch_official',side_effect=AssertionError('offline')))
        stack.enter_context(patch.object(executor.subprocess,'run',side_effect=AssertionError('no transport')))
        self.s = s = Store(root)
        p = s.create('测试',5,'9:16',0,self.model,'480p')
        self.pid = pid = p['id']
        self.path = Path(p['path'])
        stack.enter_context(owned_service(s))
        sid = s.save_draft(pid,'fixture')
        s.confirm_script(pid,sid,'confirmed')
        self.seg = seg = s.add_segment(pid,dict(position=1,title='scene',start=0,end=5))
        self.shot = shot = s.add_shot(pid,seg,dict(position=1,title='test',engine_id='S001'))
        self.prod = self.path/'production'
        self.prod.mkdir()
        self.config = dict(payment.TARGET,model=self.model,resolution='480p')
        self.body = dict(model=self.model,resolution='480p',duration=5,aspect_ratio='9:16',prompt='fixture',image={'url':'dummy'})
        self.evidence = payment.request_evidence(self.config,self.body,'a'*64)
        self.quote = pricing.quote(*payment.spec(self.body))
        for key,val in [('project',{'auto_flow':dict(version=1,authorized=True,same_issue_limit=2,retake_budget_usd='0')}),
                        ('shots',{'shots':[{'id':'S001','seconds':5}]}),('tasks',{'takes':[]}),('provider',self.config)]:
            (self.prod/(key+'.json')).write_text(json.dumps(val))
        version = to_video(s,pid,seg,strict=True)
        self.args = dict(segment_id=seg,shot_id=shot,segment_version=version,script_id=sid)
        self.planner = stack.enter_context(patch.object(executor,'_managed_plan',
                                                return_value=({**self.body,'_managed_request':self.evidence},self.quote)))

        stack.enter_context(isolated_authorization(s))

    def start(self, key='first', kind='video', **kwargs):
        return self.s.start_job(self.pid,dict(self.args,request_key=key,kind=kind,**kwargs),require_version=True)

    def asset(self):
        (self.path/'assets'/'existing').touch()
        return self.s.add_asset(self.pid,dict(self.args,kind='video',path='assets/existing'))

    def job(self, jid):
        return next(j for j in self.s.get(self.pid)['jobs'] if j['id']==jid)

    def accept_failure(self, jid):
        self.s.begin_video_submission(self.pid,jid)
        self.s.video_receipt(self.pid,jid,'submitted','take-'+jid,'remote-'+jid)
        self.s.update_job(self.pid,jid,'failed',detail='test provider failure')
        path=self.prod/'tasks.json'
        tasks=json.loads(path.read_text())
        tasks['takes'].append(dict(id='take-'+jid,shot_id='S001',remote_id='remote-'+jid,
                                   status='failed',auto_issue=self.job(jid)['issue_key']))
        path.write_text(json.dumps(tasks))

    def api(self, route, body):
        request=object.__new__(Handler)
        request.server=SimpleNamespace(store=self.s,server_port=11888)
        request.command,request.path='POST',f'/api/projects/{self.pid}/'+route
        request.headers={'Origin':'http://127.0.0.1:11888'}
        request.body=lambda:body
        request.reply=lambda status,value:value
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}), patch('video_flow.server.compatibility.require_compatible'):
            return request.dispatch()

    def test_existing_video_before_creation_or_after_queue_never_gets_first_rate(self):
        jid=self.start()
        self.asset()
        self.assertIn(self.job(jid)['state'],('cancelled','failed'))
        with self.assertRaises(Conflict):
            self.s.begin_video_submission(self.pid,jid)
        with self.assertRaisesRegex(Conflict,'重做'):
            self.start('new')
        self.assertFalse(self.s.events(self.pid,'video_authorization'))

    def test_asset_after_claim_blocks_authorization(self):
        jid=self.start()
        job=self.s.begin_video_submission(self.pid,jid)
        self.asset()
        with self.assertRaisesRegex(Conflict,'重做'):
            payment.authorize(self.s,self.pid,job,self.evidence,self.quote)

    def test_asset_after_authorization_blocks_engine_final_gate(self):
        jid=self.start()
        job=self.s.begin_video_submission(self.pid,jid)
        manifest=payment.authorize(self.s,self.pid,job,self.evidence,self.quote)
        self.asset()
        with self.assertRaisesRegex(Conflict,'重做'):
            payment.verify_final(self.path/DB_NAME,dict(job_id=jid,shot_id='S001',issue_key=None,retake=False,
                                authorization=manifest),self.config,self.body,'a'*64)

    def test_single_run_setting_change_cannot_burn_a_submission(self):
        single_run.configure(self.s,self.pid,'1')
        before=self.s.get(self.pid)
        with self.assertRaisesRegex(Conflict,'单次'):
            self.api('video-settings',dict(video_model=self.model,video_resolution='720p'))
        after=self.s.get(self.pid)
        for field in ('version','video_resolution','single_run'):
            self.assertEqual(before[field],after[field])
        self.assertFalse(self.s.events(self.pid,'video_settings_sync_pending'))

    def test_incompatible_single_run_quote_is_refused_before_reserving(self):
        single_run.configure(self.s,self.pid,'1')
        jid=self.start()
        with self.assertRaisesRegex(Conflict,'规格'):
            self.s.begin_video_submission(self.pid,jid,single_run_quote=dict(self.quote,resolution='720p'))
        self.assertFalse(self.s.events(self.pid,'single_run_reservation'))
        self.assertEqual(self.job(jid)['state'],'queued')

    def interrupted(self):
        single_run.configure(self.s,self.pid,'1')
        jid=self.start()
        video_dispatch.enqueue(self.s,self.pid,jid)
        video_dispatch.claim(self.s,self.pid)
        return self.s.begin_video_submission(self.pid,jid,single_run_quote=self.quote)

    def recover(self):
        for _ in range(2):
            self.s.recover_after_restart()
            payment.recover(self.s)
            video_dispatch.recover(self.s)
        project=self.s.get(self.pid)
        self.assertTrue(project['paused'])
        self.assertEqual(len(self.s.events(self.pid,'run_outcome')),1)
        self.assertEqual(project['single_run']['used_submissions'],1)
        self.assertIsNone(video_dispatch.claim(self.s,self.pid))
        return project['single_run']

    def test_restart_before_authorization_is_proven_unsent_and_zero(self):
        job=self.interrupted()
        run=self.recover()
        self.assertEqual((run['terminal']['outcome'],run['payable']),('failed','0'))
        self.assertEqual(self.job(job['id'])['acceptance'],'not_accepted')
        self.assertEqual(self.s.event_by_id(self.pid,'video-dispatch-'+job['id'])['state'],'failed')

    def test_restart_after_authorization_keeps_uncertain_charge(self):
        job=self.interrupted()
        payment.authorize(self.s,self.pid,job,self.evidence,self.quote)
        run=self.recover()
        self.assertEqual((run['terminal']['outcome'],run['payable']),('unknown',self.quote['amount']))

    def test_lost_authorization_record_alone_is_not_proof_of_no_send(self):
        job=self.interrupted()
        payment.authorize(self.s,self.pid,job,self.evidence,self.quote)
        with self.s.connect(self.path,True) as db:
            db.execute("DELETE FROM events WHERE kind='video_authorization'")
        run=self.recover()
        self.assertEqual((run['terminal']['outcome'],run['payable']),('unknown',self.quote['amount']))

    def test_live_interruption_before_issuance_also_clears_payable_and_stops(self):
        job=self.interrupted()
        self.assertTrue(self.s.mark_submitting_unknown(self.pid,job['id']))
        run=self.s.get(self.pid)['single_run']
        self.assertEqual((run['terminal']['outcome'],run['payable']),('failed','0'))
        self.assertFalse(self.s.mark_submitting_unknown(self.pid,job['id']))

    def test_restart_cannot_assume_unissued_for_legacy_or_missing_evidence(self):
        self.interrupted()
        with self.s.connect(self.path,True) as db:
            db.execute("DELETE FROM events WHERE kind='video_authorization_gate'")
        run=self.recover()
        self.assertEqual((run['terminal']['outcome'],run['payable']),('unknown',self.quote['amount']))

    def blocked(self):
        jid=self.start()
        self.accept_failure(jid)
        plan=executor.retry_plan(self.s,self.pid,jid)
        with self.assertRaisesRegex(Conflict,'预算不足'):
            self.api('jobs/'+jid+'/retry',dict(request_key='manual',plan_id=plan['plan_id']))
        wait=self.s.events(self.pid,'budget_waiting','pending')[0]
        self.s.set_budget(self.pid,1)
        synchronize.sync_budgets(self.s,self.pid)
        return jid,plan,wait

    def test_budget_resume_only_uses_persisted_user_plan_and_original_key(self):
        jid,plan,wait=self.blocked()
        saved=json.loads(wait['payload'])['request']
        self.assertEqual((saved['plan_id'],saved['amount'],saved['kind'],saved['confirmation_source']),
                         (plan['plan_id'],self.quote['amount'],'video_retake','board'))
        details=next(d for d in (json.loads(r['payload']) for r in self.s.events(self.pid,'local_continuation','pending'))
                     if wait['id'] in d.get('budget_wait_ids',[]))
        prompt=task_context._budget(self.s,self.pid,details)
        self.assertIn('resume-retry',prompt)
        self.assertNotIn('CLI retry ',prompt)
        route='events/'+wait['id']+'/resume-retry'
        self.assertTrue(ipc._production_write_allowed(route))
        self.assertFalse(ipc._production_write_allowed('jobs/'+jid+'/retry'))
        with self.assertRaises((ValueError,PermissionError)):
            self.api(route,{'request_key':'override'})
        result=self.api(route,{})
        self.assertEqual(result['id'],self.s.find_retry(self.pid,jid,'manual'))
        self.planner.side_effect=AssertionError('duplicate must not replan')
        self.assertEqual(self.api(route,{}),result)
        self.assertEqual(len(self.s.events(self.pid,'video_dispatch')),1)

    def test_budget_wait_keeps_original_quote_even_on_legacy_cli(self):
        jid,plan,wait=self.blocked()
        self.planner.return_value=(self.body,dict(self.quote,amount='0.21'))
        with patch.object(pricing,'quote',return_value=dict(self.quote,amount='0.21')):
            with self.assertRaisesRegex(Conflict,'刷新后重新确认'):
                executor.retry(self.s,self.pid,jid,'manual')
            with self.assertRaisesRegex(Conflict,'刷新后重新确认'):
                self.api('events/'+wait['id']+'/resume-retry',{})
        self.assertEqual(len(self.s.get(self.pid)['jobs']),1)
        self.assertFalse(self.s.events(self.pid,'video_dispatch'))
        self.assertEqual(self.s.event_by_id(self.pid,wait['id'])['state'],'reconfirm')
        self.assertIn('刷新后重新确认',self.s.get(self.pid)['segments'][0]['issue'])

    def test_repeated_budget_changes_never_grant_a_second_request(self):
        jid,_,wait=self.blocked()
        self.s.set_budget(self.pid,'0.01')
        synchronize.sync_budgets(self.s,self.pid)
        route='events/'+wait['id']+'/resume-retry'
        with self.assertRaisesRegex(Conflict,'预算不足'):
            self.api(route,{})
        self.assertFalse(self.s.events(self.pid,'video_dispatch'))
        self.s.set_budget(self.pid,'1')
        synchronize.sync_budgets(self.s,self.pid)
        ready=self.s.events(self.pid,'budget_waiting','retry_ready')
        self.assertEqual(len(ready),1)
        self.assertNotEqual(ready[0]['id'],wait['id'])
        with self.assertRaises(Conflict):
            self.api(route,{})
        restored=self.api('events/'+ready[0]['id']+'/resume-retry',{})
        self.assertEqual(self.s.find_retry(self.pid,jid,'manual'),restored['id'])

    def test_worker_cli_and_file_queue_reach_only_the_saved_event(self):
        jid,_,wait=self.blocked()
        route='events/'+wait['id']+'/resume-retry'
        key='d'*32
        queue=self.path/'.video-flow-ipc'
        queue.mkdir(exist_ok=True)
        # Bridge the file consumer into the real HTTP handler without sockets or a server.
        def local(req,timeout):
            self.assertEqual(req.full_url,'http://127.0.0.1:11555/api/projects/'+self.pid+'/'+route)
            self.assertEqual(timeout,90)
            out=io.BytesIO(json.dumps(self.api(route,json.loads(req.data))).encode())
            out.status=202
            return out
        def send(root,pid,path,body,*,port,instance_id,timeout):
            self.assertEqual((port,instance_id,timeout),(11555,key,100))
            work=queue/'fixture.work'
            work.write_text(json.dumps(dict(path=path,project_id=pid,body=body,instance_id=key,
                                             expires=time.time()+30,port=port)))
            ipc._process(Path(root),pid,work,port,key)
            result=json.loads(work.with_suffix('.response').read_text())
            self.assertEqual(result['status'],202)
            return result['body']
        with patch.dict(os.environ,{'VIDEO_FLOW_INSTANCE':key,'VIDEO_FLOW_PROJECT_PATH':str(self.path),
                                   'VIDEO_FLOW_PROJECT_ID':self.pid}), \
             patch.object(sys,'argv',['cli','--port','11555','resume-retry',self.pid,wait['id']]), \
             patch('urllib.request.urlopen',side_effect=local), patch.object(ipc,'client',side_effect=send), \
             redirect_stdout(io.StringIO()) as output:
            cli.main()
        self.assertEqual(json.loads(output.getvalue())['id'],self.s.find_retry(self.pid,jid,'manual'))

    def test_agent_cannot_forge_manual_confirmation_through_jobs(self):
        with self.assertRaises((Conflict,PermissionError,ValueError)):
            self.api('jobs',dict(self.args,kind='video',request_key='forged',plan_id='x',confirmation_source='board'))

    @confirmed_reservations
    def test_manual_plan_and_enqueue_stop_at_engine_issue_limit(self):
        self.s.set_budget(self.pid,1)
        synchronize.sync_budgets(self.s,self.pid)
        self.accept_failure(self.start())
        spec=dict(issue_key='hands',model=self.model,resolution='480p',duration=5,image_count=1)
        for key in ('one','two'):
            old=self.start(key,'video_retake',**spec)
            self.accept_failure(old)
        with self.assertRaisesRegex(Conflict,'两次'):
            executor.retry_plan(self.s,self.pid,old)
        self.planner.assert_not_called()
        with self.assertRaisesRegex(Conflict,'两次'):
            self.start('manual','video_retake',automatic=False,retry_of=old,**spec)

    @confirmed_reservations
    def test_imported_engine_attempts_count_once_and_rejections_do_not_count(self):
        self.s.set_budget(self.pid,1)
        synchronize.sync_budgets(self.s,self.pid)
        self.accept_failure(self.start())
        spec=dict(issue_key='hands',model=self.model,resolution='480p',duration=5,image_count=1)
        first=self.start('one','video_retake',**spec)
        self.accept_failure(first)
        takes=[dict(id='take-'+first,shot_id='S001',auto_issue='hands',status='failed'),
               dict(id='imported',shot_id='S001',auto_issue='hands',status='submission_rejected')]
        (self.prod/'tasks.json').write_text(json.dumps({'takes':takes}))
        self.assertEqual(executor.retry_plan(self.s,self.pid,first)['issue_key'],'hands')
        takes[1]['status']='failed'
        (self.prod/'tasks.json').write_text(json.dumps({'takes':takes}))
        with self.assertRaisesRegex(Conflict,'两次'):
            executor.retry_plan(self.s,self.pid,first)

    def test_old_wait_without_confirmation_requires_new_user_action(self):
        jid,_,wait=self.blocked()
        with self.s.connect(self.path,True) as db:
            db.execute("UPDATE events SET payload=json_remove(payload,'$.request.plan_id') WHERE id=?",(wait['id'],))
        with self.assertRaisesRegex(Conflict,'刷新后重新确认'):
            self.api('events/'+wait['id']+'/resume-retry',{})
        with self.assertRaisesRegex(Conflict,'刷新后重新确认'):
            executor.retry(self.s,self.pid,jid,'manual')
        self.assertFalse(self.s.events(self.pid,'video_dispatch'))
