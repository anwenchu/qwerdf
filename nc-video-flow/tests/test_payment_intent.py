"""Production handlers and the real paired video.main in temporary, network-free projects."""
import unittest
from pathlib import Path
from contextlib import ExitStack
from unittest.mock import patch
from types import SimpleNamespace
from datetime import datetime, timezone
import json, os, sys, tempfile, subprocess
from video_flow import executor,payment,engine,pricing,synchronize,video_dispatch,runtime_settings,single_run,server
from video_flow.store import Store,Conflict
from test_store import to_video
from offline_video_transport import owned_service
import io
SCRIPTS=engine.ENGINE/'skills/nc-drama/scripts'
with patch.object(sys,'path',[str(SCRIPTS),*sys.path]):
    import workflow,budget,grok,video
from contextlib import redirect_stdout,contextmanager
from video_flow import ipc,managed_preflight
model='grok-imagine-video-1.5-lite'
config={**grok.DEFAULT,'model':model,'resolution':'480p'}
def setup(root,cap='0',n=1):
    store=Store(root)
    project=store.create('offline',5*n,'9:16',cap,model,'480p')
    pid=project['id'];path=Path(project['path']);e=path/'production';e.mkdir()
    sid=store.save_draft(pid,'fixture');store.confirm_script(pid,sid,'confirmed')
    seg=store.add_segment(pid,dict(position=1,title='scene',start=0,end=5*n))
    (e/'input.png').write_bytes(b'\x89PNG\r\n\x1a\nfixture')
    shots=[dict(id='S%03d'%i,seconds=5,prompt='A key remains on the table.',first_frame='input.png') for i in range(1,n+1)]
    ids=[store.add_shot(pid,seg,dict(position=i,title='test',engine_id=s['id'])) for i,s in enumerate(shots,1)]
    p={'ratio':'9:16','audio_mode':'native','auto_flow':dict(version=1,authorized=True,same_issue_limit=2,retake_budget_usd=cap)}
    for name,val in [('project',p),('shots',{'shots':shots}),('tasks',{'takes':[]}),('provider',config)]:
        (e/(name+'.json')).write_text(json.dumps(val))
    (e/'source.md').write_text('fixture');(e/'script.md').write_text('fixture')
    brief={x:'fixture' for x in ('format','audience','promise','dramatic_engine','review_route')};brief.update(must_have=['x'],forbidden=['y'])
    handoffs=[{'from':a['id'],'to':b['id'],'type':'continuous',**{key:'fixture' for key in
               ('time_space','character_eyeline','action_props','visual_bridge','sound_bridge','orientation_cue')}} for a,b in zip(shots,shots[1:])]
    workflow.configure(e,p,dict(shots=shots),dict(brief=brief,pilot_shots=[s['id'] for s in shots],pilot_reason='fixture',handoffs=handoffs))
    version=to_video(store,pid,seg,strict=True)
    jobs=[dict(kind='video',segment_id=seg,shot_id=shot,request_key='initial-%s'%i,segment_version=version,script_id=sid) for i,shot in enumerate(ids)]
    return store,pid,path,e,jobs
def retake(job,key,issue):
    return dict(job,kind='video_retake',request_key=key,automatic=True,issue_key=issue,model=model,resolution='480p',duration=5,image_count=1)
def action(s,pid,route,data,*,worker):
    # Use the real handler, with no socket or HTTP server. An IPC production request gets only the instance header.
    if worker and data is not None: assert ipc._production_write_allowed(route)
    h=object.__new__(server.Handler)
    h.path='/api/projects/'+pid+'/'+route;h.command='GET' if data is None else 'POST';h.server=SimpleNamespace(store=s,server_port=8765)
    h.headers={'X-Video-Flow-Instance':s.service_identity['instance_id']} if worker else {'Origin':'http://127.0.0.1:8765'}
    h.body=lambda:data;h.reply=lambda status,obj:(status,obj)
    return h.dispatch()
