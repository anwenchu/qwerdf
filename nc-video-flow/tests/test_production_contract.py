"""Offline production handoffs. No provider, image tools, services or real projects."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_frame_resolutions
import test_revision_integrity
from video_flow import (art_bind,art_definitions,art_import,art_plan,art_reference,context_write,
                        production_prompt,run_control,single_run,stage_repair,storyboard_write,
                        task_context,visual_observation)
from video_flow.production_script import compile_script
from video_flow.server import Handler
from video_flow.store import Store,Conflict


def put(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class OfflineProduction(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp=Path(temp.name)
        for guard in [*(patch('video_flow.'+m+'.ROOT',self.temp) for m in ('settings','worker','handoff','engine')),
                      patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}),
                      patch('subprocess.Popen',side_effect=AssertionError('offline fixture only'))]:
            guard.start()
            self.addCleanup(guard.stop)


class StageReceipts(OfflineProduction):
    def setUp(self):
        super().setUp()
        s=self.s=Store(self.temp)
        p=s.create('单段交接',5,'9:16',1)
        pid=self.pid=p['id']
        self.path=Path(p['path'])
        root=self.root=self.path/'production'
        root.mkdir()
        source='门口，甲把钥匙递给乙。'
        v=self.v=s.save_draft(pid,source)
        s.confirm_script(pid,v,'initial')
        single_run.configure(s,pid,1)
        self.begin(s.claim_event(pid,'initial')['job_id'])
        body,self.marker=compile_script(source,v)
        (root/'script.md').write_text(body)
        put(root/'.flow-script.json',self.marker)
        put(root/'project.json',{'characters':[dict(id='C001',name='甲',voice='低声')],'auto_flow':{'version':1,'authorized':True}})
        put(root/'shots.json',dict(shots=[]))
        put(root/'assets.json',dict(items=[]))
        put(root/'creative.json',dict(version=1,beats=[dict(id='B001')],script_sha256=self.marker['sha256']))

    def begin(self,job):
        self.contract=dict(job_id=job,script_id=self.v,run_id=self.s.get(self.pid)['single_run']['run_id'])
        self.s.begin_codex_launch(self.pid,job,contract=self.contract)

    def receipt(self,stage,eid,seg=None,version=None):
        return dict(**self.contract,stage=stage,outcome='done',segment_id=seg,segment_version=version,
                    evidence_ids=[eid],reason='完成本轮'+stage)

    def check(self,receipt):
        with self.s.connect(self.path) as db:
            job=db.execute('SELECT * FROM jobs WHERE id=?',(self.contract['job_id'],)).fetchone()
            return run_control.validate_result(self.s,db,job,receipt)['outcome']

    def commit(self,receipt):
        self.s.update_job(self.pid,self.contract['job_id'],'completed',result=receipt)
        p=self.s.get(self.pid)
        self.assertFalse(p['paused'])
        self.assertFalse(p['single_run']['terminal'])
        self.assertEqual(p['single_run']['used_submissions'],0)
        self.assertEqual(len(self.s.events(self.pid,'local_continuation','pending')),1)

    def board(self):
        s,pid,v=self.s,self.pid,self.v
        self.seg=seg=s.add_segment(pid,dict(position=1,title='递钥匙',start=0,end=5,script_id=v),True)
        shot=s.add_shot(pid,seg,dict(position=1,title='甲',engine_id='S001',version=1,script_id=v),True)
        fields=dict(seconds=5,purpose='交接',visual='门口',action='伸手',camera='双人中景',start_state='甲持钥匙',
                    end_state='乙接住钥匙',prompt='甲递出钥匙',beat_refs=['B001'],characters=['C001'])
        self.written=storyboard_write.apply(s,pid,seg,1,v,sha(self.root/'shots.json'),dict(S001=fields),'动作检查','board',
                    metadata=dict(script_sha256=self.marker['sha256'],required_beats=self.marker['required_beats']))
        for h in (shot,None,None):
            s.review(pid,seg,'分镜','pass','逐镜及段落核对',h,1,v,require_engine=True)
        self.review,self.obsolete=[row['id'] for row in s.get(pid)['reviews'] if row['shot_id'] is None]

    def test_only_actual_latest_review_bridges_a_single_advance(self):
        self.board()
        old=self.receipt('分镜',self.review,self.seg,1)
        self.assertEqual(self.check(old),'done')
        result=self.s.set_stage(self.pid,self.seg,'首帧',1,require_engine=True)
        new=self.receipt('分镜',self.review,self.seg,2)
        self.assertEqual(self.check(old),'superseded')
        self.assertEqual(self.check(new),'done')
        self.assertEqual(self.check({**new,'evidence_ids':[self.obsolete]}),'unknown')
        self.assertEqual(self.check({**new,'evidence_ids':[self.written['id']]}),'unknown')
        self.assertEqual(self.check({**new,'segment_id':None,'segment_version':None}),'unknown')
        self.assertEqual(self.check({**new,'stage':'首帧'}),'unknown')
        self.assertEqual(self.check({**new,'segment_id':'other'}),'unknown')
        self.assertEqual(self.check({**new,'evidence_ids':[result['id']]}),'done')
        self.commit(new)
        self.begin(self.s.claim_rollback(self.pid)['job_id'])
        for eid in (self.review,result['id']):
            self.assertEqual(self.check(self.receipt('分镜',eid,self.seg,2)),'unknown')

    def test_transaction_is_attributed_to_the_running_job_and_invalid_after_rollback(self):
        self.board()
        s,pid,seg=self.s,self.pid,self.seg
        with self.assertRaises(Conflict):
            s.set_stage(pid,seg,'首帧',1,require_engine=True,job_id='wrong')
        self.assertFalse(s.events(pid,'stage_advanced'))
        result=s.set_stage(pid,seg,'首帧',1,require_engine=True,job_id=self.contract['job_id'])
        self.assertEqual((result['from_stage'],result['from_version'],result['stage'],result['version']),('分镜',1,'首帧',2))
        self.assertEqual(len(s.events(pid,'stage_advanced')),1)
        s.rollback(pid,seg,'分镜',2,'调整动作')
        self.assertEqual(self.check(self.receipt('分镜',result['id'],seg,3)),'unknown')

    def test_managed_routes_return_the_committed_ids_and_keep_old_review_shape(self):
        self.board()
        h=Handler.__new__(Handler)
        h.command='POST'
        h.server=SimpleNamespace(store=self.s)
        h.check_origin=lambda:None
        h.reply=lambda status,body:body
        def call(action,**data):
            h.path=f'/api/projects/{self.pid}/segments/{self.seg}/'+action
            h.body=lambda:data
            return h.dispatch()
        body=dict(stage='分镜',version=1,script_id=self.v,verdict='pass',evidence='末帧动作衔接核对')
        self.assertEqual(call('review',**body),{'ok':True})
        with self.assertRaises(Conflict):call('review',**body,job_id='old')
        owner=self.contract['job_id']
        review=call('review',**body,job_id=owner)
        result=call('advance',stage='首帧',version=1,job_id=owner)
        self.assertIn(review['id'],result['review_ids'])
        self.assertEqual(result['job_id'],owner)
        self.commit(self.receipt('分镜',result['id'],self.seg,result['version']))

    def test_art_definitions_continue_but_do_not_pass_frame_review(self):
        event=art_definitions.apply(self.s,self.pid,self.v,sha(self.root/'assets.json'),
            [dict(id='C001',kind='character',prompt='甲，门口，侧脸',references=[])],'角色定义','cast-def')
        self.assertEqual(self.check(self.receipt('剧本',event['id'])),'unknown')
        receipt=self.receipt('首帧',event['id'])
        self.assertEqual(self.check(receipt),'done')
        self.commit(receipt)
        self.assertFalse(self.s.get(self.pid)['reviews'])
        result=self.s.event_by_id(self.pid,'result-'+self.contract['job_id'])
        self.assertEqual(json.loads(result['payload'])['intermediate'],'art_definitions')


class RevisedFrame(OfflineProduction):
    def setup_revision(self):
        r=test_revision_integrity.RevisionIntegrityTests()
        r.setUp()
        self.addCleanup(r.doCleanups)
        r.setup_project()
        root=r.prod
        cfg=root/'project.json'
        data=json.loads(cfg.read_text())
        data['characters']=[dict(id='C001',name='甲',voice='低声')]
        put(cfg,data)
        put(root/'assets.json',dict(items=[]))
        board=root/'shots.json'
        shots=json.loads(board.read_text())
        shots['shots'][0].update(seconds=5,purpose='入场',visual='门口',camera='中景',start_state='门外',end_state='屋里',
                                 prompt='甲进门',characters=['C001'],beat_refs=['B001'])
        put(board,shots)
        r.s.review(r.pid,r.segs[0],'分镜','pass','逐镜核对',r.shots[0],1,r.old,require_engine=True)
        r.review(0)
        r.new_script('甲进门。\n\n乙收钥匙。')
        return r

    def test_new_script_overrides_pending_frame_in_the_actual_task(self):
        r=self.setup_revision()
        s,pid=r.s,r.pid
        job=s.claim_event(pid,'next')['job_id']
        p=s.get(pid)
        with patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'0'}):
            spec=task_context.prepare_task(s,p,next(x for x in p['jobs'] if x['id']==job),r.prod,'/stub/engine')
        self.assertEqual(production_prompt.task_scope(p)[0],'剧本')
        self.assertIn('--impact-fingerprint',spec.prompt)
        self.assertTrue(p['script_impact_pending'])
        self.assertEqual((p['script_impact']['base_script'],p['script_impact']['script_id']),(r.old,r.new))
        with self.assertRaises(Conflict):
            art_plan.create(s,pid,r.segs[0],r.shots[0],2,r.old,'F001','too-early')
        s.apply_script_impact(pid,r.new,[r.segs[1]],'只改乙的动作',*r.context())
        p=s.get(pid)
        self.assertFalse(p['script_impact_pending'])
        self.assertEqual([(seg['stage'],seg['script_id']) for seg in p['segments']],[('首帧',r.old),('分镜',r.new)])

    def test_retained_shot_uses_newly_accepted_cast_then_rechecks_on_change(self):
        r=self.setup_revision()
        s,pid,root=r.s,r.pid,r.prod
        s.apply_script_impact(pid,r.new,[r.segs[1]],'只改乙的动作',*r.context())
        s.set_segment_script(pid,r.segs[1],'乙收钥匙。',2,r.new)
        meta=json.loads((root/'.flow-script.json').read_text())
        board=root/'shots.json'
        shots=json.loads(board.read_text())
        shots.update(script_sha256=meta['sha256'],required_beats=meta['required_beats'])
        put(board,shots)
        put(root/'creative.json',dict(version=1,beats=[dict(id=b) for b in meta['required_beats']],script_sha256=meta['sha256']))
        library=root/'assets.json'
        art_definitions.apply(s,pid,r.new,sha(library),[
            dict(id='C001',kind='character',prompt='甲',references=[]),
            dict(id='F001',kind='frame',prompt='甲进门',references=['C001'])],'引用新稿接纳的甲','new-cast')
        role=root/'role.png'
        role.write_bytes(b'inert test bytes')
        with patch.object(art_reference,'_plan',return_value=dict(kind='character',fingerprint='f',references=[])):
            plan=art_reference.create_plan(s,pid,r.new,'C001','ref-plan')
            approved=dict(id='ref1',flow_plan_id=plan['id'],sha256=sha(role),file=role.name,fingerprint='f',status='approved')
            with patch.object(art_reference,'_approved',return_value=approved):
                art_reference.accept(s,pid,r.new,'C001',plan['id'],sha(root/'project.json'),'accept')
        ref=dict(asset_id='C001',candidate_id='ref1',sha256=sha(role),file=str(role))
        args=(s,pid,r.segs[0],r.shots[0],2,r.old)
        with patch.object(art_plan,'_plan',return_value=dict(kind='frame',fingerprint='ff',references=[ref])),patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'0'}):
            frame=art_plan.create(*args,'F001','frame')
            self.assertEqual((frame['segment_script_id'],frame['project_script_id']),(r.old,r.new))
            (root/'assets').mkdir()
            raw=b'inert candidate'
            data=json.loads(library.read_text())
            data['items'][0].update(selected='ref1',candidates=[approved])
            put(library,data)
            snapshot=dict(extension='.png',bytes=raw,sha256=hashlib.sha256(raw).hexdigest())
            with patch.object(art_import,'inspect_source',return_value=snapshot):
                imported=art_import.create(s,pid,'frame',r.old,'F001',frame['id'],'fixture.png',sha(library),
                                           'import',r.segs[0],r.shots[0],2)
            candidate=json.loads(library.read_text())['items'][1]['candidates'][0]
            descriptor=dict(engine_asset_id='F001',candidate_id=imported['candidate_id'],plan_id=frame['id'])
            observed=visual_observation._candidate_frame(*args,descriptor)
            self.assertEqual(observed['references'][0]['candidate_id'],'ref1')
            art_bind.select_candidate(*args,'F001',frame['id'],candidate['id'],sha(library),'实际选图检查','select')
            with patch.object(art_bind,'_approved',return_value=candidate):
                art_bind.bind(*args,'F001',sha(board),'bind',frame['id'])
            self.assertEqual(visual_observation._bound_frame(*args)['references'],observed['references'])
            self.assertTrue(visual_observation.observation_inputs_current(r.path,root,observed))
            cfg=root/'project.json'
            original=cfg.read_bytes()
            data=json.loads(original)
            data['characters'][0]['name']='新身份'
            put(cfg,data)
            self.assertFalse(visual_observation.observation_inputs_current(r.path,root,observed))
            cfg.write_bytes(original)
            with s.connect(r.path,True) as db:
                s.event(db,'art_reference',dict(script_id=r.new,engine_asset_id='C001',candidate_id='ref2',asset_sha256='other'),'completed')
            with self.assertRaises(Conflict):art_plan.create(*args,'F001','frame')
            with self.assertRaises(Conflict):visual_observation._candidate_frame(*args,descriptor)
            with self.assertRaises(Conflict):visual_observation._bound_frame(*args)

    def test_visual_scope_tracks_wardrobe_location_and_transitive_reference(self):
        library=[dict(id='F1',references=['L1']),dict(id='L1',references=['C1']),dict(id='C1')]
        config={'locations':[{'id':'L1','name':'门厅'}],'characters':[{'id':'C1','name':'甲'}],
                'costumes':[{'id':'W1','name':'灰衣'}],'style':'自然光'}
        def capture():
            return visual_observation._project_scope(json.dumps(config).encode(),{'wardrobe':'W1'},library,'F1')
        original=capture()
        config['characters'].append({'id':'C9','name':'无关演员'})
        self.assertTrue(visual_observation._same_observation_input(original,capture()))
        for key in ('locations','characters','costumes'):
            with self.subTest(key=key):
                entry=config[key][0]
                entry['modified']=True
                self.assertFalse(visual_observation._same_observation_input(original,capture()))
                del entry['modified']

    def test_unrelated_cast_preserves_approval_and_real_change_has_the_same_repair_reason(self):
        t=test_frame_resolutions.FrameResolutionTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        c=t.c
        text,meta=compile_script('剧本',c.script)
        (c.prod/'script.md').write_text(text)
        put(c.prod/'.flow-script.json',meta)
        cfg=c.prod/'project.json'
        cast=[dict(id='C001',name='甲',voice='低声')]
        put(cfg,dict(characters=cast))
        t.attach(t.soft)
        t.review()
        c.store.review(c.pid,c.seg,'首帧','pass','整段核对',None,2,c.script,require_engine=True)
        c.store.set_stage(c.pid,c.seg,'视频',2,require_engine=True)
        def gates():
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}),c.store.connect(c.path) as db:
                project=db.execute('SELECT * FROM project').fetchone()
                segment=db.execute('SELECT * FROM segments WHERE id=?',(c.seg,)).fetchone()
                return (c.store.completed_frame_review_problem(db,c.path,project,segment,2),
                        stage_repair._blocker(c.store,db,c.path,project,segment,'首帧'))
        self.assertEqual(gates(),('',''))
        context_write.apply(c.store,c.pid,c.script,sha(cfg),dict(characters=cast+[dict(id='C099',name='无关演员')]),
                            '不影响当前段','new-extra',affected=[])
        self.assertEqual(gates(),('',''))
        self.assertEqual(c.store.get(c.pid)['visual_observations'][0]['context_state'],'matched')
        put(cfg,dict(characters=cast,style='黑白写实'))
        problem,repair=gates()
        self.assertTrue(problem)
        self.assertEqual(problem,repair)
        self.assertEqual(c.store.get(c.pid)['visual_observations'][0]['context_state'],'changed')
