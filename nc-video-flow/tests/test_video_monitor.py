import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from video_flow import executor


class VideoMonitorTests(unittest.TestCase):
    def test_poll_and_download_errors_explain_wait_without_resubmission(self):
        store=Mock()
        job={'id':'j','kind':'video','state':'submitted','engine_take':'take','shot_id':'shot'}
        store.get.return_value={'jobs':[job],'shots':[{'id':'shot','engine_id':'S001'}],
                                'path':'/tmp/project','assets':[]}
        for status,expected,command in [('submitted','远端状态查询暂时失败','video_flow.poll_remote'),
                                         ('remote_succeeded','下载暂时失败','video_flow.download_remote')]:
            snapshot=(Path('/tmp/project'),dict(job,engine_id='S001'),{'id':'take','status':status})
            with self.subTest(status=status), patch('video_flow.payment.poll_snapshot',return_value=snapshot), \
                 patch.object(executor,'environment',return_value={}), \
                 patch.object(executor.subprocess,'run',return_value=SimpleNamespace(returncode=1)) as run:
                executor.poll(store,'p','j')
                self.assertIn(expected,store.note_video_monitor.call_args.args[2])
                self.assertIn(command,run.call_args.args[0])
                self.assertNotIn('submit',run.call_args.args[0])
        store.update_job.assert_not_called()

    def test_successful_poll_clears_previous_warning(self):
        store=Mock();job={'id':'j','state':'submitted','engine_take':'take','shot_id':'shot'}
        store.get.return_value={'jobs':[job],'shots':[{'id':'shot','engine_id':'S001'}],
                                'path':'/tmp/project','assets':[]}
        snapshot=(Path('/tmp/project'),dict(job,engine_id='S001'),{'id':'take','status':'submitted'})
        with patch('video_flow.payment.poll_snapshot',return_value=snapshot), \
             patch.object(executor,'environment',return_value={}), \
             patch.object(executor.subprocess,'run',return_value=SimpleNamespace(returncode=0)):
            executor.poll(store,'p','j')
        store.note_video_monitor.assert_called_once_with('p','j','视频已提交，等待生成')

    def test_slow_project_does_not_block_others_or_overlap_itself(self):
        store=Mock()
        store.list.return_value=[{'id':'slow'}, {'id':'fast'}]
        store.polling_project.side_effect=lambda pid: {'jobs':[{'id':pid+'-job','kind':'video','state':'submitted'}]}
        slow_started=threading.Event(); release=threading.Event(); fast_seen=threading.Event()
        calls=[];lock=threading.Lock()
        def poll(_store,pid,_job):
            with lock: calls.append(pid)
            if pid=='slow':
                slow_started.set();release.wait(3)
            else:fast_seen.set()
        stop=threading.Event()
        with patch.object(executor,'poll',side_effect=poll):
            thread=threading.Thread(target=executor.monitor,args=(store,stop,.03))
            thread.start()
            try:
                self.assertTrue(slow_started.wait(1))
                self.assertTrue(fast_seen.wait(1))
                time.sleep(.12)
                with lock:self.assertEqual(calls.count('slow'),1)
            finally:
                stop.set();release.set();thread.join(2)
        self.assertFalse(thread.is_alive())

    def test_one_failed_poll_does_not_skip_next_job(self):
        store=Mock();store.polling_project.return_value={'jobs':[{'id':'bad','kind':'video','state':'submitted'},
                                                      {'id':'good','kind':'video','state':'running'}]}
        def check(_store,_project,job):
            if job=='bad':raise RuntimeError('失败')
        with patch.object(executor,'poll',side_effect=check) as poll:
            executor._poll_project(store,'project')
        self.assertCountEqual([x.args[2] for x in poll.call_args_list],['bad','good'])
        store.note_video_monitor.assert_called_once_with('project','bad','视频状态检查意外中断；保留原任务，稍后重试查询')

    def test_each_cycle_polls_all_jobs_and_rotates_first_job(self):
        store=Mock()
        store.polling_project.return_value={'jobs':[{'id':str(i),'kind':'video','state':'submitted'} for i in range(9)]}
        with patch.object(executor,'poll') as poll:
            cursor=executor._poll_project(store,'project')
            executor._poll_project(store,'project',cursor)
        self.assertEqual(cursor,'0')
        self.assertCountEqual([x.args[2] for x in poll.call_args_list],list('012345678')*2)

    def test_slow_query_does_not_block_other_shots_in_same_project(self):
        store=Mock();store.polling_project.return_value={'jobs':[{'id':'slow','kind':'video','state':'submitted'},
                                                     {'id':'fast','kind':'video','state':'submitted'}]}
        slow=threading.Event();fast=threading.Event();release=threading.Event()
        def poll(_store,_pid,job):
            if job=='slow':slow.set();release.wait(2)
            else:fast.set()
        with patch.object(executor,'poll',side_effect=poll):
            thread=threading.Thread(target=executor._poll_project,args=(store,'p'));thread.start()
            try:self.assertTrue(slow.wait(1));self.assertTrue(fast.wait(1))
            finally:release.set();thread.join(3)
        self.assertFalse(thread.is_alive())
