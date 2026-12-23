"""Frame binding keeps versions, engine files and asset registration aligned."""
import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow.art_bind import bind,select_candidate,recover_selections
from video_flow.art_plan import create
import video_flow.art_reference  # Load engine helper before per-test plan mocks.
from video_flow.engine import write_atomic
from video_flow.store import Conflict,Store
from video_flow.storyboard_write import recover


class ArtBindTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name)
        self.p=self.store.create('绑定测试',5,'9:16',1);self.pid=self.p['id'];self.path=Path(self.p['path'])
        self.script=self.store.save_draft(self.pid,'剧本');self.store.confirm_script(self.pid,self.script,'confirm')
        self.seg=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        self.shot=self.store.add_shot(self.pid,self.seg,{'position':1,'title':'镜','engine_id':'S001'})
        self.prod=self.path/'production';self.prod.mkdir();(self.prod/'assets').mkdir()
        (self.prod/'project.json').write_text('{}')
        self.file=self.prod/'shots.json';self.file.write_text('{"shots":[{"id":"S001","action":"等待","art_refs":[]}]}')
        (self.prod/'assets.json').write_text('{"items":[{"id":"F001","kind":"frame"}]}')
        self.image=self.prod/'assets'/'fixture.png';self.image.write_bytes(b'fixture')
        self.store.review(self.pid,self.seg,'分镜','pass','测试分镜',version=1,script_id=self.script,require_engine=True)
        self.store.set_stage(self.pid,self.seg,'首帧',1,require_engine=True)
        self.expected=hashlib.sha256(self.file.read_bytes()).hexdigest()
        with patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'}):
            self.plan=create(self.store,self.pid,self.seg,self.shot,2,self.script,'F001','plan-1')['id']
        self.candidate={'id':'candidate-1','file':'assets/fixture.png','sha256':hashlib.sha256(b'fixture').hexdigest(),
                        'fingerprint':'fixture-plan','flow_plan_id':self.plan}
        self.plan_patcher=patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'})
        self.current_plan=self.plan_patcher.start();self.addCleanup(self.plan_patcher.stop)

    def tearDown(self):self.tmp.cleanup()

    def test_managed_frame_selection_is_versioned_and_idempotent(self):
        assets=self.prod/'assets.json';candidate={**self.candidate,'status':'downloaded'}
        assets.write_text(json.dumps({'items':[{'id':'F001','kind':'frame','candidates':[candidate]}]}))
        expected=hashlib.sha256(assets.read_bytes()).hexdigest()
        args=(self.store,self.pid,self.seg,self.shot,2,self.script,'F001',self.plan,candidate['id'],expected,'测试色块','select')
        result=select_candidate(*args)
        self.assertEqual(select_candidate(*args),result)
        current=json.loads(assets.read_text())['items'][0]
        self.assertEqual((current['selected'],current['candidates'][0]['status']),(candidate['id'],'approved'))
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        self.assertEqual(len(self.store.events(self.pid,'art_frame_select')),1)

    def test_managed_frame_selection_recovers_after_write(self):
        assets=self.prod/'assets.json';candidate={**self.candidate,'status':'downloaded'}
        assets.write_text(json.dumps({'items':[{'id':'F001','kind':'frame','candidates':[candidate]}]}))
        expected=hashlib.sha256(assets.read_bytes()).hexdigest()
        def write_then_fail(path,content):
            write_atomic(path,content);raise OSError('simulated interruption')
        with patch('video_flow.art_bind.write_atomic',side_effect=write_then_fail):
            with self.assertRaises(OSError):
                select_candidate(self.store,self.pid,self.seg,self.shot,2,self.script,'F001',self.plan,candidate['id'],expected,'测试色块','interrupted')
        self.assertEqual(self.store.events(self.pid,'art_frame_select')[0]['state'],'pending')
        with patch('video_flow.art_bind._approved',return_value={**self.candidate,'review':'测试色块'}):recover_selections(self.store)
        self.assertEqual(self.store.events(self.pid,'art_frame_select')[0]['state'],'completed')

    def test_managed_frame_selection_rejects_old_version(self):
        assets=self.prod/'assets.json';candidate={**self.candidate,'status':'downloaded'}
        assets.write_text(json.dumps({'items':[{'id':'F001','kind':'frame','candidates':[candidate]}]}))
        with self.assertRaisesRegex(Conflict,'版本已变化'):
            select_candidate(self.store,self.pid,self.seg,self.shot,1,self.script,'F001',self.plan,candidate['id'],hashlib.sha256(assets.read_bytes()).hexdigest(),'测试色块','old')
        self.assertFalse(self.store.events(self.pid,'art_frame_select'))

    def test_cli_frame_selection_uses_service(self):
        import subprocess,sys
        from video_flow.server import Server
        assets=self.prod/'assets.json';candidate={**self.candidate,'status':'downloaded'}
        assets.write_text(json.dumps({'items':[{'id':'F001','kind':'frame','candidates':[candidate]}]}))
        server=Server(('127.0.0.1',0),self.store)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            args=[sys.executable,'-m','video_flow.cli','--port',str(server.server_port),'art-select',self.pid,self.seg,
                  '--shot',self.shot,'--version','2','--script-id',self.script,'--engine-asset','F001','--plan-id',self.plan,
                  '--candidate',candidate['id'],'--expected-sha256',hashlib.sha256(assets.read_bytes()).hexdigest(),
                  '--note','测试夹具','--request-key','cli-select']
            result=subprocess.run(args,check=True,capture_output=True,text=True)
            self.assertEqual(json.loads(result.stdout)['state'],'completed')
        finally:
            server.shutdown();server.server_close();thread.join()

    def test_repeated_plan_is_rechecked_after_pause_or_input_change(self):
        args=(self.store,self.pid,self.seg,self.shot,2,self.script,'F001','plan-1')
        with patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'}):
            self.assertEqual(create(*args)['id'],self.plan)
            self.store.set_paused(self.pid,True)
            with self.assertRaisesRegex(Conflict,'暂停'):create(*args)
            self.store.set_paused(self.pid,False)
        with patch('video_flow.art_plan._plan',return_value={'fingerprint':'changed-plan'}):
            with self.assertRaisesRegex(Conflict,'输入已变化'):create(*args)

    def test_automatic_art_plan_checks_storyboard_even_if_stage_was_advanced_earlier(self):
        import os
        args=(self.store,self.pid,self.seg,self.shot,2,self.script,'F001','automatic-plan')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.art_plan._plan') as plan:
            status=self.store.get(self.pid)
            self.assertIn('需核对',next(s for s in status['segments'] if s['id']==self.seg)['frame_readiness_issue'])
            self.store.snapshot(self.path)
            self.assertIn('首帧前的创作、分镜或逐镜审查需核对',(self.path/'项目状态.md').read_text())
            with self.assertRaisesRegex(Conflict,'创作交接'):
                create(*args)
            plan.assert_not_called()
        self.assertFalse(any(e['kind']=='art_plan' and 'automatic-plan' in e['payload'] for e in self.store.get(self.pid)['events']))

    def test_incomplete_existing_frame_stage_queues_one_local_repair(self):
        import os
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_confirmed'")
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            event=self.store.schedule_frame_readiness(self.pid)
            self.assertTrue(event);self.assertIsNone(self.store.schedule_frame_readiness(self.pid))
            payload=json.loads(self.store.event_by_id(self.pid,event)['payload'])
            self.assertEqual((payload['reason'],payload['segment_ids']),('首帧准备待核对',[self.seg]))
            claim=self.store.claim_rollback(self.pid);self.assertEqual(claim['event_id'],event)
            self.assertFalse(any(e['kind']=='coordination_required' for e in self.store.get(self.pid)['events']))
        from video_flow.worker import start
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1'}), \
             patch('video_flow.engine.prepare',return_value=self.prod), \
             patch('video_flow.engine.environment',return_value={}), \
             patch('video_flow.worker.subprocess.Popen',side_effect=OSError('模拟不启动')):
            start(self.store,self.pid,claim['job_id'])
        spec=json.loads((self.path/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
        self.assertIn('隔离的无费用首帧准备核对演练',spec['prompt'])
        self.assertIn('不得仅凭版本号判断有效或无效',spec['prompt'])
        self.assertIn('用户已授权必要的剧本自主修订',spec['prompt'])
        self.assertIn('不要求先生成视频或完成真实排演',spec['prompt'])
        self.assertIn('不得把文本通过冒充素材通过',spec['prompt'])
        self.assertIn('本次不要回退、写入、创建段落或推进阶段',spec['prompt'])
        self.assertNotIn('请仅对测试项目执行：通过 CLI 创建一个',spec['prompt'])

    def test_frame_readiness_repair_waits_when_video_is_inflight(self):
        import os
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_confirmed'")
            db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,cost,created,updated)
                VALUES('inflight',?,?,'video','unknown',?,2,'0','now','now')""",(self.seg,self.shot,self.script))
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            self.assertIsNone(self.store.schedule_frame_readiness(self.pid))
            self.assertEqual(next(j for j in self.store.get(self.pid)['jobs'] if j['id']=='inflight')['state'],'unknown')

    def test_frame_readiness_repair_is_discarded_when_already_resolved(self):
        import os
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_confirmed'")
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            event=self.store.schedule_frame_readiness(self.pid)
            self.assertTrue(event)
            with patch.object(Store,'require_automatic_storyboard_inputs'),patch.object(Store,'require_downstream_shot_reviews'):
                self.assertIsNone(self.store.claim_rollback(self.pid))
            self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'superseded')

    def test_automatic_art_plan_requires_historical_shot_review_before_segment_review(self):
        import os
        args=(self.store,self.pid,self.seg,self.shot,2,self.script,'F001','review-fence')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch.object(Store,'require_automatic_storyboard_inputs'), \
             patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'}):
            with self.assertRaisesRegex(Conflict,'S001.*逐镜分镜审查'):
                create(*args)
            with self.store.connect(self.path,True) as db:
                project=db.execute('SELECT * FROM project').fetchone()
                shot_hash=Store.storyboard_hash(db,self.path,project,self.seg,self.shot,required=True)
                db.execute("""INSERT INTO reviews(id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created,engine_hash)
                    VALUES('shot-review',?,?,'分镜','pass','fixture',?,1,'now',?)""",(self.seg,self.shot,self.script,shot_hash))
            with self.assertRaisesRegex(Conflict,'S001.*逐镜分镜审查'):
                create(*args)
            with self.store.connect(self.path,True) as db:
                project=db.execute('SELECT * FROM project').fetchone()
                seg_hash=Store.storyboard_hash(db,self.path,project,self.seg,required=True)
                db.execute("""INSERT INTO reviews(id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created,engine_hash)
                    VALUES('segment-review',?,NULL,'分镜','pass','fixture',?,1,'now',?)""",(self.seg,self.script,seg_hash))
            self.assertTrue(create(*args)['id'].startswith('art-plan-'))

    def test_repeated_frame_plan_reports_previously_imported_candidate(self):
        library=self.prod/'assets.json';data=json.loads(library.read_text())
        data['items'][0]['candidates']=[self.candidate];library.write_text(json.dumps(data))
        with patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'}):
            result=create(self.store,self.pid,self.seg,self.shot,2,self.script,'F001','plan-1')
        self.assertEqual(result['existing_candidates'][0]['id'],'candidate-1')
        self.assertEqual(result['existing_candidates'][0]['plan_id'],self.plan)
        self.assertTrue(result['existing_candidates'][0]['file_valid'])
        with patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'}):
            another=create(self.store,self.pid,self.seg,self.shot,2,self.script,'F001','new-request')
        self.assertNotEqual(another['id'],self.plan)
        self.assertEqual(another['existing_candidates'][0]['plan_id'],self.plan)
        self.image.unlink()
        with patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'}):
            result=create(self.store,self.pid,self.seg,self.shot,2,self.script,'F001','plan-1')
        self.assertFalse(result['existing_candidates'][0]['file_valid'])

    def test_frame_plan_exposes_interrupted_art_for_this_segment_only(self):
        job=self.store.start_job(self.pid,{'kind':'art','segment_id':self.seg,'shot_id':self.shot,
            'request_key':'progress:jparent:art'})
        self.store.update_job(self.pid,job,'unknown',detail='所属 Codex 已结束，工作结果待核实')
        other=self.store.add_segment(self.pid,{'position':2,'title':'另一段','start':4,'end':5})
        other_job=self.store.start_job(self.pid,{'kind':'art','segment_id':other,'request_key':'progress:jother:art'})
        self.store.update_job(self.pid,other_job,'unknown',detail='其他段落待核实')
        with patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'}):
            result=create(self.store,self.pid,self.seg,self.shot,2,self.script,'F001','plan-1')
        self.assertEqual([j['job_id'] for j in result['uncertain_art_jobs']],[job])
        self.assertEqual(result['uncertain_art_jobs'][0]['codex_job_id'],'jparent')

    def bind(self,**kwargs):
        args={'version':2,'script_id':self.script,'engine_asset_id':'F001','expected':self.expected,'request_key':'bind-1','plan_id':self.plan};args.update(kwargs)
        return bind(self.store,self.pid,self.seg,self.shot,**args)

    def test_bind_registers_once_and_invalidates_art_review(self):
        self.store.review(self.pid,self.seg,'首帧','pass','旧首帧已审查',version=2,script_id=self.script)
        with patch('video_flow.art_bind._approved',return_value=self.candidate):
            result=self.bind();self.assertEqual(self.bind(),result)
        state=self.store.get(self.pid);self.assertEqual(len(state['assets']),1)
        self.assertEqual(state['assets'][0]['id'],result['asset_id']);self.assertEqual(state['assets'][0]['review'],'uninspected')
        self.assertEqual(state['reviews'][0]['verdict'],'uninspected')
        self.assertEqual(json.loads(self.file.read_text())['shots'][0]['first_frame'],'assets/fixture.png')
        self.assertFalse(state['segments'][0]['storyboard_review_stale'])
        self.store.review(self.pid,self.seg,'首帧','pass','已重审',version=2,script_id=self.script)
        latest=hashlib.sha256(self.file.read_bytes()).hexdigest()
        with patch('video_flow.art_bind._approved',return_value=self.candidate):
            repeated=self.bind(expected=latest,request_key='same-frame')
        self.assertEqual(repeated['asset_id'],result['asset_id']);self.assertEqual(len(self.store.get(self.pid)['assets']),1)
        self.assertEqual(self.store.get(self.pid)['reviews'][0]['verdict'],'pass')

    def test_visual_observation_records_bound_version_without_approval(self):
        from video_flow.visual_observation import observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):bound=self.bind()
        def observer(root,path,sha,**kwargs):
            self.assertEqual(path,'production/assets/fixture.png')
            return {'image_path':path,'sha256':sha,'result':'observation_only',
                    'observations':['测试观察一','测试观察二'],'uncertainties':[]}
        result=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=observer)
        self.assertEqual(result['asset_id'],bound['asset_id'])
        self.assertEqual(result['result'],'observation_only')
        self.assertEqual(self.store.events(self.pid,'visual_observation')[0]['state'],'completed')
        self.assertFalse(any(r['verdict']=='pass' and r['stage']=='首帧' for r in self.store.get(self.pid)['reviews']))
        previous=result['id']
        newer=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=observer)['id']
        with self.store.connect(self.path,True) as db:
            for i in range(45):self.store.event(db,'test_activity',{'index':i},'completed')
        visible=self.store.get(self.pid)['visual_observations']
        self.assertEqual([x['id'] for x in visible],[newer,previous])
        self.assertEqual((visible[0]['shot_id'],visible[0]['observations']),(self.shot,['测试观察一','测试观察二']))

    def test_observation_image_endpoint_serves_only_recorded_unchanged_bytes(self):
        import io
        from types import SimpleNamespace
        from video_flow.server import Handler
        from video_flow.visual_observation import observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        record=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=fake)
        handler=Handler.__new__(Handler);handler.command='GET'
        handler.path=f'/api/projects/{self.pid}/visual-observations/{record["id"]}/image'
        handler.server=SimpleNamespace(store=self.store);handler.wfile=io.BytesIO()
        handler.send_response=lambda status:None;handler.send_header=lambda *args:None;handler.end_headers=lambda:None
        handler.dispatch();self.assertEqual(handler.wfile.getvalue(),b'fixture')
        self.image.write_bytes(b'changed')
        with self.assertRaisesRegex(Conflict,'图片已变化'):handler.dispatch()
        with self.store.connect(self.path,True) as db:
            raw=db.execute('SELECT payload FROM events WHERE id=?',(record['id'],)).fetchone()['payload']
            payload=json.loads(raw);payload['image_path']='../outside.png'
            db.execute('UPDATE events SET payload=? WHERE id=?',(json.dumps(payload),record['id']))
        with self.assertRaises(FileNotFoundError):handler.dispatch()

    def test_observation_check_reports_changed_image_and_historical_version(self):
        from types import SimpleNamespace
        from video_flow.server import Handler
        from video_flow.visual_observation import observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        record=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=fake)
        handler=Handler.__new__(Handler);handler.command='GET';handler.server=SimpleNamespace(store=self.store)
        handler.path=f'/api/projects/{self.pid}/visual-observations/{record["id"]}/check'
        handler.reply=lambda status,body:(status,body)
        self.assertEqual(handler.dispatch(),(200,{'current_version':True,'inputs_match':True,'binding_state':'matched'}))
        self.image.write_bytes(b'changed')
        self.assertEqual(handler.dispatch(),(200,{'current_version':True,'inputs_match':False,'binding_state':'unavailable'}))
        self.image.write_bytes(b'fixture');self.store.rollback(self.pid,self.seg,'分镜',2)
        self.assertFalse(handler.dispatch()[1]['current_version'])

    def test_observation_check_distinguishes_rebound_frame(self):
        from types import SimpleNamespace
        from video_flow.server import Handler
        from video_flow.visual_observation import observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        record=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=fake)
        other=self.prod/'assets'/'other.png';other.write_bytes(b'other')
        candidate={**self.candidate,'id':'candidate-2','file':'assets/other.png','sha256':hashlib.sha256(b'other').hexdigest()}
        latest=hashlib.sha256(self.file.read_bytes()).hexdigest()
        with patch('video_flow.art_bind._approved',return_value=candidate):
            self.bind(expected=latest,request_key='bind-other')
        handler=Handler.__new__(Handler);handler.command='GET';handler.server=SimpleNamespace(store=self.store)
        handler.path=f'/api/projects/{self.pid}/visual-observations/{record["id"]}/check'
        handler.reply=lambda status,body:(status,body)
        status,body=handler.dispatch()
        self.assertEqual(status,200)
        self.assertTrue(body['current_version'])
        self.assertEqual(body['binding_state'],'different')

    def test_unaffected_old_segment_observation_follows_current_project(self):
        import os
        from types import SimpleNamespace
        from video_flow.server import Handler
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        new=self.store.save_draft(self.pid,'新版中其他段落改变')
        self.store.confirm_script(self.pid,new,'confirm-new')
        self.store.apply_script_impact(self.pid,new,[],'此段及相邻接切未改变')
        # This fixture exercises the post-sync state; it does not test script sync.
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_sync_pending' AND state='pending'")
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            request=request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'unaffected',launch=tasks.append)
            tasks[0]()
        self.assertEqual(self.store.event_by_id(self.pid,request['id'])['state'],'completed')
        observation=self.store.get(self.pid)['visual_observations'][0]
        handler=Handler.__new__(Handler);handler.command='GET';handler.server=SimpleNamespace(store=self.store)
        handler.path=f'/api/projects/{self.pid}/visual-observations/{observation["id"]}/check'
        handler.reply=lambda status,body:(status,body)
        self.assertEqual(handler.dispatch(),(200,{'current_version':True,'inputs_match':True,'binding_state':'matched'}))
        pending=[e for e in self.store.events(self.pid,'local_continuation','pending')
                 if json.loads(e['payload']).get('reason')=='首帧观察已完成']
        self.assertEqual(len(pending),1);self.assertEqual(json.loads(pending[0]['payload'])['script_id'],new)
        self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],pending[0]['id'])

    def test_visual_observation_reports_changed_or_unreadable_context(self):
        from video_flow.visual_observation import observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=fake)
        def state():return self.store.get(self.pid)['visual_observations'][0]['context_state']
        self.assertEqual(state(),'matched')
        config=self.prod/'project.json';old=config.read_text();config.write_text('{"style":"changed"}')
        self.assertEqual(state(),'changed')
        config.write_text(old);self.file.unlink()
        self.assertEqual(state(),'unknown')

    def test_visual_observation_rejects_changed_bound_frame(self):
        from video_flow.visual_observation import observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def observer(root,path,sha,**kwargs):
            self.image.write_bytes(b'changed')
            return {'image_path':path,'sha256':sha,'result':'observation_only',
                    'observations':['测试观察一','测试观察二'],'uncertainties':[]}
        with self.assertRaises(Conflict):
            observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=observer)
        self.assertEqual(self.store.events(self.pid,'visual_observation'),[])

    def test_visual_observation_rejects_rollback_during_observation(self):
        from video_flow.visual_observation import observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def observer(root,path,sha,**kwargs):
            self.store.rollback(self.pid,self.seg,'分镜',2)
            return {'image_path':path,'sha256':sha,'result':'observation_only',
                    'observations':['测试观察一','测试观察二'],'uncertainties':[]}
        with self.assertRaises(Conflict):
            observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=observer)
        self.assertEqual(self.store.events(self.pid,'visual_observation'),[])

    def test_visual_observation_captures_accepted_references_and_fences_changes(self):
        from video_flow.visual_observation import observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        ref_file=self.prod/'assets'/'character.png';ref_file.write_bytes(b'character')
        ref_sha=hashlib.sha256(b'character').hexdigest()
        ref={'asset_id':'C001','candidate_id':'c1','file':str(ref_file),'sha256':ref_sha}
        library={'items':[{'id':'F001','kind':'frame','references':['C001']},
                          {'id':'C001','kind':'character','selected':'c1',
                           'candidates':[{'id':'c1','file':'assets/character.png','sha256':ref_sha,'status':'approved'}]}]}
        (self.prod/'assets.json').write_text(json.dumps(library))
        with self.store.connect(self.path,True) as db:
            row=db.execute('SELECT payload FROM events WHERE id=?',(self.plan,)).fetchone()
            payload=json.loads(row['payload']);payload['plan']['references']=[ref]
            db.execute('UPDATE events SET payload=? WHERE id=?',(json.dumps(payload),self.plan))
            self.store.event(db,'art_reference',{'engine_asset_id':'C001','script_id':self.script,
                             'candidate_id':'c1','asset_sha256':ref_sha},'completed')
        self.current_plan.return_value={'fingerprint':'fixture-plan','references':[ref]}
        def fake(root,path,sha,*,references,**kwargs):
            self.assertEqual(references[0]['image_path'],'production/assets/character.png')
            return {'image_path':path,'sha256':sha,'result':'observation_only',
                    'observations':['观察一','观察二'],'uncertainties':[]}
        result=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=fake)
        self.assertEqual(result['references'][0]['sha256'],ref_sha)
        def changed(root,path,sha,*,references,**kwargs):
            ref_file.write_bytes(b'changed')
            return fake(root,path,sha,references=references)
        with self.assertRaisesRegex(Conflict,'参考图'):
            observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=changed)
        self.assertEqual(len(self.store.events(self.pid,'visual_observation')),1)

    def test_candidate_observation_before_approval_and_binding(self):
        from video_flow.visual_observation import observe_bound_frame,request_observation
        candidate={**self.candidate,'status':'downloaded'}
        library={'items':[{'id':'F001','kind':'frame','candidates':[candidate]}]}
        (self.prod/'assets.json').write_text(json.dumps(library))
        selection={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':self.plan}
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only',
                    'observations':['候选画面一','候选画面二'],'uncertainties':[]}
        result=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,candidate=selection,observer=fake)
        self.assertEqual(result['candidate'],selection)
        library['items'][0]['candidates'].append({'id':'other','status':'downloaded'})
        (self.prod/'assets.json').write_text(json.dumps(library))
        observation=next(x for x in self.store.get(self.pid)['visual_observations'] if x['id']==result['id'])
        self.assertEqual(observation['context_state'],'matched')
        library['items'][0]['description']='changed';(self.prod/'assets.json').write_text(json.dumps(library))
        observation=next(x for x in self.store.get(self.pid)['visual_observations'] if x['id']==result['id'])
        self.assertEqual(observation['context_state'],'changed')
        del library['items'][0]['description'];(self.prod/'assets.json').write_text(json.dumps(library))
        self.assertNotIn('first_frame',json.loads(self.file.read_text())['shots'][0])
        self.assertEqual(json.loads((self.prod/'assets.json').read_text())['items'][0]['candidates'][0]['status'],'downloaded')
        tasks=[];request=request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'candidate-request',candidate=selection,launch=tasks.append)
        self.assertEqual(request['state'],'running');self.assertEqual(len(tasks),1)
        with self.assertRaises(Conflict):
            request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'other',candidate={**selection,'plan_id':'wrong'},launch=tasks.append)

    def test_candidate_observation_rejects_candidate_changed_mid_run(self):
        from video_flow.visual_observation import observe_bound_frame
        candidate={**self.candidate,'status':'downloaded'}
        (self.prod/'assets.json').write_text(json.dumps({'items':[{'id':'F001','kind':'frame','candidates':[candidate]}]}))
        selection={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':self.plan}
        def changed(root,path,sha,**kwargs):
            self.image.write_bytes(b'changed')
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        with self.assertRaises(Conflict):
            observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,candidate=selection,observer=changed)
        self.assertFalse(self.store.events(self.pid,'visual_observation'))

    def test_candidate_observation_remains_current_after_approval_and_binding_metadata(self):
        from video_flow.visual_observation import observe_bound_frame,observation_inputs_current
        candidate={**self.candidate,'status':'downloaded'}
        library={'items':[{'id':'F001','kind':'frame','candidates':[candidate]}]}
        file=self.prod/'assets.json';file.write_text(json.dumps(library))
        selection={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':self.plan}
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        result=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,candidate=selection,observer=fake)
        candidate.update(status='approved',review='检查记录');library['items'][0]['selected']='candidate-1';file.write_text(json.dumps(library))
        board=json.loads(self.file.read_text());board['shots'][0].update(first_frame='assets/fixture.png',frame_history=[],
            selected_take=None,art_refs=['F001']);self.file.write_text(json.dumps(board))
        record=next(o for o in self.store.get(self.pid)['visual_observations'] if o['id']==result['id'])
        self.assertEqual(record['context_state'],'matched')
        self.assertTrue(observation_inputs_current(self.path,self.prod,record))
        board['shots'][0]['art_refs'].append('C001');self.file.write_text(json.dumps(board))
        record=next(o for o in self.store.get(self.pid)['visual_observations'] if o['id']==result['id'])
        self.assertEqual(record['context_state'],'changed')
        self.assertFalse(observation_inputs_current(self.path,self.prod,record))

    def test_candidate_observation_preserves_structured_checks_without_approval(self):
        from video_flow.visual_observation import observe_bound_frame
        candidate={**self.candidate,'status':'downloaded'}
        (self.prod/'assets.json').write_text(json.dumps({'items':[{'id':'F001','kind':'frame','candidates':[candidate]}]}))
        selection={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':self.plan}
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[],
                    'checks':[{'name':'shot_match','status':'issue','evidence':'画面与设定不符'}]}
        result=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,candidate=selection,observer=fake)
        record=next(x for x in self.store.get(self.pid)['visual_observations'] if x['id']==result['id'])
        self.assertEqual(record['checks'][0]['status'],'issue')
        self.assertFalse(any(r['stage']=='首帧' and r['verdict']=='pass' for r in self.store.get(self.pid)['reviews']))

    def test_unrelated_candidate_does_not_repeat_existing_observation(self):
        from video_flow.visual_observation import observe_bound_frame,request_observation
        candidate={**self.candidate,'status':'downloaded'}
        library={'items':[{'id':'F001','kind':'frame','candidates':[candidate]}]}
        file=self.prod/'assets.json';file.write_text(json.dumps(library))
        selection={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':self.plan}
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        tasks=[];args=(self.store,self.pid,self.seg,self.shot,2,self.script)
        with patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            first=request_observation(*args,'original',candidate=selection,launch=tasks.append);tasks[0]()
            library['items'][0]['candidates'].append({'id':'unrelated','status':'downloaded'})
            file.write_text(json.dumps(library))
            reused=request_observation(*args,'another-key',candidate=selection,launch=tasks.append)
            self.assertEqual(reused['id'],first['id']);self.assertTrue(reused['reused'])
            self.assertEqual(len(tasks),1)

    def test_observation_finishing_during_pause_keeps_result_for_resume(self):
        from video_flow.visual_observation import observe_bound_frame,request_observation
        import os
        (self.prod/'assets.json').write_text(json.dumps({'items':[{'id':'F001','kind':'frame',
            'candidates':[{**self.candidate,'status':'downloaded'}]}]}))
        selection={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':self.plan}
        def fake(root,path,sha,**kwargs):
            self.store.set_paused(self.pid,True)
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            request=request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'pause-observation',candidate=selection,launch=tasks.append)
            tasks[0]()
            self.assertEqual(self.store.event_by_id(self.pid,request['id'])['state'],'completed')
            followups=[e for e in self.store.events(self.pid,'local_continuation','pending') if '首帧观察已完成' in e['payload']]
            self.assertEqual(len(followups),1)
            self.assertIsNone(self.store.claim_rollback(self.pid))
            self.store.set_paused(self.pid,False)
            self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],followups[0]['id'])

    def test_unrelated_candidate_added_during_observation_keeps_result(self):
        from video_flow.visual_observation import observe_bound_frame
        candidate={**self.candidate,'status':'downloaded'}
        library={'items':[{'id':'F001','kind':'frame','candidates':[candidate]}]}
        file=self.prod/'assets.json';file.write_text(json.dumps(library))
        selection={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':self.plan}
        def fake(root,path,sha,**kwargs):
            library['items'][0]['candidates'].append({'id':'another','status':'downloaded'})
            file.write_text(json.dumps(library))
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        result=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,candidate=selection,observer=fake)
        self.assertEqual(result['result'],'observation_only')
        self.assertEqual(next(x for x in self.store.get(self.pid)['visual_observations'] if x['id']==result['id'])['context_state'],'matched')

    def test_related_candidate_changed_during_observation_rejects_result(self):
        from video_flow.visual_observation import observe_bound_frame
        candidate={**self.candidate,'status':'downloaded'}
        library={'items':[{'id':'F001','kind':'frame','candidates':[candidate]}]}
        file=self.prod/'assets.json';file.write_text(json.dumps(library))
        selection={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':self.plan}
        def fake(root,path,sha,**kwargs):
            library['items'][0]['candidates'][0]['status']='approved';file.write_text(json.dumps(library))
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        with self.assertRaisesRegex(Conflict,'观察期间'):
            observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,candidate=selection,observer=fake)
        self.assertFalse(self.store.events(self.pid,'visual_observation'))

    def test_visual_request_is_durable_and_never_relaunched_by_duplicate(self):
        from video_flow.visual_observation import request_observation
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        tasks=[]
        args=(self.store,self.pid,self.seg,self.shot,2,self.script,'request-1')
        first=request_observation(*args,launch=tasks.append)
        self.assertEqual(first['state'],'running');self.assertEqual(len(tasks),1)
        self.assertEqual(request_observation(*args,launch=tasks.append),first)
        self.assertEqual(len(tasks),1)
        with self.assertRaisesRegex(Conflict,'已有观察任务'):
            request_observation(*args[:-1],'request-2',launch=tasks.append)
        with self.assertRaisesRegex(Conflict,'其他观察任务'):
            request_observation(self.store,self.pid,self.seg,'different-shot',2,self.script,'request-1',launch=tasks.append)
        from video_flow.visual_observation import observe_bound_frame
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        def actual(*args,**kwargs):return observe_bound_frame(*args,**kwargs,observer=fake)
        with patch('video_flow.visual_observation.observe_bound_frame',side_effect=actual) as run:
            tasks[0]()
            self.assertEqual(run.call_args.kwargs['expected']['sha256'],self.candidate['sha256'])
        event=self.store.event_by_id(self.pid,first['id'])
        self.assertEqual(event['state'],'completed')
        receipt=self.store.event_by_id(self.pid,json.loads(event['payload'])['observation_id'])
        self.assertEqual(json.loads(receipt['payload'])['request_id'],first['id'])
        self.assertEqual(request_observation(*args,launch=tasks.append)['state'],'completed')
        alias=request_observation(*args[:-1],'new-key',launch=tasks.append)
        self.assertEqual(alias,{'id':first['id'],'state':'completed','reused':True})
        self.assertEqual(request_observation(*args[:-1],'new-key',launch=tasks.append),alias)
        with self.assertRaisesRegex(Conflict,'其他观察任务'):
            request_observation(self.store,self.pid,self.seg,'other-shot',2,self.script,'new-key',launch=tasks.append)
        self.assertEqual(len(tasks),1)
        with self.store.connect(self.path,True) as db:
            db.execute('UPDATE events SET payload=? WHERE id=?',('{"request_id":"wrong"}',receipt['id']))
        with self.assertRaisesRegex(Conflict,'结果记录需核实'):
            request_observation(*args[:-1],'after-corruption',launch=tasks.append)
        self.assertEqual(len(tasks),1)

    def test_visual_request_failure_is_recorded_without_provider_details(self):
        from video_flow.visual_observation import request_observation
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        tasks=[];args=(self.store,self.pid,self.seg,self.shot,2,self.script,'request-1')
        result=request_observation(*args,launch=tasks.append)
        with patch('video_flow.visual_observation.observe_bound_frame',side_effect=ValueError('secret provider detail')):tasks[0]()
        event=self.store.event_by_id(self.pid,result['id'])
        self.assertEqual(event['state'],'failed');self.assertNotIn('secret',event['error'])
        self.assertEqual(request_observation(*args,launch=tasks.append)['state'],'failed')
        self.assertEqual(len(tasks),1)
        with self.store.connect(self.path,True) as db:
            for i in range(45):self.store.event(db,'test_activity',{'index':i},'completed')
        self.assertEqual(self.store.get(self.pid)['visual_requests'][0]['state'],'failed')
        self.assertIn('图片观察｜失败，需要排查',(self.path/'项目状态.md').read_text())

    def test_observation_launcher_error_preserves_late_completion_and_deduplicates(self):
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        pending=[]
        def launch(work):
            pending.append(work)
            raise RuntimeError('launcher outcome unknown')
        result=request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'launch-error',launch=launch)
        self.assertEqual(result['state'],'unknown')
        self.assertEqual(self.store.event_by_id(self.pid,result['id'])['state'],'unknown')
        with self.assertRaisesRegex(Conflict,'结果待核实'):
            request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'another',launch=launch)
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        with patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            pending.pop()()
        self.assertEqual(self.store.event_by_id(self.pid,result['id'])['state'],'completed')
        self.assertEqual(len(self.store.get(self.pid)['visual_observations']),1)

    def test_observation_launcher_error_preserves_late_failure(self):
        from video_flow.visual_observation import request_observation
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        pending=[]
        def launch(work):
            pending.append(work)
            raise RuntimeError('launcher outcome unknown')
        result=request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'launch-failure',launch=launch)
        with patch('video_flow.visual_observation.observe_bound_frame',side_effect=ValueError('无法启动图片观察程序')):
            pending.pop()()
        self.assertEqual(self.store.event_by_id(self.pid,result['id'])['state'],'failed')

    def test_launcher_exception_does_not_overwrite_already_finished_observation(self):
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        def launch(work):
            work()
            raise RuntimeError('late launcher error')
        with patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            result=request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'already-finished',launch=launch)
        self.assertEqual(result['state'],'completed')
        self.assertEqual(self.store.event_by_id(self.pid,result['id'])['state'],'completed')

    def test_visual_failure_queues_one_local_diagnostic_and_updates_latest(self):
        import os
        from video_flow.visual_observation import request_observation
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        tasks=[];results=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=ValueError('无法启动图片观察程序')):
            for key in ('failure-1','failure-2'):
                results.append(request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,key,launch=tasks.append))
                tasks[-1]()
        events=[e for e in self.store.events(self.pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='图片观察失败']
        self.assertEqual(len(events),1)
        self.assertEqual(json.loads(events[0]['payload'])['failed_visual_request_id'],results[-1]['id'])
        self.assertEqual(self.store.get(self.pid)['visual_requests'][0]['error'],'无法启动图片观察程序')
        claim=self.store.claim_rollback(self.pid)
        self.assertEqual(claim['event_id'],events[0]['id'])
        from video_flow.worker import start
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1'}), \
             patch('video_flow.engine.prepare',return_value=self.prod), \
             patch('video_flow.engine.environment',return_value={}), \
             patch('video_flow.worker.subprocess.Popen',side_effect=OSError('simulated no launch')):
            start(self.store,self.pid,claim['job_id'])
        spec=json.loads((self.path/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
        self.assertIn(results[-1]['id'],spec['prompt'])
        self.assertIn('结果不明不得重复启动',spec['prompt'])
        self.assertIn('visual-retry-<原失败任务ID>',spec['prompt'])
        self.assertIn('不得通过更换 request-key 无限重试',spec['prompt'])
        self.assertIn('图片观察失败恢复演练',spec['prompt'])
        self.assertNotIn('请仅对测试项目执行：通过 CLI 创建一个',spec['prompt'])
        self.assertIn('不得把观察冒充审查通过',spec['prompt'])
        self.assertFalse(any(j['kind'] in ('video','video_retake') for j in self.store.get(self.pid)['jobs']))

    def test_observation_failure_followup_is_discarded_after_new_success(self):
        import os
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            with patch('video_flow.visual_observation.observe_bound_frame',side_effect=ValueError('无法启动图片观察程序')):
                request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'fail',launch=tasks.append);tasks[-1]()
            pending=[e for e in self.store.events(self.pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='图片观察失败'][0]
            def fake(root,path,sha,**kwargs):
                return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
            with patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
                request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'success',launch=tasks.append);tasks[-1]()
        ready = self.store.next_local_event_id(self.pid)
        claim = self.store.claim_rollback(self.pid)
        self.assertEqual(claim['event_id'], ready)
        payload = json.loads(self.store.event_by_id(self.pid,ready)['payload'])
        self.assertEqual(payload['reason'],'首帧观察已完成')
        self.assertTrue(payload['observation_ids'])
        self.assertEqual(self.store.event_by_id(self.pid,pending['id'])['state'],'superseded')
        self.assertEqual(self.store.get(self.pid)['visual_requests'][0]['state'],'completed')

    def test_fixed_environment_retry_uses_one_request_and_clears_failure(self):
        import os
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        tasks=[];args=(self.store,self.pid,self.seg,self.shot,2,self.script)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            with patch('video_flow.visual_observation.observe_bound_frame',side_effect=ValueError('无法启动图片观察程序')):
                failed=request_observation(*args,'first',launch=tasks.append);tasks.pop()()
            def fake(root,path,sha,**kwargs):
                return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
            key='visual-retry-'+failed['id']
            with patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
                retry=request_observation(*args,key,launch=tasks.append)
                self.assertEqual(request_observation(*args,key,launch=tasks.append)['id'],retry['id'])
                self.assertEqual(len(tasks),1);tasks.pop()()
                self.assertEqual(request_observation(*args,key,launch=tasks.append)['state'],'completed')
            self.assertEqual(len(tasks),0)
            self.assertEqual(self.store.event_by_id(self.pid,failed['id'])['state'],'failed')
            self.assertEqual(self.store.event_by_id(self.pid,retry['id'])['state'],'completed')
            self.assertFalse(any(j['kind'] in ('video','video_retake') for j in self.store.get(self.pid)['jobs']))

    def test_repeated_visual_failure_after_diagnostic_is_visible_once(self):
        import os
        from video_flow.visual_observation import request_observation
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=ValueError('无法启动图片观察程序')):
            request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'failure-first',launch=tasks.append);tasks[-1]()
            claim=self.store.claim_rollback(self.pid)
            self.store.update_job(self.pid,claim['job_id'],'completed',detail='模拟排查结束')
            for key in ('failure-again','failure-third'):
                request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,key,launch=tasks.append);tasks[-1]()
        alerts=[e for e in self.store.events(self.pid,'coordination_required') if '图片观察相同输入再次失败' in e['payload']]
        self.assertEqual(len(alerts),1)
        self.assertEqual(alerts[0]['state'],'pending')
        self.assertIn('图片观察重复失败，需核对',(self.path/'项目状态.md').read_text())
        self.assertFalse([e for e in self.store.events(self.pid,'local_continuation','pending')
                          if json.loads(e['payload']).get('reason')=='图片观察失败'])

    def test_success_supersedes_old_repeated_failure_even_if_delivery_was_inflight(self):
        import os
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            with patch('video_flow.visual_observation.observe_bound_frame',side_effect=ValueError('无法启动图片观察程序')):
                request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'first-fail',launch=tasks.append);tasks[-1]()
                claim=self.store.claim_rollback(self.pid);self.store.update_job(self.pid,claim['job_id'],'completed')
                request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'repeat-fail',launch=tasks.append);tasks[-1]()
            alert=next(e for e in self.store.events(self.pid,'coordination_required') if '图片观察相同输入再次失败' in e['payload'])
            self.assertTrue(self.store.begin_handoff_delivery(self.pid,alert['id']))
            def fake(root,path,sha,**kwargs):
                return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['画面一','画面二'],'uncertainties':[]}
            with patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
                request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'later-success',launch=tasks.append);tasks[-1]()
            self.assertEqual(self.store.event_by_id(self.pid,alert['id'])['state'],'superseded')
            self.store.handoff_state(self.pid,alert['id'],'accepted')
            self.assertEqual(self.store.event_by_id(self.pid,alert['id'])['state'],'superseded')

    def test_visual_timeout_remains_unknown_and_blocks_duplicate(self):
        from video_flow.visual_observation import request_observation,ObservationUnknown
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        tasks=[];args=(self.store,self.pid,self.seg,self.shot,2,self.script,'timeout-request')
        request=request_observation(*args,launch=tasks.append)
        snapshot=(self.path/'项目状态.md').read_text()
        self.assertIn('段落 1 / S001｜图片观察｜进行中',snapshot)
        with patch('video_flow.visual_observation.observe_bound_frame',side_effect=ObservationUnknown('timeout')):tasks[0]()
        self.assertEqual(self.store.event_by_id(self.pid,request['id'])['state'],'unknown')
        self.assertEqual(self.store.event_by_id(self.pid,'observation-check-'+request['id'])['state'],'pending')
        self.assertIn('段落 1 / S001｜图片观察｜结果待核实，不自动重复',(self.path/'项目状态.md').read_text())
        self.assertEqual(request_observation(*args,launch=tasks.append)['state'],'unknown')
        with self.assertRaisesRegex(Conflict,'已有观察任务'):
            request_observation(*args[:-1],'another-key',launch=tasks.append)
        self.assertEqual(len(tasks),1)

    def test_unknown_candidate_does_not_hide_or_block_distinct_candidate(self):
        from video_flow.visual_observation import request_observation,observe_bound_frame,ObservationUnknown
        second_file=self.prod/'assets'/'second.png';second_file.write_bytes(b'second')
        first={**self.candidate,'status':'downloaded'}
        second={**self.candidate,'id':'candidate-2','file':'assets/second.png',
                'sha256':hashlib.sha256(b'second').hexdigest(),'status':'downloaded'}
        (self.prod/'assets.json').write_text(json.dumps({'items':[{'id':'F001','kind':'frame','candidates':[first,second]}]}))
        a={'engine_asset_id':'F001','candidate_id':'candidate-1','plan_id':self.plan}
        b={'engine_asset_id':'F001','candidate_id':'candidate-2','plan_id':self.plan}
        tasks=[];args=(self.store,self.pid,self.seg,self.shot,2,self.script)
        old=request_observation(*args,'unknown-a',candidate=a,launch=tasks.append)
        with patch('video_flow.visual_observation.observe_bound_frame',side_effect=ObservationUnknown('timeout')):tasks.pop(0)()
        with self.assertRaisesRegex(Conflict,'已有观察任务'):
            request_observation(*args,'duplicate-a',candidate=a,launch=tasks.append)
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        request_observation(*args,'independent-b',candidate=b,launch=tasks.append)
        with patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            tasks.pop(0)()
        self.assertEqual(self.store.event_by_id(self.pid,old['id'])['state'],'unknown')
        requests=self.store.get(self.pid)['visual_requests']
        self.assertTrue(any(x['request']['candidate']==a and x['state']=='unknown' for x in requests))
        self.assertTrue(any(x['request']['candidate']==b and x['state']=='completed' for x in requests))
        self.assertIn('结果待核实，不自动重复',(self.path/'项目状态.md').read_text())

    def test_visual_request_restart_marks_unknown_without_replay(self):
        from video_flow.visual_observation import request_observation
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        tasks=[];args=(self.store,self.pid,self.seg,self.shot,2,self.script,'restart-request')
        result=request_observation(*args,launch=tasks.append)
        self.store.recover_after_restart()
        event=self.store.event_by_id(self.pid,result['id'])
        self.assertEqual(event['state'],'unknown')
        self.assertIn('待核实',event['error'])
        self.assertEqual(request_observation(*args,launch=tasks.append)['state'],'unknown')
        with self.assertRaisesRegex(Conflict,'已有观察任务'):
            request_observation(*args[:-1],'new-key',launch=tasks.append)
        self.assertEqual(len(tasks),1)
        self.assertTrue(any(e['id']==result['id'] for e in self.store.get(self.pid)['events']))
        with patch('video_flow.visual_observation.observe_bound_frame',return_value={'id':'late-observation'}):tasks[0]()
        self.assertEqual(self.store.event_by_id(self.pid,result['id'])['state'],'unknown')

    def test_late_visual_receipt_recovers_unknown_request_atomically(self):
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        tasks=[];args=(self.store,self.pid,self.seg,self.shot,2,self.script,'late-request')
        result=request_observation(*args,launch=tasks.append);self.store.recover_after_restart()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        def actual(*args,**kwargs):return observe_bound_frame(*args,**kwargs,observer=fake)
        with patch('video_flow.visual_observation.observe_bound_frame',side_effect=actual):tasks[0]()
        event=self.store.event_by_id(self.pid,result['id'])
        self.assertEqual(event['state'],'completed')
        self.assertEqual(self.store.event_by_id(self.pid,'observation-check-'+result['id'])['state'],'superseded')
        self.assertEqual(self.store.event_by_id(self.pid,json.loads(event['payload'])['observation_id'])['state'],'completed')
        self.assertEqual(len(tasks),1)

    def test_visual_observation_queues_one_local_followup_without_bot(self):
        import os
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        def actual(*args,**kwargs):return observe_bound_frame(*args,**kwargs,observer=fake)
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=actual):
            for key in ('first-visual','second-visual'):
                if key=='second-visual':
                    library=self.prod/'assets.json';library.write_text(library.read_text()+'\n')
                request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,key,launch=tasks.append)
                tasks[-1]()
        continuations=[e for e in self.store.events(self.pid,'local_continuation','pending')
                       if json.loads(e['payload']).get('reason')=='首帧观察已完成']
        self.assertEqual(len(continuations),1)
        payload=json.loads(continuations[0]['payload'])
        self.assertEqual(payload['segment_ids'],[self.seg]);self.assertEqual(len(payload['observation_ids']),2)
        self.assertEqual(len(tasks),2)
        self.assertFalse(any(j['kind'] in ('video','video_retake') for j in self.store.get(self.pid)['jobs']))
        with self.store.connect(self.path,True) as db:
            db.execute("INSERT INTO jobs(id,kind,state,script_id,cost,created,updated,request_key) VALUES('active-codex','codex','running',?,'0','now','now','active')",(self.script,))
        self.assertIsNone(self.store.claim_rollback(self.pid))
        with self.store.connect(self.path,True) as db:db.execute("UPDATE jobs SET state='completed' WHERE id='active-codex'")
        claim=self.store.claim_rollback(self.pid)
        self.assertEqual(claim['event_id'],continuations[0]['id'])
        from video_flow.worker import start
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1','VIDEO_FLOW_SIMULATION_VISUAL_REUSE':'1'}), \
             patch('video_flow.engine.prepare',return_value=self.prod), \
             patch('video_flow.engine.environment',return_value={}), \
             patch('video_flow.worker.subprocess.Popen',side_effect=OSError('simulated no launch')):
            start(self.store,self.pid,claim['job_id'])
        spec=json.loads((self.path/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
        first, second = payload['observation_ids']
        self.assertNotIn(first, spec['prompt'])
        self.assertIn(second, spec['prompt'])
        self.assertEqual(self.store.event_by_id(self.pid,first)['state'],'completed')
        self.assertIsNone(self.store.event_by_id(self.pid,'visual-stale-'+first))
        for phrase in ('多余肢体','记录 fail','先检查可复用的历史候选','再对新候选发起观察并复查','不得冒充亲自看过'):
            self.assertIn(phrase,spec['prompt'])
        self.assertIn('不能把某一候选的问题当作全部候选失败',spec['prompt'])
        self.assertIn('其他候选尚可复核或有可能适用',spec['prompt'])
        self.assertIn('关键角色一致性或必要服装状态待核实时',spec['prompt'])
        self.assertIn('无法提出不同且有依据的修正',spec['prompt'])
        self.assertIn('这是隔离的无费用观察问题接续演练',spec['prompt'])
        self.assertIn('说明可先核对较好候选',spec['prompt'])

    def test_continuation_attaches_verified_image_and_cleans_on_launch_failure(self):
        import os
        from video_flow.visual_observation import request_observation,observe_bound_frame
        from video_flow.worker import start
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'attach',launch=tasks.append);tasks[0]()
        claim=self.store.claim_rollback(self.pid)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1','VIDEO_FLOW_SIMULATION_ATTACH_OBSERVATION':'1'}), \
             patch('video_flow.engine.prepare',return_value=self.prod),patch('video_flow.engine.environment',return_value={}), \
             patch('video_flow.worker.subprocess.Popen',side_effect=OSError('no launch')):
            start(self.store,self.pid,claim['job_id'])
        spec=json.loads((self.path/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
        self.assertIn('--image',spec['command'])
        self.assertIn('本会话附图映射',spec['prompt'])
        self.assertFalse(Path(spec['visual_attachment_dir']).exists())
        self.assertEqual(self.image.read_bytes(),b'fixture')

    def test_continuation_maps_every_image_in_a_batch(self):
        import os
        from video_flow.visual_observation import observe_bound_frame
        from video_flow.worker import start
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        a=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=fake)
        b=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=fake)
        with self.store.connect(self.path,True) as db:
            self.store.event(db,'local_continuation',{'project_id':self.pid,'script_id':self.script,
                'reason':'首帧观察已完成','segment_ids':[self.seg],'observation_ids':[a['id'],b['id']]},'pending','two-observations')
        claim=self.store.claim_rollback(self.pid)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1','VIDEO_FLOW_SIMULATION_ATTACH_OBSERVATION':'1'}), \
             patch('video_flow.engine.prepare',return_value=self.prod),patch('video_flow.engine.environment',return_value={}), \
             patch('video_flow.worker.subprocess.Popen',side_effect=OSError('no launch')):
            start(self.store,self.pid,claim['job_id'])
        spec=json.loads((self.path/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
        index=spec['command'].index('--image')
        self.assertEqual(len(spec['command'][index+1:-1]),2)
        self.assertIn('"image": 1',spec['prompt']);self.assertIn('"image": 2',spec['prompt'])
        self.assertIn(a['id'],spec['prompt']);self.assertIn(b['id'],spec['prompt'])
        self.assertIn('参考图本身完整满足本镜首帧要求',spec['prompt'])
        self.assertIn('参考图接纳或候选选择不等于首帧审查通过',spec['prompt'])
        self.assertIn('不要把 --reuse 用于尚未导入的其他资产',spec['prompt'])
        self.assertTrue(all(not Path(d).exists() for d in spec['visual_attachment_dirs']))

    def test_shot_review_links_only_to_current_attested_attachment(self):
        from video_flow.visual_observation import observe_bound_frame
        from video_flow.visual_attachments import manifest_digest
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        obs=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=fake)
        with self.store.connect(self.path,True) as db:
            self.store.event(db,'local_continuation',{'project_id':self.pid,'script_id':self.script,
                'reason':'首帧观察已完成','segment_ids':[self.seg],'observation_ids':[obs['id']]},'pending','evidence-continuation')
        claim=self.store.claim_rollback(self.pid);job=claim['job_id'];self.store.begin_codex_launch(self.pid,job)
        from video_flow.task_context import Task, _observation
        import os
        task = Task()
        self.addCleanup(task.cleanup)
        details = json.loads(self.store.event_by_id(self.pid,claim['event_id'])['payload'])
        with patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'0'}):
            _observation(self.store,self.store.get(self.pid),self.prod,job,details,task)
        manifest = task.manifest
        self.assertTrue(obs['asset_id'])
        self.assertEqual(manifest[0]['asset_id'],obs['asset_id'])
        drafts=self.path/'drafts'
        receipt=drafts/('codex-'+job+'.attachments.json')
        def attest(entries):
            (drafts/('codex-'+job+'.spec.json')).write_text(json.dumps({'job_id':job,'visual_attachment_manifest':entries}))
            receipt.write_text(json.dumps({'job_id':job,'manifest_sha256':manifest_digest(entries)}))
        for wrong in (None,'other-asset'):
            attest([{**manifest[0],'asset_id':wrong}])
            with self.assertRaisesRegex(Conflict,'凭据不可核实'):
                self.store.review(self.pid,self.seg,'首帧','uninspected','素材不符',self.shot,2,self.script,
                                  visual_job_id=job,visual_observation_id=obs['id'])
        attest(manifest)
        self.store.review(self.pid,self.seg,'首帧','uninspected','真实检查范围待确认',self.shot,2,self.script,
                          visual_job_id=job,visual_observation_id=obs['id'])
        links=self.store.events(self.pid,'review_visual_evidence');self.assertEqual(len(links),1)
        payload=json.loads(links[0]['payload']);self.assertEqual(payload['image_sha256'],obs['sha256'])
        review=self.store.get(self.pid)['reviews'][0]
        self.assertEqual(payload['review_id'],review['id'])
        self.assertEqual(review['visual_evidence']['observation_id'],obs['id'])
        receipt.write_text(json.dumps({'job_id':job,'manifest_sha256':'bad'}))
        with self.assertRaisesRegex(Conflict,'凭据不可核实'):
            self.store.review(self.pid,self.seg,'首帧','uninspected','检查',self.shot,2,self.script,
                              visual_job_id=job,visual_observation_id=obs['id'])
        receipt.write_text(json.dumps({'job_id':job,'manifest_sha256':manifest_digest(manifest)}))
        self.image.write_bytes(b'changed')
        with self.assertRaisesRegex(Conflict,'已变化'):
            self.store.review(self.pid,self.seg,'首帧','uninspected','检查',self.shot,2,self.script,
                              visual_job_id=job,visual_observation_id=obs['id'])
        self.assertEqual(len(self.store.events(self.pid,'review_visual_evidence')),1)

    def test_frame_visual_evidence_requires_pass_bound_image_and_current_receipt(self):
        from video_flow.visual_observation import observe_bound_frame
        from video_flow.visual_attachments import manifest_digest
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        obs=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=fake)
        with self.store.connect(self.path,True) as db:
            self.store.event(db,'local_continuation',{'project_id':self.pid,'script_id':self.script,
                'reason':'首帧观察已完成','segment_ids':[self.seg],'observation_ids':[obs['id']]},'pending','attested')
        claim=self.store.claim_rollback(self.pid);job=claim['job_id'];self.store.begin_codex_launch(self.pid,job)
        manifest=[{'path':'/tmp/fixture.png','sha256':obs['sha256'],'observation_id':obs['id'],'asset_id':obs.get('asset_id')}]
        drafts=self.path/'drafts';spec=drafts/('codex-'+job+'.spec.json');receipt=drafts/('codex-'+job+'.attachments.json')
        spec.write_text(json.dumps({'job_id':job,'visual_attachment_manifest':manifest}))
        receipt.write_text(json.dumps({'job_id':job,'manifest_sha256':manifest_digest(manifest)}))
        def problem():
            with self.store.connect(self.path) as db:
                project=db.execute('SELECT * FROM project').fetchone();segment=db.execute('SELECT * FROM segments WHERE id=?',(self.seg,)).fetchone()
                return Store.frame_visual_evidence_problem(db,self.path,project,segment)
        self.assertIn('缺少当前版本',problem())
        self.store.review(self.pid,self.seg,'首帧','pass','隔离测试凭据，不代表画质通过',self.shot,2,self.script,
                          visual_job_id=job,visual_observation_id=obs['id'])
        self.assertEqual(problem(),'')
        from types import SimpleNamespace
        from video_flow.server import Handler
        handler=Handler.__new__(Handler);handler.command='GET';handler.server=SimpleNamespace(store=self.store)
        handler.path=f'/api/projects/{self.pid}/segments/{self.seg}/frame-evidence';handler.reply=lambda status,body:(status,body)
        status,result=handler.dispatch();self.assertEqual(status,200);self.assertTrue(result['evidence_current'])
        self.assertIn('不代表画面质量通过',result['note'])
        receipt.write_text(json.dumps({'job_id':job,'manifest_sha256':'bad'}));self.assertIn('凭据已变化',problem())
        self.assertFalse(handler.dispatch()[1]['evidence_current'])
        receipt.write_text(json.dumps({'job_id':job,'manifest_sha256':manifest_digest(manifest)}))
        self.image.write_bytes(b'changed');self.assertTrue(problem())

    def test_visual_followup_drops_outdated_segment_but_keeps_other_segment(self):
        # Two observations can be merged while waiting for Codex. If one
        # segment changes, its ID must not survive in the continuation prompt.
        with self.store.connect(self.path,True) as db:
            db.execute('UPDATE segments SET end=2 WHERE id=?',(self.seg,))
        second=self.store.add_segment(self.pid,{'position':2,'title':'第二段','start':2,'end':5})
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET stage='首帧' WHERE id=?",(second,))
            self.store.event(db,'visual_observation',{'segment_id':self.seg,'version':2,'script_id':self.script},'completed','old-observation')
            self.store.event(db,'visual_observation',{'segment_id':second,'version':1,'script_id':self.script},'completed','current-observation')
            self.store.event(db,'local_continuation',{'project_id':self.pid,'script_id':self.script,
                'reason':'首帧观察已完成','segment_ids':[self.seg,second],
                'observation_ids':['old-observation','current-observation']},'pending','merged-observation')
            db.execute('UPDATE segments SET version=version+1 WHERE id=?',(self.seg,))
        with patch('video_flow.visual_observation.observation_inputs_current',return_value=True):
            claim=self.store.claim_rollback(self.pid)
        self.assertEqual(claim['event_id'],'merged-observation')
        payload=json.loads(self.store.event_by_id(self.pid,claim['event_id'])['payload'])
        self.assertEqual(payload['observation_ids'],['current-observation'])
        self.assertEqual(payload['segment_ids'],[second])
        self.assertFalse(any(j['kind'] in ('video','video_retake') for j in self.store.get(self.pid)['jobs']))

    def test_large_visual_followup_splits_into_bounded_batches_without_losing_items(self):
        ids=['batch-observation-'+str(i) for i in range(9)]
        with self.store.connect(self.path,True) as db:
            for oid in ids:
                self.store.event(db,'visual_observation',{'segment_id':self.seg,'version':2,'script_id':self.script,'references':[]},'completed',oid)
            self.store.event(db,'local_continuation',{'project_id':self.pid,'script_id':self.script,
                'reason':'首帧观察已完成','segment_ids':[self.seg],'observation_ids':ids},'pending','large-visual-batch')
        with patch('video_flow.visual_observation.observation_inputs_current',return_value=True):
            first=self.store.claim_rollback(self.pid)
            a=json.loads(self.store.event_by_id(self.pid,first['event_id'])['payload'])
            self.assertEqual(a['observation_ids'],ids[:8])
            self.store.update_job(self.pid,first['job_id'],'completed')
            second=self.store.claim_rollback(self.pid)
            b=json.loads(self.store.event_by_id(self.pid,second['event_id'])['payload'])
            self.assertEqual(b['observation_ids'],ids[8:])
            self.assertEqual(b['segment_ids'],[self.seg])

    def test_visual_batch_limit_counts_reference_images(self):
        with self.store.connect(self.path,True) as db:
            for oid in ('first-ref-set','second-ref-set'):
                self.store.event(db,'visual_observation',{'segment_id':self.seg,'version':2,'script_id':self.script,
                    'references':[{}, {}, {}, {}]},'completed',oid)
            self.store.event(db,'local_continuation',{'project_id':self.pid,'script_id':self.script,
                'reason':'首帧观察已完成','segment_ids':[self.seg],
                'observation_ids':['first-ref-set','second-ref-set']},'pending','reference-batch')
        with patch('video_flow.visual_observation.observation_inputs_current',return_value=True):
            first=self.store.claim_rollback(self.pid)
            self.assertEqual(json.loads(self.store.event_by_id(self.pid,first['event_id'])['payload'])['observation_ids'],['first-ref-set'])
            self.store.update_job(self.pid,first['job_id'],'completed')
            second=self.store.claim_rollback(self.pid)
            self.assertEqual(json.loads(self.store.event_by_id(self.pid,second['event_id'])['payload'])['observation_ids'],['second-ref-set'])

    def test_visual_observation_does_not_schedule_when_automation_disabled(self):
        import os
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'off',launch=tasks.append);tasks[0]()
        self.assertFalse(self.store.events(self.pid,'local_continuation','pending'))

    def test_automatic_reuse_of_manual_observation_queues_followup_once(self):
        import os
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        tasks=[];args=(self.store,self.pid,self.seg,self.shot,2,self.script)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            first=request_observation(*args,'manual',launch=tasks.append);tasks[0]()
            self.assertFalse(self.store.events(self.pid,'local_continuation','pending'))
            os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='1'
            self.assertEqual(request_observation(*args,'manual',launch=tasks.append)['id'],first['id'])
            self.assertEqual(request_observation(*args,'auto-new',launch=tasks.append)['id'],first['id'])
            self.assertEqual(request_observation(*args,'auto-new',launch=tasks.append)['id'],first['id'])
            pending=self.store.events(self.pid,'local_continuation','pending')
            self.assertEqual(len(pending),1)
            self.assertEqual(len(json.loads(pending[0]['payload'])['observation_ids']),1)
            self.assertEqual(len(tasks),1)

    def test_visual_failure_during_pause_is_processed_after_resume(self):
        import os
        from video_flow.visual_observation import request_observation
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=ValueError('无法启动图片观察程序')):
            request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'pause-failure',launch=tasks.append)
            self.store.set_paused(self.pid,True);tasks[0]()
            pending=[e for e in self.store.events(self.pid,'local_continuation','pending')
                     if json.loads(e['payload']).get('reason')=='图片观察失败']
            self.assertEqual(len(pending),1);self.assertIsNone(self.store.claim_rollback(self.pid))
            self.store.set_paused(self.pid,False)
            self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],pending[0]['id'])

    def test_visual_result_after_automation_disabled_retains_followup(self):
        import os
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only',
                    'observations':['画面一','画面二'],'uncertainties':[]}
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            request=request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'disabled-finish',launch=tasks.append)
            os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='0';tasks[0]()
            self.assertEqual(self.store.event_by_id(self.pid,request['id'])['state'],'completed')
            pending=[e for e in self.store.events(self.pid,'local_continuation','pending')
                     if json.loads(e['payload']).get('reason')=='首帧观察已完成']
            self.assertEqual(len(pending),1)
            self.assertFalse(any(j['kind']=='codex' and j['state'] in ('queued','running') for j in self.store.get(self.pid)['jobs']))
            os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='1'
            self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],pending[0]['id'])

    def test_visual_failure_after_automation_disabled_retains_followup(self):
        import os
        from video_flow.visual_observation import request_observation
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=ValueError('无法启动图片观察程序')):
            request=request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'disabled-failure',launch=tasks.append)
            os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='0';tasks[0]()
            self.assertEqual(self.store.event_by_id(self.pid,request['id'])['state'],'failed')
            pending=[e for e in self.store.events(self.pid,'local_continuation','pending')
                     if json.loads(e['payload']).get('reason')=='图片观察失败']
            self.assertEqual(len(pending),1)
            self.assertFalse(any(j['kind']=='codex' and j['state'] in ('queued','running') for j in self.store.get(self.pid)['jobs']))
            os.environ['VIDEO_FLOW_ENABLE_AUTOMATION']='1'
            self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],pending[0]['id'])

    def test_visual_observation_finishing_after_pause_keeps_failure_followup(self):
        import os
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['画面一','画面二'],'uncertainties':[]}
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            request=request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'pause-finish',launch=tasks.append)
            self.store.set_paused(self.pid,True);tasks[0]()
            self.assertEqual(self.store.event_by_id(self.pid,request['id'])['state'],'failed')
            pending=[e for e in self.store.events(self.pid,'local_continuation','pending')
                     if json.loads(e['payload']).get('reason')=='图片观察失败']
            self.assertEqual(len(pending),1);self.assertIsNone(self.store.claim_rollback(self.pid))
            self.store.set_paused(self.pid,False)
            self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],pending[0]['id'])

    def test_supervisor_requires_the_actual_images_for_visual_review(self):
        from video_flow.visual_attachments import validate_launch
        blank={'command':['codex','exec','-'],'visual_attachment_manifest':[], 'visual_attachment_dirs':[]}
        validate_launch(blank)  # Normal writing tasks take no attachments.
        with self.assertRaisesRegex(ValueError,'附图清单缺失'):
            validate_launch(dict(blank,requires_review_images=True))

    def test_visual_continuation_flags_changed_image_without_losing_work(self):
        import os
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'changed-image',launch=tasks.append);tasks[0]()
        observation=self.store.get(self.pid)['visual_observations'][0]
        self.image.write_bytes(b'changed after observation')
        self.assertIsNone(self.store.claim_rollback(self.pid))
        self.assertIsNone(self.store.next_local_event_id(self.pid))
        self.assertEqual(self.store.event_by_id(self.pid,observation['id'])['state'],'completed')
        self.assertTrue(self.store.events(self.pid,'coordination_required','pending'))
        self.assertFalse([j for j in self.store.get(self.pid)['jobs'] if j['kind']=='codex'])

    def assert_stale_review_not_launched(self, claim, launch):
        launch.assert_not_called()
        self.assertFalse((self.path/'drafts'/('codex-'+claim['job_id']+'.spec.json')).exists())
        job=next(j for j in self.store.get(self.pid)['jobs'] if j['id']==claim['job_id'])
        self.assertEqual(job['state'],'cancelled')
        self.assertIsNone(self.store.claim_rollback(self.pid))
        self.assertIsNone(self.store.next_local_event_id(self.pid))
        self.assertFalse([r for r in self.store.get(self.pid)['reviews']
                          if r['stage']=='首帧' and r['verdict']=='pass'])

    def test_visual_continuation_rechecks_image_after_claim(self):
        import os
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'after-claim',launch=tasks.append);tasks[0]()
        observation=self.store.get(self.pid)['visual_observations'][0]
        claim=self.store.claim_rollback(self.pid)
        self.assertFalse(json.loads(self.store.event_by_id(self.pid,claim['event_id'])['payload']).get('stale_observation_ids'))
        self.image.write_bytes(b'changed after claim')
        from video_flow.worker import start
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.engine.prepare',return_value=self.prod), \
             patch('video_flow.engine.environment',return_value={}), \
             patch('video_flow.worker.subprocess.Popen') as launch:
            start(self.store,self.pid,claim['job_id'])
        self.assert_stale_review_not_launched(claim, launch)

    def test_changed_reference_after_claim_is_not_attached(self):
        import os
        from video_flow.visual_observation import observe_bound_frame
        from video_flow.worker import start
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        ref_file=self.prod/'assets'/'character.png';ref_file.write_bytes(b'character')
        sha=hashlib.sha256(b'character').hexdigest()
        ref={'asset_id':'C001','candidate_id':'c1','file':str(ref_file),'sha256':sha}
        library={'items':[{'id':'F001','kind':'frame','references':['C001']},
                          {'id':'C001','kind':'character','selected':'c1',
                           'candidates':[{'id':'c1','file':'assets/character.png','sha256':sha,'status':'approved'}]}]}
        (self.prod/'assets.json').write_text(json.dumps(library))
        with self.store.connect(self.path,True) as db:
            row=db.execute('SELECT payload FROM events WHERE id=?',(self.plan,)).fetchone()
            payload=json.loads(row['payload']);payload['plan']['references']=[ref]
            db.execute('UPDATE events SET payload=? WHERE id=?',(json.dumps(payload),self.plan))
            self.store.event(db,'art_reference',{'engine_asset_id':'C001','script_id':self.script,
                             'candidate_id':'c1','asset_sha256':sha},'completed')
        self.current_plan.return_value={'fingerprint':'fixture-plan','references':[ref]}
        def fake(root,path,digest,**kwargs):
            return {'image_path':path,'sha256':digest,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        observation=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=fake)
        with self.store.connect(self.path,True) as db:
            self.store.event(db,'local_continuation',{'project_id':self.pid,'script_id':self.script,
                'reason':'首帧观察已完成','segment_ids':[self.seg],'observation_ids':[observation['id']]},'pending','ref-changed')
        claim=self.store.claim_rollback(self.pid);ref_file.write_bytes(b'changed')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.engine.prepare',return_value=self.prod),patch('video_flow.engine.environment',return_value={}), \
             patch('video_flow.worker.subprocess.Popen') as launch:
            start(self.store,self.pid,claim['job_id'])
        self.assert_stale_review_not_launched(claim, launch)

    def test_visual_continuation_rechecks_segment_version_after_claim(self):
        import os
        from video_flow.visual_observation import request_observation,observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            request_observation(self.store,self.pid,self.seg,self.shot,2,self.script,'version-after-claim',launch=tasks.append);tasks[0]()
        observation=self.store.get(self.pid)['visual_observations'][0]
        claim=self.store.claim_rollback(self.pid)
        with self.store.connect(self.path,True) as db:
            db.execute('UPDATE segments SET version=version+1 WHERE id=?',(self.seg,))
        from video_flow.worker import start
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.engine.prepare',return_value=self.prod), \
             patch('video_flow.engine.environment',return_value={}), \
             patch('video_flow.worker.subprocess.Popen') as launch:
            start(self.store,self.pid,claim['job_id'])
        self.assert_stale_review_not_launched(claim, launch)

    def test_service_observation_to_project_state_without_video_or_review_pass(self):
        from types import SimpleNamespace
        from video_flow.server import Handler
        from video_flow.visual_observation import observe_bound_frame
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        handler=Handler.__new__(Handler);handler.command='POST'
        handler.path=f'/api/projects/{self.pid}/segments/{self.seg}/visual-observation'
        handler.server=SimpleNamespace(store=self.store);handler.check_origin=lambda:None
        handler.body=lambda:{'shot_id':self.shot,'version':2,'script_id':self.script,'request_key':'api-visual'}
        handler.reply=lambda status,body:(status,body)
        def fake_observer(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only',
                    'observations':['画面中有蓝色','画面中有红色'],'uncertainties':['场景位置未知']}
        def run_observation(*args,**kwargs):
            return observe_bound_frame(*args,**kwargs,observer=fake_observer)
        def immediate_thread(*,target,daemon):
            return SimpleNamespace(start=target)
        with patch('video_flow.visual_observation.observe_bound_frame',side_effect=run_observation), \
             patch('video_flow.visual_observation.threading.Thread',side_effect=immediate_thread):
            status,result=handler.dispatch()
        self.assertEqual(status,202)
        self.assertEqual(self.store.event_by_id(self.pid,result['id'])['state'],'completed')
        state=self.store.get(self.pid)
        self.assertEqual(state['visual_observations'][0]['observations'],['画面中有蓝色','画面中有红色'])
        self.assertFalse(any(j['kind'] in ('video','video_retake') for j in state['jobs']))
        self.assertFalse(any(r['stage']=='首帧' and r['verdict']=='pass' for r in state['reviews']))

    def test_video_stage_requires_current_frame_binding_and_file(self):
        self.store.review(self.pid,self.seg,'首帧','pass','测试：段落审查',version=2,script_id=self.script)
        with self.assertRaisesRegex(Conflict,'尚未绑定首帧'):
            self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        self.store.review(self.pid,self.seg,'首帧','pass','测试：重新审查',version=2,script_id=self.script)
        self.image.write_bytes(b'changed')
        with self.assertRaisesRegex(Conflict,'文件已变化'):
            self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
        self.image.write_bytes(b'fixture')
        data=json.loads(self.file.read_text());data['shots'][0]['art_refs']=[]
        self.file.write_text(json.dumps(data))
        with self.assertRaisesRegex(Conflict,'未按当前版本绑定'):
            self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
        data['shots'][0]['art_refs']=['F001'];self.file.write_text(json.dumps(data))
        self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
        self.assertEqual(self.store.get(self.pid)['segments'][0]['stage'],'视频')

    def test_missing_frame_file_does_not_advance(self):
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        self.store.review(self.pid,self.seg,'首帧','pass','测试：审查',version=2,script_id=self.script)
        self.image.unlink()
        with self.assertRaisesRegex(Conflict,'首帧文件缺失'):
            self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)

    def test_unverified_background_visual_review_cannot_pass(self):
        import os
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            with self.assertRaisesRegex(Conflict,'必须关联实际附图凭据'):
                self.store.review(self.pid,self.seg,'首帧','pass','声称看过',shot_id=self.shot,version=2,script_id=self.script,require_engine=True)
            with self.assertRaisesRegex(Conflict,'整段首帧审查不能通过'):
                self.store.review(self.pid,self.seg,'首帧','pass','声称看过',version=2,script_id=self.script,require_engine=True)
            self.store.review(self.pid,self.seg,'首帧','uninspected','无法核实实际看图',version=2,script_id=self.script,require_engine=True)
        state=self.store.get(self.pid)
        self.assertEqual(state['segments'][0]['status'],'待检查')
        self.assertEqual(state['reviews'][0]['verdict'],'uninspected')

    def test_automatic_evidenced_frame_advances_and_rechecks_before_handoff(self):
        import os
        from video_flow.visual_observation import observe_bound_frame
        from video_flow.visual_attachments import manifest_digest
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        def fake(root,path,sha,**kwargs):
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['隔离夹具','仅用于验证来源'],'uncertainties':[]}
        obs=observe_bound_frame(self.store,self.pid,self.seg,self.shot,2,self.script,observer=fake)
        with self.store.connect(self.path,True) as db:
            self.store.event(db,'local_continuation',{'project_id':self.pid,'script_id':self.script,
                'reason':'首帧观察已完成','segment_ids':[self.seg],'observation_ids':[obs['id']]},'pending','auto-frame-test')
        claim=self.store.claim_rollback(self.pid);job=claim['job_id'];self.store.begin_codex_launch(self.pid,job)
        manifest=[{'path':'/tmp/fixture.png','sha256':obs['sha256'],'observation_id':obs['id'],'asset_id':obs.get('asset_id')}]
        drafts=self.path/'drafts'
        (drafts/('codex-'+job+'.spec.json')).write_text(json.dumps({'job_id':job,'visual_attachment_manifest':manifest}))
        (drafts/('codex-'+job+'.attachments.json')).write_text(json.dumps({'job_id':job,'manifest_sha256':manifest_digest(manifest)}))
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            with self.assertRaisesRegex(Conflict,'整段首帧审查不能通过'):
                self.store.review(self.pid,self.seg,'首帧','pass','尚无逐镜',version=2,script_id=self.script,require_engine=True)
            self.store.review(self.pid,self.seg,'首帧','pass','隔离附图夹具',self.shot,2,self.script,require_engine=True,
                              visual_job_id=job,visual_observation_id=obs['id'])
            self.store.review(self.pid,self.seg,'首帧','pass','隔离整段夹具',version=2,script_id=self.script,require_engine=True)
            with self.assertRaisesRegex(Conflict,'创作交接或分镜缺失'):
                self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
            # This fixture intentionally lacks a creative handoff. Bypass only
            # that independent readiness check to exercise the attested gate.
            for method in ('require_automatic_storyboard_inputs','require_downstream_shot_reviews','require_engine_direction'):
                fake_check=patch.object(self.store,method,return_value=None);fake_check.start();self.addCleanup(fake_check.stop)
            self.store.review(self.pid,self.seg,'首帧','pass','复核后更新逐镜',self.shot,2,self.script,require_engine=True,
                              visual_job_id=job,visual_observation_id=obs['id'])
            with self.assertRaisesRegex(Conflict,'需要再次审查整个段落'):
                self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
            self.store.review(self.pid,self.seg,'首帧','pass','逐镜更新后复核整段',version=2,script_id=self.script,require_engine=True)
            self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
            video=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'evidenced-video'})
            self.store.begin_video_submission(self.pid,video)
            self.image.write_bytes(b'changed')
            self.assertFalse(self.store.validate_video_handoff(self.pid,video))
        result=next(j for j in self.store.get(self.pid)['jobs'] if j['id']==video)
        self.assertEqual((result['state'],result['acceptance']),('failed','not_accepted'))

    def test_engine_direction_check_reports_missing_performance(self):
        script=self.prod/'script.md';script.write_text('B001 测试\n')
        sha=hashlib.sha256(script.read_bytes()).hexdigest()
        project={'creative_policy':'enterprise-v1','characters':[{'id':'C001','voice':'测试声线'}]}
        (self.prod/'project.json').write_text(json.dumps(project,ensure_ascii=False))
        fields=lambda names:{name:'隔离测试' for name in names.split()}
        creative={'version':1,'script_sha256':sha,
                  'story':fields('audience language viewing_promise premise opening_hook escalation climax payoff emotional_arc'),
                  'characters':[{'id':'C001',**fields('want fear contradiction relationship speech_pattern voice')}],
                  'beats':[{'id':'B001',**fields('scene objective opposition action turn consequence')}]}
        (self.prod/'creative.json').write_text(json.dumps(creative,ensure_ascii=False))
        self.file.write_text(json.dumps({'shots':[{'id':'S001','characters':['C001']}]}))
        with self.store.connect(self.path) as db:
            p=db.execute('SELECT * FROM project').fetchone();segment=db.execute('SELECT * FROM segments WHERE id=?',(self.seg,)).fetchone()
            with self.assertRaisesRegex(Conflict,'缺少人物表演方案 performance'):
                Store.require_engine_direction(db,self.path,p,segment)

    def test_existing_pass_cannot_bypass_background_visual_gate(self):
        import os
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0','VIDEO_FLOW_SIMULATION':'0'}):
            self.store.review(self.pid,self.seg,'首帧','pass','测试：先前审查记录',version=2,script_id=self.script,require_engine=True)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            with self.assertRaisesRegex(Conflict,'首帧审查凭据不完整'):
                self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
        self.assertEqual(self.store.get(self.pid)['segments'][0]['stage'],'首帧')

    def test_preexisting_video_stage_cannot_bypass_background_visual_gate(self):
        import os
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0','VIDEO_FLOW_SIMULATION':'0'}):
            self.store.review(self.pid,self.seg,'首帧','pass','测试：先前审查记录',version=2,script_id=self.script,require_engine=True)
            self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'old-stage'})
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            with self.assertRaisesRegex(Conflict,'提交前首帧审查凭据无效'):
                self.store.begin_video_submission(self.pid,job)
        current=next(j for j in self.store.get(self.pid)['jobs'] if j['id']==job)
        self.assertEqual(current['state'],'queued')

    def test_submission_rechecks_frame_and_rejects_changed_file(self):
        import os
        from types import SimpleNamespace
        from video_flow.worker import start
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        self.store.review(self.pid,self.seg,'首帧','pass','测试：审查',version=2,script_id=self.script)
        self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'frame-recheck'})
        self.store.begin_video_submission(self.pid,job)
        self.image.write_bytes(b'changed-after-stage')
        self.assertFalse(self.store.validate_video_handoff(self.pid,job))
        state=next(j for j in self.store.get(self.pid)['jobs'] if j['id']==job)
        self.assertEqual((state['state'],state['acceptance']),('failed','not_accepted'))
        self.assertIn('首帧',state['detail'])
        claim=self.store.claim_rollback(self.pid)
        fake=self.path/'fake-codex';fake.write_text('fixture')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0','VIDEO_FLOW_CODEX':str(fake)}), \
             patch('video_flow.engine.prepare',return_value=self.prod), \
             patch('video_flow.worker.subprocess.Popen',return_value=SimpleNamespace(pid=12345)), \
             patch('video_flow.worker.threading.Thread'):
            start(self.store,self.pid,claim['job_id'])
        spec=json.loads((self.path/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
        self.assertIn('因首帧核对失败而明确未提交',spec['prompt'])
        self.assertIn('优先按复用流程重新绑定',spec['prompt'])
        self.assertIn('不能自行伪造确认',spec['prompt'])

    def test_submission_accepts_unchanged_prior_stage_frame(self):
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        self.store.review(self.pid,self.seg,'首帧','pass','测试：审查',version=2,script_id=self.script)
        self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'frame-unchanged'})
        self.store.begin_video_submission(self.pid,job)
        self.assertTrue(self.store.validate_video_handoff(self.pid,job))

    def test_reuse_after_frame_failure_recovers_without_new_media(self):
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        self.store.review(self.pid,self.seg,'首帧','pass','测试：首帧审查',version=2,script_id=self.script)
        self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'old-video'})
        self.store.begin_video_submission(self.pid,job)
        self.image.write_bytes(b'changed')
        self.assertFalse(self.store.validate_video_handoff(self.pid,job))
        self.image.write_bytes(b'fixture')
        self.store.rollback(self.pid,self.seg,'首帧',3)
        with patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'}), \
             patch('video_flow.art_plan._approved',return_value=self.candidate):
            reuse=create(self.store,self.pid,self.seg,self.shot,4,self.script,'F001','reuse-after-failure',
                         reuse=True,note='测试：已查看并核对已有首帧')['id']
        expected=hashlib.sha256(self.file.read_bytes()).hexdigest()
        with patch('video_flow.art_bind._approved',return_value=self.candidate):
            rebound=self.bind(version=4,plan_id=reuse,expected=expected,request_key='rebind-after-failure')
        self.assertEqual(rebound['state'],'completed')
        self.store.review(self.pid,self.seg,'首帧','pass','测试：复核绑定',version=4,script_id=self.script)
        self.store.set_stage(self.pid,self.seg,'视频',4,require_engine=True)
        state=self.store.get(self.pid)
        self.assertEqual(state['segments'][0]['stage'],'视频')
        self.assertEqual([j['id'] for j in state['jobs'] if j['kind'] in ('video','video_retake')],[job])
        self.assertEqual(self.image.read_bytes(),b'fixture')

    def test_every_shot_must_have_its_own_frame(self):
        with patch('video_flow.art_bind._approved',return_value=self.candidate):self.bind()
        data=json.loads(self.file.read_text());data['shots'].append({'id':'S002','action':'等待'})
        self.file.write_text(json.dumps(data))
        with self.store.connect(self.path,True) as db:
            db.execute("INSERT INTO shots(id,segment_id,position,title,engine_id) VALUES(?,?,?,?,?)",
                       ('second',self.seg,2,'第二镜','S002'))
            segment=db.execute('SELECT * FROM segments WHERE id=?',(self.seg,)).fetchone()
            project=db.execute('SELECT * FROM project').fetchone()
            self.assertIn('S002 尚未绑定首帧',self.store.first_frame_problem(db,self.path,project,segment))

    def test_old_version_and_unapproved_candidate_do_not_bind(self):
        with patch('video_flow.art_bind._approved',side_effect=Conflict('首帧未通过检查')):
            with self.assertRaisesRegex(Conflict,'版本已变化'):self.bind(version=1)
            with self.assertRaisesRegex(Conflict,'未通过检查'):self.bind()
        self.assertEqual(hashlib.sha256(self.file.read_bytes()).hexdigest(),self.expected)
        self.assertFalse(self.store.get(self.pid)['assets'])

    def test_frame_plan_reference_must_still_be_the_last_accepted_candidate(self):
        with self.store.connect(self.path,True) as db:
            row=db.execute('SELECT payload FROM events WHERE id=?',(self.plan,)).fetchone()
            payload=json.loads(row['payload'])
            payload['plan']['references']=[{'asset_id':'C001','candidate_id':'old','sha256':'old-sha'}]
            db.execute('UPDATE events SET payload=? WHERE id=?',(json.dumps(payload),self.plan))
            self.store.event(db,'art_reference',{'script_id':self.script,'engine_asset_id':'C001','candidate_id':'old','asset_sha256':'old-sha'},'completed')
            self.store.event(db,'art_reference',{'script_id':self.script,'engine_asset_id':'C001','candidate_id':'new','asset_sha256':'new-sha'},'completed')
        with patch('video_flow.art_bind._approved',return_value=self.candidate):
            with self.assertRaisesRegex(Conflict,'最近接纳记录不一致'):self.bind()
        self.assertFalse(self.store.get(self.pid)['assets'])

    def test_changed_storyboard_cannot_bind_old_frame(self):
        self.file.write_text('{"shots":[{"id":"S001","action":"转身离开","art_refs":[]}]}')
        expected=hashlib.sha256(self.file.read_bytes()).hexdigest()
        with patch('video_flow.art_bind._approved',return_value=self.candidate):
            with self.assertRaisesRegex(Conflict,'发生变化'):self.bind(expected=expected)
        self.assertFalse(self.store.get(self.pid)['assets'])

    def test_old_candidate_requires_explicit_reviewed_reuse_for_new_version(self):
        self.store.rollback(self.pid,self.seg,'分镜',2)
        self.store.review(self.pid,self.seg,'分镜','pass','新版已核对',version=3,script_id=self.script,require_engine=True)
        self.store.set_stage(self.pid,self.seg,'首帧',3,require_engine=True)
        with patch('video_flow.art_bind._approved',return_value=self.candidate):
            with self.assertRaisesRegex(Conflict,'不属于当前'):
                self.bind(version=4)
        with patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'}):
            new_plan=create(self.store,self.pid,self.seg,self.shot,4,self.script,'F001','new-generation-plan')['id']
        with patch('video_flow.art_bind._approved',return_value=self.candidate):
            with self.assertRaisesRegex(Conflict,'缺少匹配'):
                self.bind(version=4,plan_id=new_plan,request_key='old-candidate-new-plan')
        with patch('video_flow.art_plan._plan',return_value={'fingerprint':'fixture-plan'}), \
             patch('video_flow.art_plan._approved',return_value=self.candidate):
            with self.assertRaisesRegex(ValueError,'实际检查证据'):
                create(self.store,self.pid,self.seg,self.shot,4,self.script,'F001','bad-reuse',reuse=True)
            reuse=create(self.store,self.pid,self.seg,self.shot,4,self.script,'F001','reviewed-reuse',reuse=True,note='实际查看旧图并核对新版构图')['id']
        with patch('video_flow.art_bind._approved',return_value=self.candidate):
            result=self.bind(version=4,plan_id=reuse,request_key='bind-reused')
        self.assertEqual(result['state'],'completed')
        self.store.review(self.pid,self.seg,'首帧','pass','测试：复用图片已复核',version=4,script_id=self.script)
        self.store.set_stage(self.pid,self.seg,'视频',4,require_engine=True)
        state=self.store.get(self.pid)
        self.assertEqual(state['segments'][0]['stage'],'视频')
        self.assertFalse(any(j['kind'] in ('video','video_retake') for j in state['jobs']))

    def test_interrupted_after_binding_recovers_one_asset(self):
        def crash(path,text):write_atomic(path,text);raise OSError('模拟写后中断')
        with patch('video_flow.art_bind._approved',return_value=self.candidate), \
             patch('video_flow.art_bind.write_atomic',side_effect=crash):
            with self.assertRaises(OSError):self.bind()
        self.assertEqual(self.store.events(self.pid,'art_bind')[0]['state'],'pending')
        with self.assertRaisesRegex(Conflict,'待核对'):
            self.store.review(self.pid,self.seg,'首帧','pass','不能跳过',version=2,script_id=self.script)
        with patch('video_flow.art_bind._approved',return_value=self.candidate):
            recover(self.store);recover(self.store)
        self.assertEqual(self.store.events(self.pid,'art_bind')[0]['state'],'completed')
        self.assertEqual(len(self.store.get(self.pid)['assets']),1)

    def test_changed_frame_during_recovery_requires_manual_check(self):
        def crash(path,text):write_atomic(path,text);raise OSError('模拟写后中断')
        with patch('video_flow.art_bind._approved',return_value=self.candidate), \
             patch('video_flow.art_bind.write_atomic',side_effect=crash):
            with self.assertRaises(OSError):self.bind()
        self.image.write_bytes(b'changed')
        with patch('video_flow.art_bind._approved',return_value=self.candidate):recover(self.store)
        self.assertEqual(self.store.events(self.pid,'art_bind')[0]['state'],'conflict')
        self.assertFalse(self.store.get(self.pid)['assets'])
        self.assertIn('首帧绑定待核对',(self.path/'项目状态.md').read_text())

    def test_revoked_frame_approval_during_recovery_is_not_registered(self):
        def crash(path,text):write_atomic(path,text);raise OSError('模拟写后中断')
        with patch('video_flow.art_bind._approved',return_value=self.candidate), \
             patch('video_flow.art_bind.write_atomic',side_effect=crash):
            with self.assertRaises(OSError):self.bind()
        with patch('video_flow.art_bind._approved',side_effect=Conflict('审批已失效')):recover(self.store)
        self.assertEqual(self.store.events(self.pid,'art_bind')[0]['state'],'conflict')
        self.assertFalse(self.store.get(self.pid)['assets'])

    def test_rollback_waits_for_binding_then_marks_result_for_review(self):
        entered=threading.Event();release=threading.Event();finished=threading.Event();errors=[]
        def approved(*_):entered.set();release.wait(3);return self.candidate
        def do_bind():
            try:self.bind()
            except Exception as exc:errors.append(exc)
        def do_rollback():
            try:self.store.rollback(self.pid,self.seg,'分镜',2)
            except Exception as exc:errors.append(exc)
            finally:finished.set()
        with patch('video_flow.art_bind._approved',side_effect=approved):
            first=threading.Thread(target=do_bind);first.start();self.assertTrue(entered.wait(2))
            second=threading.Thread(target=do_rollback);second.start()
            self.assertFalse(finished.wait(.1));release.set();first.join(3);second.join(3)
        self.assertTrue(finished.is_set())
        if errors:
            self.assertTrue(all(isinstance(exc,Conflict) for exc in errors))
            recover(self.store)
        state=self.store.get(self.pid)
        self.assertEqual(state['segments'][0]['stage'],'分镜')
        if state['assets']:self.assertEqual(state['assets'][0]['state'],'needs_review')
        else:self.assertNotIn('first_frame',json.loads(self.file.read_text())['shots'][0])


if __name__=='__main__':unittest.main()
