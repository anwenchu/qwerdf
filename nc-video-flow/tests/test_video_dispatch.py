import json
import tempfile
import threading
import unittest
import os
import time
from unittest.mock import patch
from video_flow import video_dispatch
from video_flow.store import Store


class VideoDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=Store(self.tmp.name);p=self.store.create('提交队列',5,'9:16',1);self.pid=p['id']
        script=self.store.save_draft(self.pid,'剧本');self.store.confirm_script(self.pid,script,'start')
        initial=self.store.claim_event(self.pid,'start')['job_id'];self.store.update_job(self.pid,initial,'cancelled')
        self.seg=self.store.add_segment(self.pid,{'position':1,'title':'段','start':0,'end':5})
        shot=self.store.add_shot(self.pid,self.seg,{'position':1,'title':'镜'})
        self.job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':shot,'request_key':'video'})

    def test_duplicate_requests_and_concurrent_claim_are_idempotent(self):
        a=video_dispatch.enqueue(self.store,self.pid,self.job)
        self.assertEqual(video_dispatch.enqueue(self.store,self.pid,self.job),a)
        results=[];threads=[threading.Thread(target=lambda:results.append(video_dispatch.claim(self.store,self.pid))) for _ in range(2)]
        for thread in threads:thread.start()
        for thread in threads:thread.join()
        self.assertEqual(sum(result is not None for result in results),1)
        self.assertEqual(len(self.store.events(self.pid,'video_dispatch')),1)

    def test_waiting_dispatch_remains_visible_after_many_activities(self):
        snapshot=self.store.path_for(self.pid)/'项目状态.md'
        self.assertIn('任务已创建，尚未请求提交',snapshot.read_text())
        event=video_dispatch.enqueue(self.store,self.pid,self.job)['id']
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            for _ in range(50):self.store.event(db,'routine_activity',{})
            self.store.touch(db)
        self.assertIn(event,{row['id'] for row in self.store.get(self.pid)['events']})
        self.assertIn('等待后台提交（尚未确认供应商受理）',snapshot.read_text())
        self.assertIn('视频等待后台提交',snapshot.read_text())
        self.store.update_job(self.pid,self.job,'cancelled')
        self.assertNotIn('视频等待后台提交',(self.store.path_for(self.pid)/'项目状态.md').read_text())

    def test_corrupt_dispatch_is_isolated_and_does_not_block_next_job(self):
        first=video_dispatch.enqueue(self.store,self.pid,self.job)['id']
        shot=self.store.add_shot(self.pid,self.seg,{'position':2,'title':'镜二'})
        second=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':shot,'request_key':'other'})
        video_dispatch.enqueue(self.store,self.pid,second)
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute('UPDATE events SET payload=? WHERE id=?',('{invalid',first))
        self.assertEqual(video_dispatch.claim(self.store,self.pid)['job_id'],second)
        self.assertEqual(self.store.event_by_id(self.pid,first)['state'],'conflict')
        self.assertEqual(video_dispatch.enqueue(self.store,self.pid,self.job)['state'],'conflict')
        self.assertIn('视频提交队列记录损坏待核对',(self.store.path_for(self.pid)/'项目状态.md').read_text())
        self.assertTrue(any('视频提交队列损坏' in e['payload'] for e in self.store.events(self.pid,'local_continuation','pending')))

    def test_corrupt_claimed_dispatch_does_not_break_restart_recovery(self):
        event=video_dispatch.enqueue(self.store,self.pid,self.job)['id'];video_dispatch.claim(self.store,self.pid)
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute('UPDATE events SET payload=? WHERE id=?',('{invalid',event))
        video_dispatch.recover(self.store)
        self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'conflict')

    def test_unreadable_project_does_not_stop_other_project_recovery(self):
        event=video_dispatch.enqueue(self.store,self.pid,self.job)['id'];video_dispatch.claim(self.store,self.pid)
        projects=[{'id':'unreadable','legacy':False},{'id':self.pid,'legacy':False}]
        real_path=self.store.path_for
        def path(project_id):
            if project_id=='unreadable':raise OSError('unavailable')
            return real_path(project_id)
        with patch.object(self.store,'list',return_value=projects),patch.object(self.store,'path_for',side_effect=path):
            with self.assertLogs(level='WARNING'):
                video_dispatch.recover(self.store)
        self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'pending')

    def test_restart_requeues_only_definitely_unstarted_work(self):
        event=video_dispatch.enqueue(self.store,self.pid,self.job)['id'];video_dispatch.claim(self.store,self.pid)
        video_dispatch.recover(self.store)
        self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'pending')
        video_dispatch.claim(self.store,self.pid)
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE jobs SET state='unknown' WHERE id=?",(self.job,))
        video_dispatch.recover(self.store)
        self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'unknown')
        self.assertIsNone(video_dispatch.claim(self.store,self.pid))

    def test_uncertain_launcher_is_not_replayed_and_late_receipt_can_resolve_it(self):
        event=video_dispatch.enqueue(self.store,self.pid,self.job)['id'];work=video_dispatch.claim(self.store,self.pid)
        video_dispatch._launch_unknown(self.store,self.pid,event)
        self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'unknown')
        diagnostic=self.store.events(self.pid,'local_continuation','pending')[0]
        self.assertIn('视频提交启动待核实',diagnostic['payload'])
        self.assertIsNone(video_dispatch.claim(self.store,self.pid))
        video_dispatch.finish(self.store,self.pid,event,self.job)
        self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'unknown')
        self.store.update_job(self.pid,self.job,'submitted')
        video_dispatch.finish(self.store,self.pid,event,self.job)
        self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'completed')
        self.assertEqual(self.store.event_by_id(self.pid,diagnostic['id'])['state'],'superseded')

    def test_uncertain_launcher_diagnostic_is_claimed_with_no_resubmit_instruction(self):
        from types import SimpleNamespace
        from video_flow.worker import start
        event=video_dispatch.enqueue(self.store,self.pid,self.job)['id'];video_dispatch.claim(self.store,self.pid)
        video_dispatch._launch_unknown(self.store,self.pid,event)
        diagnostic=self.store.events(self.pid,'local_continuation','pending')[0]
        claimed=self.store.claim_rollback(self.pid)
        self.assertEqual(claimed['event_id'],diagnostic['id'])
        project=self.store.path_for(self.pid);fake=project/'fake-codex';fake.write_text('fixture')
        production=project/'production';production.mkdir()
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0','VIDEO_FLOW_CODEX':str(fake)}), \
             patch('video_flow.engine.prepare',return_value=production), \
             patch('video_flow.worker.subprocess.Popen',return_value=SimpleNamespace(pid=12345)), \
             patch('video_flow.worker.threading.Thread'):
            start(self.store,self.pid,claimed['job_id'])
        spec=json.loads((project/'drafts'/('codex-'+claimed['job_id']+'.spec.json')).read_text())
        self.assertIn('不得重新提交',spec['prompt']);self.assertIn(self.job,spec['prompt'])

    def test_monitor_serializes_one_project_and_respects_pause(self):
        shot=self.store.add_shot(self.pid,self.seg,{'position':2,'title':'镜二'})
        second=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':shot,'request_key':'video-2'})
        video_dispatch.enqueue(self.store,self.pid,self.job);video_dispatch.enqueue(self.store,self.pid,second)
        self.store.set_paused(self.pid,True)
        self.assertIsNone(video_dispatch.claim(self.store,self.pid))
        self.store.set_paused(self.pid,False)
        first_started=threading.Event();second_started=threading.Event();release=threading.Event();stop=threading.Event()
        def submit(store,pid,job):
            if job==self.job:first_started.set();release.wait(3)
            else:second_started.set()
            store.update_job(pid,job,'completed')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.executor.submit',side_effect=submit):
            monitor=threading.Thread(target=video_dispatch.monitor,args=(self.store,stop,.03));monitor.start()
            try:
                self.assertTrue(first_started.wait(2));self.assertFalse(second_started.wait(.15))
                release.set();self.assertTrue(second_started.wait(2))
                deadline=time.monotonic()+2
                while time.monotonic()<deadline and self.store.event_by_id(self.pid,'video-dispatch-'+second)['state']!='completed':time.sleep(.02)
                self.assertEqual(self.store.event_by_id(self.pid,'video-dispatch-'+second)['state'],'completed')
            finally:stop.set();release.set();monitor.join(3)
        self.assertFalse(monitor.is_alive())

    def test_pre_submit_failure_schedules_one_local_diagnostic(self):
        event=video_dispatch.enqueue(self.store,self.pid,self.job)['id']
        work=video_dispatch.claim(self.store,self.pid)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.executor.submit',side_effect=ValueError('前置条件未满足')):
            video_dispatch._run(self.store,self.pid,work)
        self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'failed')
        pending=self.store.events(self.pid,'local_continuation','pending')
        self.assertEqual(len(pending),1);self.assertIn('视频提交前检查未通过',pending[0]['payload'])
        self.assertEqual(self.store.claim_rollback(self.pid)['event_id'],pending[0]['id'])

    def test_busy_projects_do_not_starve_later_project(self):
        from unittest.mock import Mock
        fake=Mock();fake.list.return_value=[{'id':str(i)} for i in range(5)]
        release=threading.Event();fifth=threading.Event();started=set();lock=threading.Lock();ready=threading.Event();stop=threading.Event()
        def run(_store,pid,_work):
            with lock:
                started.add(pid)
                if len(started)>=4:ready.set()
            if pid=='4':fifth.set()
            else:release.wait(2)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.video_dispatch.claim',side_effect=lambda _store,pid:{'job_id':pid,'event_id':pid}), \
             patch('video_flow.video_dispatch._run',side_effect=run):
            thread=threading.Thread(target=video_dispatch.monitor,args=(fake,stop,.02));thread.start()
            try:
                self.assertTrue(ready.wait(2));release.set();self.assertTrue(fifth.wait(2))
            finally:stop.set();release.set();thread.join(3)
        self.assertFalse(thread.is_alive())

    def test_unexpected_worker_exit_marks_unstarted_request_failed_without_resubmit(self):
        event=video_dispatch.enqueue(self.store,self.pid,self.job)['id'];stop=threading.Event()
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.video_dispatch._run',side_effect=RuntimeError('worker failed')) as run:
            thread=threading.Thread(target=video_dispatch.monitor,args=(self.store,stop,.02));thread.start()
            try:
                deadline=time.monotonic()+2
                while time.monotonic()<deadline and self.store.event_by_id(self.pid,event)['state']!='failed':time.sleep(.02)
                self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'failed')
                self.assertEqual(run.call_count,1)
                self.assertEqual(len(self.store.events(self.pid,'local_continuation','pending')),1)
            finally:stop.set();thread.join(3)

    def test_unexpected_worker_exit_during_submission_remains_unknown(self):
        event=video_dispatch.enqueue(self.store,self.pid,self.job)['id'];stop=threading.Event()
        def fail(store,pid,work):
            with store.connect(store.path_for(pid),True) as db:
                db.execute("UPDATE jobs SET state='submitting' WHERE id=?",(work['job_id'],))
            raise RuntimeError('worker failed')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.video_dispatch._run',side_effect=fail) as run:
            thread=threading.Thread(target=video_dispatch.monitor,args=(self.store,stop,.02));thread.start()
            try:
                deadline=time.monotonic()+2
                while time.monotonic()<deadline and self.store.event_by_id(self.pid,event)['state']!='unknown':time.sleep(.02)
                self.assertEqual(self.store.event_by_id(self.pid,event)['state'],'unknown')
                self.assertEqual(next(j for j in self.store.get(self.pid)['jobs'] if j['id']==self.job)['state'],'unknown')
                self.assertEqual(run.call_count,1)
            finally:stop.set();thread.join(3)

    def test_rollback_after_queue_claim_cancels_before_provider_submission(self):
        from test_store import to_video
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('回退排队视频',5,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            version=to_video(store,pid,seg)
            job=store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'video'})
            video_dispatch.enqueue(store,pid,job);work=video_dispatch.claim(store,pid)
            store.rollback(pid,seg,'分镜',version)
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
                 patch('video_flow.executor._submit_claimed') as provider:
                video_dispatch._run(store,pid,work)
                provider.assert_not_called()
            self.assertEqual(next(j for j in store.get(pid)['jobs'] if j['id']==job)['state'],'cancelled')

    def test_resolved_pre_submit_diagnostic_is_not_started(self):
        event=video_dispatch.enqueue(self.store,self.pid,self.job)['id'];work=video_dispatch.claim(self.store,self.pid)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.executor.submit',side_effect=ValueError('未启动')):
            video_dispatch._run(self.store,self.pid,work)
        diagnostic=self.store.events(self.pid,'local_continuation','pending')[0]
        video_dispatch.enqueue(self.store,self.pid,self.job)
        self.assertIsNone(self.store.claim_rollback(self.pid))
        self.assertEqual(self.store.event_by_id(self.pid,diagnostic['id'])['state'],'superseded')

    def test_repeated_pre_submit_failure_is_bounded_and_visible(self):
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
             patch('video_flow.executor.submit',side_effect=ValueError('未启动')):
            for attempt in range(3):
                video_dispatch.enqueue(self.store,self.pid,self.job)
                video_dispatch._run(self.store,self.pid,video_dispatch.claim(self.store,self.pid))
                if attempt<2:
                    diagnostic=self.store.claim_rollback(self.pid)
                    self.assertIsNotNone(diagnostic)
                    self.store.update_job(self.pid,diagnostic['job_id'],'cancelled')
            self.assertEqual(len(self.store.events(self.pid,'coordination_required','pending')),1)
            self.assertFalse(self.store.events(self.pid,'local_continuation','pending'))
            self.assertEqual(next(j for j in self.store.get(self.pid)['jobs'] if j['id']==self.job)['state'],'queued')

            alert=self.store.events(self.pid,'coordination_required','pending')[0]['id']
            video_dispatch.enqueue(self.store,self.pid,self.job)
            with patch('video_flow.executor.submit',side_effect=lambda store,pid,job:store.update_job(pid,job,'submitted')):
                video_dispatch._run(self.store,self.pid,video_dispatch.claim(self.store,self.pid))
            self.assertEqual(self.store.event_by_id(self.pid,alert)['state'],'superseded')