@contextmanager
def offline_engine(s,pid,*,turn_off=False):
    # Run both halves of the managed submission in-process. No subprocess is permitted.
    # Skip only creative review gates. All financial gates and the permit consumer are live.
    observations={'provider_stub_calls':0}
    def provider(*a):
        observations['provider_stub_calls']+=1
        return {'request_id':'offline-receipt'}
    def transport(cmd,**kw):
        assert str(cmd[1]).endswith('/video.py') and cmd[2] in ('plan','submit'),cmd
        out=io.StringIO()
        if cmd[2]=='submit':
            observations['child_flag']=kw['env'].get('VIDEO_FLOW_ENABLE_AUTOMATION')
        with patch.dict(os.environ,kw['env'],clear=True), patch.object(sys,'argv',cmd[1:]),redirect_stdout(out):
            try:video.main()
            except ValueError as exc:return subprocess.CompletedProcess(cmd,1,'',str(exc))
        if turn_off and cmd[2]=='plan':
            assert os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']=='1'
            runtime_settings.set_enabled(s,False)
            observations['signed_at_disable']=len(s.events(pid,'video_authorization'))
            observations['reserved_at_disable']=len(s.events(pid,'single_run_reservation'))
            observations['job_at_disable']=next(j['state'] for j in s.get(pid)['jobs'] if j['kind'] in ('video','video_retake') and j['state']!='failed')
        if cmd[2]=='submit':observations.update(managed_preflight=managed.call_count,standalone_preflight=standalone.call_count)
        return subprocess.CompletedProcess(cmd,0,out.getvalue(),'')
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','XAI_API_KEY':'offline-only'}))
        for fn in ('completed_frame_review_problem','first_frame_problem','require_automatic_storyboard_inputs','require_downstream_shot_reviews','require_engine_direction'):
            stack.enter_context(patch.object(Store,fn,return_value=''))
        managed=stack.enter_context(patch.object(managed_preflight,'validate'))
        standalone=stack.enter_context(patch.object(video,'preflight'))
        stack.enter_context(patch.object(video,'request',side_effect=provider))
        stack.enter_context(patch.object(executor.subprocess,'run',side_effect=transport))
        yield observations
        observations.update(managed_preflight=managed.call_count,standalone_preflight=standalone.call_count)


