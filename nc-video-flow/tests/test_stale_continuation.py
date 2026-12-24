"""Local wakeup for stale storyboards; no provider or Bot calls."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from video_flow.store import Store
from test_store import to_video


class StaleContinuationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.store=Store(self.tmp.name)
        self.project=self.store.create('自动复审',5,'9:16',1);self.pid=self.project['id']
        self.script=self.store.save_draft(self.pid,'剧本');self.store.confirm_script(self.pid,self.script,'confirm')
        self.seg=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        self.shot=self.store.add_shot(self.pid,self.seg,{'position':1,'title':'镜','engine_id':'S001'})
        self.path=Path(self.project['path']);production=self.path/'production';production.mkdir()
        self.board=production/'shots.json';self.original='{"shots":[{"id":"S001","action":"原动作"}]}'
        self.board.write_text(self.original);to_video(self.store,self.pid,self.seg,strict=True)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")

    def tearDown(self):self.tmp.cleanup()

    def change(self):self.board.write_text('{"shots":[{"id":"S001","action":"已变化"}]}')

    def test_deduplicated_local_event_can_continue_after_preview(self):
        with self.store.connect(self.path,True) as db:db.execute("UPDATE project SET state='预览完成'")
        self.change();eid=self.store.schedule_stale_storyboard(self.pid)
        self.assertIsNotNone(eid);self.assertIsNone(self.store.schedule_stale_storyboard(self.pid))
        event=self.store.event_by_id(self.pid,eid);payload=json.loads(event['payload'])
        self.assertEqual(payload['segment_ids'],[self.seg]);self.assertEqual(payload['reason'],'分镜需复审')
        self.assertFalse(any(e['id']==eid for _,e in self.store.pending_handoffs()))
        claim=self.store.claim_rollback(self.pid);self.assertEqual(claim['event_id'],eid)
        self.assertIsNone(self.store.schedule_stale_storyboard(self.pid))

    def test_finished_preview_stale_retry_is_bounded_then_escalates(self):
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE project SET state='预览完成'")
            db.execute("UPDATE segments SET stage='完成' WHERE id=?",(self.seg,))
        self.change();self.assertIsNotNone(self.store.schedule_stale_storyboard(self.pid))
        first=self.store.claim_rollback(self.pid);self.store.update_job(self.pid,first['job_id'],'completed')
        pending=self.store.events(self.pid,'local_continuation','pending')
        self.assertEqual(len(pending),1);self.assertEqual(json.loads(pending[0]['payload'])['reason'],'分镜需复审')
        second=self.store.claim_rollback(self.pid);self.store.update_job(self.pid,second['job_id'],'completed')
        self.assertFalse(self.store.events(self.pid,'local_continuation','pending'))
        self.assertTrue(self.store.events(self.pid,'coordination_required','pending'))
        self.assertIsNone(self.store.schedule_stale_storyboard(self.pid))

    def test_concurrent_monitors_only_create_one_event(self):
        self.change();barrier=threading.Barrier(3);results=[];errors=[]
        def run():
            try:
                barrier.wait();results.append(self.store.schedule_stale_storyboard(self.pid))
            except Exception as exc:errors.append(exc)
        threads=[threading.Thread(target=run) for _ in range(2)]
        for thread in threads:thread.start()
        barrier.wait()
        for thread in threads:thread.join()
        self.assertFalse(errors)
        self.assertEqual(sum(result is not None for result in results),1)
        self.assertEqual(len(self.store.events(self.pid,'local_continuation','pending')),1)

    def test_retired_wait_does_not_block_neighbor_storyboard_review(self):
        from video_flow.worker import claim_next_continuation
        self.change()
        with self.store.connect(self.path,True) as db:
            self.store.event(db,'budget_sync_pending',{'budget':'1'},'pending','budget-sync')
            self.store.event(db,'local_continuation',{'script_id':self.script,'reason':'预算增加'},'pending','budget-wait')
        self.store.recover_after_restart()
        event=self.store.schedule_stale_storyboard(self.pid)
        self.assertIsNotNone(event)
        self.assertEqual(claim_next_continuation(self.store,self.pid)['event_id'],event)
        self.assertEqual(self.store.event_by_id(self.pid,'budget-wait')['state'],'superseded')

    def test_claim_passes_stale_context_to_codex_start(self):
        from video_flow.worker import start
        self.change();self.store.schedule_stale_storyboard(self.pid);claim=self.store.claim_rollback(self.pid)
        fake=self.path/'fake-codex';fake.write_text('fixture')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1','VIDEO_FLOW_CODEX':str(fake)}), \
             patch('video_flow.engine.prepare',return_value=self.path/'production'), \
             patch('video_flow.worker.subprocess.Popen',return_value=SimpleNamespace(pid=12345)), \
             patch('video_flow.worker.threading.Thread'):
            start(self.store,self.pid,claim['job_id'])
        spec=json.loads((self.path/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
        for name in ('nc-drama','nc-drama-script','nc-drama-director','nc-drama-art','nc-drama-review','nc-drama-post'):
            self.assertIn('/skills/'+name+'/SKILL.md',spec['prompt'])
        self.assertIn('分镜或相邻交接发生变化需要复审',spec['prompt'])
        self.assertIn(self.seg,spec['prompt']);self.assertIn('必须等待用户二次确认',spec['prompt'])
        self.assertIn('不得新建段落或镜头',spec['prompt'])
        self.assertIn('本机会按时间轴为确定的输入安排临时预览',spec['prompt'])
        self.assertIn('不要另起重复剪辑',spec['prompt'])
        self.assertNotIn('通过 CLI 创建一个 0 至',spec['prompt'])

    def test_video_in_flight_needs_user_confirmation_and_no_automatic_wakeup(self):
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'video'})
        self.store.update_job(self.pid,job,'submitted');self.change()
        self.assertIsNone(self.store.schedule_stale_storyboard(self.pid))
        self.assertIn('二次确认',self.store.get(self.pid)['segments'][0]['storyboard_review_reason'])
        self.store.snapshot(self.path);self.assertIn('二次确认',(self.path/'项目状态.md').read_text())

    def test_media_binding_does_not_wake_codex(self):
        self.board.write_text('{"shots":[{"id":"S001","action":"原动作","first_frame":"frame.png","selected_take":"T1"}]}')
        self.assertIsNone(self.store.schedule_stale_storyboard(self.pid))
        self.assertFalse(self.store.events(self.pid,'local_continuation','pending'))

    def test_paused_held_and_pending_handoff_do_not_queue(self):
        self.change();self.store.set_paused(self.pid,True)
        self.assertIsNone(self.store.schedule_stale_storyboard(self.pid))
        self.store.set_paused(self.pid,False)
        with self.store.connect(self.path,True) as db:
            db.execute("DELETE FROM events WHERE kind='local_continuation'")
            db.execute("UPDATE events SET state='pending' WHERE id='confirm'")
        self.assertIsNone(self.store.schedule_stale_storyboard(self.pid))
        with self.store.connect(self.path,True) as db:db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
        (self.path/'production'/'workflow.json').write_text('{"hold":true}')
        self.assertIsNone(self.store.schedule_stale_storyboard(self.pid))

    def test_change_fixed_before_claim_does_not_start_codex(self):
        self.change();eid=self.store.schedule_stale_storyboard(self.pid)
        self.board.write_text(self.original)
        self.assertIsNone(self.store.claim_rollback(self.pid))
        self.assertEqual(self.store.event_by_id(self.pid,eid)['state'],'superseded')

    def test_running_codex_is_not_duplicated_then_change_is_scheduled(self):
        job=self.store.start_job(self.pid,{'kind':'codex','request_key':'running'})
        self.store.update_job(self.pid,job,'running');self.change()
        self.assertIsNone(self.store.schedule_stale_storyboard(self.pid))
        with self.store.connect(self.path,True) as db:db.execute("UPDATE jobs SET state='completed' WHERE id=?",(job,))
        self.assertIsNotNone(self.store.schedule_stale_storyboard(self.pid))

    def test_monitor_only_schedules_when_automation_enabled(self):
        self.change();stop=Mock();stop.wait.side_effect=[False,True]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0'}):self.store.monitor_snapshots(stop)
        self.assertFalse(self.store.events(self.pid,'local_continuation','pending'))
        stop.wait.side_effect=[False,True]
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}):self.store.monitor_snapshots(stop)
        self.assertEqual(len(self.store.events(self.pid,'local_continuation','pending')),1)


if __name__=='__main__':unittest.main()
