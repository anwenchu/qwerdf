"""Regression scenarios for waits, restart and unrelated work."""
import json
import unittest

import test_scheduler_decisions
from test_store import to_video

class ContinuationRecoveryTests(unittest.TestCase):
    def begin(self, single=False):
        t=self.scene=test_scheduler_decisions.SchedulerTests()
        self.addCleanup(t.doCleanups)
        t.begin(single)
        return t,t.s,t.p

    def test_second_block_runs_the_third_segment_without_retrying_either_block(self):
        t,s,p=self.begin()
        a,b,c=[t.segment(i,3)[0] for i in (1,2,3)]
        for sid,expected in [(a,[b,c]),(b,[c]),(c,[])]:
            self.assertEqual(t.finish('blocked',[],'分镜',segment_id=sid,segment_version=1),'blocked')
            events=s.events(p,'local_continuation','pending')
            self.assertEqual([json.loads(e['payload'])['segment_ids'] for e in events],[expected] if expected else [])
            if expected: t.claim()
        self.assertIsNone(s.claim_rollback(p))
        self.assertTrue(s.progress(p)['waiting'])
        self.assertEqual([r['status'] for r in s.get(p)['segments']],['blocked']*3)
        self.assertEqual(len(s.events(p,'coordination_required','pending')),1)

    def test_waiting_provider_enters_preview_once_and_never_in_single_mode(self):
        for single in (False,True):
            with self.subTest(single=single):
                t,s,p=self.begin(single)
                a,sh=t.segment(1,1)
                to_video(s,p,a)
                j=s.start_job(p,dict(kind='video',segment_id=a,shot_id=sh,request_key='film'))
                s.update_job(p,j,'submitted')
                self.assertEqual(t.finish('waiting_provider',[j],segment_id=a,segment_version=3),'waiting_provider')
                if single:
                    self.assertFalse(s.events(p,'local_continuation','pending'))
                else:
                    e,=s.events(p,'local_continuation','pending')
                    self.assertEqual(json.loads(e['payload'])['reason'],'视频等待期间制作预览')
                    claim=s.claim_rollback(p)
                    self.assertEqual(claim['edit']['kind'],'edit')
                    self.assertEqual(s.event_by_id(p,'preview-launch-'+claim['job_id'])['state'],'preparing')
                    self.assertIsNone(s.claim_rollback(p))

    def test_queued_dispatch_preview_is_rechecked_if_provider_returns_first(self):
        from video_flow import video_dispatch
        t,s,p=self.begin()
        a,sh=t.segment(1,1)
        to_video(s,p,a)
        j=s.start_job(p,dict(kind='video',segment_id=a,shot_id=sh,request_key='film'))
        video_dispatch.enqueue(s,p,j)
        self.assertEqual(t.finish('waiting_provider',[j],segment_id=a,segment_version=3),'waiting_provider')
        pending,=s.events(p,'local_continuation','pending')
        self.assertEqual(json.loads(pending['payload'])['action'],'waiting_preview')
        with s.connect(t.c.path,True) as db:
            db.execute("UPDATE jobs SET state='failed' WHERE id=?",(j,))
        self.assertIsNone(s.claim_rollback(p))

    def test_blocked_segment_does_not_hide_other_editable_footage(self):
        t,s,p=self.begin()
        a,_=t.segment(1)
        b,_=t.segment(2)
        with s.connect(t.c.path,True) as db:
            db.execute("UPDATE segments SET stage='剪辑' WHERE id=?",(b,))
        t.finish('blocked',[],'分镜',segment_id=a,segment_version=1)
        e,=s.events(p,'local_continuation','pending')
        self.assertEqual(json.loads(e['payload'])['reason'],'阻断期间制作预览')
        self.assertEqual(s.claim_rollback(p)['edit']['kind'],'edit')
        self.assertIsNone(s.claim_rollback(p))

    def test_restart_settles_visual_wait_only_once(self):
        for single in (False,True):
            with self.subTest(single=single):
                t,s,p=self.begin(single)
                a,sh=t.segment(1,1 if single else 2)
                if not single:b,_=t.segment(2,2)
                with s.connect(t.c.path,True) as db:
                    s.event(db,'visual_request',dict(request=dict(segment_id=a,shot_id=sh,
                        version=1,script_id=t.c.sid),auto_followup=True),'running','visual-a')
                self.assertEqual(t.finish('waiting_visual_review',['visual-a'],'首帧',segment_id=a,segment_version=1),'waiting_visual_review')
                s.recover_after_restart()
                s.recover_after_restart()
                self.assertEqual(s.event_by_id(p,'visual-a')['state'],'unknown')
                self.assertIn('观察',s.progress(p)['waiting'])
                if single:
                    self.assertEqual(s.get(p)['single_run']['terminal']['outcome'],'unknown')
                    self.assertIsNone(s.claim_rollback(p))
                else:
                    e,=s.events(p,'local_continuation','pending')
                    self.assertEqual(json.loads(e['payload'])['segment_ids'],[b])
                    self.assertEqual(len(s.events(p,'coordination_required','pending')),1)
