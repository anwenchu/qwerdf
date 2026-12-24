"""Regression coverage for non-financial fences that used to surround price lookup."""
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

from offline_video_transport import confirmed_reservations
from test_store import to_video
from video_flow.store import Conflict, Store

GROK='grok-imagine-video-1.5-lite'
SEEDANCE='doubao-seedance-2-0-260128'


@confirmed_reservations
class SubmissionLockingTests(unittest.TestCase):
    def setUp(self):
        root=tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        s=self.store=Store(root.name)
        p=s.create('提交核对',10,'9:16',budget='ignored',model=GROK,resolution='480p')
        pid=self.pid=p['id']
        self.script=s.save_draft(pid,'剧本')
        s.confirm_script(pid,self.script,'confirm')
        self.seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        shot=s.add_shot(pid,self.seg,{'position':1,'title':'镜','engine_id':'S001'})
        self.data=dict(kind='video_retake',segment_id=self.seg,shot_id=shot,request_key='one',issue_key='hand',
                       model=GROK,resolution='480p',duration=5,image_count=1)

    def test_parallel_requests_cannot_duplicate_a_take(self):
        def reserve(key):
            try:
                return self.store.start_job(self.pid,dict(self.data,request_key=key))
            except Conflict:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(reserve,('first','second')))
        self.assertEqual(results.count(None),1)
        self.assertEqual(len(self.store.get(self.pid)['jobs']),1)

    def test_identical_concurrent_requests_share_one_confirmation(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:self.store.start_job(self.pid,self.data),range(2)))
        self.assertEqual(results[0],results[1])
        self.assertEqual(len(self.store.get(self.pid)['jobs']),1)

    def test_paused_and_stale_requests_stay_blocked(self):
        s,p=self.store,self.pid
        s.set_paused(p,True)
        with self.assertRaisesRegex(Conflict,'暂停'):
            s.start_job(p,self.data)
        s.set_paused(p,False)
        s.rollback(p,self.seg,'剧本',1)
        with self.assertRaisesRegex(Conflict,'版本已变化'):
            s.start_job(p,dict(self.data,segment_version=1,script_id=self.script),require_version=True)
        self.assertFalse(s.get(p)['jobs'])

    def test_script_revision_cancels_only_the_affected_retake(self):
        s,p=self.store,self.pid
        other=s.add_segment(p,{'position':2,'title':'未变段','start':5,'end':10})
        shot=s.add_shot(p,other,{'position':1,'title':'镜','engine_id':'S002'})
        first=s.start_job(p,self.data)
        second=s.start_job(p,dict(self.data,segment_id=other,shot_id=shot,request_key='two'))
        new=s.save_draft(p,'新版剧本')
        s.confirm_script(p,new,'new')
        s.apply_script_impact(p,new,[self.seg],'仅第一段变化')
        self.assertEqual(s.job_status(p,first)['state'],'cancelled')
        self.assertEqual(s.job_status(p,second)['state'],'queued')
        self.assertEqual(json.loads(s.job_status(p,second)['detail'])['spec']['duration'],5)

    def test_switching_model_requires_new_manual_confirmation_for_queued_retake(self):
        s,p=self.store,self.pid
        to_video(s,p,self.seg)
        job=s.start_job(p,self.data)
        s.set_video_settings(p,SEEDANCE,'480p')
        with self.assertRaisesRegex(Conflict,'重新确认'):
            s.begin_video_submission(p,job,require_storyboard=False)
        self.assertEqual(s.job_status(p,job)['state'],'queued')
        self.assertFalse(s.events(p,'video_submitting'))

    def test_retakes_need_matching_model_even_at_enqueue(self):
        with self.assertRaisesRegex(Conflict,'重新确认'):
            self.store.start_job(self.pid,dict(self.data,model=SEEDANCE))
        self.assertFalse(self.store.get(self.pid)['jobs'])


class ProviderDurationTests(unittest.TestCase):
    def test_minimum_duration_applies_to_new_and_existing_projects(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root)
            with self.assertRaisesRegex(ValueError,'4 秒'):
                s.create('过短',None,'9:16',model=SEEDANCE,api_seconds=3)
            p=s.create('保留',None,'9:16',model=GROK,api_seconds=3)
            with self.assertRaisesRegex(ValueError,'4 秒'):
                s.set_video_settings(p['id'],SEEDANCE,'720p')
            saved=s.get(p['id'])
            self.assertEqual((saved['video_model'],saved['api_seconds']),(GROK,3))
            self.assertFalse(s.events(p['id'],'video_settings_changed'))
            s.create('允许',None,'9:16',model=SEEDANCE,api_seconds=4)

    def test_switch_does_not_change_dynamic_cap_or_history(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root)
            p=s.create('动态',None,'9:16',model=GROK,duration_mode='dynamic')
            pid=p['id']
            script=s.save_draft(pid,'剧本')
            s.confirm_script(pid,script,'confirm')
            s.set_video_settings(pid,SEEDANCE,'720p')
            saved=s.get(pid)
            self.assertEqual((saved['video_model'],saved['api_seconds'],saved['duration_mode']),(SEEDANCE,15,'dynamic'))
            self.assertEqual(saved['script_id'],script)
            self.assertFalse(saved['jobs'])
