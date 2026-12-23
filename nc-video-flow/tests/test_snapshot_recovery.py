import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from video_flow.store import Store


class SnapshotRecoveryTests(unittest.TestCase):
    def test_preview_file_changes_refresh_summary_when_automation_off(self):
        import os
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('预览摘要',5,'9:16',1);pid=p['id'];path=Path(p['path'])
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            file=path/'outputs'/'preview.mp4';file.write_bytes(b'fixture')
            store.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script})
            stop=Mock();calls=iter((0,1,2));seen=[]
            def wait(_):
                stage=next(calls)
                if stage==0:file.unlink();return False
                if stage==1:
                    seen.append((path/'项目状态.md').read_text());file.write_bytes(b'fixture');return False
                return True
            stop.wait.side_effect=wait
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0'}):store.monitor_snapshots(stop)
            self.assertIn('当前预览：文件缺失，需核对',seen[0])
            self.assertIn('当前预览：文件存在，内容待检查',(path/'项目状态.md').read_text())

    def test_summary_identifies_segment_versions_and_bound_scripts(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('段落版本摘要',10,'9:16',1);pid=p['id'];path=Path(p['path'])
            old=store.save_draft(pid,'旧剧本');store.confirm_script(pid,old,'old')
            first=store.add_segment(pid,{'position':1,'title':'第一段','start':0,'end':5})
            second=store.add_segment(pid,{'position':2,'title':'第二段','start':5,'end':10})
            new=store.save_draft(pid,'新剧本');store.confirm_script(pid,new,'new')
            store.apply_script_impact(pid,new,[first],'仅第一段变化')
            text=(path/'项目状态.md').read_text()
            self.assertIn(f'段落 ID：{first}｜版本：2｜绑定剧本：{new}',text)
            self.assertIn(f'段落 ID：{second}｜版本：1｜绑定剧本：{old}',text)

    def test_old_version_missing_file_is_not_counted_as_current(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('素材版本摘要',5,'9:16',1);pid=p['id'];path=Path(p['path'])
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            segment=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=store.add_shot(pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
            image=path/'assets'/'frame.png';image.parent.mkdir(exist_ok=True);image.write_bytes(b'fixture')
            asset=store.add_asset(pid,{'kind':'image','path':'assets/frame.png','segment_id':segment,
                                       'shot_id':shot,'segment_version':1,'script_id':script})
            image.unlink()
            with store.connect(path,True) as db:
                db.execute('UPDATE assets SET segment_version=0 WHERE id=?',(asset,));store.touch(db)
            self.assertNotIn('素材文件缺失 1 个',(path/'项目状态.md').read_text())
            with store.connect(path,True) as db:
                db.execute('UPDATE assets SET segment_version=1 WHERE id=?',(asset,));store.touch(db)
            self.assertIn('素材文件缺失 1 个',(path/'项目状态.md').read_text())
    def test_missing_assets_queue_local_diagnosis_and_recheck_before_claim(self):
        import json,os
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('素材故障接续',5,'9:16',1);pid=p['id'];path=Path(p['path'])
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            segment=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=store.add_shot(pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
            file=path/'assets'/'frame.png';file.parent.mkdir(exist_ok=True);file.write_bytes(b'fixture')
            asset=store.add_asset(pid,{'kind':'image','path':'assets/frame.png','segment_id':segment,
                                       'shot_id':shot,'segment_version':1,'script_id':script})
            with store.connect(path,True) as db:db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
            file.unlink()
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0','VIDEO_FLOW_SIMULATION':'0'}):
                self.assertIsNone(store.schedule_missing_assets(pid))
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
                event=store.schedule_missing_assets(pid);self.assertTrue(event)
                self.assertIsNone(store.schedule_missing_assets(pid))
                self.assertIn('素材文件待核对',(path/'项目状态.md').read_text())
                file.write_bytes(b'restored');self.assertIsNone(store.schedule_missing_assets(pid))
                self.assertIsNone(store.claim_rollback(pid))
                self.assertEqual(store.event_by_id(pid,event)['state'],'superseded')
                file.unlink();second=store.schedule_missing_assets(pid);self.assertTrue(second);self.assertNotEqual(event,second)
                claim=store.claim_rollback(pid);self.assertEqual(claim['event_id'],second)
                fake=path/'fake-codex';fake.write_text('fixture')
                from video_flow.worker import start
                with patch.dict(os.environ,{'VIDEO_FLOW_CODEX':str(fake)}), \
                     patch('video_flow.engine.prepare',return_value=path/'production'), \
                     patch('video_flow.engine.environment',return_value={}), \
                     patch('video_flow.worker.subprocess.Popen',side_effect=OSError('模拟不启动')):
                    start(store,pid,claim['job_id'])
                spec=json.loads((path/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
                self.assertIn(asset,spec['prompt']);self.assertIn('不得重复提交状态不明或在途视频',spec['prompt'])
                self.assertFalse(any(j['kind'] in ('video','video_retake') for j in store.get(pid)['jobs']))

    def test_missing_preview_is_detected_without_bot_configuration(self):
        import os,json
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('预览本地恢复',5,'9:16',1);pid=p['id'];path=Path(p['path'])
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            with store.connect(path,True) as db:db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
            file=path/'outputs'/'preview.mp4';file.write_bytes(b'fixture')
            asset=store.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script})
            file.unlink()
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0',
                                        'VIDEO_FLOW_BOT_WEBHOOK_URL':'','VIDEO_FLOW_BOT_WEBHOOK_KEY':''}):
                event=store.schedule_missing_preview(pid);self.assertTrue(event)
                self.assertIsNone(store.schedule_missing_preview(pid))
                self.assertEqual(json.loads(store.event_by_id(pid,event)['payload'])['preview_asset_id'],asset)
                file.write_bytes(b'fixture');self.assertIsNone(store.claim_rollback(pid))
                self.assertEqual(store.event_by_id(pid,event)['state'],'superseded')
                file.unlink();second=store.schedule_missing_preview(pid)
                self.assertTrue(second);self.assertNotEqual(second,event)
                self.assertIsNone(store.schedule_missing_preview(pid))

    def test_preview_missing_again_while_prior_diagnostic_runs_waits_for_exit(self):
        import os
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('预览重入',5,'9:16',1);pid=p['id'];path=Path(p['path'])
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            with store.connect(path,True) as db:db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
            file=path/'outputs'/'preview.mp4';file.write_bytes(b'fixture')
            store.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script})
            file.unlink()
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
                first=store.schedule_missing_preview(pid);claim=store.claim_rollback(pid)
                self.assertEqual(claim['event_id'],first)
                file.write_bytes(b'fixture');self.assertIsNone(store.schedule_missing_preview(pid))
                file.unlink();self.assertIsNone(store.schedule_missing_preview(pid))
                self.assertFalse(store.events(pid,'local_continuation','pending'))
                store.update_job(pid,claim['job_id'],'completed')
                second=store.schedule_missing_preview(pid)
                self.assertTrue(second);self.assertNotEqual(second,first)
                self.assertIsNone(store.schedule_missing_preview(pid))

    def test_missing_unaffected_asset_is_rescheduled_after_project_revision(self):
        import json,os
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('缺失素材跨版本',5,'9:16',1);pid=p['id'];path=Path(p['path'])
            old=store.save_draft(pid,'原剧本');store.confirm_script(pid,old,'first')
            seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            file=path/'assets'/'frame.png';file.parent.mkdir(exist_ok=True);file.write_bytes(b'fixture')
            asset=store.add_asset(pid,{'kind':'image','path':'assets/frame.png','segment_id':seg,
                                       'shot_id':shot,'segment_version':1,'script_id':old})
            with store.connect(path,True) as db:db.execute("UPDATE events SET state='claimed' WHERE id='first'")
            file.unlink()
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
                prior=store.schedule_missing_assets(pid);self.assertTrue(prior)
                new=store.save_draft(pid,'新版其他内容');store.confirm_script(pid,new,'second')
                store.apply_script_impact(pid,new,[],'该段未受影响')
                with store.connect(path,True) as db:
                    db.execute("UPDATE events SET state='completed' WHERE kind='script_sync_pending'")
                    db.execute("UPDATE events SET state='claimed' WHERE id='second'")
                event=store.schedule_missing_assets(pid);self.assertTrue(event);self.assertNotEqual(prior,event)
                payload=json.loads(store.event_by_id(pid,event)['payload'])
                self.assertEqual((payload['script_id'],payload['asset_ids']),(new,[asset]))
                self.assertIsNone(store.claim_rollback(pid))
                self.assertEqual(store.event_by_id(pid,prior)['state'],'superseded')
                self.assertEqual(store.claim_rollback(pid)['event_id'],event)

    def test_monitor_records_missing_asset_without_database_change(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('素材摘要',5,'9:16',1);pid=p['id'];path=Path(p['path'])
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            segment=store.add_segment(pid,{'position':1,'title':'段落','start':0,'end':5})
            shot=store.add_shot(pid,segment,{'position':1,'title':'镜头','engine_id':'S001'})
            image=path/'assets'/'fixture.png';image.parent.mkdir(exist_ok=True);image.write_bytes(b'test')
            store.add_asset(pid,{'kind':'image','path':'assets/fixture.png','segment_id':segment,
                                 'shot_id':shot,'segment_version':1,'script_id':script})
            version=store.get(pid)['version'];stop=Mock();calls=iter([False,True])
            def wait(_interval):
                result=next(calls)
                if not result:image.unlink()
                return result
            stop.wait.side_effect=wait;store.monitor_snapshots(stop)
            self.assertEqual(store.get(pid)['version'],version)
            self.assertIn('素材文件缺失 1 个',(path/'项目状态.md').read_text())

    def test_old_job_and_event_secrets_are_redacted_on_read_and_summary(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('旧数据脱敏',5,'9:16',1);pid=p['id'];path=Path(p['path'])
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            secret='test-only-secret-value-12345';job=store.start_job(pid,{'kind':'review','request_key':'fixture'})
            with patch('video_flow.worker.redaction_environment',return_value={'XAI_API_KEY':secret}):
                with store.connect(path,True) as db:
                    db.execute('UPDATE jobs SET detail=? WHERE id=?',('旧任务 '+secret,job))
                    event=store.event(db,'coordination_required',{'note':secret},'pending')
                    db.execute('UPDATE events SET error=? WHERE id=?',('错误 '+secret,event))
                    store.touch(db)
                state=store.get(pid);text=(path/'项目状态.md').read_text()
            self.assertNotIn(secret,str(state));self.assertNotIn(secret,text)
            self.assertIn('工作说明：旧任务 [已隐藏]',text)
            self.assertIn('[已隐藏]',next(j['detail'] for j in state['jobs'] if j['id']==job))
            with store.connect(path) as db:self.assertIn(secret,db.execute('SELECT detail FROM jobs WHERE id=?',(job,)).fetchone()['detail'])

    def test_summary_includes_pending_local_work_and_preview_notification(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('接续摘要',10,'9:16',1);pid=p['id']
            with store.connect(store.path_for(pid),True) as db:
                for kind in ('rollback_requested','video_result','preview_failed','local_continuation','preview_ready'):
                    store.event(db,kind,{'secret':'not-for-summary'},'pending')
                store.touch(db)
            text=(Path(p['path'])/'项目状态.md').read_text()
            for label in ('段落回退待处理','视频结果待复核','预览失败待排查','Codex 本地续作待处理','预览通知待交接'):
                self.assertIn(label+'｜pending',text)
            self.assertNotIn('not-for-summary',text)

    def test_read_only_write_transaction_does_not_rewrite_snapshot(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('无变化',10,'9:16',1)
            with patch.object(store,'snapshot') as snapshot:
                with store.connect(Path(project['path']),True) as db:db.execute('SELECT * FROM project').fetchone()
                snapshot.assert_not_called()

    def test_monitor_updates_summary_when_engine_storyboard_changes_without_db_write(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('分镜摘要',10,'9:16',1);pid=project['id'];path=Path(project['path'])
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            segment=store.add_segment(pid,{'position':1,'title':'第一段','start':0,'end':5})
            store.add_shot(pid,segment,{'position':1,'title':'镜头','engine_id':'S001'})
            prod=path/'production';prod.mkdir(exist_ok=True);board=prod/'shots.json'
            board.write_text('{"shots":[{"id":"S001","action":"原动作"}]}')
            store.review(pid,segment,'分镜','pass','检查过',version=1,script_id=script,require_engine=True)
            store.set_stage(pid,segment,'首帧',1,require_engine=True)
            original_version=store.get(pid)['version']
            stop=Mock();calls=iter([False,True])
            def wait(_interval):
                result=next(calls)
                if not result:board.write_text('{"shots":[{"id":"S001","action":"已变化"}]}')
                return result
            stop.wait.side_effect=wait
            store.monitor_snapshots(stop)
            state=store.get(pid);text=(path/'项目状态.md').read_text()
            self.assertEqual(state['version'],original_version)
            self.assertTrue(state['segments'][0]['storyboard_review_stale'])
            self.assertIn('待复审：分镜或相邻交接',text)

    def test_monitor_updates_hold_summary_on_external_change(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('停止状态更新',10,'9:16',1);path=Path(project['path'])
            production=path/'production';production.mkdir(exist_ok=True)
            stop=Mock();calls=iter([False,True])
            def wait(_interval):
                result=next(calls)
                if not result:(production/'workflow.json').write_text('{"hold":true}')
                return result
            stop.wait.side_effect=wait;store.monitor_snapshots(stop)
            self.assertIn('摘要生成时）：已设置',(path/'项目状态.md').read_text())

    def test_monitor_refreshes_when_creative_file_changes_externally(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('创作摘要',10,'9:16',1);path=Path(project['path'])
            production=path/'production';production.mkdir(exist_ok=True)
            stop=Mock();calls=iter([False,True])
            def wait(_interval):
                result=next(calls)
                if not result:(production/'creative.json').write_text('{"version":1}')
                return result
            stop.wait.side_effect=wait
            with patch.object(store,'snapshot',wraps=store.snapshot) as snapshot:
                store.monitor_snapshots(stop)
            self.assertEqual(snapshot.call_count,2)

    def test_snapshot_reports_engine_hold_without_copying_its_contents(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('引擎停止',10,'9:16',1);pid=project['id'];path=Path(project['path'])
            production=path/'production';production.mkdir(exist_ok=True)
            workflow=production/'workflow.json'
            workflow.write_text('{"hold":{"reason":"private-detail"}}')
            store.snapshot(path);text=(path/'项目状态.md').read_text()
            self.assertIn('引擎停止标记（摘要生成时）：已设置',text)
            self.assertNotIn('private-detail',text)
            workflow.write_text('{"hold":true}')
            self.assertIsNotNone(store.get(pid)['engine_hold'])
            store.snapshot(path);self.assertIn('摘要生成时）：已设置',(path/'项目状态.md').read_text())
            workflow.write_text('{not json')
            store.snapshot(path);self.assertIn('摘要生成时）：无法读取，需先核对',(path/'项目状态.md').read_text())
            self.assertIn('无法读取',store.get(pid)['engine_hold']['reason'])

    def test_summary_keeps_old_unknown_video_and_pending_events_after_many_jobs(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('长期待核实',10,'9:16',1);pid=project['id']
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            segment=store.add_segment(pid,{'position':1,'title':'第一段','start':0,'end':5})
            shot=store.add_shot(pid,segment,{'position':1,'title':'镜头','engine_id':'S001'})
            video=store.start_job(pid,{'kind':'video','segment_id':segment,'shot_id':shot,'request_key':'video'})
            store.update_job(pid,video,'unknown',detail='测试未知')
            with store.connect(store.path_for(pid),True) as db:
                store.event(db,'timeline_sync_pending',{'segment_ids':[segment],'secret':'do-not-display'},'pending')
                store.touch(db)
            for i in range(14):
                job=store.start_job(pid,{'kind':'review','request_key':'recent-'+str(i)})
                store.update_job(pid,job,'completed')
            text=(Path(project['path'])/'项目状态.md').read_text()
            self.assertIn('## 未结束及待核实任务',text)
            self.assertIn(video,text);self.assertIn('段落 1 / S001｜video｜unknown',text)
            self.assertIn('段落或镜头同步｜pending',text)
            self.assertNotIn('do-not-display',text)

    def test_summary_links_interrupted_art_to_its_codex_log_without_copying_log(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('中断美术状态',5,'9:16',1);pid=project['id']
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            segment=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=store.add_shot(pid,segment,{'position':1,'title':'镜','engine_id':'S001'})
            codex=store.start_job(pid,{'kind':'codex','request_key':'parent'})
            art=store.start_job(pid,{'kind':'art','segment_id':segment,'shot_id':shot,'request_key':'progress:'+codex+':art'})
            log=Path(project['path'])/'drafts'/('codex-'+codex+'.jsonl');log.write_text('do-not-copy-log')
            store.update_job(pid,art,'running');store.update_job(pid,codex,'completed')
            for n in range(14):
                job=store.start_job(pid,{'kind':'review','request_key':'later-'+str(n)})
                store.update_job(pid,job,'completed')
            text=(Path(project['path'])/'项目状态.md').read_text()
            self.assertIn('段落 1 / S001｜art｜unknown',text)
            self.assertIn('drafts/codex-'+codex+'.jsonl',text)
            self.assertNotIn('do-not-copy-log',text)
            log.unlink();store.snapshot(Path(project['path']))
            self.assertIn('所属 Codex 记录尚未找到', (Path(project['path'])/'项目状态.md').read_text())

    def test_failed_snapshot_is_reported_then_rebuilt_without_another_write(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('摘要恢复',10,'9:16',1);pid=project['id']
            path=Path(project['path'])/'项目状态.md';old=path.read_text()
            with patch.object(store,'snapshot',side_effect=OSError('模拟磁盘写入失败')):
                draft=store.save_draft(pid,'测试剧本')
            self.assertTrue(store.get(pid)['snapshot_warning'])
            self.assertEqual(path.read_text(),old)
            stop=Mock();stop.wait.side_effect=[True]
            store.monitor_snapshots(stop)
            current=store.get(pid)
            self.assertFalse(current['snapshot_warning'])
            self.assertIn(f"状态版本：{current['version']}",path.read_text())
            self.assertTrue(any(s['id']==draft for s in current['scripts']))

    def test_monitor_retries_failed_snapshot_without_a_new_transaction(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('摘要重试',10,'9:16',1);path=Path(project['path'])
            original=store.snapshot;calls=[]
            def flaky(folder):
                calls.append(folder)
                if len(calls)==1:raise OSError('模拟暂时不可写')
                original(folder)
            stop=Mock();stop.wait.side_effect=[False,True]
            with patch.object(store,'snapshot',side_effect=flaky):store.monitor_snapshots(stop)
            self.assertEqual(len(calls),2)
            self.assertFalse(store.get(project['id'])['snapshot_warning'])
            self.assertTrue((path/'项目状态.md').is_file())