class IntentTests(unittest.TestCase):
    def setUp(self):
        self.scope=stack=ExitStack()
        self.addCleanup(stack.close)
        self.root=root=Path(stack.enter_context(tempfile.TemporaryDirectory()))
        for name in ('settings','worker','engine','handoff'):
            stack.enter_context(patch('video_flow.'+name+'.ROOT',root))
        stack.enter_context(patch.object(sys,'path',[str(SCRIPTS),*sys.path]))
        stack.enter_context(patch('video_flow.worker.redaction_environment',return_value={}))
        stack.enter_context(patch.object(pricing,'VERIFIED_AT',datetime.now(timezone.utc).date().isoformat()))
        stack.enter_context(patch.object(pricing,'fetch_official',side_effect=AssertionError('no network')))
        stack.enter_context(patch('socket.socket',side_effect=AssertionError('no network')))
        stack.enter_context(patch('subprocess.Popen',side_effect=AssertionError('no process')))
        stack.enter_context(patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0','VIDEO_FLOW_SIMULATION':'0'}))

    def failed(self,s,pid,job,e):
        j=s.start_job(pid,job,require_version=True)
        s.begin_video_submission(pid,j)
        s.video_receipt(pid,j,'submitted','T0','remote-0')
        s.update_job(pid,j,'failed',detail='failure')
        (e/'tasks.json').write_text(json.dumps({'takes':[dict(id='T0',shot_id='S001',status='failed',remote_id='remote-0')]}))
        return j

    def test_reconfirmation_excludes_new_request_and_issue_until_fresh_user_action(self):
        s,pid,path,e,(job,other)=setup(self.root,n=2)
        j=self.failed(s,pid,job,e)
        with owned_service(s),offline_engine(s,pid) as obs:
            route='jobs/'+j+'/retry'
            shown=action(s,pid,route+'-plan',None,worker=False)[1]
            with self.assertRaisesRegex(Conflict,'预算不足'):
                action(s,pid,route,dict(request_key='user-1',plan_id=shown['plan_id']),worker=False)
            wait=s.events(pid,'budget_waiting','pending')[0]
            s.set_budget(pid,'1');synchronize.sync_budgets(s,pid)
            with patch.dict(pricing.RATES[model],{'480p':'.04'}):
                with self.assertRaisesRegex(Conflict,'重新确认'):
                    action(s,pid,'events/'+wait['id']+'/resume-retry',{},worker=True)
                for issue in (shown['issue_key'],'renamed'):
                    auto=retake(job,'worker-'+issue,issue)
                    with self.assertRaises((Conflict,PermissionError)):
                        action(s,pid,'jobs',auto,worker=True)
                    with self.assertRaises(Conflict):
                        s.start_job(pid,auto,require_version=True)
                self.assertEqual(s.event_by_id(pid,wait['id'])['state'],'reconfirm')
                self.assertFalse(s.events(pid,'video_authorization'))
                self.assertTrue(action(s,pid,'jobs',other,worker=True)[1]['id'])
                fresh=action(s,pid,route+'-plan',None,worker=False)[1]
                self.assertNotEqual(shown['plan_id'],fresh['plan_id'])
                args=dict(request_key='user-2',plan_id=fresh['plan_id'])
                result=action(s,pid,route,args,worker=False)
                self.assertEqual(action(s,pid,route,args,worker=False),result)
                video_dispatch._run(s,pid,video_dispatch.claim(s,pid))
                self.assertEqual(obs['provider_stub_calls'],1)
                self.assertEqual(str(budget.used(e,retakes_only=True)),'0.21')
                self.assertEqual(s.event_by_id(pid,wait['id'])['state'],'superseded')
                manifest=json.loads(s.events(pid,'video_authorization')[0]['payload'])
                self.assertEqual(manifest['confirmation']['source'],'board')

    def test_no_automatic_retake_even_with_budget_and_no_pending_review(self):
        s,pid,path,e,(job,)=setup(self.root,cap='1')
        old=self.failed(s,pid,job,e)
        with owned_service(s),offline_engine(s,pid) as obs:
            auto=retake(job,'worker','hands')
            with self.assertRaises((Conflict,PermissionError)):
                action(s,pid,'jobs',auto,worker=True)
            with self.assertRaises(Conflict):
                s.start_job(pid,auto)
            with self.assertRaises(Conflict):
                action(s,pid,'jobs/'+old+'/retry',{'request_key':'manual'},worker=False)
            self.assertFalse(s.events(pid,'video_dispatch'))
            self.assertEqual(obs['provider_stub_calls'],0)

    def test_legacy_asset_is_bound_to_exact_shot_and_checked_before_reserving(self):
        s,pid,path,e,(job,)=setup(self.root,cap='1')
        file=path/'assets'/'old.mp4'
        file.write_bytes(b'text fixture')
        data={k:job[k] for k in ('shot_id','segment_id','segment_version','script_id')}
        aid=s.add_asset(pid,dict(data,kind='video',path='assets/old.mp4'))
        with owned_service(s),offline_engine(s,pid) as obs,patch.object(payment,'_decodable',return_value=False) as decode:
            with self.assertRaisesRegex(Conflict,'重做'):
                s.start_job(pid,job,require_version=True)
            route='assets/'+aid+'/retake'
            self.assertFalse(ipc._production_write_allowed(route))
            with self.assertRaisesRegex(Conflict,'素材|原片|来源|绑定'):
                action(s,pid,route+'-plan',None,worker=False)
            decode.return_value=True
            shown=action(s,pid,route+'-plan',None,worker=False)[1]
            req=dict(request_key='manual',plan_id=shown['plan_id'])
            file.write_bytes(b'other text')
            with self.assertRaisesRegex(Conflict,'重新确认'):
                action(s,pid,route,req,worker=False)
            self.assertFalse(s.get(pid)['jobs'])
            file.write_bytes(b'text fixture')
            response=action(s,pid,route,req,worker=False)
            self.assertEqual(response[0],202)
            self.assertEqual(response,action(s,pid,route,req,worker=False))
            video_dispatch._run(s,pid,video_dispatch.claim(s,pid))
            self.assertEqual(obs['provider_stub_calls'],1)
            self.assertEqual(str(budget.used(e,retakes_only=True)),'0.11')
            auth=json.loads(s.events(pid,'video_authorization')[0]['payload'])
            self.assertEqual(auth['confirmation']['asset']['id'],aid)
            self.assertTrue(auth['retake'])

    def test_switch_off_before_issuance_blocks_initial_scoped_and_retry(self):
        for kind in ('first','single','retry'):
            with self.subTest(kind=kind):
                root=self.root/kind
                s,pid,path,e,(job,)=setup(root,cap='1')
                if kind=='single':
                    s=single_run.ScopedStore(root,pid)
                    single_run.configure(s,pid,'1')
                with owned_service(s,pid if kind=='single' else None):
                    if kind=='retry':
                        old=self.failed(s,pid,job,e)
                        with offline_engine(s,pid):
                            shown=executor.retry_plan(s,pid,old)
                            action(s,pid,'jobs/'+old+'/retry',dict(request_key='manual',plan_id=shown['plan_id']),worker=False)
                    else:
                        jid=s.start_job(pid,job,require_version=True)
                        video_dispatch.enqueue(s,pid,jid)
                    work=video_dispatch.claim(s,pid)
                    with offline_engine(s,pid,turn_off=True) as obs:
                        video_dispatch._run(s,pid,work)
                    self.assertEqual(obs['signed_at_disable'],0)
                    self.assertEqual(obs['provider_stub_calls'],0)
                    self.assertEqual(obs['standalone_preflight'],0)
                    self.assertFalse(s.events(pid,'video_authorization'))
                    self.assertFalse(s.events(pid,'single_run_reservation'))
                    self.assertEqual(str(budget.used(e)),'0')

    def test_original_crash_does_not_block_a_different_shot_or_resend(self):
        s,pid,path,e,(a,b)=setup(self.root,n=2)
        first=s.start_job(pid,a,require_version=True);second=s.start_job(pid,b,require_version=True)
        for key in (first,second):video_dispatch.enqueue(s,pid,key)
        self.assertEqual(video_dispatch.claim(s,pid)['job_id'],first)
        with owned_service(s),offline_engine(s,pid):
            j=s.begin_video_submission(pid,first)
            body,q=executor._managed_plan(e,'S001')
            m=payment.authorize(s,pid,j,body['_managed_request'],q)
            permit=e/'.video-flow-submit-permit'
            permit.write_text(json.dumps(dict(token='f'*64,job_id=first,shot_id='S001',retake=False,issue_key=None,authorization=m)))
        with owned_service(s),offline_engine(s,pid) as obs:
            s.recover_after_restart();payment.recover(s);video_dispatch.recover(s)
            work=video_dispatch.claim(s,pid)
            self.assertEqual(work['job_id'],second)
            video_dispatch._run(s,pid,work)
            states={j['id']:j for j in s.get(pid)['jobs']}
            self.assertEqual(states[first]['state'],'unknown')
            self.assertEqual(states[second]['state'],'submitted')
            self.assertEqual(obs['provider_stub_calls'],1)
            self.assertEqual(obs['managed_preflight'],1)
            self.assertEqual(obs['standalone_preflight'],0)
            self.assertIsNone(video_dispatch.claim(s,pid))
            self.assertFalse(permit.exists())
            self.assertEqual(len(list((e/'.video-flow-permits').glob('quarantine-*'))),1)

    def test_old_automatic_queue_releases_only_unsubmitted_authorizations(self):
        for issued in (False,True):
            with self.subTest(issued=issued):
                s,pid,path,e,(job,)=setup(self.root/str(issued),cap='1')
                jid=s.start_job(pid,job,require_version=True)
                video_dispatch.enqueue(s,pid,jid)
                with s.connect(path,True) as db:
                    db.execute("UPDATE jobs SET kind='video_retake', automatic=1, issue_key='old', cost='0.11' WHERE id=?",(jid,))
                    if issued:
                        s.event(db,'video_authorization',{'job_id':jid},'recorded','video-authorization-'+jid)
                with owned_service(s),offline_engine(s,pid) as obs:
                    video_dispatch.recover(s)
                    video_dispatch.recover(s)
                    self.assertIsNone(video_dispatch.claim(s,pid))
                    record=next(j for j in s.get(pid)['jobs'] if j['id']==jid)
                    if issued:
                        self.assertEqual(record['cost'],'0.11')
                        self.assertEqual(s.event_by_id(pid,'video-dispatch-'+jid)['state'],'unknown')
                    else:
                        self.assertEqual((record['state'],record['acceptance'],record['cost']),('failed','not_accepted','0'))
                        self.assertIn('用户',record['detail'])
                    self.assertEqual(obs['provider_stub_calls'],0)

    def test_new_key_cannot_replay_a_confirmation_after_an_unaccepted_retry(self):
        s,pid,path,e,(job,)=setup(self.root,cap='1')
        old=self.failed(s,pid,job,e)
        with owned_service(s),offline_engine(s,pid) as obs:
            plan=executor.retry_plan(s,pid,old)
            first=executor.retry(s,pid,old,'attempt-1',expected_plan=plan['plan_id'])
            s.begin_video_submission(pid,first)
            s.video_receipt(pid,first,'failed',detail='local check failed')
            self.assertEqual(executor.retry(s,pid,old,'attempt-1',expected_plan=plan['plan_id']),first)
            with self.assertRaisesRegex(Conflict,'重新确认'):
                executor.retry(s,pid,old,'attempt-2',expected_plan=plan['plan_id'])
            fresh=executor.retry_plan(s,pid,old)
            self.assertNotEqual(plan['plan_id'],fresh['plan_id'])
            self.assertNotEqual(first,executor.retry(s,pid,old,'attempt-2',expected_plan=fresh['plan_id']))
            self.assertEqual(obs['provider_stub_calls'],0)

    def test_changed_source_after_reserving_never_reaches_the_engine(self):
        s,pid,path,e,(job,)=setup(self.root,cap='1')
        file=path/'assets'/'old.mp4'
        file.write_bytes(b'old')
        data={k:job[k] for k in ('shot_id','segment_id','segment_version','script_id')}
        aid=s.add_asset(pid,dict(data,kind='video',path='assets/old.mp4'))
        with owned_service(s),offline_engine(s,pid) as obs,patch.object(payment,'_decodable',return_value=True):
            plan=executor.retry_plan(s,pid,'asset:'+aid)
            jid=executor.retry(s,pid,'asset:'+aid,'explicit',expected_plan=plan['plan_id'])
            video_dispatch.enqueue(s,pid,jid)
            file.write_bytes(b'new')
            self.assertIsNone(video_dispatch.claim(s,pid))
            row=next(j for j in s.get(pid)['jobs'] if j['id']==jid)
            self.assertEqual((row['state'],row['cost']),('failed','0'))
            self.assertEqual(obs['provider_stub_calls'],0)
            self.assertFalse(s.events(pid,'video_authorization'))

    def test_isolated_one_use_permits_leave_an_unknown_legacy_file_untouched(self):
        from video_flow import submission_permit as permit
        s,pid,path,e,(job,)=setup(self.root)
        legacy=e/permit.LEGACY
        legacy.write_text('{"truncated":')
        with owned_service(s):
            self.assertFalse(permit.quarantine_legacy(s,s.get(pid),e))
        a=dict(project_id=pid,issuer=dict(instance_id='owner'),run_id='R',job_id='A',
               shot_id='S001',retake=False,issue_key=None)
        keys={permit._key(item) for item in (a,dict(a,issuer=dict(instance_id='next')),
                                              dict(a,run_id='new-run'),dict(a,job_id='B'))}
        self.assertEqual(len(keys),4)
        first,second={},{}
        with permit.issue(e,a,first),permit.issue(e,dict(a,job_id='B'),second):
            with patch.dict(os.environ,{**second,'VIDEO_FLOW_SUBMISSION_TOKEN':first['VIDEO_FLOW_SUBMISSION_TOKEN']}):
                with self.assertRaises(Conflict):permit.consume(e)
            for env,expected in ((second,'B'),(first,'A')):
                with patch.dict(os.environ,env):
                    self.assertEqual(permit.consume(e)['job_id'],expected)
                    with self.assertRaises(FileNotFoundError):permit.consume(e)
        self.assertEqual(legacy.read_text(),'{"truncated":')

    def test_disabling_at_final_signing_and_in_child_cannot_downgrade_preflight(self):
        for when in ('issuer','child'):
            with self.subTest(when=when):
                s,pid,path,e,(job,)=setup(self.root/when)
                jid=s.start_job(pid,job,require_version=True)
                with owned_service(s),offline_engine(s,pid) as obs:
                    if when=='issuer':
                        original=payment._issuer
                        def disable(*args):
                            owner=original(*args)
                            runtime_settings.set_enabled(s,False)
                            return owner
                        with patch.object(payment,'_issuer',side_effect=disable):
                            executor.submit(s,pid,jid)
                        self.assertFalse(s.events(pid,'video_authorization'))
                    else:
                        original=executor.environment
                        def disabled_child(provider=True):
                            env=original(provider=provider)
                            if provider:env['VIDEO_FLOW_ENABLE_AUTOMATION']='0'
                            return env
                        with patch.object(executor,'environment',side_effect=disabled_child):
                            executor.submit(s,pid,jid)
                        self.assertEqual(obs['child_flag'],'0')
                        self.assertEqual(len(s.events(pid,'video_authorization')),1)
                self.assertEqual(obs['provider_stub_calls'],0)
                self.assertEqual(obs['standalone_preflight'],0)
                self.assertEqual(str(budget.used(e)),'0')
                record=next(j for j in s.get(pid)['jobs'] if j['id']==jid)
                self.assertEqual((record['state'],record['acceptance']),('failed','not_accepted'))

    def test_regular_service_cannot_create_or_consume_a_scoped_run(self):
        s,pid,path,e,(job,)=setup(self.root)
        single_run.configure(s,pid,'1')
        regular=Store(self.root)
        with self.assertRaisesRegex(Conflict,'单次'):
            regular.start_job(pid,job,require_version=True)
        scoped=single_run.ScopedStore(self.root,pid)
        jid=scoped.start_job(pid,job,require_version=True)
        with self.assertRaisesRegex(Conflict,'单次'):
            video_dispatch.enqueue(regular,pid,jid)
        video_dispatch.enqueue(scoped,pid,jid)
        self.assertIsNone(video_dispatch.claim(regular,pid))
        with owned_service(regular),offline_engine(regular,pid) as obs:
            with self.assertRaisesRegex(Conflict,'单次'):
                executor.submit(regular,pid,jid)
            self.assertFalse(s.events(pid,'single_run_reservation'))
            self.assertFalse(s.events(pid,'video_authorization'))
            self.assertEqual(obs['provider_stub_calls'],0)
        with owned_service(scoped,pid),offline_engine(scoped,pid) as obs:
            video_dispatch._run(scoped,pid,video_dispatch.claim(scoped,pid))
            self.assertEqual(obs['provider_stub_calls'],1)
            self.assertEqual(len(s.events(pid,'single_run_reservation')),1)
