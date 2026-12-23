"""Deterministic wait cuts. No engine, model, network or media encoding."""
import json
import os
import unittest
from unittest.mock import Mock,patch

import test_scheduler_decisions
from test_store import to_video
from video_flow import executor,preview_recovery,scheduler,worker


class LocalPreviewDispatch(unittest.TestCase):
    def waiting(self):
        t=test_scheduler_decisions.SchedulerTests()
        self.addCleanup(t.doCleanups)
        t.begin()
        s,p=t.s,t.p
        a,shot=t.segment(1,1)
        to_video(s,p,a)
        video=s.start_job(p,dict(kind='video',segment_id=a,shot_id=shot,request_key='fixture'))
        s.update_job(p,video,'submitted')
        self.assertEqual(t.finish('waiting_provider',[video],segment_id=a,segment_version=3),'waiting_provider')
        event,=s.events(p,'local_continuation','pending')
        return s,p,video,event

    def test_monitor_launches_only_one_editor_and_no_model(self):
        s,p,video,event=self.waiting()
        stop=Mock()
        stop.wait.side_effect=[False,False,True]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}), \
             patch.object(worker,'start_claimed') as codex,patch.object(executor,'start_preview_thread') as render:
            worker.monitor_rollbacks(s,stop)
        codex.assert_not_called()
        render.assert_called_once()
        edit=render.call_args.args[2]
        self.assertEqual((edit['kind'],edit['state']),('edit','running'))
        self.assertEqual(s.event_by_id(p,event['id'])['state'],'claimed')
        self.assertEqual(s.event_by_id(p,'preview-launch-'+edit['id'])['state'],'preparing')
        self.assertEqual([j['id'] for j in s.get(p)['jobs'] if j['kind']=='video'],[video])

    def test_legacy_reason_and_localized_action_have_the_same_gate(self):
        for legacy in (True,False):
            with self.subTest(legacy=legacy):
                s,p,video,event=self.waiting()
                payload=json.loads(event['payload'])
                if legacy:payload.pop('action')
                else:payload['reason']='剪辑临时稿'
                with s.connect(s.path_for(p),True) as db:
                    db.execute('UPDATE events SET id=?,payload=? WHERE id=?',
                               ('early-event' if legacy else event['id'],json.dumps(payload),event['id']))
                claim=s.claim_rollback(p)
                self.assertEqual(claim['edit']['kind'],'edit')
                self.assertIsNone(s.claim_rollback(p))

    def test_late_failure_before_lease_cancels_edit_without_model_repair(self):
        s,p,video,event=self.waiting()
        edit=s.claim_rollback(p)['edit']
        s.update_job(p,video,'failed',detail='拒绝')
        # The result may already have been claimed. Do not rely on a pending flag.
        claim=s.claim_rollback(p)
        self.assertNotIn('edit',claim)
        with preview_recovery.launch(s,p,edit,s.path_for(p),{}) as lease:
            self.assertIsNone(lease)
        self.assertEqual(next(j['state'] for j in s.get(p)['jobs'] if j['id']==edit['id']),'cancelled')
        self.assertFalse(s.events(p,'preview_failed','pending'))

    def test_late_failure_after_lease_keeps_preview_historical(self):
        s,p,video,event=self.waiting()
        edit=s.claim_rollback(p)['edit']
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}), \
             preview_recovery.launch(s,p,edit,s.path_for(p),{}) as lease:
            self.assertIsNotNone(lease)
            s.update_job(p,video,'failed',detail='拒绝')
        with patch('video_flow.delivery.capture',return_value={}),patch('video_flow.delivery.publish'):
            s.finish_preview(p,edit['id'],preview={'path':'outputs/fixture.mp4','script_id':edit['script_id']})
        self.assertEqual(next(a['state'] for a in s.get(p)['assets'] if a['kind']=='preview'),'historical')
        self.assertFalse(s.events(p,'preview_ready','pending'))
        self.assertEqual(len(s.events(p,'video_result','pending')),1)

    def test_failed_edit_hands_off_a_local_only_repair(self):
        s,p,video,event=self.waiting()
        edit=s.claim_rollback(p)['edit']
        with patch('threading.Thread.start',side_effect=RuntimeError('no thread')),self.assertRaises(RuntimeError):
            executor.start_preview_thread(s,p,edit)
        self.assertEqual(len(s.events(p,'preview_failed','pending')),1)
        repair=s.claim_rollback(p)
        self.assertNotIn('edit',repair)
        with self.assertRaises(PermissionError):scheduler.require_submission_scope(s,p)
        self.assertEqual(next(j['state'] for j in s.get(p)['jobs'] if j['id']==video),'submitted')

    def test_hold_prevents_direct_render(self):
        s,p,video,event=self.waiting()
        edit=s.claim_rollback(p)['edit']
        root=s.path_for(p)/'production'
        root.mkdir(exist_ok=True)
        (root/'workflow.json').write_text('{"hold":{"reason":"stop"}}')
        with patch.object(preview_recovery,'launch') as launch:
            executor.render_preview(s,p,edit['id'],edit)
        launch.assert_not_called()
        failure,=s.events(p,'preview_failed','pending')
        self.assertIn('停止标记',failure['payload'])

    def test_unmanaged_engine_cannot_enter_direct_render(self):
        s,p,video,event=self.waiting()
        edit=s.claim_rollback(p)['edit']
        root=s.path_for(p)/'production'
        root.mkdir(exist_ok=True)
        for name,data in [('project',{}),('shots',{'shots':[{'id':'S001'}]}),('tasks',{'takes':[]})]:
            (root/(name+'.json')).write_text(json.dumps(data))
        with patch.object(preview_recovery,'launch') as launch:
            executor.render_preview(s,p,edit['id'],edit)
        launch.assert_not_called()
        failure,=s.events(p,'preview_failed','pending')
        self.assertIn('未启用受管预览',failure['payload'])

    def test_ambiguous_take_ids_require_local_repair_before_rendering(self):
        s,p,video,event=self.waiting()
        edit=s.claim_rollback(p)['edit']
        root=s.path_for(p)/'production'
        root.mkdir(exist_ok=True)
        take={'id':'duplicated','shot_id':'S001','status':'downloaded'}
        for name,data in [('project',{'auto_flow':{'version':1,'authorized':True}}),
                          ('shots',{'shots':[{'id':'S001'}]}),
                          ('tasks',{'takes':[dict(take,file='one.mp4'),dict(take,file='two.mp4')]})]:
            (root/(name+'.json')).write_text(json.dumps(data))
        with patch.object(preview_recovery,'launch') as launch:
            executor.render_preview(s,p,edit['id'],edit)
        launch.assert_not_called()
        failure,=s.events(p,'preview_failed','pending')
        self.assertIn('候选编号重复',failure['payload'])
        self.assertNotIn('edit',s.claim_rollback(p))
        with self.assertRaises(PermissionError):scheduler.require_submission_scope(s,p)

    def test_lost_preparing_lease_recovers_without_repeating_edit(self):
        s,p,video,event=self.waiting()
        edit=s.claim_rollback(p)['edit']
        s.recover_after_restart()
        preview_recovery.reconcile_preview(s,p,edit['id'])
        s.recover_after_restart()
        self.assertEqual(len(s.events(p,'preview_failed','pending')),1)
        self.assertEqual([j['state'] for j in s.get(p)['jobs'] if j['kind']=='edit'],['failed'])
