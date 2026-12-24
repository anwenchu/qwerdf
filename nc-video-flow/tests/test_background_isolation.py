import tempfile
import json
import threading
import time
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from video_flow import synchronize, worker
from video_flow.store import Store


class BackgroundIsolationTests(unittest.TestCase):
    def test_known_codex_commands_show_safe_progress_and_completion(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('进度显示',5,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            job=store.claim_event(pid,'confirm')['job_id'];store.begin_codex_launch(pid,job)
            store.attach_codex_supervisor(pid,job,12345)
            log=Path(p['path'])/'drafts'/('codex-'+job+'.jsonl')
            command="python3 -m video_flow.cli preview p123 --request-key private-argument"
            event={'type':'item.started','item':{'id':'x','type':'command_execution','command':command}}
            log.write_text(json.dumps(event)+'\n')
            with patch('video_flow.worker.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout='video_flow.supervisor '+job)):
                worker.reconcile(store,pid,job)
                detail=next(j['detail'] for j in store.get(pid)['jobs'] if j['id']==job)
                self.assertIn('请求制作整片预览',detail);self.assertNotIn('private-argument',detail)
                event['type']='item.completed';log.write_text(json.dumps(event)+'\n')
                worker.reconcile(store,pid,job)
                self.assertIn('本地操作已结束',next(j['detail'] for j in store.get(pid)['jobs'] if j['id']==job))
                event['item']['exit_code']=2;log.write_text(json.dumps(event)+'\n')
                worker.reconcile(store,pid,job)
                self.assertIn('退出码 2',next(j['detail'] for j in store.get(pid)['jobs'] if j['id']==job))
        self.assertIn('读取项目状态',worker.command_progress('python3 -m video_flow.cli status p1'))
        self.assertIn('执行本地操作',worker.command_progress('cat /tmp/private-argument'))
        self.assertIn('执行本地操作',worker.command_progress('echo python3 -m video_flow.cli preview p1'))
        self.assertIn('请求制作整片预览',worker.command_progress("/bin/zsh -lc 'python3 -m video_flow.cli preview p1'"))
        segments=[{'id':'s'+'a'*32,'position':3},{'id':'s'+'b'*32,'position':4}]
        command='python3 -m video_flow.cli storyboard p '+segments[0]['id']+' draft.json'
        self.assertIn('段落 03',worker.command_progress(command,segments))
        self.assertNotIn('段落',worker.command_progress(command+' '+segments[1]['id'],segments))
        self.assertNotIn(segments[0]['id'],worker.command_progress(command,segments))
        for selector in ('--project-dir "/tmp/private path"',"--project-dir '/tmp/private path'",'--project-dir=/tmp/private-path'):
            progress=worker.command_progress('python3 -m video_flow.cli '+selector+' storyboard p '+segments[0]['id']+' draft.json',segments)
            self.assertIn('更新分镜（段落 03）',progress)
            self.assertNotIn('private',progress)
        self.assertIn('调整镜头顺序',worker.command_progress('python3 -m video_flow.cli shot-order p s file'))

    def test_verified_live_lock_wait_does_not_spend_failure_attempts(self):
        import os
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('引擎忙等待',5,'9:16',1);pid=project['id'];path=store.path_for(pid)
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            production=path/'production';production.mkdir();lock=production/'.operation.lock';lock.write_text(str(os.getpid()))
            self.assertTrue(worker.live_engine_lock(store.get(pid)))
            claim=store.claim_event(pid,'confirm')
            for _ in range(4):
                self.assertEqual(store.defer_codex_launch(pid,claim['job_id'],'引擎正在执行其他操作',delay=0,live_lock=True),'queued_local')
                self.assertEqual(store.event_by_id(pid,'confirm')['launch_attempts'],0)
                claim=store.claim_waiting_handoff(pid)
            self.assertFalse(store.events(pid,'coordination_required','pending'))
            with store.connect(path,True) as db:
                payload=json.loads(db.execute("SELECT payload FROM events WHERE id='confirm'").fetchone()['payload'])
                payload['engine_lock_wait_started']=time.time()-121
                db.execute("UPDATE events SET payload=? WHERE id='confirm'",(json.dumps(payload),))
            store.defer_codex_launch(pid,claim['job_id'],'引擎正在执行其他操作',delay=0,live_lock=True)
            self.assertEqual(store.event_by_id(pid,'confirm')['launch_attempts'],1)
            lock.write_text('not-a-pid');self.assertFalse(worker.live_engine_lock(store.get(pid)))

    def test_live_engine_lock_is_deferred_by_actual_launcher(self):
        import os,sys
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('引擎忙启动',5,'9:16',1);pid=project['id'];path=store.path_for(pid)
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            production=path/'production';production.mkdir();(production/'.operation.lock').write_text(str(os.getpid()))
            job=store.claim_event(pid,'confirm')['job_id']
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_CODEX':sys.executable}), \
                 patch('video_flow.engine.prepare',side_effect=ValueError('短剧引擎正在执行操作，稍后重试')), \
                 patch('video_flow.worker.subprocess.Popen') as launch:
                worker.start(store,pid,job)
                launch.assert_not_called()
            event=store.event_by_id(pid,'confirm')
            self.assertEqual(event['state'],'queued_local');self.assertEqual(event['launch_attempts'],0)

    def test_continuation_claim_skips_superseded_events_without_waiting(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('跳过过期续作',5,'9:16',1);pid=project['id'];path=store.path_for(pid)
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            with store.connect(path,True) as db:
                store.event(db,'local_continuation',{'script_id':'old','reason':'旧事件'},'pending','stale-one')
                store.event(db,'local_continuation',{'script_id':'old','reason':'旧事件'},'pending','stale-two')
                store.event(db,'local_continuation',{'script_id':script,'reason':'继续制作'},'pending','valid')
            claim=worker.claim_next_continuation(store,pid)
            self.assertEqual(claim['event_id'],'valid')
            self.assertEqual(store.event_by_id(pid,'stale-one')['state'],'superseded')
            self.assertEqual(store.event_by_id(pid,'stale-two')['state'],'superseded')

    def test_continuation_claim_does_not_spin_on_unchanged_blocker(self):
        store=Mock();store.next_local_event_id.return_value='blocked';store.claim_rollback.return_value=None
        self.assertIsNone(worker.claim_next_continuation(store,'project'))
        store.claim_rollback.assert_called_once_with('project')

    def test_corrupt_video_event_is_isolated_and_next_local_task_runs(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('损坏事件隔离',5,'9:16',1);pid=project['id'];path=store.path_for(pid)
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            with store.connect(path,True) as db:
                store.event(db,'video_result',{},'pending','broken')
                db.execute("UPDATE events SET payload='{bad' WHERE id='broken'")
                store.event(db,'local_continuation',{'script_id':script,'reason':'继续制作'},'pending','valid')
            claim=worker.claim_next_continuation(store,pid)
            self.assertEqual(claim['event_id'],'valid')
            self.assertEqual(store.event_by_id(pid,'broken')['state'],'conflict')
            self.assertEqual(store.event_by_id(pid,'broken')['payload'],'{bad')
            checks=store.events(pid,'local_continuation','pending')
            self.assertEqual(len(checks),1);self.assertIn('续作事件数据损坏',checks[0]['payload'])
            with store.connect(path,True) as db:
                for _ in range(45):store.event(db,'routine',{})
                store.touch(db)
            self.assertTrue(any(e['id']=='broken' for e in store.get(pid)['events']))
            self.assertIn('本地续作记录损坏待核对',(path/'项目状态.md').read_text())

    def test_legacy_wakeup_is_skipped_even_after_old_sync_completes(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('预算等待隔离',5,'9:16',1);pid=project['id'];path=store.path_for(pid)
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            with store.connect(path,True) as db:
                store.event(db,'budget_sync_pending',{'budget':'1'},'pending','budget')
                store.event(db,'local_continuation',{'script_id':script,'reason':'预算增加'},'pending','wait-budget')
                store.event(db,'local_continuation',{'script_id':script,'reason':'继续制作'},'pending','unrelated')
            claim=worker.claim_next_continuation(store,pid)
            self.assertEqual(claim['event_id'],'unrelated')
            self.assertEqual(store.event_by_id(pid,'wait-budget')['state'],'pending')
            store.update_job(pid,claim['job_id'],'cancelled')
            with store.connect(path,True) as db:db.execute("UPDATE events SET state='completed' WHERE id='budget'")
            self.assertIsNone(worker.claim_next_continuation(store,pid))

    def test_finished_codex_continues_other_segments_despite_retired_wait(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('预算等待继续制作',5,'9:16',1);pid=project['id'];path=store.path_for(pid)
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            job=store.claim_event(pid,'confirm')['job_id'];store.update_job(pid,job,'running')
            store.add_segment(pid,{'position':1,'title':'待制作','start':0,'end':5})
            with store.connect(path,True) as db:
                store.event(db,'budget_sync_pending',{'budget':'1'},'pending','budget')
                store.event(db,'local_continuation',{'script_id':script,'reason':'预算增加'},'pending','wait-budget')
            store.update_job(pid,job,'completed')
            pending=store.events(pid,'local_continuation','pending')
            self.assertEqual(len(pending),2)
            claim=worker.claim_next_continuation(store,pid)
            self.assertNotEqual(claim['event_id'],'wait-budget')
            self.assertEqual(store.event_by_id(pid,'wait-budget')['state'],'pending')

    def test_unexpected_launcher_error_defers_only_provably_unstarted_task(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('启动异常',5,'9:16',1);pid=project['id']
            script=store.save_draft(pid,'测试');store.confirm_script(pid,script,'confirm')
            job=store.claim_event(pid,'confirm')['job_id']
            with patch.object(worker,'start',side_effect=RuntimeError('unexpected')):
                worker.start_claimed(store,pid,job)
            state=store.get(pid);current=next(j for j in state['jobs'] if j['id']==job)
            self.assertEqual(current['state'],'failed')
            event=store.event_by_id(pid,'confirm')
            self.assertEqual(event['state'],'queued_local');self.assertEqual(event['launch_attempts'],1)
            self.assertIn('启动前发生异常',event['error'])
            for attempt in (2,3):
                from pathlib import Path
                with store.connect(Path(project['path']),True) as db:
                    db.execute("UPDATE events SET next_attempt=0 WHERE id='confirm'")
                retry=store.claim_waiting_handoff(pid);self.assertIsNotNone(retry)
                with patch.object(worker,'start',side_effect=RuntimeError('unexpected')):
                    worker.start_claimed(store,pid,retry['job_id'])
                event=store.event_by_id(pid,'confirm');self.assertEqual(event['launch_attempts'],attempt)
            self.assertEqual(event['state'],'failed')
            self.assertIn('已达到自动重试上限',event['error'])
            self.assertIsNone(store.claim_waiting_handoff(pid))
            self.assertEqual(len(store.events(pid,'coordination_required','pending')),1)

    def test_unexpected_launcher_error_after_begin_never_restarts_task(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('启动结果不明',5,'9:16',1);pid=project['id']
            script=store.save_draft(pid,'测试');store.confirm_script(pid,script,'confirm')
            job=store.claim_event(pid,'confirm')['job_id']
            def fail_after_begin(store,pid,job):
                store.begin_codex_launch(pid,job)
                raise RuntimeError('may have launched')
            with patch.object(worker,'start',side_effect=fail_after_begin):
                worker.start_claimed(store,pid,job)
            state=store.get(pid);current=next(j for j in state['jobs'] if j['id']==job)
            self.assertEqual(current['state'],'unknown')
            self.assertIn('不会重复启动',current['detail'])
            self.assertEqual(store.event_by_id(pid,'confirm')['state'],'claimed')
            self.assertIsNone(store.claim_waiting_handoff(pid))

    def test_job_details_are_redacted_before_database_events_and_snapshot(self):
        import json
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('任务脱敏',5,'9:16',1);pid=p['id']
            v=store.save_draft(pid,'测试');store.confirm_script(pid,v,'confirm')
            segment=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            job=store.start_job(pid,{'kind':'art','segment_id':segment,'request_key':'test-art'})
            secret='synthetic-secret-value-12345';url='https://example.invalid/synthetic-private-path'
            with patch('video_flow.worker.redaction_environment',return_value={'XAI_API_KEY':secret,'VIDEO_FLOW_BOT_WEBHOOK_URL':url}):
                store.update_job(pid,job,'unknown',detail='模拟 '+secret+' '+url)
                store.update_job(pid,job,'failed',detail='核对 '+secret+' '+url)
            state=store.get(pid);serialized=json.dumps(state,ensure_ascii=False)
            snapshot=(Path(p['path'])/'项目状态.md').read_text()
            self.assertNotIn(secret,serialized);self.assertNotIn(url,serialized)
            self.assertNotIn(secret,snapshot);self.assertNotIn(url,snapshot)
            self.assertIn('[已隐藏]',next(j for j in state['jobs'] if j['id']==job)['detail'])
            event=next(e for e in state['events'] if e['kind']=='progress_reconciled')
            self.assertIn('[已隐藏]',event['payload'])

    def test_recovery_redacts_older_progress_detail_before_preserving_it(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('历史进度脱敏',5,'9:16',1);pid=p['id']
            v=store.save_draft(pid,'测试');store.confirm_script(pid,v,'confirm')
            seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            codex=store.start_job(pid,{'kind':'codex','request_key':'parent'})
            art=store.start_job(pid,{'kind':'art','segment_id':seg,'request_key':'progress:'+codex+':art'})
            store.update_job(pid,codex,'running');store.update_job(pid,art,'running')
            secret='synthetic-historical-secret-12345'
            with store.connect(Path(p['path']),True) as db:
                db.execute('UPDATE jobs SET detail=? WHERE id=?',('旧记录 '+secret,art))
            with patch('video_flow.worker.redaction_environment',return_value={'XAI_API_KEY':secret}):
                store.recover_after_restart()
            detail=next(j for j in store.get(pid)['jobs'] if j['id']==art)['detail']
            self.assertNotIn(secret,detail);self.assertIn('[已隐藏]',detail)

    def test_same_sync_error_does_not_keep_changing_project_version(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            project = store.create('同步错误', 10, '9:16', 1)
            pid = project['id']
            script=store.save_draft(pid,'剧本')
            store.confirm_script(pid,script,'confirm')
            with store.connect(store.path_for(pid),True) as db:
                store.event(db,'script_sync_pending',{'script_id':script},'pending')
            with patch.object(synchronize, 'prepare', side_effect=ValueError('引擎暂不可用')):
                synchronize.sync_scripts(store, pid)
                first = store.get(pid)
                synchronize.sync_scripts(store, pid)
                second = store.get(pid)
            self.assertEqual(first['version'], second['version'])
            event = store.events(pid, 'script_sync_pending', 'pending')[0]
            self.assertEqual(event['error'], '引擎暂不可用')
            with patch.object(synchronize, 'prepare'):
                synchronize.sync_scripts(store, pid)
            self.assertEqual(store.events(pid, 'script_sync_pending', 'pending'), [])

    def test_sync_monitor_continues_other_operations_and_projects(self):
        store = Mock()
        kinds = {'script_sync_pending','video_settings_sync_pending'}
        store.list.return_value = [dict(id=i,_pending=kinds) for i in ('first','second')]
        stop = Mock()
        stop.wait.side_effect = [False, True]
        with patch.object(synchronize, 'sync_scripts', side_effect=[ValueError('损坏'), None]) as scripts, \
             patch.object(synchronize, 'sync_video') as video:
            synchronize.monitor(store, stop)
        self.assertEqual(scripts.call_count, 2)
        self.assertEqual(video.call_count, 2)

    def test_same_video_settings_error_does_not_refresh_project_repeatedly(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            project = store.create('视频设置同步', 10, '9:16', 1)
            pid = project['id']
            store.set_video_settings(pid, 'grok-imagine-video-1.5-lite', '480p')
            with patch.object(synchronize, 'sync_video_settings', side_effect=ValueError('引擎暂不可用')):
                synchronize.sync_video(store, pid)
                version = store.get(pid)['version']
                synchronize.sync_video(store, pid)
            self.assertEqual(version, store.get(pid)['version'])
            self.assertEqual(store.events(pid, 'video_settings_sync_pending', 'pending')[0]['error'], '引擎暂不可用')

    def test_rollback_monitor_continues_other_projects(self):
        store = Mock()
        store.list.return_value = [{'id': 'first'}, {'id': 'second'}]
        store.claim_waiting_handoff.side_effect = [ValueError('损坏'), None]
        store.claim_rollback.return_value = {'job_id': 'job'}
        stop = Mock()
        stop.wait.side_effect = [False, True]
        with patch.dict('os.environ', {'VIDEO_FLOW_ENABLE_AUTOMATION': '1'}), \
             patch.object(worker, 'start') as start:
            worker.monitor_rollbacks(store, stop)
            for thread in list(threading.enumerate()):
                if thread.name.startswith('codex-launch'):thread.join(1)
        start.assert_called_once_with(store, 'second', 'job')

    def test_slow_codex_launch_does_not_delay_another_project(self):
        store=Mock();store.list.return_value=[{'id':'first'},{'id':'second'}]
        store.claim_waiting_handoff.side_effect=lambda pid:{'job_id':'job-'+pid}
        first_started=threading.Event();second_started=threading.Event();release=threading.Event();stopped=threading.Event()
        class FastStop:
            def wait(self,_):return stopped.wait(.02)
        def launch(_store,pid,_job):
            if pid=='first':first_started.set();release.wait(3)
            else:second_started.set()
        try:
            with patch.dict('os.environ',{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}),patch.object(worker,'start_claimed',side_effect=launch):
                thread=threading.Thread(target=worker.monitor_rollbacks,args=(store,FastStop()))
                thread.start()
                self.assertTrue(first_started.wait(1))
                self.assertTrue(second_started.wait(1),'另一项目不应等待第一个项目的启动准备')
                stopped.set();release.set();thread.join(2)
                self.assertFalse(thread.is_alive())
        finally:stopped.set();release.set()

    def test_parallel_launch_runs_isolated_fake_codex_processes(self):
        import os
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);projects=[]
            for name in ('slow','fast'):
                project=store.create(name,5,'9:16',1);pid=project['id']
                script=store.save_draft(pid,'测试剧本');store.confirm_script(pid,script,'confirm')
                with store.connect(store.path_for(pid),True) as db:
                    db.execute("UPDATE events SET state='queued_local' WHERE id='confirm'")
                (Path(project['path'])/'production').mkdir()
                projects.append(project)
            fake=Path(root)/'fake-codex';child_release=Path(root)/'release-children'
            from fake_codex_fixture import install_fake
            install_fake(fake,f'''
                ref=reference()
                (stage/'child-started').touch()
                deadline=time.monotonic()+15
                while not Path({str(child_release)!r}).exists() and time.monotonic()<deadline:time.sleep(.02)
                done((stage/'asset-id').read_text(),'美术','本项目参考图已登记')
            ''')
            slow=projects[0]['id'];entered=threading.Event();release=threading.Event();stopped=threading.Event()
            class FastStop:
                def wait(self,_):return stopped.wait(.02)
            def prepare(project):
                if project['id']==slow:entered.set();release.wait(15)
                return Path(project['path'])/'production'
            env={'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1','VIDEO_FLOW_SIMULATION_ONE_SHOT':'0','VIDEO_FLOW_CODEX':str(fake)}
            try:
                with patch.dict(os.environ,env),patch('video_flow.engine.prepare',side_effect=prepare):
                    monitor=threading.Thread(target=worker.monitor_rollbacks,args=(store,FastStop()));monitor.start()
                    self.assertTrue(entered.wait(2))
                    def marker(p):
                        jobs=[j for j in store.get(p['id'])['jobs'] if j['kind']=='codex']
                        self.assertLessEqual(len(jobs),1)
                        if not jobs:return None
                        file=Path(p['path'])/'drafts'/('work-'+jobs[0]['id'])/'child-started'
                        return file if file.exists() else None
                    deadline=time.monotonic()+8
                    while not marker(projects[1]) and time.monotonic()<deadline:time.sleep(.05)
                    self.assertTrue(marker(projects[1]),'第二个项目应在第一个准备完成前启动')
                    self.assertIsNone(marker(projects[0]))
                    stopped.set();release.set();monitor.join(2)
                    self.assertFalse(monitor.is_alive())
                    deadline=time.monotonic()+5
                    while not marker(projects[0]) and time.monotonic()<deadline:time.sleep(.05)
                    evidence={}
                    for project in projects:
                        file=marker(project)
                        self.assertIsNotNone(file)
                        self.assertFalse((Path(project['path'])/'production'/'child-started').exists())
                        pid=project['id']
                        relative=file.with_name('reference.png').relative_to(Path(project['path']))
                        evidence[pid]=store.add_asset(pid,{'kind':'reference','path':str(relative),
                                                           'script_id':store.get(pid)['script_id']})
                        file.with_name('asset-id').write_text(evidence[pid])
                    child_release.touch()
                    deadline=time.monotonic()+5
                    while time.monotonic()<deadline:
                        states=[next((j['state'] for j in store.get(p['id'])['jobs'] if j['kind']=='codex'),None) for p in projects]
                        if all(x in ('completed','failed','unknown') for x in states):break
                        time.sleep(.05)
                    self.assertEqual(states,['completed','completed'])
                    self.assertEqual(len(set(evidence.values())),2)
                    for p in projects:
                        state=store.get(p['id']);jobs=[j for j in state['jobs'] if j['kind']=='codex']
                        self.assertEqual(len(jobs),1)
                        result=json.loads((Path(p['path'])/'drafts'/('codex-'+jobs[0]['id']+'.result.json')).read_text())
                        self.assertEqual((result['started'],result['exit_code']),(True,0))
                        self.assertEqual(result['result']['evidence_ids'],[evidence[p['id']]])
                        self.assertEqual([a['id'] for a in state['assets']],[evidence[p['id']]])
            finally:stopped.set();release.set();child_release.touch()
