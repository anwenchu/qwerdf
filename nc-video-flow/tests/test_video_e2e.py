"""Offline service → real engine → localhost provider exercise; never uses paid APIs."""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from video_flow.engine import ENGINE
from video_flow.executor import submit, poll
from video_flow.store import Store, Conflict
from test_store import to_video
from offline_video_transport import offline_engine, owned_service, isolated_authorization, current_permit_file
from video_flow.payment import TARGET


class OfflineVideoTests(unittest.TestCase):
    def test_unexpected_error_after_claim_becomes_unknown_and_cannot_be_resent(self):
        from video_flow.engine import prepare
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('提交异常',5,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'测试剧本');s.confirm_script(pid,script,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            production=prepare(s.get(pid));(production/'shots.json').write_text('{"shots":[{"id":"S001"}]}')
            to_video(s,pid,seg,strict=True);job=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'unexpected'})
            with patch('video_flow.executor._submit_claimed',side_effect=RuntimeError('模拟异常')) as claimed:
                submit(s,pid,job)
                self.assertEqual(claimed.call_count,1)
                actual=next(j for j in s.get(pid)['jobs'] if j['id']==job)
                self.assertEqual(actual['state'],'unknown');self.assertEqual(actual['acceptance'],'unknown')
                with self.assertRaises(Conflict):submit(s,pid,job)
                self.assertEqual(claimed.call_count,1)

    def test_late_exception_does_not_overwrite_a_submitted_receipt(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('回执不覆盖',5,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'测试剧本');s.confirm_script(pid,script,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(s,pid,seg)
            job=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'late'})
            s.begin_video_submission(pid,job,require_storyboard=False);s.video_receipt(pid,job,'submitted','take','remote')
            self.assertFalse(s.mark_submitting_unknown(pid,job))
            actual=next(j for j in s.get(pid)['jobs'] if j['id']==job)
            self.assertEqual(actual['state'],'submitted');self.assertEqual(actual['remote_id'],'remote')

    def test_real_engine_local_provider_budget_and_duplicate_fence(self):
        sys.path.insert(0,str(ENGINE/'tests'))
        sys.path.insert(0,str(ENGINE/'skills/nc-drama/scripts'))
        import test_workflow
        from auto_flow import configure
        from common import read, save
        fixture=test_workflow.WorkflowTest('runTest');fixture.setUp()
        temp=tempfile.TemporaryDirectory(dir='/private/tmp' if os.environ.get('VIDEO_FLOW_INLINE_CODEX_E2E')=='1' else None);server=None
        try:
            root=Path(temp.name);video=root/'sample.mp4';ffmpeg=ENGINE/'.venv/bin/ffmpeg'
            subprocess.run([str(ffmpeg),'-v','error','-f','lavfi','-i','color=c=blue:s=32x32:r=24',
                            '-t','2','-pix_fmt','yuv420p','-y',str(video)],check=True,capture_output=True)
            counts={'post':0,'reject_next':False,'drop_next':False}
            class Provider(BaseHTTPRequestHandler):
                def log_message(self,*args):pass
                def send(self,data,kind='application/json'):
                    self.send_response(200);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
                def do_POST(self):
                    body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    if body.get('model')!='grok-imagine-video-1.5-lite':raise AssertionError('unexpected model')
                    counts['post']+=1
                    if counts['drop_next']:
                        counts['drop_next']=False;self.connection.shutdown(socket.SHUT_RDWR);self.connection.close();return
                    if counts['reject_next']:
                        counts['reject_next']=False;self.send_response(429);self.send_header('Content-Length','0');self.end_headers();return
                    self.send(json.dumps({'request_id':'offline-'+str(counts['post'])}).encode())
                def do_GET(self):
                    if self.path=='/media.mp4':return self.send(video.read_bytes(),'video/mp4')
                    self.send(json.dumps({'status':'done','video':{'url':f'http://127.0.0.1:{self.server.server_port}/media.mp4'}}).encode())
            server=ThreadingHTTPServer(('127.0.0.1',0),Provider)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();port=server.server_port
            cfg={**TARGET,
                 'model':'grok-imagine-video-1.5-lite','resolution':'480p','task_id_path':'request_id',
                 'status_path':'status','video_url_path':'video.url','success_values':['done'],'failure_values':['failed']}
            save(fixture.root/'provider.json',cfg)
            fixture.p=read(fixture.root/'project.json');configure(fixture.root,fixture.p,'.10','隔离虚拟供应商测试')
            # Build a real local approved-frame fixture for the engine's
            # managed submission fence; no image provider is involved.
            from art import signature
            frame=fixture.root/'assets'/'fixture-frame.png'
            subprocess.run([str(ffmpeg),'-v','error','-f','lavfi','-i','color=red:s=160x284',
                            '-frames:v','1','-y',str(frame)],check=True,capture_output=True)
            image_hash=hashlib.sha256(frame.read_bytes()).hexdigest()
            item={'id':'F001','kind':'frame','prompt':'offline fixture','references':[],'selected':'fixture-image'}
            item['candidates']=[{'id':'fixture-image','status':'approved','file':'assets/fixture-frame.png',
                                 'sha256':image_hash,'fingerprint':signature(fixture.root,fixture.p,item)}]
            save(fixture.root/'assets.json',{'items':[item]})
            fixture.s.update(first_frame='assets/fixture-frame.png',art_refs=['F001'])
            save(fixture.root/'shots.json',fixture.data)
            fixture.review()
            s=Store(root/'projects');p=s.create('离线视频',2,'9:16','.10',resolution='480p');pid=p['id']
            v=s.save_draft(pid,(fixture.root/'script.md').read_text());s.confirm_script(pid,v,'test')
            handoff=s.claim_event(pid,'test')['job_id'];s.update_job(pid,handoff,'cancelled')
            seg=s.add_segment(pid,{'position':1,'title':'测试段','start':0,'end':2})
            shot=s.add_shot(pid,seg,{'position':1,'title':'测试镜头','engine_id':'S001'})
            # Initialize and synchronize the confirmed script through the real
            # service before overlaying the synthetic engine fixture.
            from video_flow.engine import prepare
            production=prepare(s.get(pid))
            shutil.copytree(fixture.root,production,dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns('script.md','.flow-script.json'))
            to_video(s,pid,seg,strict=True)
            def bind_frame_fixture(project=p,project_id=pid,segment_id=seg,shot_id=shot,script_id=v):
                current=next(x for x in s.get(project_id)['segments'] if x['id']==segment_id)
                binding_version=current['version']-1
                record='fixture-frame-v'+str(binding_version)
                with s.connect(Path(project['path']),True) as db:
                    db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,review,created)
                        VALUES(?,?,?,'image','production/assets/fixture-frame.png',?,?,'candidate','uninspected','fixture')""",
                        (record,segment_id,shot_id,script_id,binding_version))
                    s.event(db,'art_bind',{'asset_record_id':record,'asset_sha256':image_hash,'engine_asset_id':'F001'},'completed')
            bind_frame_fixture()
            env=os.environ.copy()
            for key in list(env):
                if 'API_KEY' in key or 'WEBHOOK' in key:env.pop(key,None)
            env['PYTHONPATH']=str(Path(__file__).resolve().parents[1])
            # This fixture predates managed creative sidecars. Keep its full independent
            # engine preflight and temporarily enable the paid path only for submission.
            from video_flow.executor import submit as managed_submit, retry, retry_plan
            def submit(store,project_id,job):
                with isolated_authorization(store):
                    managed_submit(store,project_id,job)
            env.update(FLOW_TEST_LEGACY_SCENE='1',VIDEO_FLOW_ENABLE_AUTOMATION='1',
                       VIDEO_FLOW_MANAGED_ENGINE='1',VIDEO_FLOW_SIMULATION='0')
            with owned_service(s), offline_engine(port, env):
                # Simulate a storyboard edit after the service's final check but
                # before the real engine acquires its lock. No provider call is allowed.
                stale=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'changed-before-engine'})
                board=production/'shots.json';original=board.read_text();real_run=subprocess.run
                def change_before_engine(cmd,*args,**kwargs):
                    if 'submit' in cmd and any(str(x).endswith('/video.py') for x in cmd):
                        data=json.loads(original);data['shots'][0]['prompt']='改变后的镜头提示词'
                        board.write_text(json.dumps(data,ensure_ascii=False))
                    return real_run(cmd,*args,**kwargs)
                try:
                    with patch('video_flow.executor.subprocess.run',side_effect=change_before_engine):
                        submit(s,pid,stale)
                finally:
                    board.write_text(original)
                state=next(j for j in s.get(pid)['jobs'] if j['id']==stale)
                self.assertEqual((state['state'],state['acceptance']),('failed','not_accepted'),state['detail'])
                self.assertEqual(counts['post'],0)
                pending_job=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'settings-before-engine'})
                def queue_settings_before_engine(cmd,*args,**kwargs):
                    if 'submit' in cmd and any(str(x).endswith('/video.py') for x in cmd):
                        with s.connect(Path(p['path']),True) as db:
                            s.event(db,'video_settings_sync_pending',{'reason':'离线竞态测试'},'pending','test-pending-settings')
                    return real_run(cmd,*args,**kwargs)
                try:
                    with patch('video_flow.executor.subprocess.run',side_effect=queue_settings_before_engine):
                        submit(s,pid,pending_job)
                finally:
                    with s.connect(Path(p['path']),True) as db:
                        db.execute("UPDATE events SET state='superseded' WHERE id='test-pending-settings'")
                state=next(j for j in s.get(pid)['jobs'] if j['id']==pending_job)
                self.assertEqual((state['state'],state['acceptance']),('failed','not_accepted'),state['detail'])
                self.assertEqual(counts['post'],0)
                changed_frame=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'frame-before-engine'})
                def invalidate_binding_before_engine(cmd,*args,**kwargs):
                    if 'submit' in cmd and any(str(x).endswith('/video.py') for x in cmd):
                        with s.connect(Path(p['path']),True) as db:
                            db.execute("UPDATE assets SET state='needs_review' WHERE id='fixture-frame-v2'")
                    return real_run(cmd,*args,**kwargs)
                try:
                    with patch('video_flow.executor.subprocess.run',side_effect=invalidate_binding_before_engine):
                        submit(s,pid,changed_frame)
                finally:
                    with s.connect(Path(p['path']),True) as db:
                        db.execute("UPDATE assets SET state='candidate' WHERE id='fixture-frame-v2'")
                state=next(j for j in s.get(pid)['jobs'] if j['id']==changed_frame)
                self.assertEqual((state['state'],state['acceptance']),('failed','not_accepted'),state['detail'])
                self.assertIn('首帧',state['detail'])
                self.assertEqual(counts['post'],0)
                if os.environ.get('VIDEO_FLOW_CODEX_SUBMIT_FIXTURE')=='1':
                    from manual_codex_offline_submit import submit_fixture
                    initial=submit_fixture(s,pid,seg,shot,v)
                else:
                    from video_flow.video_dispatch import enqueue,monitor as monitor_dispatch
                    initial=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'initial'})
                    queued=enqueue(s,pid,initial);self.assertEqual(queued['state'],'pending')
                    busy_calls=[]
                    def engine_busy_once(cmd,*args,**kwargs):
                        if 'submit' in cmd and any(str(x).endswith('/video.py') for x in cmd):
                            busy_calls.append(1)
                            if len(busy_calls)==1:
                                return subprocess.CompletedProcess(cmd,1,'','项目正在执行另一命令；崩溃遗留锁须确认无进程后删除')
                        return real_run(cmd,*args,**kwargs)
                    with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
                         patch.object(s,'completed_frame_review_problem',return_value=''), \
                         patch.object(s,'require_automatic_storyboard_inputs'), \
                         patch.object(s,'require_downstream_shot_reviews'), \
                         patch.object(s,'require_engine_direction'), \
                         patch('video_flow.executor.subprocess.run',side_effect=engine_busy_once):
                        import time
                        stop_dispatch=threading.Event()
                        dispatch_thread=threading.Thread(target=monitor_dispatch,args=(s,stop_dispatch,.05),daemon=True)
                        dispatch_thread.start()
                        try:
                            deadline=time.monotonic()+15
                            while time.monotonic()<deadline:
                                if s.event_by_id(pid,queued['id'])['state'] in ('completed','failed','unknown'):break
                                time.sleep(.05)
                        finally:stop_dispatch.set();dispatch_thread.join(3)
                    self.assertEqual(s.event_by_id(pid,queued['id'])['state'],'completed',next(j for j in s.get(pid)['jobs'] if j['id']==initial)['detail'])
                    self.assertEqual(len(busy_calls),2)
                state=next(j for j in s.get(pid)['jobs'] if j['id']==initial)
                self.assertEqual(state['state'],'submitted',state['detail'])
                if os.environ.get('VIDEO_FLOW_INLINE_MONITOR')=='1':
                    import time
                    from video_flow.executor import monitor
                    stop=threading.Event();watch=threading.Thread(target=monitor,args=(s,stop,.1),daemon=True);watch.start()
                    try:
                        deadline=time.monotonic()+30
                        while time.monotonic()<deadline:
                            current=next(j for j in s.get(pid)['jobs'] if j['id']==initial)
                            if current['state'] in ('completed','failed','unknown'):break
                            time.sleep(.1)
                    finally:stop.set();watch.join(timeout=5)
                else:poll(s,pid,initial)
                self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==initial)['state'],'completed')
                self.assertEqual(counts['post'],1)
                if os.environ.get('VIDEO_FLOW_INLINE_CODEX_E2E')=='1':
                    # One project and one local provider lifetime: continue the
                    # actual downloaded result with Codex before cleanup.
                    from manual_video_result_codex import captured_main
                    os.environ['VIDEO_FLOW_SIMULATION_RESULT_PREVIEW']='1'
                    os.environ['VIDEO_FLOW_INLINE_CODEX_RESULT']='1'
                    self.assertEqual(captured_main(root/'projects'),0)
                    self.assertEqual(counts['post'],1)
                    return
                # Optional isolated handoff fixture for the real-Codex follow-up
                # exercise. The caller chooses a new temporary destination; no
                # production project or provider credentials are copied.
                capture=os.environ.get('VIDEO_FLOW_CAPTURE_OFFLINE_RESULT')
                if capture:
                    destination=Path(capture)
                    if not destination.is_absolute() or not destination.is_relative_to(Path('/private/tmp')):
                        raise ValueError('capture destination must be under /private/tmp')
                    shutil.copytree(root/'projects',destination)
                self.assertEqual(len(s.events(pid,'video_result','pending')),4)
                self.assertFalse(any(event['kind']=='video_result' for _,event in s.pending_handoffs()))
                continuation=s.claim_rollback(pid)
                self.assertIsNotNone(continuation)
                self.assertEqual(s.event_by_id(pid,continuation['event_id'])['kind'],'video_result')
                self.assertEqual(json.loads(s.event_by_id(pid,continuation['event_id'])['payload'])['job_id'],initial)
                self.assertEqual(len(s.events(pid,'video_result','superseded')),3)
                self.assertIsNone(s.claim_rollback(pid))
                s.update_job(pid,continuation['job_id'],'cancelled')
                self.assertEqual(counts['post'],1)
                with self.assertRaises(Conflict):submit(s,pid,initial)
                original='asset:'+next(a['id'] for a in s.get(pid)['assets'] if a['kind']=='video')
                def request_retake(key):
                    plan=retry_plan(s,pid,original)
                    return retry(s,pid,original,key,expected_plan=plan['plan_id'])
                counts['reject_next']=True
                rejected=request_retake('rejected');submit(s,pid,rejected)
                rejected_state=next(j for j in s.get(pid)['jobs'] if j['id']==rejected)
                self.assertEqual((rejected_state['state'],rejected_state['acceptance'],rejected_state['cost']),('failed','not_accepted','0'))
                # Save the second permitted retake for the crash/recovery case.
                # A rollback does not reset either the per-issue limit or spending.
                job=request_retake('retake-0');submit(s,pid,job)
                state=next(j for j in s.get(pid)['jobs'] if j['id']==job)
                self.assertEqual(state['state'],'submitted',state['detail']);poll(s,pid,job)
                self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==job)['state'],'completed')
                self.assertEqual(counts['post'],3)
                from decimal import Decimal
                jobs=s.get(pid)['jobs']
                self.assertEqual(sum((Decimal(j['cost']) for j in jobs if j['kind']=='video_retake'),Decimal(0)),Decimal('.05'))
                self.assertEqual(next(j for j in jobs if j['id']==initial)['cost'],'0')
                self.assertEqual(len([a for a in s.get(pid)['assets'] if a['kind']=='video']),2)
                # Use the actual locally downloaded result for a provisional cut;
                # preserve its review status and never call a production provider.
                from video_flow.executor import render_preview
                current=read(production/'project.json');current.update(width=160,height=284)
                save(production/'project.json',current)
                edit=s.start_job(pid,{'kind':'edit','request_key':'offline-preview'})
                render_preview(s,pid,edit)
                preview_state=s.get(pid)
                self.assertEqual(next(j for j in preview_state['jobs'] if j['id']==edit)['state'],'completed')
                preview=next(a for a in preview_state['assets'] if a['kind']=='preview')
                manifest=json.loads((Path(p['path'])/preview['path']).with_suffix('.json').read_text())
                self.assertEqual(manifest['clips'][0]['take'],state['engine_take'])
                self.assertEqual(preview['review'],'uninspected')
                self.assertEqual(counts['post'],3)
                # Continue the same project through a user rollback, budget
                # adjustment, replacement and restart; all provider calls are local.
                current_segment=next(x for x in preview_state['segments'] if x['id']==seg)
                s.rollback(pid,seg,'分镜',current_segment['version'],note='隔离测试：调整镜头')
                rolled=s.get(pid)
                self.assertEqual(next(a for a in rolled['assets'] if a['id']==preview['id'])['state'],'historical')
                self.assertTrue(all(a['state']=='needs_review' for a in rolled['assets'] if a['kind']=='video'))
                to_video(s,pid,seg,strict=True)
                bind_frame_fixture()
                s.set_budget(pid,'.05')
                from video_flow.synchronize import sync_budgets
                sync_budgets(s,pid)
                with self.assertRaisesRegex(Conflict,'预算不足'):
                    request_retake('budget-low')
                s.set_budget(pid,'.20')
                sync_budgets(s,pid)
                self.assertFalse(s.events(pid,'budget_sync_pending','pending'))
                from common import load
                from review import record
                _,review_project,review_shots=load(production)
                for stage in ('script','art','director','preflight'):
                    record(production,review_project,review_shots,stage,'pass','隔离合成素材的测试复审，不代表作品质量',[])
                replacement=request_retake('replacement')
                # Crash after the engine has persisted the remote receipt but
                # before the service can commit it. Never issue another POST.
                with patch.object(s, 'video_receipt', side_effect=RuntimeError('simulated service crash')):
                    submit(s,pid,replacement)
                self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==replacement)['state'],'unknown')
                from video_flow.payment import recover
                restarted=Store(root/'projects')
                restarted.recover_after_restart()
                recover(restarted)
                recover(restarted)
                self.assertEqual(len(s.events(pid,'video_receipt_recovered')),1)
                self.assertEqual(counts['post'],4)
                replacement_state=next(j for j in s.get(pid)['jobs'] if j['id']==replacement)
                self.assertEqual(replacement_state['state'],'submitted',replacement_state['detail'])
                poll(s,pid,replacement)
                self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==replacement)['state'],'completed')
                edit2=s.start_job(pid,{'kind':'edit','request_key':'offline-preview-after-rollback'})
                render_preview(s,pid,edit2)
                after=s.get(pid);self.assertEqual(next(j for j in after['jobs'] if j['id']==edit2)['state'],'completed')
                current_preview=next(a for a in after['assets'] if a['kind']=='preview' and a['state']!='historical')
                clips=json.loads((Path(p['path'])/current_preview['path']).with_suffix('.json').read_text())['clips']
                self.assertEqual(clips[0]['take'],replacement_state['engine_take'])
                self.assertEqual(current_preview['review'],'uninspected')
                self.assertEqual(counts['post'],4)
                Store(root/'projects').recover_after_restart()
                restored=s.get(pid)
                self.assertEqual(next(j for j in restored['jobs'] if j['id']==replacement)['state'],'completed')
                self.assertEqual(next(a for a in restored['assets'] if a['id']==preview['id'])['state'],'historical')
                self.assertEqual(counts['post'],4)
                self.assertEqual(sum((Decimal(j['cost']) for j in restored['jobs'] if j['kind']=='video_retake'),Decimal(0)),Decimal('.10'))
                self.assertEqual(len([a for a in restored['assets'] if a['kind']=='video']),3)
                with self.assertRaisesRegex(Conflict,'两次'):request_retake('third')
                with self.assertRaises(Conflict):
                    s.start_job(pid,dict(kind='video_retake',segment_id=seg,shot_id=shot,issue_key='other',
                                        request_key='unconfirmed',model='grok-imagine-video-1.5-lite',
                                        resolution='480p',duration=2,image_count=1))
                self.assertEqual(counts['post'],4)
                second=s.create('离线结果不明',2,'9:16','.10',resolution='480p');pid2=second['id']
                v2=s.save_draft(pid2,(fixture.root/'script.md').read_text());s.confirm_script(pid2,v2,'test-2')
                seg2=s.add_segment(pid2,{'position':1,'title':'测试段','start':0,'end':2})
                shot2=s.add_shot(pid2,seg2,{'position':1,'title':'镜头','engine_id':'S001'})
                shutil.copytree(fixture.root,Path(second['path'])/'production')
                to_video(s,pid2,seg2,strict=True)
                bind_frame_fixture(second,pid2,seg2,shot2,v2)
                # The engine must reject a changed permit while holding its
                # lock, even when all the earlier stage checks still pass.
                tampered=s.start_job(pid2,{'kind':'video','segment_id':seg2,'shot_id':shot2,'request_key':'changed-limit'})
                def change_limit(cmd,*args,**kwargs):
                    if 'submit' in cmd and any(str(x).endswith('/video.py') for x in cmd):
                        path=current_permit_file(Path(second['path'])/'production')
                        permit=json.loads(path.read_text())
                        permit['authorization']['max_amount']='1.00'
                        path.write_text(json.dumps(permit))
                    return real_run(cmd,*args,**kwargs)
                with patch('video_flow.executor.subprocess.run',side_effect=change_limit):
                    submit(s,pid2,tampered)
                blocked=next(j for j in s.get(pid2)['jobs'] if j['id']==tampered)
                self.assertEqual(blocked['acceptance'],'not_accepted',blocked['detail'])
                self.assertIn('最终视频报价',blocked['detail'])
                self.assertEqual(counts['post'],4)
                # Explicit refusal preserves the first-attempt semantics of
                # a manual retry. Run the actual one-use engine permit check.
                counts['reject_next']=True
                first=s.start_job(pid2,{'kind':'video','segment_id':seg2,'shot_id':shot2,'request_key':'rejected-first'})
                submit(s,pid2,first)
                self.assertEqual(next(j for j in s.get(pid2)['jobs'] if j['id']==first)['acceptance'],'not_accepted')
                from video_flow.executor import retry
                lost=retry(s,pid2,first,'first-retry',expected_plan=retry_plan(s,pid2,first)['plan_id'])
                retry_job=next(j for j in s.get(pid2)['jobs'] if j['id']==lost)
                self.assertEqual((retry_job['kind'],retry_job['issue_key']),('video',''))
                counts['drop_next']=True
                submit(s,pid2,lost)
                self.assertEqual(next(j for j in s.get(pid2)['jobs'] if j['id']==lost)['state'],'unknown')
                with self.assertRaises(Conflict):s.start_job(pid2,{'kind':'video','segment_id':seg2,'shot_id':shot2,'request_key':'duplicate'})
                self.assertEqual(counts['post'],6)
                recover(restarted)
                self.assertEqual(next(j for j in s.get(pid2)['jobs'] if j['id']==lost)['state'],'unknown')
                self.assertEqual(counts['post'],6)
        finally:
            if server:server.shutdown();server.server_close();thread.join()
            temp.cleanup();fixture.tearDown()
