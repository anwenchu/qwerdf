"""One offline ten-second run. Only Codex/image output and xAI transport are fixtures.

Uses real production mode and real engine files, review checks, FFmpeg, SQLite,
attachments, supervisor, run receipts, one-use permit and download. The solid
colour assets prove plumbing, never visual, dialogue, or release quality.
"""
from contextlib import ExitStack
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from offline_video_transport import offline_engine, owned_service
import test_production_script as scripted
from video_flow import (art_bind, art_definitions, art_import, art_plan, engine_review, executor,
                        production_plan, single_run, supervisor, video_dispatch, visual_attachments,
                        visual_observation, worker)
from video_flow.engine import ENGINE, ROOT, python_binary
from video_flow.store import Conflict


class SingleRunProductionTests(unittest.TestCase):
    def setUp(self):
        stack=self.stack=ExitStack()
        self.addCleanup(stack.close)
        sandbox=Path(stack.enter_context(tempfile.TemporaryDirectory()))
        env={k:os.environ[k] for k in ('PATH','LANG','TMPDIR','VIDEO_FLOW_ENGINE') if k in os.environ}
        env.update(HOME=str(sandbox),PYTHONPATH=str(ROOT),PYTHONDONTWRITEBYTECODE='1',
                   VIDEO_FLOW_ENABLE_AUTOMATION='1',VIDEO_FLOW_SIMULATION='0',
                   VIDEO_FLOW_DEFAULT_VIDEO_MODEL='grok-imagine-video-1.5-lite',VIDEO_FLOW_DEFAULT_VIDEO_RESOLUTION='480p')
        stack.enter_context(patch.dict(os.environ,env,clear=True))
        for module in ('settings','worker'):
            stack.enter_context(patch('video_flow.'+module+'.ROOT',sandbox))
        self.ffmpeg=str(ENGINE/'.venv/bin/ffmpeg')
        self.requests=[]
        video=sandbox/'synthetic-video.mp4'
        subprocess.run([self.ffmpeg,'-v','error','-f','lavfi','-i','color=c=blue:s=90x160:r=24',
                        '-f','lavfi','-i','sine=frequency=330:sample_rate=48000','-t','10','-c:v','libx264',
                        '-pix_fmt','yuv420p','-c:a','aac',str(video)],check=True,timeout=20)
        requests=self.requests
        class Provider(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def reply(self,data,content_type='application/json'):
                self.send_response(200)
                self.send_header('Content-Type',content_type)
                self.send_header('Content-Length',str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            def do_POST(self):
                if self.path!='/generate':return self.send_error(404)
                requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.reply(b'{"request_id":"synthetic-one"}')
            def do_GET(self):
                if self.path=='/media.mp4':return self.reply(video.read_bytes(),'video/mp4')
                if self.path!='/status/synthetic-one':return self.send_error(404)
                url=f'http://127.0.0.1:{self.server.server_port}/media.mp4'
                self.reply(json.dumps({'status':'done','video':{'url':url}}).encode())
        server=stack.enter_context(ThreadingHTTPServer(('127.0.0.1',0),Provider))
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        stack.callback(thread.join,3)
        stack.callback(server.shutdown)
        stack.enter_context(offline_engine(server.server_port,env))

    def begin(self,claim):
        self.assertIsNotNone(claim)
        self.job=claim['job_id']
        self.contract={'run_id':self.run_id,'job_id':self.job,'script_id':self.version}
        self.s.begin_codex_launch(self.pid,self.job,contract=self.contract)

    def finish(self,stage,outcome,evidence):
        state=self.s.get(self.pid)
        segment=state['segments'][0]
        result={**self.contract,'segment_id':None if outcome=='done' else self.seg,
                'segment_version':None if outcome=='done' else segment['version'],
                'stage':stage,'outcome':outcome,'evidence_ids':[evidence],'reason':'隔离合成素材与进度交接'}
        self.s.update_job(self.pid,self.job,'completed',result=result)
        self.assertEqual(self.job_state(self.job)['state'],'completed',self.job_state(self.job)['detail'])

    def job_state(self,job):
        return next(x for x in self.s.get(self.pid)['jobs'] if x['id']==job)

    def prime(self):
        # Reuse the full unnumbered dialogue fixture and all its real-engine
        # assertions, but claim the handoff before any creative writes.
        owner=self
        class Scene(scripted.ProductionScriptTests):
            def confirm(scene,source):
                mapping=super().confirm(source)
                owner.pid,owner.version,owner.root=scene.pid,scene.version,scene.root
                owner.path=scene.path
                scene.store=owner.s=single_run.ScopedStore(scene.path.parent,scene.pid)
                owner.stack.enter_context(owned_service(scene.store,only_project=scene.pid))
                single_run.configure(scene.store,scene.pid)
                with scene.store.connect(scene.path) as db:
                    owner.run_id=single_run.policy(db)['run_id']
                owner.begin(scene.store.claim_event(scene.pid,'confirm'))
                # Configuring and claiming the run advance the project version, not the script.
                return dict(mapping,project_version=scene.store.get(scene.pid)['version'])
        scene=Scene('test_unnumbered_dialogue_reaches_real_ten_second_engine_checks')
        scene.setUp()
        self.stack.callback(scene.doCleanups)
        scene.test_unnumbered_dialogue_reaches_real_ten_second_engine_checks()
        state=self.s.get(self.pid)
        self.seg=state['segments'][0]['id']
        self.shot=state['shots'][0]['id']
        self.plan_args=(self.s,self.pid,self.seg,self.shot,2,self.version)
        plan={'brief':{'format':'9:16','audience':'离线验收','promise':'递杯','dramatic_engine':'店员请客',
                       'review_route':'合成素材只验证流程','must_have':['一段一镜'],'forbidden':['真实付费']},
              'pilot_shots':['S001'],'pilot_reason':'单镜十秒','batches':[],'handoffs':[]}
        production_plan.apply(self.s,self.pid,self.version,plan,scripted.sha(self.root/'shots.json'),'plan')
        from quality import CRITERIA
        binding=subprocess.run([python_binary(),'-B',str(ENGINE/'skills/nc-drama/scripts/quality.py'),
                                'binding',str(self.root),'--stage','script'],cwd=self.root,check=True,
                               capture_output=True,text=True,timeout=15).stdout.strip()
        report={'stage':'script','binding':binding,'verdict':'pass','reviewer':'codex','summary':'离线剧本审查模型夹具',
                'checks':{key:{'status':'pass','evidence':[{'ref':'B001','observation':'合成剧本，店员主动把最后一杯递给客人'}]}
                          for key in CRITERIA['script']},'findings':[]}
        for key, quote, observation in (
                ('hook','最后一杯咖啡','只剩一杯会留给谁'),
                ('causal_escalation','推给门外的客人','客人得到店员主动递出的饮品'),
                ('emotional_payoff','算我的','店员承诺自己承担费用'),
                ('story_engagement','拿着吧，算我的','请客这句排除了正常收款')):
            report['checks'][key]['evidence'][0].update(quote=quote,observation=observation)
        report['checks']['story_engagement']['evidence'][0]['misreading']='正在柜台正常结账'
        engine_review.apply(self.s,self.pid,self.version,'script','离线审查夹具','script-check',report)
        self.advance('分镜','首帧',1)

    def advance(self,stage,target,version,**evidence):
        verdict='uninspected' if stage=='视频' else 'pass'
        for shot_id in (self.shot,None):
            self.s.review(self.pid,self.seg,stage,verdict,'隔离合成素材模型夹具，不代表真实视听质量',
                          shot_id,version,self.version,require_engine=True,**(evidence if shot_id else {}))
        self.s.set_stage(self.pid,self.seg,target,version,require_engine=True)

    def frame(self):
        library=self.root/'assets.json'
        art_definitions.apply(self.s,self.pid,self.version,scripted.sha(library),
            [{'id':'F001','kind':'frame','prompt':'隔离流程用蓝色色块','references':[]}],'离线帧定义','def')
        plan=art_plan.create(*self.plan_args,'F001','art')
        image=self.path/'drafts'/'offline.png'
        subprocess.run([self.ffmpeg,'-v','error','-f','lavfi','-i','color=c=blue:s=90x160',
                        '-frames:v','1','-y',str(image)],check=True,timeout=15)
        result=art_import.create(self.s,self.pid,'frame',self.version,'F001',plan['id'],'drafts/offline.png',
                                 scripted.sha(library),'image',self.seg,self.shot,2)
        candidate={'engine_asset_id':'F001','candidate_id':result['candidate_id'],'plan_id':plan['id']}
        def observer(root,path,sha,**kwargs):
            self.assertEqual(sha,scripted.sha(image))
            return {'image_path':path,'sha256':sha,'result':'observation_only',
                    'observations':['蓝色合成测试图','无可辨认人物'],'uncertainties':[]}
        observed=partial(visual_observation.observe_bound_frame,observer=observer)
        with patch.object(visual_observation,'observe_bound_frame',observed):
            request=visual_observation.request_observation(*self.plan_args,'observe',candidate=candidate,launch=lambda work:work())
        event=self.s.event_by_id(self.pid,request['id'])
        self.assertEqual(event['state'],'completed',event['error'])
        obs_id=json.loads(event['payload'])['observation_id']
        self.finish('首帧','waiting_visual_review',obs_id)
        self.assertFalse(self.s.get(self.pid)['paused'])
        self.assertEqual(self.requests,[])
        claim=worker.claim_next_continuation(self.s,self.pid)
        self.begin(claim)
        pending=json.loads(self.s.event_by_id(self.pid,claim['event_id'])['payload'])
        self.assertEqual(pending['observation_ids'],[obs_id])
        self.assertIsNone(worker.claim_next_continuation(self.s,self.pid))
        self.attest(obs_id)
        art_bind.select_candidate(*self.plan_args,'F001',plan['id'],result['candidate_id'],
                                  scripted.sha(library),'离线色块来源已核对','select')
        art_bind.bind(*self.plan_args,'F001',scripted.sha(self.root/'shots.json'),'bind',plan['id'])
        self.advance('首帧','视频',2,visual_job_id=self.job,visual_observation_id=obs_id)

    def attest(self,obs_id):
        # Actual supervisor validates the snapshot, starts a stand-in reader
        # instead of Codex and emits the unmodified launch-attestation format.
        observation=json.loads(self.s.event_by_id(self.pid,obs_id)['payload'])
        folder,images=visual_attachments.snapshot(self.path,self.root,observation)
        self.addCleanup(visual_attachments.cleanup,folder)
        self.assertEqual(len(images),1)
        script=('import sys,hashlib,pathlib;sys.stdin.read();'
                'assert hashlib.sha256(pathlib.Path(sys.argv[-2]).read_bytes()).hexdigest()==sys.argv[1]')
        manifest=[{'path':images[0],'sha256':observation['sha256'],'observation_id':obs_id,'asset_id':observation.get('asset_id')}]
        spec={'job_id':self.job,'cwd':str(self.root),'prompt':'offline','visual_attachment_dirs':[folder],
              'visual_attachment_manifest':manifest,
              'command':[sys.executable,'-B','-c',script,observation['sha256'],'--image',*images,'-']}
        path=self.path/'drafts'/('codex-'+self.job+'.spec.json')
        path.write_text(json.dumps(spec))
        with patch.object(sys,'argv',['supervisor',self.job,str(path)]):
            supervisor.main()
        receipt=json.loads(path.with_name('codex-'+self.job+'.result.json').read_text())
        self.assertEqual(receipt['exit_code'],0,receipt['error'])

    def test_ten_seconds_one_paid_slot_zero_real_requests(self):
        self.prime()
        self.frame()
        job=self.s.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'film'})
        video_dispatch.enqueue(self.s,self.pid,job)
        self.finish('视频','waiting_provider',job)
        self.assertFalse(self.s.get(self.pid)['paused'])
        work=video_dispatch.claim(self.s,self.pid)
        self.assertEqual(work['job_id'],job)
        video_dispatch._run(self.s,self.pid,work)
        current=self.job_state(job)
        self.assertEqual(current['state'],'submitted',current['detail'])
        self.assertEqual(len(self.requests),1)
        body=self.requests[0]
        self.assertEqual((body['duration'],body['model'],body['resolution']),(10,'grok-imagine-video-1.5-lite','480p'))
        self.assertIn('拿着吧，算我的。',body['prompt'])
        self.assertTrue(body['image']['url'].startswith('data:image/png;base64,'))
        self.assertTrue(body['generate_audio'])
        self.assertEqual(len(self.s.events(self.pid,'single_run_reservation')),1)
        reservation=json.loads(self.s.events(self.pid,'single_run_reservation')[0]['payload'])
        self.assertEqual(reservation['spec'],dict(model=body['model'],resolution='480p',duration=10,image_count=1))
        self.assertNotIn('pricing',reservation)
        with self.assertRaises(Conflict):executor.submit(self.s,self.pid,job)
        executor.poll(self.s,self.pid,job)
        self.assertEqual(self.job_state(job)['state'],'completed',self.job_state(job)['detail'])
        self.begin(worker.claim_next_continuation(self.s,self.pid))
        self.advance('视频','剪辑',3)
        edit=self.s.start_job(self.pid,{'kind':'edit','request_key':'preview'})
        executor.render_preview(self.s,self.pid,edit)
        self.assertEqual(self.job_state(edit)['state'],'completed',self.job_state(edit)['detail'])
        preview=next(a for a in self.s.get(self.pid)['assets'] if a['kind']=='preview')
        output=self.path/preview['path']
        self.assertGreater(output.stat().st_size,0)
        clips=json.loads(output.with_suffix('.json').read_text())['clips']
        self.assertEqual(len(clips),1)
        self.assertFalse(clips[0]['placeholder'])
        self.assertEqual(clips[0]['duration'],10)
        self.assertEqual(clips[0]['take'],self.job_state(job)['engine_take'])
        self.finish('剪辑','done',preview['id'])
        self.assertEqual(len(self.requests),1)
        state=self.s.get(self.pid)
        self.assertEqual(state['state'],'预览完成')
        self.assertEqual(state['single_run']['used_submissions'],1)
        self.assertEqual(state['single_run']['terminal']['outcome'],'completed')
        self.assertEqual(state['segments'][0]['stage'],'剪辑')
        self.assertIsNone(worker.claim_next_continuation(self.s,self.pid))


