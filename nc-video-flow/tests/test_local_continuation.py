from legacy_handoff import confirm_legacy
import json
import os
import tempfile
import unittest
from offline_video_transport import confirmed_reservations
from pathlib import Path
from unittest.mock import patch

from video_flow.store import Store
from test_store import to_video


class LocalContinuationTests(unittest.TestCase):
    def test_old_video_result_only_requests_preview_check_for_placeholder(self):
        for placeholder,current_video,change_before_claim,task_matches in ((True,False,False,True),(False,False,False,True),(True,True,False,True),(True,False,True,True),(True,False,False,False)):
            with self.subTest(placeholder=placeholder,current_video=current_video,change_before_claim=change_before_claim,task_matches=task_matches),tempfile.TemporaryDirectory() as root:
                s=Store(root);p=s.create('旧视频与预览',5,'9:16',1);pid=p['id']
                script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'confirm')
                seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
                shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});version=to_video(s,pid,seg)
                video=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'old'})
                s.update_job(pid,video,'submitted')
                with s.connect(s.path_for(pid),True) as db:
                    db.execute("UPDATE jobs SET engine_take='old-take' WHERE id=?",(video,))
                    db.execute('UPDATE segments SET version=version+1 WHERE id=?',(seg,))
                production=Path(p['path'])/'production';(production/'videos').mkdir(parents=True)
                (production/'videos'/'old.mp4').write_bytes(b'old video')
                (production/'tasks.json').write_text(json.dumps({'takes':[{'id':'old-take' if task_matches else 'different','shot_id':'S001',
                    'status':'downloaded','file':'videos/old.mp4'}]}))
                s.add_asset(pid,{'kind':'video','path':'production/videos/old.mp4','segment_id':seg,'shot_id':shot,
                    'segment_version':version,'script_id':script})
                output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'preview')
                output.with_suffix('.json').write_text(json.dumps({'preview':True,'clips':[{'shot':'S001','placeholder':placeholder}]}))
                preview=s.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script})
                if current_video:
                    current=Path(p['path'])/'assets'/'current.mp4';current.write_bytes(b'current')
                    s.add_asset(pid,{'kind':'video','path':'assets/current.mp4','segment_id':seg,'shot_id':shot,
                        'segment_version':version+1,'script_id':script})
                    # This simulates a preview already regenerated for current state.
                    with s.connect(s.path_for(pid),True) as db:db.execute("UPDATE assets SET state='candidate' WHERE id=?",(preview,))
                with s.connect(s.path_for(pid),True) as db:
                    s.event(db,'preview_ready',{'project_id':pid,'script_id':script,'asset_id':preview},'pending','preview-notice')
                s.update_job(pid,video,'completed',detail='旧视频已完成')
                events=[e for e in s.events(pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='旧视频可替换预览占位']
                self.assertEqual(len(events),int(placeholder and not current_video and task_matches))
                self.assertEqual(next(a for a in s.get(pid)['assets'] if a['id']==preview)['state'],'candidate')
                if events:
                    if change_before_claim:
                        output.with_suffix('.json').write_text(json.dumps({'preview':True,'clips':[{'shot':'S001','placeholder':False}]}))
                        self.assertIsNone(s.claim_rollback(pid))
                        self.assertEqual(s.event_by_id(pid,events[0]['id'])['state'],'superseded')
                        self.assertTrue(s.begin_handoff_delivery(pid,'preview-notice'))
                    else:
                        self.assertFalse(s.begin_handoff_delivery(pid,'preview-notice'))
                        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}):s.snapshot(s.path_for(pid))
                        self.assertIn('旧视频替换占位待核对，通知暂缓',(Path(p['path'])/'项目状态.md').read_text())
                        claim=s.claim_rollback(pid);self.assertEqual(claim['event_id'],events[0]['id'])
                        self.assertFalse(s.begin_handoff_delivery(pid,'preview-notice'))
                        s.update_job(pid,claim['job_id'],'completed')
                        self.assertTrue(s.begin_handoff_delivery(pid,'preview-notice'))
                self.assertEqual(len([j for j in s.get(pid)['jobs'] if j['kind']=='video']),1)
    def test_blocked_preview_does_not_displace_actionable_segment(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('阻断占位预览',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            codex=s.claim_event(pid,'start')['job_id']
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            s.review(pid,seg,'分镜','fail','阻断待修复',version=1,script_id=script)
            other=s.add_segment(pid,{'position':2,'title':'其他可继续段','start':5,'end':10})
            s.add_shot(pid,other,{'position':1,'title':'第二镜','engine_id':'S002'})
            s.update_job(pid,codex,'completed')
            pending=s.events(pid,'local_continuation','pending')
            self.assertEqual(json.loads(pending[0]['payload'])['segment_ids'],[other])
            with s.connect(s.path_for(pid),True) as db:
                db.execute("UPDATE events SET state='claimed' WHERE id=?",(pending[0]['id'],))
                db.execute("INSERT INTO assets(id,kind,path,script_id,state,review,created) VALUES('test-preview','preview','outputs/preview.mp4',?,'candidate','uninspected','test')",(script,))
            with s.connect(s.path_for(pid)) as db:self.assertFalse(s.needs_blocked_preview(db,script))

    def test_video_failure_makes_waiting_preview_historical_and_queues_result(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('视频失败更新预览',5,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            codex=s.claim_event(pid,'start')['job_id']
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(s,pid,seg)
            video=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'video'})
            s.update_job(pid,video,'submitted')
            edit=s.start_job(pid,{'kind':'edit','request_key':'preview'});s.begin_local_job(pid,edit,'edit')
            output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'fixture')
            asset=s.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script,'issues':'视频仍在处理'})
            s.finish_preview(pid,edit,asset);s.update_job(pid,codex,'completed')
            s.update_job(pid,video,'failed',detail='明确失败')
            state=s.get(pid)
            self.assertEqual(next(a['state'] for a in state['assets'] if a['id']==asset),'historical')
            self.assertTrue(output.is_file())
            self.assertNotEqual(state['state'],'预览完成')
            self.assertEqual(len(s.events(pid,'video_result','pending')),1)

    def test_old_version_video_failure_keeps_current_preview(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('旧视频结果',5,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(s,pid,seg)
            video=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'old-video'})
            s.update_job(pid,video,'submitted')
            with s.connect(s.path_for(pid),True) as db:db.execute('UPDATE segments SET version=version+1 WHERE id=?',(seg,))
            edit=s.start_job(pid,{'kind':'edit','request_key':'new-preview'});s.begin_local_job(pid,edit,'edit')
            (Path(p['path'])/'outputs'/'preview.mp4').write_bytes(b'fixture')
            asset=s.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script})
            s.finish_preview(pid,edit,asset);s.update_job(pid,video,'failed',detail='旧版本失败')
            self.assertEqual(next(a['state'] for a in s.get(pid)['assets'] if a['id']==asset),'candidate')
            self.assertFalse(s.events(pid,'video_result','pending'))

    def test_old_failed_preview_does_not_block_changed_timeline(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('预览变更后恢复',5,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            s.claim_event(pid,'start')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(s,pid,seg)
            edit=s.start_job(pid,{'kind':'edit','request_key':'failed-preview'});s.begin_local_job(pid,edit,'edit')
            s.update_job(pid,edit,'failed',detail='测试失败')
            with s.connect(s.path_for(pid),True) as db:
                self.assertFalse(s.needs_waiting_video_preview(db,script))
                db.execute('UPDATE segments SET end=4 WHERE id=?',(seg,))
                self.assertTrue(s.needs_waiting_video_preview(db,script))
                db.execute('UPDATE jobs SET input_snapshot=NULL WHERE id=?',(edit,))
                self.assertFalse(s.needs_waiting_video_preview(db,script))

    def test_waiting_video_without_preview_gets_bounded_local_continuation(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('等待视频先预览',5,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            codex=s.claim_event(pid,'start')['job_id']
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(s,pid,seg)
            video=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'video'})
            s.update_job(pid,video,'submitted');s.update_job(pid,codex,'completed')
            events=s.events(pid,'local_continuation','pending');self.assertEqual(len(events),1)
            self.assertEqual(json.loads(events[0]['payload'])['reason'],'视频等待期间制作预览')
            s.snapshot(s.path_for(pid))
            self.assertIn('视频等待中，预览待制作',(s.path_for(pid)/'项目状态.md').read_text())
            claim=s.claim_rollback(pid);self.assertIsNotNone(claim)
            self.assertEqual(claim['edit']['kind'],'edit')
            self.assertIsNone(s.claim_rollback(pid))
            self.assertEqual(len([j for j in s.get(pid)['jobs'] if j['kind']=='codex']),1)
            self.assertFalse(s.events(pid,'local_continuation','pending'))
            self.assertEqual(next(j['state'] for j in s.get(pid)['jobs'] if j['id']==video),'submitted')

    def test_waiting_preview_continuation_is_superseded_when_edit_starts(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('剪辑已开始',5,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            codex=s.claim_event(pid,'start')['job_id']
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(s,pid,seg)
            video=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'video'})
            s.update_job(pid,video,'submitted');s.update_job(pid,codex,'completed')
            event=s.events(pid,'local_continuation','pending')[0]
            edit=s.start_job(pid,{'kind':'edit','request_key':'preview'});s.begin_local_job(pid,edit,'edit')
            self.assertIsNone(s.claim_rollback(pid))
            self.assertEqual(s.event_by_id(pid,event['id'])['state'],'superseded')

    def test_preview_failure_limit_keeps_unrelated_local_work(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('预览失败隔离',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            segment=s.add_segment(pid,{'position':1,'title':'其他段','start':0,'end':5})
            with s.connect(s.path_for(pid),True) as db:
                event=s.event(db,'local_continuation',{'project_id':pid,'script_id':script,
                    'reason':'其他段需要继续','segment_ids':[segment]},'pending')
            for i in range(3):
                job=s.start_job(pid,{'kind':'edit','request_key':f'preview-failure-{i}'})
                s.begin_local_job(pid,job,'edit');s.update_job(pid,job,'failed',detail='模拟同一预览错误')
            self.assertEqual(s.event_by_id(pid,event)['state'],'pending')
            self.assertFalse(s.events(pid,'preview_failed','pending'))
            self.assertEqual(len(s.events(pid,'coordination_required','pending')),1)
            self.assertEqual(s.claim_rollback(pid)['event_id'],event)

    def test_changed_timeline_resets_repeated_preview_failure_count(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('新时间轴失败',5,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            for i in range(3):
                if i==2:
                    with s.connect(s.path_for(pid),True) as db:db.execute('UPDATE segments SET end=4 WHERE id=?',(seg,))
                job=s.start_job(pid,{'kind':'edit','request_key':f'failure-{i}'})
                s.begin_local_job(pid,job,'edit');s.update_job(pid,job,'failed',detail='同一个错误')
            self.assertEqual(len(s.events(pid,'preview_failed','pending')),2)
            self.assertFalse(s.events(pid,'coordination_required','pending'))
            for i in (3,4):
                job=s.start_job(pid,{'kind':'edit','request_key':f'failure-{i}'})
                s.begin_local_job(pid,job,'edit');s.update_job(pid,job,'failed',detail='同一个错误')
            remaining=s.events(pid,'preview_failed','pending');self.assertEqual(len(remaining),1)
            self.assertEqual(json.loads(remaining[0]['payload'])['job_id'],next(j['id'] for j in s.get(pid)['jobs'] if j['request_key']=='failure-1'))
            self.assertEqual(len(s.events(pid,'coordination_required','pending')),1)

    def test_new_preview_supersedes_older_pending_video_review(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('新版预览复核',5,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            initial=s.claim_event(pid,'start')['job_id'];s.update_job(pid,initial,'cancelled')
            def preview(name,fingerprint):
                job=s.start_job(pid,{'kind':'edit','request_key':name});s.begin_local_job(pid,job,'edit')
                path=Path(p['path'])/'outputs'/name;path.write_bytes(b'fixture')
                asset=s.add_asset(pid,{'kind':'preview','path':'outputs/'+name,'script_id':script,
                                       'issues':'S001：视频文件或候选在审查后变化，需重新审查'})
                s.finish_preview(pid,job,asset,video_review_fingerprint=fingerprint)
                return asset
            first=preview('first.mp4','fingerprint-a')
            old=next(e for e in s.events(pid,'local_continuation','pending') if '视频审查需复核' in e['payload'])
            second=preview('second.mp4','fingerprint-b')
            state=s.get(pid)
            self.assertEqual(next(a['state'] for a in state['assets'] if a['id']==first),'historical')
            self.assertEqual(s.event_by_id(pid,old['id'])['state'],'superseded')
            pending=[e for e in s.events(pid,'local_continuation','pending') if '视频审查需复核' in e['payload']]
            self.assertEqual(len(pending),1)
            self.assertEqual(json.loads(pending[0]['payload'])['preview_asset_id'],second)
            self.assertEqual(s.claim_rollback(pid)['event_id'],pending[0]['id'])

    def test_video_result_is_not_superseded_by_another_shot_or_cancelled_retry(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('不同镜头结果',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'handoff')
            handoff=s.claim_event(pid,'handoff')['job_id'];s.update_job(pid,handoff,'cancelled')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':10})
            first=s.add_shot(pid,seg,{'position':1,'title':'一','engine_id':'S001'})
            other=s.add_shot(pid,seg,{'position':2,'title':'二','engine_id':'S002'});to_video(s,pid,seg)
            old=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':first,'request_key':'old'})
            s.begin_video_submission(pid,old,require_storyboard=False);s.video_receipt(pid,old,'failed',detail='未受理')
            cancelled=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':first,'request_key':'cancelled'})
            s.update_job(pid,cancelled,'cancelled')
            other_job=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':other,'request_key':'other'})
            s.begin_video_submission(pid,other_job,require_storyboard=False);s.video_receipt(pid,other_job,'submitted','T2','remote')
            s.update_job(pid,other_job,'completed')
            claim=s.claim_rollback(pid);self.assertIsNotNone(claim)
            import json
            self.assertEqual(json.loads(s.event_by_id(pid,claim['event_id'])['payload'])['job_id'],old)
            self.assertEqual(s.event_by_id(pid,claim['event_id'])['state'],'claimed')

    def test_timing_problem_schedules_one_local_review_without_bot_or_repeat(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('预览时间核对',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'handoff')
            initial=s.claim_event(pid,'handoff')['job_id'];s.update_job(pid,initial,'cancelled')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':10})
            s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            with s.connect(s.path_for(pid),True) as db:db.execute("UPDATE segments SET stage='完成' WHERE id=?",(seg,))
            def preview(request,name):
                job=s.start_job(pid,{'kind':'edit','request_key':request});s.begin_local_job(pid,job,'edit')
                path=Path(p['path'])/'outputs'/name;path.write_bytes(b'fixture')
                asset=s.add_asset(pid,{'kind':'preview','path':'outputs/'+name,'script_id':script,
                                       'issues':'预览拼接时长 9 秒，项目目标 10 秒，需核对剪辑范围'})
                s.finish_preview(pid,job,asset);return asset
            first=preview('edit1','one.mp4')
            events=s.events(pid,'local_continuation','pending');self.assertEqual(len(events),1)
            import json
            self.assertEqual(json.loads(events[0]['payload'])['preview_asset_id'],first)
            self.assertFalse(any(e['kind']=='local_continuation' for _,e in s.pending_handoffs()))
            first_notice=s.events(pid,'preview_ready','pending')[0]['id']
            self.assertFalse(s.begin_handoff_delivery(pid,first_notice))
            second=preview('edit2','two.mp4')
            self.assertEqual(s.event_by_id(pid,first_notice)['state'],'superseded')
            events=s.events(pid,'local_continuation','pending');self.assertEqual(len(events),1)
            self.assertEqual(json.loads(events[0]['payload'])['preview_asset_id'],second)
            s.set_paused(pid,True);self.assertIsNone(s.claim_rollback(pid));s.set_paused(pid,False)
            with s.connect(s.path_for(pid),True) as db:db.execute("UPDATE assets SET state='historical' WHERE id=?",(second,))
            self.assertIsNone(s.claim_rollback(pid))
            self.assertEqual(len(s.events(pid,'local_continuation','superseded')),1)
            third=preview('edit3','three.mp4')
            events=s.events(pid,'local_continuation','pending');self.assertEqual(len(events),1)
            self.assertEqual(json.loads(events[0]['payload'])['preview_asset_id'],third)
            notice=s.events(pid,'preview_ready','pending')[0]['id']
            claim=s.claim_rollback(pid);self.assertIsNotNone(claim)
            self.assertFalse(s.begin_handoff_delivery(pid,notice))
            old_claim=claim
            s.recover_after_restart()
            self.assertEqual(s.event_by_id(pid,old_claim['event_id'])['state'],'pending')
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==old_claim['job_id'])['state'],'cancelled')
            claim=s.claim_rollback(pid);self.assertEqual(claim['event_id'],old_claim['event_id'])
            self.assertNotEqual(claim['job_id'],old_claim['job_id'])
            self.assertFalse(s.begin_handoff_delivery(pid,notice))
            with s.connect(s.path_for(pid),True) as db:
                for _ in range(45):s.event(db,'routine_activity',{})
                s.touch(db)
            self.assertTrue(any(e['id']==claim['event_id'] for e in s.get(pid)['events']))
            from types import SimpleNamespace
            from video_flow.worker import start
            fake=Path(p['path'])/'fake-codex';fake.write_text('fixture')
            production=Path(p['path'])/'production';production.mkdir()
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0','VIDEO_FLOW_CODEX':str(fake)}), \
                 patch('video_flow.engine.prepare',return_value=production), \
                 patch('video_flow.worker.subprocess.Popen',return_value=SimpleNamespace(pid=12345)), \
                 patch('video_flow.worker.threading.Thread'):
                start(s,pid,claim['job_id'])
            spec=json.loads((Path(p['path'])/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
            self.assertIn('本次因预览时间轴问题接续',spec['prompt'])
            self.assertIn(third,spec['prompt'])
            self.assertIn('原事件明确为 not_started',spec['prompt'])
            self.assertIn('不得更换编号无限重试',spec['prompt'])
            s.recover_after_restart()
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==claim['job_id'])['state'],'unknown')
            self.assertIsNone(s.claim_rollback(pid))
            self.assertFalse(s.begin_handoff_delivery(pid,notice))
            s.update_job(pid,claim['job_id'],'cancelled')
            self.assertTrue(s.begin_handoff_delivery(pid,notice))
            preview('edit4','four.mp4')
            self.assertFalse(s.events(pid,'local_continuation','pending'))

    def test_preview_does_not_stop_other_segment_repair_while_video_waits(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('预览后继续修复',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            codex=s.claim_event(pid,'start')['job_id']
            waiting=s.add_segment(pid,{'position':1,'title':'视频中','start':0,'end':5})
            shot=s.add_shot(pid,waiting,{'position':1,'title':'镜','engine_id':'S001'});to_video(s,pid,waiting)
            video=s.start_job(pid,{'kind':'video','segment_id':waiting,'shot_id':shot,'request_key':'video'})
            s.update_job(pid,video,'submitted')
            broken=s.add_segment(pid,{'position':2,'title':'待修复','start':5,'end':10})
            s.add_shot(pid,broken,{'position':1,'title':'镜','engine_id':'S002'})
            s.review(pid,broken,'分镜','fail','人物动作不连贯',version=1,script_id=script)
            preview=s.start_job(pid,{'kind':'edit','request_key':'preview'})
            s.begin_local_job(pid,preview,'edit')
            output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'fixture')
            asset=s.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script})
            s.finish_preview(pid,preview,asset)
            self.assertEqual(s.get(pid)['state'],'预览完成')
            s.update_job(pid,codex,'completed')
            self.assertEqual(len(s.events(pid,'local_continuation','pending')),1)
            for _ in range(2):
                claim=s.claim_rollback(pid);self.assertIsNotNone(claim)
                s.update_job(pid,claim['job_id'],'completed')
            self.assertFalse(s.events(pid,'local_continuation','pending'))
            self.assertTrue(any('没有可核实的制作进展' in e['payload'] for e in s.events(pid,'coordination_required','pending')))
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==video)['state'],'submitted')

    def test_preview_with_only_submitted_video_does_not_spin(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('预览后等待视频',5,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            codex=s.claim_event(pid,'start')['job_id']
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(s,pid,seg)
            video=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'video'})
            s.update_job(pid,video,'submitted')
            preview=s.start_job(pid,{'kind':'edit','request_key':'preview'});s.begin_local_job(pid,preview,'edit')
            output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'fixture')
            asset=s.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script});s.finish_preview(pid,preview,asset)
            s.update_job(pid,codex,'completed')
            self.assertFalse(s.events(pid,'local_continuation','pending'))

    def test_normal_exit_continues_locally_and_stops_after_repeated_no_progress(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('本地续作',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            job=s.claim_event(pid,'start')['job_id']
            for attempt in (1,2):
                s.update_job(pid,job,'completed',detail='正常退出')
                events=s.get(pid)['events']
                self.assertTrue(any(e['kind']=='local_continuation' and e['state']=='pending' for e in events))
                self.assertFalse(any(e['kind']=='codex_finished' for e in events))
                self.assertFalse(any(e['kind']=='coordination_required' for e in events))
                self.assertFalse(any(e['kind']=='local_continuation' for _,e in s.pending_handoffs()))
                claim=s.claim_rollback(pid);self.assertIsNotNone(claim);job=claim['job_id']
            s.update_job(pid,job,'completed',detail='仍无进度')
            events=s.get(pid)['events']
            self.assertFalse(any(e['kind']=='local_continuation' and e['state']=='pending' for e in events))
            self.assertTrue(any(e['kind']=='coordination_required' for e in events))

    def test_new_production_progress_resets_no_progress_count(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('进度变化',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            job=s.claim_event(pid,'start')['job_id'];s.update_job(pid,job,'completed')
            job=s.claim_rollback(pid)['job_id']
            s.add_segment(pid,{'position':1,'title':'第一段','start':0,'end':5})
            s.update_job(pid,job,'completed')
            event=next(e for e in s.get(pid)['events'] if e['kind']=='local_continuation' and e['state']=='pending')
            import json
            self.assertEqual(json.loads(event['payload'])['attempt'],1)

    def test_repeating_same_failed_review_does_not_reset_no_progress_limit(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('重复审查',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            job=s.claim_event(pid,'start')['job_id']
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            s.review(pid,seg,'分镜','fail','动作不连贯',version=1,script_id=script)
            s.update_job(pid,job,'completed')
            for _ in range(2):
                job=s.claim_rollback(pid)['job_id']
                s.review(pid,seg,'分镜','fail','仍需修复动作',version=1,script_id=script)
                s.update_job(pid,job,'completed')
            self.assertFalse(s.events(pid,'local_continuation','pending'))
            self.assertTrue(s.events(pid,'coordination_required','pending'))

    def test_blocked_segment_does_not_strand_other_segments_after_no_progress_limit(self):
        import json,os
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from video_flow.worker import start
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('阻断隔离',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            job=s.claim_event(pid,'start')['job_id']
            blocked=s.add_segment(pid,{'position':1,'title':'有阻断','start':0,'end':5})
            other=s.add_segment(pid,{'position':2,'title':'可继续','start':5,'end':10})
            s.review(pid,blocked,'分镜','fail','动作不连贯',version=1,script_id=script)
            s.update_job(pid,job,'completed')
            for _ in range(2):
                job=s.claim_rollback(pid)['job_id'];s.update_job(pid,job,'completed')
            events=s.events(pid,'local_continuation','pending');self.assertEqual(len(events),1)
            info=json.loads(events[0]['payload'])
            self.assertEqual(info['reason'],'仅继续未阻断段落');self.assertEqual(info['segment_ids'],[other])
            self.assertIn('等待继续未阻断段落：2',(Path(p['path'])/'项目状态.md').read_text())
            self.assertFalse(s.events(pid,'coordination_required','pending'))
            self.assertEqual(len(s.events(pid,'work_deferred','recorded')),1)
            job=s.claim_rollback(pid)['job_id']
            self.assertIn('Codex 已领取，目标段落：2',(Path(p['path'])/'项目状态.md').read_text())
            fake=Path(p['path'])/'fake-codex';fake.write_text('fixture')
            production=Path(p['path'])/'production';production.mkdir()
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0','VIDEO_FLOW_CODEX':str(fake)}), \
                 patch('video_flow.engine.prepare',return_value=production), \
                 patch('video_flow.worker.subprocess.Popen',return_value=SimpleNamespace(pid=12345)), \
                 patch('video_flow.worker.threading.Thread'):
                start(s,pid,job)
            spec=json.loads((Path(p['path'])/'drafts'/('codex-'+job+'.spec.json')).read_text())
            self.assertIn('本次优先处理仍可执行的段落 ID',spec['prompt']);self.assertIn(other,spec['prompt'])
            # A worker under the new contract must report its actual outcome.
            # Explicitly blocked work must not consume another no-progress turn.
            result={'job_id':job,'script_id':script,'run_id':script,'segment_id':other,'segment_version':1,
                    'outcome':'blocked','reason':'缺少本段拍摄依据','stage':'分镜','evidence_ids':[]}
            s.update_job(pid,job,'completed',result=result)
            self.assertEqual(s.event_by_id(pid,'result-'+job)['state'],'blocked')
            self.assertIsNone(s.claim_rollback(pid))
            self.assertFalse(s.events(pid,'local_continuation','pending'))
            self.assertTrue(s.events(pid,'coordination_required','pending'))
            self.assertEqual(next(x for x in s.get(pid)['segments'] if x['id']==blocked)['status'],'blocked')

    def test_unblocked_segment_continuation_is_rechecked_at_claim(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('领取前复核',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            with s.connect(s.path_for(pid),True) as db:db.execute("UPDATE events SET state='claimed' WHERE id='start'")
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            with s.connect(s.path_for(pid),True) as db:
                s.event(db,'local_continuation',{'project_id':pid,'script_id':script,'reason':'仅继续未阻断段落','segment_ids':[seg]},'pending')
            s.review(pid,seg,'分镜','fail','新问题',version=1,script_id=script)
            self.assertIsNone(s.claim_rollback(pid))
            self.assertFalse(s.events(pid,'local_continuation','pending'))
            self.assertTrue(s.events(pid,'coordination_required','pending'))

    def test_targeted_continuation_snapshot_shows_unknown_parent(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('接续状态待核实',5,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            with s.connect(s.path_for(pid),True) as db:db.execute("UPDATE events SET state='claimed' WHERE id='start'")
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            with s.connect(s.path_for(pid),True) as db:
                s.event(db,'local_continuation',{'project_id':pid,'script_id':script,'reason':'仅继续未阻断段落','segment_ids':[seg]},'pending')
            job=s.claim_rollback(pid)['job_id'];s.update_job(pid,job,'unknown',detail='状态待核实')
            self.assertIn('Codex 任务待核实，目标段落：1',(Path(p['path'])/'项目状态.md').read_text())

    def test_other_segment_can_continue_into_video_and_skip_pure_wait(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('按镜头继续',10,'9:16',0);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            with s.connect(s.path_for(pid),True) as db:db.execute("UPDATE events SET state='claimed' WHERE id='start'")
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            first=s.add_shot(pid,seg,{'position':1,'title':'一','engine_id':'S001'})
            second=s.add_shot(pid,seg,{'position':2,'title':'二','engine_id':'S002'})
            to_video(s,pid,seg);s.note_budget_block(pid,seg,first)
            with s.connect(s.path_for(pid),True) as db:
                s.event(db,'local_continuation',{'project_id':pid,'script_id':script,'reason':'仅继续未阻断段落','segment_ids':[seg]},'pending')
            claim=s.claim_rollback(pid);self.assertIsNotNone(claim)
            s.update_job(pid,claim['job_id'],'cancelled')
            s.note_budget_block(pid,seg,second)
            with s.connect(s.path_for(pid)) as db:
                self.assertFalse(s.can_continue_segment(db,db.execute('SELECT * FROM segments WHERE id=?',(seg,)).fetchone()))

    def test_external_failed_review_schedules_local_repair_without_bot(self):
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('外部审查',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            job=s.claim_event(pid,'start')['job_id'];s.update_job(pid,job,'cancelled')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
                s.review(pid,seg,'分镜','fail','动作不连贯',version=1,script_id=script,require_engine=True)
                pending=s.events(pid,'local_continuation','pending')
                self.assertEqual(len(pending),1)
                self.assertIn('阶段审查未通过',pending[0]['payload'])
                claim=s.claim_rollback(pid)
                self.assertEqual(claim['event_id'],pending[0]['id'])
                self.assertFalse(s.events(pid,'coordination_required','pending'))
                from pathlib import Path
                from types import SimpleNamespace
                from video_flow.worker import start
                fake=Path(p['path'])/'fake-codex';fake.write_text('fixture')
                production=Path(p['path'])/'production';production.mkdir()
                with patch.dict(os.environ,{'VIDEO_FLOW_CODEX':str(fake)}), \
                     patch('video_flow.engine.prepare',return_value=production), \
                     patch('video_flow.worker.subprocess.Popen',return_value=SimpleNamespace(pid=12345)), \
                     patch('video_flow.worker.threading.Thread'):
                    start(s,pid,claim['job_id'])
                spec=json.loads((Path(p['path'])/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
                self.assertIn('未通过阶段审查',spec['prompt']);self.assertIn(seg,spec['prompt'])

    def test_external_review_repair_is_skipped_if_issue_already_fixed(self):
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('审查已修复',5,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            job=s.claim_event(pid,'start')['job_id'];s.update_job(pid,job,'cancelled')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
                s.review(pid,seg,'分镜','fail','动作不连贯',version=1,script_id=script,require_engine=True)
                event=s.events(pid,'local_continuation','pending')[0]
                s.review(pid,seg,'分镜','pass','动作已修复',version=1,script_id=script)
                self.assertIsNone(s.claim_rollback(pid))
                self.assertEqual(s.event_by_id(pid,event['id'])['state'],'superseded')

    def test_repeated_registration_of_same_asset_is_not_new_progress(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('重复素材',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            (Path(p['path'])/'assets'/'frame.png').write_bytes(b'fixture')
            data={'kind':'image','path':'assets/frame.png','segment_id':seg,'shot_id':shot,'segment_version':1,'script_id':script}
            s.add_asset(pid,data)
            with s.connect(s.path_for(pid)) as db:before=s.production_fingerprint(db)
            s.add_asset(pid,data)
            with s.connect(s.path_for(pid)) as db:after=s.production_fingerprint(db)
            self.assertEqual(before,after)

    def test_legacy_codex_finished_event_does_not_wake_bot(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('旧事件',10,'9:16',1)
            with s.connect(s.path_for(p['id']),True) as db:
                s.event(db,'codex_finished',{'job_id':'old'},'pending')
            self.assertFalse(any(e['kind']=='codex_finished' for _,e in s.pending_handoffs()))

    def test_pause_between_listing_and_delivery_keeps_event_until_resume(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('暂停交接',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');confirm_legacy(s,pid,script,'handoff')
            self.assertTrue(any(e['id']=='handoff' for _,e in s.pending_handoffs()))
            s.set_paused(pid,True)
            self.assertFalse(any(e['id']=='handoff' for _,e in s.pending_handoffs()))
            self.assertFalse(s.begin_handoff_delivery(pid,'handoff'))
            self.assertEqual(s.event_by_id(pid,'handoff')['state'],'pending')
            s.set_paused(pid,False)
            self.assertTrue(s.begin_handoff_delivery(pid,'handoff'))
            self.assertFalse(s.begin_handoff_delivery(pid,'handoff'))

    def test_waiting_for_video_schedules_preview_or_other_segment_work(self):
        for other in (False,True):
            with self.subTest(other_work=other), tempfile.TemporaryDirectory() as root:
                s=Store(root);p=s.create('视频等待',10,'9:16',1);pid=p['id']
                script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
                job=s.claim_event(pid,'start')['job_id']
                seg=s.add_segment(pid,{'position':1,'title':'已提交','start':0,'end':5})
                shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
                to_video(s,pid,seg)
                video=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'video'})
                s.update_job(pid,video,'submitted')
                if other:s.add_segment(pid,{'position':2,'title':'待制作','start':5,'end':10})
                s.update_job(pid,job,'completed')
                claim=s.claim_rollback(pid)
                self.assertIsNotNone(claim)
                self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==video)['state'],'submitted')

    def test_other_shot_in_same_segment_continues_while_video_waits(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('同段并行',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start');codex=s.claim_event(pid,'start')['job_id']
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            first=s.add_shot(pid,seg,{'position':1,'title':'一','engine_id':'S001'})
            s.add_shot(pid,seg,{'position':2,'title':'二','engine_id':'S002'});to_video(s,pid,seg)
            video=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':first,'request_key':'video'});s.update_job(pid,video,'submitted')
            s.update_job(pid,codex,'completed')
            self.assertIsNotNone(s.claim_rollback(pid))

    def test_unknown_video_keeps_other_segment_actionable_without_resubmitting(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('未知视频与其他段',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            codex=s.claim_event(pid,'start')['job_id']
            first=s.add_segment(pid,{'position':1,'title':'等待结果','start':0,'end':5})
            shot=s.add_shot(pid,first,{'position':1,'title':'镜头','engine_id':'S001'})
            second=s.add_segment(pid,{'position':2,'title':'可以继续','start':5,'end':10})
            s.add_shot(pid,second,{'position':1,'title':'镜头','engine_id':'S002'})
            to_video(s,pid,first)
            video=s.start_job(pid,{'kind':'video','segment_id':first,'shot_id':shot,'request_key':'video'})
            s.update_job(pid,video,'unknown',detail='测试：结果不明')
            s.update_job(pid,codex,'completed')
            self.assertIsNotNone(s.claim_rollback(pid))
            jobs=s.get(pid)['jobs']
            self.assertEqual([(j['id'],j['state']) for j in jobs if j['kind']=='video'],[(video,'unknown')])
            self.assertEqual(next(x for x in s.get(pid)['segments'] if x['id']==second)['stage'],'分镜')

    def test_budget_waits_are_tracked_per_shot_without_extra_bot_events(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('逐镜预算等待',10,'9:16',0);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            job=s.claim_event(pid,'start')['job_id'];s.update_job(pid,job,'cancelled')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            first=s.add_shot(pid,seg,{'position':1,'title':'一','engine_id':'S001'})
            second=s.add_shot(pid,seg,{'position':2,'title':'二','engine_id':'S002'});to_video(s,pid,seg)
            s.note_budget_block(pid,seg,first)
            with s.connect(s.path_for(pid)) as db:self.assertTrue(s.has_segment_work(db))
            s.note_budget_block(pid,seg,second);s.note_budget_block(pid,seg,second)
            with s.connect(s.path_for(pid)) as db:self.assertFalse(s.has_segment_work(db))
            self.assertEqual(len(s.events(pid,'budget_waiting','pending')),2)
            self.assertEqual(len(s.events(pid,'budget_blocked','pending')),1)
            self.assertEqual(len([e for _,e in s.pending_handoffs() if e['kind']=='budget_blocked']),1)
            s.set_budget(pid,1)
            self.assertFalse(s.events(pid,'budget_waiting','pending'))
            with s.connect(s.path_for(pid)) as db:self.assertTrue(s.has_segment_work(db))

    @confirmed_reservations
    def test_released_reservation_reconsiders_uncreated_shot_once(self):
        import json
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('释放预算',10,'9:16','.11');pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            job=s.claim_event(pid,'start')['job_id'];s.update_job(pid,job,'cancelled')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            first=s.add_shot(pid,seg,{'position':1,'title':'一','engine_id':'S001'})
            second=s.add_shot(pid,seg,{'position':2,'title':'二','engine_id':'S002'});to_video(s,pid,seg)
            data={'kind':'video_retake','segment_id':seg,'shot_id':first,'request_key':'one','issue_key':'first',
                  'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image_count':1}
            with patch('video_flow.pricing.quote',return_value={'amount':'0.11'}):
                reserved=s.start_job(pid,data)
            from pathlib import Path
            (Path(p['path'])/'assets'/'existing.mp4').write_bytes(b'fixture')
            version=s.get(pid)['segments'][0]['version']
            s.add_asset(pid,{'kind':'video','path':'assets/existing.mp4','segment_id':seg,'shot_id':first,
                             'segment_version':version,'script_id':script})
            s.note_budget_block(pid,seg,second,request_context={'issue_key':'hand-issue','request_key':'original-two',
                                'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image_count':1})
            with s.connect(s.path_for(pid)) as db:self.assertFalse(s.has_segment_work(db))
            s.update_job(pid,reserved,'cancelled')
            self.assertFalse(s.events(pid,'budget_waiting','pending'))
            with s.connect(s.path_for(pid)) as db:self.assertTrue(s.has_segment_work(db))
            events=s.events(pid,'local_continuation','pending')
            self.assertEqual(len(events),1)
            payload=json.loads(events[0]['payload'])
            self.assertEqual(payload['reason'],'预算预留释放后重新核对')
            wait=s.event_by_id(pid,payload['budget_wait_ids'][0])
            request=json.loads(wait['payload'])['request']
            self.assertEqual((request['issue_key'],request['request_key']),('hand-issue','original-two'))
            claim=s.claim_rollback(pid);self.assertEqual(claim['event_id'],events[0]['id'])
            from types import SimpleNamespace
            from video_flow.worker import start
            project_dir=Path(p['path']);fake=project_dir/'fake-codex';fake.write_text('fixture')
            production=project_dir/'production';production.mkdir()
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0','VIDEO_FLOW_CODEX':str(fake)}), \
                 patch('video_flow.engine.prepare',return_value=production), \
                 patch('video_flow.worker.subprocess.Popen',return_value=SimpleNamespace(pid=12345)), \
                 patch('video_flow.worker.threading.Thread'):
                start(s,pid,claim['job_id'])
            spec=json.loads((project_dir/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
            self.assertIn('hand-issue',spec['prompt']);self.assertIn('original-two',spec['prompt'])

    def test_old_price_wait_does_not_hide_new_version_work(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('旧价格等待',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start');codex=s.claim_event(pid,'start')['job_id']
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            first=s.add_shot(pid,seg,{'position':1,'title':'一','engine_id':'S001'})
            second=s.add_shot(pid,seg,{'position':2,'title':'二','engine_id':'S002'});to_video(s,pid,seg)
            video=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':first,'request_key':'video'});s.update_job(pid,video,'submitted')
            with s.connect(s.path_for(pid),True) as db:
                current=db.execute('SELECT version,script_id FROM segments WHERE id=?',(seg,)).fetchone()
                s.event(db,'price_waiting',{'script_id':script,'segment_id':seg,'segment_version':current['version'],
                        'segment_script_id':current['script_id'],'shot_id':second},'pending')
                db.execute("UPDATE segments SET issue='视频价格待核实，其他工作可继续' WHERE id=?",(seg,))
                self.assertFalse(s.has_segment_work(db))
                self.assertTrue(s.has_price_or_budget_wait(db))
                db.execute("UPDATE segments SET version=version+1,issue='' WHERE id=?",(seg,))
                self.assertTrue(s.has_segment_work(db))
                self.assertFalse(s.has_price_or_budget_wait(db))
            s.update_job(pid,codex,'completed')
            self.assertIsNotNone(s.claim_rollback(pid))
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==video)['state'],'submitted')

    def test_waiting_only_for_budget_does_not_spin(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('只等预算',10,'9:16',0);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start');codex=s.claim_event(pid,'start')['job_id']
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(s,pid,seg)
            s.note_budget_block(pid,seg,shot);s.update_job(pid,codex,'completed')
            self.assertFalse(s.events(pid,'local_continuation','pending'))

    def test_resume_schedules_local_work_when_codex_finished_while_paused(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('暂停后接续',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            job=s.claim_event(pid,'start')['job_id'];s.update_job(pid,job,'running')
            s.set_paused(pid,True);s.update_job(pid,job,'completed')
            self.assertFalse(any(e['kind']=='local_continuation' for e in s.get(pid)['events']))
            s.set_paused(pid,False)
            self.assertEqual(sum(e['kind']=='local_continuation' and e['state']=='pending' for e in s.get(pid)['events']),1)
            claim=s.claim_rollback(pid);self.assertIsNotNone(claim)
            s.set_paused(pid,False)
            self.assertFalse(any(e['kind']=='local_continuation' and e['state']=='pending' for e in s.get(pid)['events']))

    def test_pause_during_claimed_codex_start_returns_event_without_spawning(self):
        import sys
        from pathlib import Path
        from video_flow.worker import start
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('启动前暂停',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            first=s.claim_event(pid,'start')['job_id']
            def prepare(_project):
                s.set_paused(pid,True)
                return Path(p['path'])
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_CODEX':sys.executable}), \
                 patch('video_flow.engine.prepare',side_effect=prepare), \
                 patch('video_flow.engine.environment',return_value={}), \
                 patch('video_flow.worker.subprocess.Popen') as spawn:
                start(s,pid,first)
                spawn.assert_not_called()
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==first)['state'],'cancelled')
            self.assertEqual(s.event_by_id(pid,'start')['state'],'queued_local')
            self.assertIsNone(s.claim_waiting_handoff(pid))
            s.set_paused(pid,False)
            second=s.claim_waiting_handoff(pid)
            self.assertIsNotNone(second);self.assertNotEqual(first,second['job_id'])
            self.assertEqual(s.event_by_id(pid,'start')['launch_attempts'],0)

    def test_resume_preserves_unclaimed_initial_bot_handoff(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('初次交接暂停',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');confirm_legacy(s,pid,script,'start')
            s.set_paused(pid,True);s.set_paused(pid,False)
            self.assertEqual(s.event_by_id(pid,'start')['state'],'pending')
            self.assertFalse(any(e['kind']=='local_continuation' for e in s.get(pid)['events']))

    def test_budget_increase_resumes_after_sync_and_can_alert_again(self):
        from unittest.mock import patch
        from video_flow.synchronize import sync_budgets
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('预算恢复',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'start')
            first=s.claim_event(pid,'start')['job_id'];s.update_job(pid,first,'cancelled')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            s.note_budget_block(pid,seg,shot);s.note_budget_block(pid,seg,shot)
            self.assertEqual(len(s.events(pid,'budget_blocked','pending')),1)
            s.set_budget(pid,1)
            self.assertEqual(s.get(pid)['segments'][0]['status'],'blocked')
            s.set_budget(pid,.5)
            self.assertEqual(s.get(pid)['segments'][0]['status'],'blocked')
            s.set_budget(pid,2)
            self.assertEqual(s.get(pid)['segments'][0]['status'],'pending')
            self.assertIsNone(s.claim_rollback(pid))
            with patch('video_flow.synchronize.sync_budget'):sync_budgets(s,pid)
            self.assertIsNotNone(s.claim_rollback(pid))
            s.note_budget_block(pid,seg,shot)
            self.assertEqual(len(s.events(pid,'budget_blocked','pending')),1)
            self.assertEqual(len(s.events(pid,'budget_blocked','superseded')),1)
