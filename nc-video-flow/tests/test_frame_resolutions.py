"""Evidence gates for still-frame defects, entirely local and model-free."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_art_bind
from video_flow import cli
from video_flow.store import Conflict,Store
from video_flow.visual_attachments import manifest_digest
from video_flow.visual_observation import observe_bound_frame


class FrameResolutionTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for context in (patch('video_flow.settings.ROOT',Path(temp.name)),
                        patch('video_flow.worker.ROOT',Path(temp.name)),
                        patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'1','VIDEO_FLOW_ENABLE_AUTOMATION':'0'}),
                        patch('subprocess.Popen',side_effect=AssertionError('no model or media tools'))):
            context.start()
            self.addCleanup(context.stop)
        self.c=c=test_art_bind.ArtBindTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        self.addCleanup(c.tearDown)
        with patch('video_flow.art_bind._approved',return_value=c.candidate):c.bind()
        self.issue={'name':'anatomy_objects','status':'issue','evidence':'柜台后面疑似多出一只手'}
        self.hard={'name':'reference_match','status':'unknown','critical':True,'evidence':'关键身份标志不清晰'}
        self.soft={'name':'scene_state','status':'unknown','critical':False,'evidence':'画外的路人不可见'}

    def observe(self,*checks):
        c=self.c
        def fake(_root,path,sha,**kwargs):
            return dict(image_path=path,sha256=sha,result='observation_only',observations=['柜台','钥匙'],uncertainties=[],checks=list(checks))
        return observe_bound_frame(c.store,c.pid,c.seg,c.shot,2,c.script,observer=fake)

    def attach(self,*checks):
        c=self.c
        self.obs=obs=self.observe(*checks)
        with c.store.connect(c.path,True) as db:
            c.store.event(db,'local_continuation',dict(project_id=c.pid,script_id=c.script,reason='首帧观察已完成',
                segment_ids=[c.seg],observation_ids=[obs['id']]),'pending','attached')
        self.job=job=c.store.claim_rollback(c.pid)['job_id']
        c.store.begin_codex_launch(c.pid,job)
        manifest=[dict(path='fixture.png',sha256=obs['sha256'],observation_id=obs['id'],asset_id=obs.get('asset_id'))]
        drafts=c.path/'drafts'
        (drafts/('codex-'+job+'.spec.json')).write_text(json.dumps(dict(job_id=job,visual_attachment_manifest=manifest)))
        (drafts/('codex-'+job+'.attachments.json')).write_text(json.dumps(dict(job_id=job,manifest_sha256=manifest_digest(manifest))))

    def review(self,verdict='pass',**extra):
        c=self.c
        c.store.review(c.pid,c.seg,'首帧',verdict,'检查镜头内人物与钥匙。',c.shot,2,c.script,
                       visual_job_id=self.job,visual_observation_id=self.obs['id'],**extra)

    def resolution(self,**other):
        return {**dict(observation_id=self.obs['id'],check='anatomy_objects',status='dismissed',
                       evidence='复核柜台玻璃的反光，手腕在玻璃边缘终止，对应左侧店员的左手。'),**other}

    def problem(self):
        c=self.c
        with c.store.connect(c.path) as db:
            p=db.execute('SELECT * FROM project').fetchone()
            seg=db.execute('SELECT * FROM segments WHERE id=?',(c.seg,)).fetchone()
            return Store.frame_visual_evidence_problem(db,c.path,p,seg)

    def test_legacy_issue_cannot_be_passed_or_dismissed_by_generic_text(self):
        self.attach(self.issue)
        with self.assertRaisesRegex(Conflict,'anatomy_objects'):self.review()
        for entry in [self.resolution(status='pending'),self.resolution(status='resolved'),
                      self.resolution(check='scene_state'),self.resolution(evidence='已检查'),
                      self.resolution(evidence=self.issue['evidence']),self.resolution(observation_id='other')]:
            with self.subTest(item=entry),self.assertRaises(Conflict):
                self.review(visual_resolutions=[entry])
        self.assertFalse(self.c.store.events(self.c.pid,'review_visual_evidence'))

    def test_only_critical_unknown_and_issues_require_individual_resolution(self):
        self.attach(self.issue,self.hard,self.soft)
        with self.assertRaisesRegex(Conflict,'reference_match'):
            self.review(visual_resolutions=[self.resolution()])
        decisions=[self.resolution(),self.resolution(check='reference_match',evidence='对照附图二，左领口银色燕形胸针和缺口均可见。')]
        self.review(visual_resolutions=decisions)
        self.assertEqual(self.problem(),'')
        link=self.c.store.get(self.c.pid)['reviews'][0]['visual_evidence']
        self.assertEqual(link['visual_resolutions'],decisions)

    def test_nonessential_unknown_and_legacy_observations_do_not_force_failure(self):
        self.attach(self.soft,dict(name='reference_match',status='unknown',evidence='空镜无人物对照'))
        self.review()
        self.assertEqual(self.problem(),'')

    def test_minor_issue_needs_no_form_or_new_whole_segment_review(self):
        self.attach(dict(name='scene_state',status='issue',critical=False,evidence='袖口折痕不同'))
        self.review()
        self.assertEqual(self.problem(),'')
        c=self.c
        with patch.dict(os.environ,VIDEO_FLOW_ENABLE_AUTOMATION='1',VIDEO_FLOW_SIMULATION='0'), \
                patch.object(c.store,'require_automatic_storyboard_inputs'), \
                patch.object(c.store,'require_downstream_shot_reviews'), \
                patch.object(c.store,'require_engine_direction'):
            result=c.store.set_stage(c.pid,c.seg,'视频',2,require_engine=True)
        self.assertEqual(result['frame_scope'],'shots')
        self.assertEqual(len(result['review_ids']),1)
        with c.store.connect(c.path) as db:
            project=db.execute('select * from project').fetchone()
            seg=db.execute('select * from segments where id=?',(c.seg,)).fetchone()
            self.assertEqual(Store.completed_frame_review_problem(db,c.path,project,seg,2),'')

    def test_minor_note_does_not_hide_a_real_error_or_break_older_receipts(self):
        self.attach(dict(self.issue,critical=False),self.hard)
        with self.assertRaisesRegex(Conflict,'reference_match'):
            self.review()
        self.review(visual_resolutions=[self.resolution(),self.resolution(check='reference_match',
            evidence='对照演员左耳轮廓与左眉的断点，身份标志看得清。')])
        self.assertEqual(self.problem(),'')
        self.observe(dict(self.issue,critical=True))
        self.assertIn('anatomy_objects',self.problem())

    def test_pending_may_be_recorded_without_approval(self):
        self.attach(self.issue)
        self.review('uninspected',visual_resolutions=[self.resolution(status='pending')])
        self.assertTrue(self.problem())
        self.assertEqual(self.c.store.get(self.c.pid)['reviews'][0]['verdict'],'uninspected')

    def test_unknown_criticality_must_be_a_real_boolean(self):
        with self.assertRaisesRegex(Conflict,'不完整'):
            self.observe({**self.hard,'critical':'false'})
        self.assertEqual(self.c.store.events(self.c.pid,'visual_observation'),[])

    def test_unlinked_manual_pass_cannot_override_observed_defect(self):
        c=self.c
        self.attach(self.issue)
        for shot in (c.shot,None):
            with self.assertRaisesRegex(Conflict,'anatomy_objects'):
                c.store.review(c.pid,c.seg,'首帧','pass','手工确认',shot,2,c.script)
        self.review(visual_resolutions=[self.resolution()])
        c.store.review(c.pid,c.seg,'首帧','pass','复看已处理的整段',None,2,c.script)
        with self.assertRaisesRegex(Conflict,'anatomy_objects'):
            c.store.review(c.pid,c.seg,'首帧','pass','无凭据覆盖',c.shot,2,c.script)

    def test_http_pass_rechecks_findings_before_stage_advance(self):
        from video_flow.server import Handler
        self.attach(self.hard)
        c=self.c
        handler=Handler.__new__(Handler)
        handler.command='POST'
        handler.path=f'/api/projects/{c.pid}/segments/{c.seg}/review'
        handler.server=SimpleNamespace(store=c.store)
        handler.check_origin=lambda:None
        handler.reply=lambda status,body:(status,body)
        decision=self.resolution(check='reference_match',evidence='复查图二左侧参考，两枚金色纽扣的数量和衣领位置一致。')
        handler.body=lambda:dict(stage='首帧',verdict='pass',evidence='图片与参考对照',shot_id=c.shot,
            version=2,script_id=c.script,visual_job_id=self.job,visual_observation_id=self.obs['id'],
            visual_resolutions=[decision])
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            self.assertEqual(handler.dispatch(),(200,{'ok':True}))
            c.store.review(c.pid,c.seg,'首帧','pass','复看已处理的整段',None,2,c.script,require_engine=True)
            self.observe(self.issue)
            with self.assertRaisesRegex(Conflict,'anatomy_objects'):
                c.store.set_stage(c.pid,c.seg,'视频',2,require_engine=True)
        self.assertEqual(c.store.get(c.pid)['segments'][0]['stage'],'首帧')

    def test_same_frame_new_observation_invalidates_a_previous_pass(self):
        self.attach()
        self.review()
        self.assertEqual(self.problem(),'')
        another=self.observe(self.issue)
        self.assertIn('anatomy_objects',self.problem())
        with self.assertRaises(Conflict):self.review()
        self.review(visual_resolutions=[self.resolution(observation_id=another['id'])])
        self.assertEqual(self.problem(),'')

    def test_different_image_old_finding_can_be_marked_repaired(self):
        c=self.c
        self.attach()
        payload={**self.obs,'sha256':hashlib.sha256(b'old').hexdigest(),'checks':[self.issue]}
        with c.store.connect(c.path,True) as db:
            c.store.event(db,'visual_observation',payload,'completed','old')
        self.review(visual_resolutions=[self.resolution(observation_id='old',status='resolved',
            evidence='旧图柜台后出现第三只手，新图玻璃处只有收银员右手与木质钥匙牌。')])
        self.assertEqual(self.problem(),'')

    def test_cli_sends_resolutions_as_json(self):
        self.attach(self.issue)
        c=self.c
        file=c.path/'review.json'
        file.write_text(json.dumps([self.resolution()]))
        with patch.object(sys,'argv',['cli','review',c.pid,c.seg,'--stage','首帧','--verdict','pass',
               '--version','2','--script-id',c.script,'--visual-job',self.job,'--visual-observation',
               self.obs['id'],'--shot',c.shot,'--visual-resolutions',str(file)]),patch.object(cli,'call',return_value={}) as send,patch('sys.stdout',io.StringIO()):
            cli.main()
        self.assertEqual(send.call_args.args[1]['visual_resolutions'],[self.resolution()])
