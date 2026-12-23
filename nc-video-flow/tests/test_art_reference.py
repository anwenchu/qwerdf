"""Shared reference provenance, safe reuse and interrupted acceptance."""
import hashlib
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow.art_reference import accept,create_plan,select_candidate,recover_selections
from video_flow.context_write import apply as settings
from video_flow.engine import ENGINE,prepare,python_binary,write_atomic
from video_flow.store import Conflict,Store
from video_flow.storyboard_write import recover
from video_flow.synchronize import sync_scripts


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name)
        self.p=self.store.create('参考图来源',5,'9:16',1);self.pid=self.p['id']
        self.script=self.store.save_draft(self.pid,'B001 艾米等车。');self.store.confirm_script(self.pid,self.script,'confirm')
        self.root=prepare(self.store.get(self.pid));self.path=Path(self.p['path']);self.config=self.root/'project.json'
        settings(self.store,self.pid,self.script,self.hash(self.config),{'characters':[{'id':'C001','name':'艾米','voice':'女声'}]},'测试角色','cast')
        (self.root/'assets.json').write_text(json.dumps({'items':[{'id':'C001','kind':'character','prompt':'测试角色','references':[]},
          {'id':'L001','kind':'location','prompt':'测试场景','references':['C001']}]}))
        self.source=self.root/'fixture.png';self.ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not self.ffmpeg.is_file():self.skipTest('engine ffmpeg unavailable')
        subprocess.run([str(self.ffmpeg),'-v','error','-f','lavfi','-i','color=c=blue:s=32x32','-frames:v','1','-y',str(self.source)],check=True,capture_output=True)
        self.art=ENGINE/'skills/nc-drama/scripts/art.py';self.env=os.environ.copy();self.env['FFMPEG_BIN']=str(self.ffmpeg)

    def tearDown(self):self.tmp.cleanup()
    @staticmethod
    def hash(path):return hashlib.sha256(path.read_bytes()).hexdigest()
    def run_art(self,*args):
        return subprocess.run([python_binary(),str(self.art),*map(str,args)],cwd=self.root,env=self.env,check=True,capture_output=True,text=True).stdout
    def plan(self,script=None,key='plan',reuse=False,note=''):
        return create_plan(self.store,self.pid,script or self.script,'C001',key,reuse=reuse,note=note)
    def accepted_candidate(self):
        plan=self.plan()
        with self.assertRaises(subprocess.CalledProcessError):self.run_art('import',self.root,'C001',self.source,'--fingerprint',plan['fingerprint'])
        self.run_art('import',self.root,'C001',self.source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
        self.run_art('approve',self.root,'C001','--note','仅测试色块，不代表角色质量')
        self.assertNotIn('reference',json.loads(self.config.read_text())['characters'][0])
        return plan

    def test_repeated_reference_plan_rechecks_pause_and_changed_definition(self):
        original=self.plan();self.assertEqual(self.plan(),original)
        self.store.set_paused(self.pid,True)
        with self.assertRaisesRegex(Conflict,'暂停'):self.plan()
        self.store.set_paused(self.pid,False)
        path=self.root/'assets.json';data=json.loads(path.read_text())
        data['items'][0]['prompt']='变化后的角色提示词';path.write_text(json.dumps(data))
        with self.assertRaisesRegex(Conflict,'输入已变化'):self.plan()

    def test_repeated_reference_plan_reports_imported_candidate(self):
        plan=self.accepted_candidate()
        repeated=self.plan()
        self.assertEqual(repeated['id'],plan['id'])
        self.assertEqual(len(repeated['existing_candidates']),1)
        self.assertEqual(repeated['existing_candidates'][0]['status'],'approved')
        self.assertTrue(repeated['existing_candidates'][0]['file_valid'])
        another=self.plan(key='new-request')
        self.assertNotEqual(another['id'],plan['id'])
        self.assertEqual(another['existing_candidates'][0]['plan_id'],plan['id'])

    def test_managed_reference_selection_and_acceptance(self):
        plan=self.plan()
        self.run_art('import',self.root,'C001',self.source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
        asset_file=self.root/'assets.json';candidate=json.loads(asset_file.read_text())['items'][0]['candidates'][0]
        expected=self.hash(asset_file)
        result=select_candidate(self.store,self.pid,self.script,'C001',plan['id'],candidate['id'],expected,'测试色块，仅作夹具','select')
        self.assertEqual(select_candidate(self.store,self.pid,self.script,'C001',plan['id'],candidate['id'],expected,'测试色块，仅作夹具','select'),result)
        state=json.loads(asset_file.read_text())['items'][0]
        self.assertEqual((state['selected'],state['candidates'][0]['status']),(candidate['id'],'approved'))
        accepted=accept(self.store,self.pid,self.script,'C001',plan['id'],self.hash(self.config),'accept')
        self.assertEqual(accepted['state'],'completed')
        self.assertEqual(len(self.store.events(self.pid,'art_ref_select')),1)

    def test_reference_selection_recovers_written_candidate(self):
        handoff=self.store.claim_event(self.pid,'confirm')['job_id'];self.store.update_job(self.pid,handoff,'cancelled')
        self.store.add_segment(self.pid,{'position':1,'title':'待制作','start':0,'end':5})
        plan=self.plan()
        self.run_art('import',self.root,'C001',self.source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
        asset_file=self.root/'assets.json';candidate=json.loads(asset_file.read_text())['items'][0]['candidates'][0]
        expected=self.hash(asset_file)
        def write_then_fail(path,content):
            write_atomic(path,content)
            raise OSError('simulated interruption')
        with patch('video_flow.art_reference.write_atomic',side_effect=write_then_fail):
            with self.assertRaises(OSError):select_candidate(self.store,self.pid,self.script,'C001',plan['id'],candidate['id'],expected,'测试检查','interrupted')
        self.assertEqual(self.store.events(self.pid,'art_ref_select')[0]['state'],'pending')
        recover_selections(self.store)
        self.assertEqual(self.store.events(self.pid,'art_ref_select')[0]['state'],'completed')
        self.assertEqual(len(self.store.events(self.pid,'local_continuation','pending')),1)
        self.assertEqual(accept(self.store,self.pid,self.script,'C001',plan['id'],self.hash(self.config),'accept-after-recovery')['state'],'completed')

    def test_reference_selection_rejects_changed_asset_file(self):
        plan=self.plan()
        self.run_art('import',self.root,'C001',self.source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
        asset_file=self.root/'assets.json';candidate=json.loads(asset_file.read_text())['items'][0]['candidates'][0]
        with self.assertRaisesRegex(Conflict,'资产文件已变化'):
            select_candidate(self.store,self.pid,self.script,'C001',plan['id'],candidate['id'],'0'*64,'测试检查','stale')
        self.assertFalse(self.store.events(self.pid,'art_ref_select'))

    def test_managed_import_source_checks_decode_not_only_signature(self):
        from video_flow.art_import import inspect_source
        result=inspect_source(self.path,str(self.source.relative_to(self.path)))
        self.assertEqual(result['sha256'],self.hash(self.source))
        self.assertEqual(result['extension'],'.png')
        forged=self.path/'assets'/'forged.png';forged.write_bytes(b'\x89PNG\r\n\x1a\ninvalid')
        with self.assertRaisesRegex(ValueError,'无法解码'):inspect_source(self.path,'assets/forged.png')
        with self.assertRaises(ValueError):inspect_source(self.path,'../outside.png')

    def test_managed_reference_import_creates_engine_candidate(self):
        from video_flow.art_import import create as import_image
        plan=self.plan();assets=self.root/'assets.json';expected=self.hash(assets)
        args=(self.store,self.pid,'reference',self.script,'C001',plan['id'],str(self.source.relative_to(self.path)),expected,'managed-import')
        result=import_image(*args)
        self.assertEqual(import_image(*args),result)
        candidate=json.loads(assets.read_text())['items'][0]['candidates'][0]
        self.assertEqual((candidate['id'],candidate['flow_plan_id'],candidate['status']),(result['candidate_id'],plan['id'],'downloaded'))
        self.assertEqual(self.hash(self.root/candidate['file']),self.hash(self.source))
        self.assertEqual(len(self.store.events(self.pid,'art_import')),1)

    def test_managed_import_recovers_when_both_files_were_written(self):
        from video_flow.art_import import create as import_image,recover as recover_imports
        plan=self.plan();assets=self.root/'assets.json';expected=self.hash(assets)
        def write_then_fail(path,content):
            write_atomic(path,content);raise OSError('simulated interrupted receipt')
        with patch('video_flow.art_import.write_atomic',side_effect=write_then_fail):
            with self.assertRaises(OSError):
                import_image(self.store,self.pid,'reference',self.script,'C001',plan['id'],str(self.source.relative_to(self.path)),expected,'interrupted-import')
        self.assertEqual(self.store.events(self.pid,'art_import')[0]['state'],'pending')
        recover_imports(self.store)
        self.assertEqual(self.store.events(self.pid,'art_import')[0]['state'],'completed')

    def test_managed_import_recovers_verified_image_only_write(self):
        from video_flow.art_import import create as import_image,recover as recover_imports
        plan=self.plan();assets=self.root/'assets.json';expected=self.hash(assets)
        with patch('video_flow.art_import.write_atomic',side_effect=OSError('simulated library write failure')):
            with self.assertRaises(OSError):
                import_image(self.store,self.pid,'reference',self.script,'C001',plan['id'],str(self.source.relative_to(self.path)),expected,'orphan-import')
        event=self.store.events(self.pid,'art_import')[0];candidate=json.loads(event['payload'])['candidate']
        self.assertTrue((self.root/candidate['file']).is_file());self.assertEqual(self.hash(assets),expected)
        recover_imports(self.store)
        self.assertEqual(self.store.events(self.pid,'art_import')[0]['state'],'completed')
        self.assertTrue((self.root/candidate['file']).is_file())
        self.assertEqual(json.loads(assets.read_text())['items'][0]['candidates'][0],candidate)

    def test_managed_import_does_not_recover_changed_orphan(self):
        from video_flow.art_import import create as import_image,recover as recover_imports
        handoff=self.store.claim_event(self.pid,'confirm')['job_id'];self.store.update_job(self.pid,handoff,'cancelled')
        segment=self.store.add_segment(self.pid,{'position':1,'title':'其他工作','start':0,'end':5})
        library_file=self.root/'assets.json';library=json.loads(library_file.read_text())
        library['items'].append({'id':'L002','kind':'location','prompt':'另一场景','references':[]});library_file.write_text(json.dumps(library))
        plan=self.plan();assets=self.root/'assets.json';expected=self.hash(assets)
        with patch('video_flow.art_import.write_atomic',side_effect=OSError('simulated library write failure')):
            with self.assertRaises(OSError):
                import_image(self.store,self.pid,'reference',self.script,'C001',plan['id'],str(self.source.relative_to(self.path)),expected,'changed-orphan')
        candidate=json.loads(self.store.events(self.pid,'art_import')[0]['payload'])['candidate']
        target=self.root/candidate['file'];target.write_bytes(b'changed')
        recover_imports(self.store)
        event=self.store.events(self.pid,'art_import')[0]
        self.assertEqual(event['state'],'conflict');self.assertTrue(json.loads(event['payload'])['isolation_safe'])
        self.assertEqual(target.read_bytes(),b'changed');self.assertEqual(self.hash(assets),expected)
        with self.store.connect(self.path) as db:self.assertFalse(self.store.pending_storyboard_write(db))
        with self.assertRaisesRegex(Conflict,'不能重复生成'):self.plan()
        other=create_plan(self.store,self.pid,self.script,'L002','unrelated-reference')
        self.assertEqual(other['asset_id'],'L002')
        # A safe import for another asset changes assets.json but must not
        # reactivate a project-wide block on the isolated orphan.
        imported=import_image(self.store,self.pid,'reference',self.script,'L002',other['id'],str(self.source.relative_to(self.path)),self.hash(assets),'unrelated-import')
        self.assertEqual(imported['state'],'completed')
        with self.store.connect(self.path) as db:self.assertFalse(self.store.pending_storyboard_write(db))
        self.store.add_shot(self.pid,segment,{'position':1,'title':'其他镜头','engine_id':'S001'})
        pending=self.store.events(self.pid,'local_continuation','pending')
        self.assertEqual(len(pending),1)
        claim=self.store.claim_rollback(self.pid);self.assertEqual(claim['event_id'],pending[0]['id'])
        from types import SimpleNamespace
        from video_flow.worker import start
        fake=self.path/'fake-codex';fake.write_text('fixture')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0','VIDEO_FLOW_CODEX':str(fake)}), \
             patch('video_flow.engine.prepare',return_value=self.root), \
             patch('video_flow.worker.subprocess.Popen',return_value=SimpleNamespace(pid=12345)), \
             patch('video_flow.worker.threading.Thread'):
            start(self.store,self.pid,claim['job_id'])
        spec=json.loads((self.path/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
        self.assertIn(event['id'],spec['prompt']);self.assertIn('继续处理其他可执行段落',spec['prompt'])
        # External edits can invalidate a previously safe isolation decision.
        config=json.loads(self.config.read_text());config['characters'][0]['reference']=candidate['file'];self.config.write_text(json.dumps(config))
        with self.store.connect(self.path) as db:self.assertTrue(self.store.pending_storyboard_write(db))
        displayed=next(x for x in self.store.get(self.pid)['events'] if x['id']==event['id'])
        self.assertFalse(json.loads(displayed['payload'])['isolation_safe'])

    def test_managed_import_without_file_or_library_write_is_aborted(self):
        from video_flow.art_import import create as import_image,recover as recover_imports
        plan=self.plan();assets=self.root/'assets.json';expected=self.hash(assets)
        with patch('video_flow.art_import.os.link',side_effect=OSError('simulated image write failure')):
            with self.assertRaises(OSError):
                import_image(self.store,self.pid,'reference',self.script,'C001',plan['id'],str(self.source.relative_to(self.path)),expected,'no-file-import')
        self.assertEqual(self.store.events(self.pid,'art_import')[0]['state'],'pending')
        recover_imports(self.store)
        self.assertEqual(self.store.events(self.pid,'art_import')[0]['state'],'aborted')
        self.assertEqual(self.hash(assets),expected)

    def test_unreferenced_import_conflict_is_isolated_after_unrelated_library_change(self):
        from video_flow.art_import import create as import_image,recover as recover_imports
        plan=self.plan();assets=self.root/'assets.json';expected=self.hash(assets)
        with patch('video_flow.art_import.write_atomic',side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                import_image(self.store,self.pid,'reference',self.script,'C001',plan['id'],str(self.source.relative_to(self.path)),expected,'changed-library')
        event=self.store.events(self.pid,'art_import')[0];candidate=json.loads(event['payload'])['candidate']
        library=json.loads(assets.read_text());library['items'].append({'id':'L900','kind':'location','prompt':'其他场景','references':[]})
        assets.write_text(json.dumps(library,ensure_ascii=False))
        recover_imports(self.store)
        event=self.store.event_by_id(self.pid,event['id']);payload=json.loads(event['payload'])
        self.assertEqual(event['state'],'conflict');self.assertTrue(payload['isolation_safe'])
        self.assertTrue((self.root/candidate['file']).is_file())
        with self.store.connect(self.path) as db:self.assertFalse(self.store.pending_storyboard_write(db))
        with self.assertRaisesRegex(Conflict,'不能重复生成'):self.plan()

    def test_import_conflict_is_not_isolated_if_target_is_referenced(self):
        from video_flow.art_import import create as import_image,recover as recover_imports
        plan=self.plan();assets=self.root/'assets.json';expected=self.hash(assets)
        with patch('video_flow.art_import.write_atomic',side_effect=OSError('simulated library write failure')):
            with self.assertRaises(OSError):
                import_image(self.store,self.pid,'reference',self.script,'C001',plan['id'],str(self.source.relative_to(self.path)),expected,'referenced-conflict')
        candidate=json.loads(self.store.events(self.pid,'art_import')[0]['payload'])['candidate']
        config=json.loads(self.config.read_text());config['characters'][0]['reference']=candidate['file'];self.config.write_text(json.dumps(config))
        (self.root/candidate['file']).write_bytes(b'changed')
        recover_imports(self.store)
        event=self.store.events(self.pid,'art_import')[0]
        self.assertEqual(event['state'],'conflict');self.assertNotEqual(json.loads(event['payload']).get('isolation_safe'),True)
        with self.store.connect(self.path) as db:self.assertTrue(self.store.pending_storyboard_write(db))

    def test_reference_selection_recovery_does_not_overwrite_conflict(self):
        plan=self.plan()
        self.run_art('import',self.root,'C001',self.source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
        asset_file=self.root/'assets.json';candidate=json.loads(asset_file.read_text())['items'][0]['candidates'][0]
        expected=self.hash(asset_file)
        with patch('video_flow.art_reference.write_atomic',side_effect=OSError('interrupted before write')):
            with self.assertRaises(OSError):select_candidate(self.store,self.pid,self.script,'C001',plan['id'],candidate['id'],expected,'测试检查','interrupted')
        data=json.loads(asset_file.read_text());data['items'][0]['prompt']='外部修改';asset_file.write_text(json.dumps(data))
        changed=asset_file.read_bytes();recover_selections(self.store)
        self.assertEqual(self.store.events(self.pid,'art_ref_select')[0]['state'],'conflict')
        self.assertEqual(asset_file.read_bytes(),changed)

    def test_real_engine_managed_frame_selection_and_binding(self):
        from video_flow.art_plan import create as frame_plan
        from video_flow.art_bind import bind as bind_frame,select_candidate as select_frame
        from video_flow.server import Server
        segment=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(self.pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
        board=self.root/'shots.json';board.write_text(json.dumps({'shots':[{'id':'S001','action':'等待','art_refs':[]}]}))
        assets=self.root/'assets.json';assets.write_text(json.dumps({'items':[{'id':'F001','kind':'frame','prompt':'测试首帧','references':[]}]}))
        self.store.review(self.pid,segment,'分镜','pass','测试分镜',version=1,script_id=self.script,require_engine=True)
        self.store.set_stage(self.pid,segment,'首帧',1,require_engine=True)
        plan=frame_plan(self.store,self.pid,segment,shot,2,self.script,'F001','frame-plan')
        from video_flow.art_import import create as import_image
        with self.assertRaisesRegex(Conflict,'版本已变化'):
            import_image(self.store,self.pid,'frame',self.script,'F001',plan['id'],str(self.source.relative_to(self.path)),self.hash(assets),'stale-frame-import',segment,shot,1)
        self.assertFalse(self.store.events(self.pid,'art_import'))
        server=Server(('127.0.0.1',0),self.store);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            args=[python_binary(),'-m','video_flow.cli','--port',str(server.server_port),'art-import',self.pid,'--scope','frame',
                  '--script-id',self.script,'--engine-asset','F001','--plan-id',plan['id'],'--source-path',str(self.source.relative_to(self.path)),
                  '--expected-sha256',self.hash(assets),'--request-key','frame-import','--segment',segment,'--shot',shot,'--version','2']
            self.assertEqual(json.loads(subprocess.run(args,check=True,capture_output=True,text=True).stdout)['state'],'completed')
        finally:
            server.shutdown();server.server_close();thread.join()
        candidate=json.loads(assets.read_text())['items'][0]['candidates'][0]
        selected=select_frame(self.store,self.pid,segment,shot,2,self.script,'F001',plan['id'],candidate['id'],self.hash(assets),'测试色块','frame-select')
        self.assertEqual(selected['state'],'completed')
        result=bind_frame(self.store,self.pid,segment,shot,2,self.script,'F001',self.hash(board),'frame-bind',plan['id'])
        self.assertEqual(result['state'],'completed')
        self.assertEqual(json.loads(board.read_text())['shots'][0]['first_frame'],candidate['file'])

    def test_frame_import_recovers_verified_image_only_write(self):
        from video_flow.art_plan import create as frame_plan
        from video_flow.art_import import create as import_image,recover as recover_imports
        segment=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(self.pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
        board=self.root/'shots.json';board.write_text(json.dumps({'shots':[{'id':'S001','action':'等待','art_refs':[]}]}))
        assets=self.root/'assets.json';assets.write_text(json.dumps({'items':[{'id':'F001','kind':'frame','prompt':'测试首帧','references':[]}]}))
        self.store.review(self.pid,segment,'分镜','pass','测试分镜',version=1,script_id=self.script,require_engine=True)
        self.store.set_stage(self.pid,segment,'首帧',1,require_engine=True)
        plan=frame_plan(self.store,self.pid,segment,shot,2,self.script,'F001','frame-plan')
        with patch('video_flow.art_import.write_atomic',side_effect=OSError('simulated library write failure')):
            with self.assertRaises(OSError):
                import_image(self.store,self.pid,'frame',self.script,'F001',plan['id'],str(self.source.relative_to(self.path)),self.hash(assets),'frame-interrupted',segment,shot,2)
        candidate=json.loads(self.store.events(self.pid,'art_import')[0]['payload'])['candidate']
        recover_imports(self.store)
        self.assertEqual(self.store.events(self.pid,'art_import')[0]['state'],'completed')
        self.assertEqual(json.loads(assets.read_text())['items'][0]['candidates'][0],candidate)

    def test_unaccepted_reference_is_visible_and_file_integrity_checked(self):
        from video_flow.frame_candidates import image_bytes
        plan=self.plan()
        self.run_art('import',self.root,'C001',self.source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
        state=self.store.get(self.pid);candidate=state['reference_candidates'][0]
        self.assertEqual((candidate['engine_asset_id'],candidate['kind'],candidate['status']),('C001','character','downloaded'))
        self.assertTrue(candidate['file_present'])
        image,contents=image_bytes(self.store,self.pid,plan['id'],candidate['candidate_id'],'reference')
        self.assertEqual(hashlib.sha256(contents).hexdigest(),candidate['sha256'])
        image.write_bytes(b'changed')
        with self.assertRaises((Conflict,FileNotFoundError)):
            image_bytes(self.store,self.pid,plan['id'],candidate['candidate_id'],'reference')
        image.unlink()
        self.assertFalse(self.store.get(self.pid)['reference_candidates'][0]['file_present'])

    def test_reference_plan_surfaces_interrupted_art_as_a_clue(self):
        segment=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        job=self.store.start_job(self.pid,{'kind':'art','segment_id':segment,'request_key':'progress:jparent:art'})
        self.store.update_job(self.pid,job,'unknown',detail='工作结果待核实')
        result=self.plan()
        self.assertEqual(result['uncertain_art_jobs'][0]['job_id'],job)
        self.assertEqual(result['uncertain_art_jobs'][0]['codex_job_id'],'jparent')

    def test_shared_reference_is_automatically_observed_once_and_respects_unknown(self):
        from video_flow.visual_observation import schedule_reference_candidate
        plan=self.plan()
        self.run_art('import',self.root,'C001',self.source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
        candidate=json.loads((self.root/'assets.json').read_text())['items'][0]['candidates'][0]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.request_reference_observation',return_value={'id':'start','state':'running'}) as launch:
            self.assertEqual(schedule_reference_candidate(self.store,self.pid)['id'],'start')
            self.assertEqual(launch.call_args.args[2:6],(self.script,'C001',candidate['id'],plan['id']))
            request={'scope':'reference','script_id':self.script,'candidate':{'engine_asset_id':'C001','candidate_id':candidate['id'],'plan_id':plan['id']}}
            with self.store.connect(self.path,True) as db:self.store.event(db,'visual_request',{'request':request},'unknown','unknown-ref')
            self.assertIsNone(schedule_reference_candidate(self.store,self.pid))
            self.assertEqual(launch.call_count,1)
            self.store.set_paused(self.pid,True)
            self.assertIsNone(schedule_reference_candidate(self.store,self.pid))

    def test_failed_reference_observation_retries_only_after_inputs_change(self):
        from video_flow.visual_observation import schedule_reference_candidate
        plan=self.plan()
        self.run_art('import',self.root,'C001',self.source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
        candidate=json.loads((self.root/'assets.json').read_text())['items'][0]['candidates'][0]
        selection={'engine_asset_id':'C001','candidate_id':candidate['id'],'plan_id':plan['id']}
        request={'scope':'reference','script_id':self.script,'candidate':selection}
        with self.store.connect(self.path,True) as db:
            self.store.event(db,'visual_request',{'request':request,'input':{'shot_context':'before'}},'failed','failed-ref')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation._reference_candidate',return_value={'shot_context':'before'}) as inputs, \
             patch('video_flow.visual_observation.request_reference_observation',return_value={'id':'new','state':'running'}) as launch:
            self.assertIsNone(schedule_reference_candidate(self.store,self.pid));launch.assert_not_called()
            inputs.return_value={'shot_context':'after'}
            self.assertEqual(schedule_reference_candidate(self.store,self.pid)['id'],'new')
            self.assertEqual(launch.call_count,1)
            with self.store.connect(self.path,True) as db:db.execute("UPDATE events SET state='unknown' WHERE id='failed-ref'")
            self.assertIsNone(schedule_reference_candidate(self.store,self.pid));self.assertEqual(launch.call_count,1)

    def test_reference_observation_finishing_during_pause_waits_for_resume(self):
        from video_flow.visual_observation import observe_bound_frame,request_reference_observation
        plan=self.plan()
        self.run_art('import',self.root,'C001',self.source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
        candidate=json.loads((self.root/'assets.json').read_text())['items'][0]['candidates'][0]
        def fake(root,path,sha,**kwargs):
            self.store.set_paused(self.pid,True)
            return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['一','二'],'uncertainties':[]}
        tasks=[]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
            request=request_reference_observation(self.store,self.pid,self.script,'C001',candidate['id'],plan['id'],'pause-reference',launch=tasks.append)
            tasks[0]()
            self.assertEqual(self.store.event_by_id(self.pid,request['id'])['state'],'completed')
            followups=[e for e in self.store.events(self.pid,'local_continuation','pending') if '参考图观察已完成' in e['payload']]
            self.assertEqual(len(followups),1)
            self.assertIsNone(self.store.claim_rollback(self.pid))
            self.store.set_paused(self.pid,False)
            self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],followups[0]['id'])

    def test_missing_reference_candidate_queues_diagnostic_without_approval(self):
        from video_flow.visual_observation import schedule_reference_candidate
        plan=self.plan()
        self.run_art('import',self.root,'C001',self.source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
        candidate=json.loads((self.root/'assets.json').read_text())['items'][0]['candidates'][0]
        (self.root/candidate['file']).unlink()
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.request_reference_observation') as launch:
            schedule_reference_candidate(self.store,self.pid);schedule_reference_candidate(self.store,self.pid)
            events=[e for e in self.store.events(self.pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='参考图候选无法观察']
            self.assertEqual(len(events),1);launch.assert_not_called()
            self.assertEqual(json.loads(events[0]['payload'])['candidate']['candidate_id'],candidate['id'])
            self.assertIn('参考图候选待排查',(self.path/'项目状态.md').read_text())

    def test_reference_failure_after_recovery_creates_new_diagnostic(self):
        from video_flow.visual_observation import schedule_reference_candidate
        plan=self.plan()
        self.run_art('import',self.root,'C001',self.source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
        candidate=json.loads((self.root/'assets.json').read_text())['items'][0]['candidates'][0]
        target=self.root/candidate['file'];original=target.read_bytes();target.unlink()
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.visual_observation.request_reference_observation',return_value={'id':'started','state':'running'}):
            schedule_reference_candidate(self.store,self.pid)
            first=next(e for e in self.store.events(self.pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='参考图候选无法观察')
            with self.store.connect(self.path,True) as db:db.execute("UPDATE events SET state='claimed' WHERE id=?",(first['id'],))
            target.write_bytes(original)
            self.assertEqual(schedule_reference_candidate(self.store,self.pid)['id'],'started')
            target.unlink();schedule_reference_candidate(self.store,self.pid);schedule_reference_candidate(self.store,self.pid)
            pending=[e for e in self.store.events(self.pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='参考图候选无法观察']
            self.assertEqual(len(pending),1);self.assertNotEqual(pending[0]['id'],first['id'])

    def test_shared_reference_requires_acceptance_before_dependent_plan(self):
        plan=self.accepted_candidate()
        with self.assertRaisesRegex(Conflict,'尚未在当前剧本版本'):
            create_plan(self.store,self.pid,self.script,'L001','scene-before')
        result=accept(self.store,self.pid,self.script,'C001',plan['id'],self.hash(self.config),'accept')
        state=self.store.get(self.pid);self.assertEqual(state['assets'][0]['id'],result['asset_id'])
        self.assertEqual(state['assets'][0]['review'],'uninspected')
        scene=create_plan(self.store,self.pid,self.script,'L001','scene-after')
        self.assertEqual(scene['references'][0]['asset_id'],'C001')
        self.assertEqual(scene['references'][0]['sha256'],self.hash(self.root/json.loads(self.config.read_text())['characters'][0]['reference']))

    def test_cli_and_http_reference_workflow(self):
        from video_flow.server import Server
        server=Server(('127.0.0.1',0),self.store)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        def cli(*args):
            result=subprocess.run([python_binary(),'-m','video_flow.cli','--port',str(server.server_port),*args],check=True,capture_output=True,text=True)
            return json.loads(result.stdout)
        try:
            plan=cli('art-ref-plan',self.pid,'--script-id',self.script,'--engine-asset','C001','--request-key','cli-plan')
            imported=cli('art-import',self.pid,'--scope','reference','--script-id',self.script,'--engine-asset','C001',
                         '--plan-id',plan['id'],'--source-path',str(self.source.relative_to(self.path)),
                         '--expected-sha256',self.hash(self.root/'assets.json'),'--request-key','cli-import')
            self.assertEqual(imported['state'],'completed')
            asset_file=self.root/'assets.json';candidate=json.loads(asset_file.read_text())['items'][0]['candidates'][0]
            chosen=cli('art-ref-select',self.pid,'--script-id',self.script,'--engine-asset','C001','--plan-id',plan['id'],
                       '--candidate',candidate['id'],'--expected-sha256',self.hash(asset_file),'--note','本地色块测试，不代表角色质量','--request-key','cli-select')
            self.assertEqual(chosen['state'],'completed')
            args=('art-ref-accept',self.pid,'--script-id',self.script,'--engine-asset','C001','--plan-id',plan['id'],'--expected-sha256',self.hash(self.config),'--request-key','cli-accept')
            result=cli(*args)
            self.assertEqual(result['state'],'completed');self.assertEqual(cli(*args),result)
            self.assertEqual(self.store.get(self.pid)['assets'][0]['review'],'uninspected')
        finally:
            server.shutdown();server.server_close();thread.join()

    def test_sandbox_cli_uses_file_queue_for_reference_workflow(self):
        from video_flow.ipc import monitor
        from video_flow.server import Server
        server=Server(('127.0.0.1',0),self.store)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        stop=threading.Event()
        queue_thread=threading.Thread(target=monitor,args=(self.store,server.server_port,stop),daemon=True);queue_thread.start()
        fallback="""import errno,runpy,sys,urllib.error,urllib.request
def denied(*args,**kwargs): raise urllib.error.URLError(PermissionError(errno.EPERM,'sandbox'))
urllib.request.urlopen=denied
sys.argv=['video_flow.cli']+sys.argv[1:]
runpy.run_module('video_flow.cli',run_name='__main__')
"""
        def cli(*args):
            result=subprocess.run([python_binary(),'-c',fallback,'--port',str(server.server_port),'--project-dir',str(self.path),*args],check=True,capture_output=True,text=True,timeout=15)
            return json.loads(result.stdout)
        try:
            plan=cli('art-ref-plan',self.pid,'--script-id',self.script,'--engine-asset','C001','--request-key','ipc-plan')
            imported=cli('art-import',self.pid,'--scope','reference','--script-id',self.script,'--engine-asset','C001',
                         '--plan-id',plan['id'],'--source-path',str(self.source.relative_to(self.path)),
                         '--expected-sha256',self.hash(self.root/'assets.json'),'--request-key','ipc-import')
            cli('art-ref-select',self.pid,'--script-id',self.script,'--engine-asset','C001','--plan-id',plan['id'],
                '--candidate',imported['candidate_id'],'--expected-sha256',self.hash(self.root/'assets.json'),
                '--note','本地色块测试，不代表角色质量','--request-key','ipc-select')
            result=cli('art-ref-accept',self.pid,'--script-id',self.script,'--engine-asset','C001','--plan-id',plan['id'],'--expected-sha256',self.hash(self.config),'--request-key','ipc-accept')
            self.assertEqual(result['state'],'completed')
            self.assertEqual(self.store.get(self.pid)['assets'][0]['review'],'uninspected')
        finally:
            stop.set();queue_thread.join();server.shutdown();server.server_close();thread.join()

    def test_old_reference_needs_reviewed_reuse_after_script_change(self):
        plan=self.accepted_candidate();accept(self.store,self.pid,self.script,'C001',plan['id'],self.hash(self.config),'accept')
        self.store.add_segment(self.pid,{'position':1,'title':'等车','start':0,'end':5})
        v2=self.store.save_draft(self.pid,'B001 艾米仍在站台。');self.store.confirm_script(self.pid,v2,'confirm-v2')
        self.store.apply_script_impact(self.pid,v2,[],'参考图待核对')
        sync_scripts(self.store,self.pid)
        newer=self.plan(script=v2,key='new-plan')
        self.assertNotIn('existing_candidates',newer)
        with self.assertRaisesRegex(Conflict,'缺少匹配'):
            accept(self.store,self.pid,v2,'C001',newer['id'],self.hash(self.config),'wrong-accept')
        with self.assertRaisesRegex(ValueError,'实际检查证据'):
            self.plan(script=v2,key='missing-note',reuse=True)
        reuse=self.plan(script=v2,key='reviewed-reuse',reuse=True,note='已查看角色参考，人物外观与新版一致')
        result=accept(self.store,self.pid,v2,'C001',reuse['id'],self.hash(self.config),'reuse-accept')
        self.assertEqual(result['state'],'completed')
        self.assertEqual(len(list((self.root/'assets').glob('*.png'))),1)

    def test_interrupted_reference_acceptance_recovers_once(self):
        plan=self.accepted_candidate()
        def crash(path,text):write_atomic(path,text);raise OSError('模拟写后中断')
        with patch('video_flow.art_reference.write_atomic',side_effect=crash):
            with self.assertRaises(OSError):accept(self.store,self.pid,self.script,'C001',plan['id'],self.hash(self.config),'accept')
        self.assertEqual(self.store.events(self.pid,'art_reference')[0]['state'],'pending')
        recover(self.store);recover(self.store)
        self.assertEqual(self.store.events(self.pid,'art_reference')[0]['state'],'completed')
        self.assertEqual(len(self.store.get(self.pid)['assets']),1)
        self.assertIn('reference',json.loads(self.config.read_text())['characters'][0])

    def test_interrupted_acceptance_with_changed_file_requires_review(self):
        plan=self.accepted_candidate()
        def crash(path,text):write_atomic(path,text);raise OSError('模拟写后中断')
        with patch('video_flow.art_reference.write_atomic',side_effect=crash):
            with self.assertRaises(OSError):accept(self.store,self.pid,self.script,'C001',plan['id'],self.hash(self.config),'accept')
        image=self.root/json.loads(self.config.read_text())['characters'][0]['reference']
        image.write_bytes(b'changed after interruption')
        recover(self.store)
        self.assertEqual(self.store.events(self.pid,'art_reference')[0]['state'],'conflict')
        self.assertEqual(len(self.store.get(self.pid)['assets']),0)

    def test_changed_reference_invalidates_only_dependent_shots(self):
        plan=self.accepted_candidate();accept(self.store,self.pid,self.script,'C001',plan['id'],self.hash(self.config),'accept')
        first=self.store.add_segment(self.pid,{'position':1,'title':'受影响','start':0,'end':2})
        second=self.store.add_segment(self.pid,{'position':2,'title':'不受影响','start':2,'end':5})
        one=self.store.add_shot(self.pid,first,{'position':1,'title':'镜头一','engine_id':'S001'})
        two=self.store.add_shot(self.pid,second,{'position':1,'title':'镜头二','engine_id':'S002'})
        (self.root/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','art_refs':['F001'],'characters':[]},{'id':'S002','art_refs':['F002'],'characters':[]}]}))
        lib=json.loads((self.root/'assets.json').read_text());lib['items'] += [
            {'id':'F001','kind':'frame','prompt':'受影响','references':['L001']},
            {'id':'F002','kind':'frame','prompt':'不受影响','references':[]}]
        (self.root/'assets.json').write_text(json.dumps(lib))
        images=[]
        for segment,shot in ((first,one),(second,two)):
            images.append(self.store.add_asset(self.pid,{'kind':'image','path':str(self.source.relative_to(self.path)),
                'segment_id':segment,'shot_id':shot,'segment_version':1,'script_id':self.script}))
            self.store.review(self.pid,segment,'分镜','pass','本地测试审查记录',version=1,script_id=self.script)
        newer=self.plan(key='new-reference')
        red=self.root/'red.png'
        subprocess.run([str(self.ffmpeg),'-v','error','-f','lavfi','-i','color=c=red:s=32x32','-frames:v','1','-y',str(red)],check=True,capture_output=True)
        self.run_art('import',self.root,'C001',red,'--fingerprint',newer['fingerprint'],'--flow-plan-id',newer['id'])
        self.run_art('approve',self.root,'C001','--note','本地红色色块测试')
        accept(self.store,self.pid,self.script,'C001',newer['id'],self.hash(self.config),'accept-new')
        state=self.store.get(self.pid);assets={a['id']:a for a in state['assets']}
        self.assertEqual(assets[images[0]]['state'],'needs_review')
        self.assertEqual(assets[images[1]]['state'],'candidate')
        latest={}
        for review in reversed(state['reviews']):latest[review['segment_id']]=review['verdict']
        self.assertEqual(latest[first],'uninspected');self.assertEqual(latest[second],'pass')

    def test_switching_back_to_old_candidate_requires_new_acceptance(self):
        plan=self.accepted_candidate();accept(self.store,self.pid,self.script,'C001',plan['id'],self.hash(self.config),'accept')
        old=json.loads((self.root/'assets.json').read_text())['items'][0]['selected']
        newer=self.plan(key='new-reference')
        red=self.root/'red.png'
        subprocess.run([str(self.ffmpeg),'-v','error','-f','lavfi','-i','color=c=red:s=32x32','-frames:v','1','-y',str(red)],check=True,capture_output=True)
        self.run_art('import',self.root,'C001',red,'--fingerprint',newer['fingerprint'],'--flow-plan-id',newer['id'])
        self.run_art('approve',self.root,'C001','--note','本地红色色块测试')
        accept(self.store,self.pid,self.script,'C001',newer['id'],self.hash(self.config),'accept-new')
        self.run_art('approve',self.root,'C001','--candidate',old,'--note','选择旧色块')
        with self.assertRaisesRegex(Conflict,'最近接纳记录不一致'):
            create_plan(self.store,self.pid,self.script,'L001','scene-with-unaccepted-old')
        reuse=self.plan(key='reuse-old',reuse=True,note='已核对选择回旧色块')
        accept(self.store,self.pid,self.script,'C001',reuse['id'],self.hash(self.config),'reaccept-old')
        self.assertEqual(create_plan(self.store,self.pid,self.script,'L001','scene-after-reaccept')['references'][0]['candidate_id'],old)

    def test_new_reference_fences_already_submitted_video(self):
        from test_store import to_video
        plan=self.accepted_candidate();accept(self.store,self.pid,self.script,'C001',plan['id'],self.hash(self.config),'accept')
        segment=self.store.add_segment(self.pid,{'position':1,'title':'等车','start':0,'end':5})
        shot=self.store.add_shot(self.pid,segment,{'position':1,'title':'站台','engine_id':'S001'})
        (self.root/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','characters':['C001'],'art_refs':[]}]}))
        version=to_video(self.store,self.pid,segment)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':segment,'shot_id':shot,'request_key':'sent'})
        self.store.begin_video_submission(self.pid,job,require_storyboard=False);self.store.video_receipt(self.pid,job,'submitted','take1','remote1')
        new=self.plan(key='new-reference');red=self.root/'red.png'
        subprocess.run([str(self.ffmpeg),'-v','error','-f','lavfi','-i','color=c=red:s=32x32','-frames:v','1','-y',str(red)],check=True,capture_output=True)
        self.run_art('import',self.root,'C001',red,'--fingerprint',new['fingerprint'],'--flow-plan-id',new['id'])
        self.run_art('approve',self.root,'C001','--note','技术测试色块')
        accept(self.store,self.pid,self.script,'C001',new['id'],self.hash(self.config),'accept-new')
        state=self.store.get(self.pid)
        self.assertEqual((state['segments'][0]['stage'],state['segments'][0]['version']),('首帧',version+1))
        self.assertEqual(next(x for x in state['jobs'] if x['id']==job)['state'],'submitted')


if __name__=='__main__':unittest.main()