class SingleRunSpecTests(unittest.TestCase):
    def setUp(self):
        from test_store import to_video
        from video_flow.store import Store
        sandbox=tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        s=self.store=Store(sandbox.name)
        p=s.create('单次规格',5,'9:16',model='doubao-seedance-2-0-260128',resolution='720p')
        self.pid=pid=p['id']
        production=Path(p['path'])/'production'
        production.mkdir()
        (production/'shots.json').write_text(json.dumps({'shots':[dict(id='S001',seconds=5)]}))
        script=s.save_draft(pid,'剧本')
        s.confirm_script(pid,script,'confirm')
        seg=s.add_segment(pid,dict(position=1,title='段',start=0,end=5))
        shot=s.add_shot(pid,seg,dict(position=1,title='镜',engine_id='S001'))
        to_video(s,pid,seg)
        single_run.configure(s,pid)
        self.request=dict(kind='video',segment_id=seg,shot_id=shot,request_key='one')
        self.job=s.start_job(pid,self.request)
        self.spec=dict(model=p['video_model'],resolution='720p',duration=5,image_count=1)

    def test_invalid_spec_does_not_consume_one_use_gate(self):
        s,p=self.store,self.pid
        with self.assertRaisesRegex(Conflict,'授权规格'):
            s.set_video_settings(p,'grok-imagine-video-1.5-lite','720p')
        for spec in (None,dict(self.spec,image_count=2),dict(self.spec,model='grok-imagine-video-1.5-lite'),
                     dict(self.spec,duration=4),dict(self.spec,resolution='480p')):
            with self.subTest(spec=spec),self.assertRaises(Conflict):
                s.begin_video_submission(p,self.job,require_storyboard=False,single_run_spec=spec)
        self.assertFalse(s.events(p,'single_run_reservation'))
        self.assertFalse(s.events(p,'video_authorization_gate'))
        self.assertEqual(s.job_status(p,self.job)['state'],'queued')

    def test_rejection_and_restart_cannot_restore_used_slot(self):
        s,p=self.store,self.pid
        s.begin_video_submission(p,self.job,require_storyboard=False,single_run_spec=self.spec)
        policy=json.loads(s.events(p,'single_run_policy')[0]['payload'])
        self.assertNotIn('limit',policy)
        reservation=json.loads(s.events(p,'single_run_reservation')[0]['payload'])
        self.assertEqual(reservation,dict(spec=self.spec,job_id=self.job,run_id=policy['run_id']))
        s.video_receipt(p,self.job,'failed',detail='本地预审失败')
        s.recover_after_restart()
        single_run.configure(s,p)
        with self.assertRaisesRegex(Conflict,'单次执行'):
            s.start_job(p,dict(self.request,request_key='again'))
        self.assertEqual(len(s.events(p,'single_run_reservation')),1)
        self.assertEqual(len(s.events(p,'video_submitting')),1)
