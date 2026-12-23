"""Segment scope changes at the video queue, permit and receipt boundaries."""
import json
from unittest.mock import patch

from test_payment import _PaymentFixture
from video_flow import executor, managed_preflight, video_dispatch
from video_flow.segment_control import SegmentPaused


class SegmentPaymentTests(_PaymentFixture):
    single = False

    def set_paused(self, flag=True):
        # Inject the committed flag at a precise point inside the delivery path.
        with self.store.connect(self.path, True) as db:
            db.execute('UPDATE segments SET paused=? WHERE id=?', (flag,self.job_data['segment_id']))

    def claim(self):
        video_dispatch.enqueue(self.store, self.pid, self.job)
        return video_dispatch.claim(self.store, self.pid)

    def check_deferred(self, work):
        self.assertEqual(self.status()['state'], 'queued')
        self.assertEqual(self.store.event_by_id(self.pid,work['event_id'])['state'], 'pending')
        self.assertFalse(self.store.events(self.pid, 'video_authorization'))
        self.assertFalse(self.store.events(self.pid, 'local_continuation', 'pending'))
        self.assertIsNone(video_dispatch.claim(self.store,self.pid))
        self.set_paused(False)
        self.assertEqual(video_dispatch.claim(self.store,self.pid), work)
        self.assertIsNone(video_dispatch.claim(self.store,self.pid))

    def test_new_dispatch_and_retry_quote_require_active_segment(self):
        self.set_paused()
        with self.assertRaises(SegmentPaused):
            video_dispatch.enqueue(self.store,self.pid,self.job)
        with self.assertRaises(SegmentPaused):
            self.store.begin_video_submission(self.pid,self.job,require_storyboard=False)
        self.assertFalse(self.store.events(self.pid,'video_dispatch'))
        self.set_paused(False)
        self.store.begin_video_submission(self.pid,self.job,require_storyboard=False)
        self.store.video_receipt(self.pid,self.job,'failed',detail='未提交')
        self.set_paused()
        with patch.object(executor, '_managed_plan') as plan, self.assertRaises(SegmentPaused):
            executor.retry_plan(self.store,self.pid,self.job)
        plan.assert_not_called()

    def test_restart_keeps_unsent_work_and_skips_paused_segment_in_queue(self):
        segment = self.store.add_segment(self.pid,dict(position=2,start=5,end=10,title='下一段'))
        shot = self.store.add_shot(self.pid,segment,dict(position=1,title='第二镜',engine_id='S002'))
        first = self.claim()
        self.set_paused()
        video_dispatch.recover(self.store)
        other = self.store.start_job(self.pid,dict(kind='video',segment_id=segment,shot_id=shot,request_key='next'))
        video_dispatch.enqueue(self.store,self.pid,other)
        self.assertEqual(video_dispatch.claim(self.store,self.pid)['job_id'],other)
        self.assertEqual(self.store.event_by_id(self.pid,first['event_id'])['state'],'pending')
        self.assertEqual(self.status()['state'],'queued')

    def test_pause_after_claim_does_not_look_like_a_failed_submit(self):
        work = self.claim()
        self.set_paused()
        with patch.object(executor,'_submit_claimed') as submit:
            video_dispatch._run(self.store,self.pid,work)
        submit.assert_not_called()
        self.check_deferred(work)

    def test_pause_after_claim_before_transaction_does_not_report_failure(self):
        work = self.claim()
        begin = self.store.begin_video_submission
        def race(*args, **kwargs):
            self.set_paused()
            return begin(*args,**kwargs)
        with patch.object(self.store,'begin_video_submission',side_effect=race), \
                patch.object(self.store,'note_queued_video_block') as block:
            video_dispatch._run(self.store,self.pid,work)
        block.assert_not_called()
        self.check_deferred(work)

    def test_pause_during_request_planning_releases_only_unissued_work(self):
        work = self.claim()
        self.store.begin_video_submission(self.pid,self.job,require_storyboard=False)
        self.set_paused()
        self.assertFalse(self.store.validate_video_handoff(self.pid,self.job))
        video_dispatch.finish(self.store,self.pid,work['event_id'],self.job)
        self.check_deferred(work)

    def test_pause_between_handoff_and_authorization_preserves_same_dispatch(self):
        work = self.claim()
        job = self.store.begin_video_submission(self.pid,self.job,require_storyboard=False)
        def handoff(*args):
            self.set_paused()
            return True
        with patch.object(self.store,'validate_video_handoff',side_effect=handoff), \
                patch.object(executor,'_managed_plan',return_value=self.plan()), \
                patch('video_flow.submission_permit.issue') as issue, \
                patch.object(executor.subprocess,'run') as transport:
            executor._submit_claimed(self.store,self.pid,self.job,self.store.get(self.pid),
                                     self.production,job)
        issue.assert_not_called()
        transport.assert_not_called()
        video_dispatch.finish(self.store,self.pid,work['event_id'],self.job)
        self.assertEqual(len(self.store.events(self.pid,'video_submitting','superseded')),1)
        self.check_deferred(work)
        permit = self.authorize()
        self.assertEqual(permit['job_id'],self.job)
        self.assertEqual(len(self.store.events(self.pid,'video_authorization')),1)

    def test_pause_fences_final_check_but_never_requeues_an_issued_permit(self):
        self.claim()
        permit = self.authorize()
        self.set_paused()
        with self.assertRaises(SegmentPaused):
            self.verify(permit)
        with self.assertRaises(SegmentPaused):
            managed_preflight.validate(self.production,{}, {},self.job,'S001')
        with self.store.connect(self.path,True) as db:
            job = db.execute('SELECT * FROM jobs WHERE id=?',(self.job,)).fetchone()
            self.assertFalse(self.store.defer_unissued_video(db,job))
        self.store.recover_after_restart()
        video_dispatch.recover(self.store)
        self.assertEqual(self.status()['state'],'unknown')
        self.assertIsNone(video_dispatch.claim(self.store,self.pid))
        self.tasks.write_text(json.dumps({'takes':[self.take(permit)]}))
        with patch.object(executor,'poll') as poll:
            executor._poll_project(self.store,self.pid)
        poll.assert_called_once_with(self.store,self.pid,self.job)
        self.assertEqual(self.status()['remote_id'],'remote-1')
        self.set_paused(False)
        self.assertIsNone(video_dispatch.claim(self.store,self.pid))
        self.assertEqual(len(self.store.events(self.pid,'video_authorization')),1)
