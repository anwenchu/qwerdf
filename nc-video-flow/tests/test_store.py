from legacy_handoff import confirm_legacy
import tempfile
import threading
import unittest
from offline_video_transport import confirmed_reservations, isolated_authorization
from pathlib import Path
from video_flow.store import Store, Conflict


def to_video(store, project_id, segment_id, strict=False):
    from unittest.mock import patch
    segment=next(x for x in store.get(project_id)['segments'] if x['id']==segment_id)
    version=segment['version']
    for stage,nxt in (('分镜','首帧'),('首帧','视频')):
        store.review(project_id,segment_id,stage,'pass','测试夹具：已核对实际输入',version=version,script_id=segment['script_id'],require_engine=strict)
        # Generic state fixtures do not create art. Real frame-gate behavior is
        # exercised separately through art-plan/bind in test_art_bind.py.
        if strict and stage=='首帧':
            with patch.object(store,'first_frame_problem',return_value=''):
                store.set_stage(project_id,segment_id,nxt,version,require_engine=True)
        else:store.set_stage(project_id,segment_id,nxt,version,require_engine=strict)
        version+=1
    return version

class StoreTests(unittest.TestCase):
    def test_repeated_asset_paths_are_checked_once_per_status_read(self):
        from unittest.mock import patch
        from video_flow.store import asset_file_present
        path=Path(self.p['path']);file=path/'assets'/'same.png';file.write_bytes(b'fixture')
        data={'kind':'image','path':'assets/same.png','segment_id':self.seg,'shot_id':self.shot,
              'segment_version':1,'script_id':self.v}
        first=self.store.add_asset(self.pid,data);second=self.store.add_asset(self.pid,data)
        with patch('video_flow.store.asset_file_present',wraps=asset_file_present) as check:
            state=self.store.get(self.pid)
        self.assertEqual(check.call_count,1)
        self.assertTrue(all(a['file_present'] for a in state['assets'] if a['id'] in (first,second)))
        file.unlink();state=self.store.get(self.pid)
        self.assertTrue(all(a['file_present'] is False for a in state['assets'] if a['id'] in (first,second)))

    def test_storyboard_signature_tracks_direct_file_changes_for_open_details(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('分镜刷新',10,'9:16',1);pid=p['id']
            self.assertEqual(store.get(pid)['storyboard_content_signature'],'missing')
            production=Path(p['path'])/'production';production.mkdir()
            board=production/'shots.json';board.write_text('{"shots":[]}')
            before=store.get(pid)['storyboard_content_signature']
            board.write_text('{"shots":[{"id":"S001"}]}')
            self.assertNotEqual(store.get(pid)['storyboard_content_signature'],before)
            board.unlink();board.symlink_to(Path(root)/'outside')
            self.assertEqual(store.get(pid)['storyboard_content_signature'],'unavailable')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)
        self.p = self.store.create('故事', 60, '9:16', '.20')
        self.pid = self.p['id']
        self.v = self.store.save_draft(self.pid, '第一版')
        self.store.confirm_script(self.pid, self.v, 'event-1')
        self.seg = self.store.add_segment(self.pid, {'position': 1, 'title': '开场', 'start':0, 'end': 15})
        self.shot = self.store.add_shot(self.pid, self.seg, {'position':1, 'title':'镜头一'})

    def tearDown(self): self.tmp.cleanup()

    def test_unresolved_engine_operations_survive_recent_activity_and_appear_in_snapshot(self):
        path=Path(self.p['path'])
        with self.store.connect(path,True) as db:
            self.store.event(db,'production_plan',{},'pending','plan-pending')
            self.store.event(db,'engine_review',{},'conflict','review-conflict')
            db.execute("UPDATE events SET error=? WHERE id=?",('测试：分镜已变化','review-conflict'))
            for i in range(45):self.store.event(db,'test_activity',{'n':i})
        events=self.store.get(self.pid)['events']
        self.assertTrue({'plan-pending','review-conflict'}.issubset({e['id'] for e in events}))
        self.store.snapshot(path)
        snapshot=(path/'项目状态.md').read_text()
        self.assertIn('制作计划写入｜进行中或结果待核实｜事件 plan-pending',snapshot)
        self.assertIn('引擎审查写入｜写入未完成，需核对｜事件 review-conflict｜测试：分镜已变化',snapshot)

    def test_unverified_background_av_cannot_pass_but_can_make_provisional_edit(self):
        import os
        from unittest.mock import patch
        version=to_video(self.store,self.pid,self.seg)
        video=Path(self.p['path'])/'existing.mp4';video.write_bytes(b'fixture')
        self.store.add_asset(self.pid,{'kind':'video','path':'existing.mp4','segment_id':self.seg,
                                      'shot_id':self.shot,'segment_version':version,'script_id':self.v})
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            with self.assertRaisesRegex(Conflict,'完整视听审查能力尚未验证'):
                self.store.review(self.pid,self.seg,'视频','pass','声称看听',version=version,script_id=self.v,require_engine=True)
            self.store.review(self.pid,self.seg,'视频','uninspected','运动和声音待检查',version=version,script_id=self.v,require_engine=True)
            self.store.set_stage(self.pid,self.seg,'剪辑',version,require_engine=True)
            current=next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)
            self.assertEqual((current['stage'],current['status']),('剪辑','待检查'))
            self.assertIn('运动和声音待检查',current['issue'])
            with self.assertRaisesRegex(Conflict,'完整视听审查能力尚未验证'):
                self.store.review(self.pid,self.seg,'剪辑','pass','声称看听',version=version+1,script_id=self.v,require_engine=True)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0','VIDEO_FLOW_SIMULATION':'0'}):
            self.store.review(self.pid,self.seg,'剪辑','pass','测试：人工核对记录',version=version+1,script_id=self.v,require_engine=True)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            with self.assertRaisesRegex(Conflict,'完整视听审查能力尚未验证'):
                self.store.set_stage(self.pid,self.seg,'完成',version+1,require_engine=True)

    def test_reference_observation_followup_survives_completed_preview(self):
        import json
        path=Path(self.p['path'])
        with self.store.connect(path,True) as db:
            db.execute("UPDATE project SET state='预览完成'")
            db.execute("UPDATE segments SET stage='完成'")
            self.store.event(db,'visual_observation',{'scope':'reference','script_id':self.v},'completed','visual-result')
            self.store.event(db,'local_continuation',{'reason':'参考图观察已完成','script_id':self.v,
                             'observation_ids':['visual-result'],'segment_ids':[]},'pending','reference-followup')
        from unittest.mock import patch
        with patch('video_flow.visual_observation.observation_inputs_current',return_value=True):
            claim=self.store.claim_rollback(self.pid)
        self.assertEqual(claim['event_id'],'reference-followup')
        self.assertEqual(self.store.event_by_id(self.pid,'reference-followup')['state'],'claimed')

    def test_visual_followup_does_not_wake_for_stale_result(self):
        path=Path(self.p['path'])
        with self.store.connect(path,True) as db:
            self.store.event(db,'visual_observation',{'segment_id':self.seg,'script_id':self.v,'version':0},'completed','stale-result')
            self.store.event(db,'local_continuation',{'reason':'首帧观察已完成','script_id':self.v,
                             'observation_ids':['stale-result'],'segment_ids':[self.seg]},'pending','stale-followup')
        self.assertIsNone(self.store.claim_rollback(self.pid))
        self.assertEqual(self.store.event_by_id(self.pid,'stale-followup')['state'],'superseded')

    @confirmed_reservations
    def test_registered_video_without_job_requires_retake_budget(self):
        from unittest.mock import patch
        file=Path(self.p['path'])/'assets'/'imported.mp4';file.write_bytes(b'isolated-video-fixture')
        self.store.add_asset(self.pid,{'kind':'video','path':'assets/imported.mp4','segment_id':self.seg,
            'shot_id':self.shot,'segment_version':1,'script_id':self.v})
        with self.assertRaisesRegex(Conflict,'已有视频任务或素材'):
            self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'incorrect-first'})
        self.store.set_budget(self.pid,'0.05')
        with patch('video_flow.pricing.quote',return_value={'amount':'0.11'}):
            with self.assertRaisesRegex(Conflict,'预算'):
                self.store.start_job(self.pid,{'kind':'video_retake','segment_id':self.seg,'shot_id':self.shot,
                    'request_key':'insufficient','issue_key':'edit','model':'grok-imagine-video-1.5-lite',
                    'resolution':'480p','duration':5,'image_count':0})
            self.store.set_budget(self.pid,'0.20')
            job=self.store.start_job(self.pid,{'kind':'video_retake','segment_id':self.seg,'shot_id':self.shot,
                'request_key':'retake-imported','issue_key':'edit','model':'grok-imagine-video-1.5-lite',
                'resolution':'480p','duration':5,'image_count':0})
        record=next(j for j in self.store.get(self.pid)['jobs'] if j['id']==job)
        self.assertEqual((record['kind'],record['cost']),('video_retake','0.11'))
        other=self.store.add_shot(self.pid,self.seg,{'position':2,'title':'未生成','engine_id':'S002'})
        first=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':other,'request_key':'true-first'})
        self.assertEqual(next(j for j in self.store.get(self.pid)['jobs'] if j['id']==first)['cost'],'0')

    def test_timeline_swap_preserves_ids_versions_and_historical_media(self):
        second=self.store.add_segment(self.pid,{'position':2,'title':'第二段','start':15,'end':30})
        root=Path(self.p['path']);(root/'assets'/'frame.png').write_bytes(b'fixture')
        asset=self.store.add_asset(self.pid,{'kind':'image','path':'assets/frame.png','segment_id':self.seg,
                                  'shot_id':self.shot,'segment_version':1,'script_id':self.v})
        changes=[{'id':self.seg,'version':1,'script_id':self.v,'position':2,'title':'第一段调整','start':15,'end':30},
                 {'id':second,'version':1,'script_id':self.v,'position':1,'title':'第二段调整','start':0,'end':15}]
        self.store.update_timeline(self.pid,changes)
        state=self.store.get(self.pid);self.assertEqual([x['id'] for x in state['segments']],[second,self.seg])
        self.assertEqual([x['version'] for x in state['segments']],[2,2])
        self.assertEqual(next(a for a in state['assets'] if a['id']==asset)['state'],'needs_review')
        self.assertEqual(next(s for s in state['shots'] if s['id']==self.shot)['segment_id'],self.seg)
        with self.assertRaises(Conflict):self.store.update_timeline(self.pid,changes)
        event=next(e for e in state['events'] if e['kind']=='segment_updated' and self.seg in e['payload'])
        import json
        self.assertEqual(json.loads(event['payload'])['old']['position'],1)

    def test_timeline_change_requires_rechecking_registered_segment_excerpt(self):
        self.store.set_segment_script(self.pid,self.seg,'第一版',1,self.v)
        self.store.update_timeline(self.pid,[{'id':self.seg,'version':1,'script_id':self.v,
                                              'position':1,'title':'新时长','start':0,'end':12}])
        self.assertFalse(self.store.get(self.pid)['segment_scripts'].get(self.seg))
        events=self.store.events(self.pid,'segment_script_invalidated')
        self.assertEqual(len(events),1)
        self.store.set_segment_script(self.pid,self.seg,'第一版',2,self.v)
        self.assertEqual(self.store.get(self.pid)['segment_scripts'][self.seg],'第一版')
        self.assertEqual(len(self.store.events(self.pid,'segment_script')),2)

    def test_title_only_change_keeps_registered_segment_excerpt(self):
        self.store.set_segment_script(self.pid,self.seg,'第一版',1,self.v)
        self.store.update_timeline(self.pid,[{'id':self.seg,'version':1,'script_id':self.v,
                                              'position':1,'title':'改标题','start':0,'end':15}])
        self.assertEqual(self.store.get(self.pid)['segment_scripts'][self.seg],'第一版')

    def test_shot_swap_preserves_ids_and_rejects_stale_or_duplicate_order(self):
        other=self.store.add_shot(self.pid,self.seg,{'position':2,'title':'镜头二'})
        changes=[{'id':self.shot,'position':2,'title':'镜头一'},{'id':other,'position':1,'title':'镜头二'}]
        self.store.update_shot_order(self.pid,self.seg,1,self.v,changes)
        state=self.store.get(self.pid);self.assertEqual([x['id'] for x in state['shots']],[other,self.shot])
        self.assertEqual(state['segments'][0]['version'],2)
        with self.assertRaises(Conflict):self.store.update_shot_order(self.pid,self.seg,1,self.v,changes)
        with self.assertRaises(Conflict):self.store.update_shot_order(self.pid,self.seg,2,self.v,[{'id':self.shot,'position':1,'title':'冲突'}])
        self.assertEqual([x['id'] for x in self.store.get(self.pid)['shots']],[other,self.shot])

    def test_timeline_change_blocks_video_until_engine_order_is_verified(self):
        import json
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
        self.store.update_timeline(self.pid,[{'id':self.seg,'version':1,'script_id':self.v,
                                              'position':1,'title':'调整','start':0,'end':12}])
        other=self.store.add_segment(self.pid,{'position':2,'title':'其他段','start':15,'end':25})
        other_shot=self.store.add_shot(self.pid,other,{'position':1,'title':'其他镜','engine_id':'S002'})
        to_video(self.store,self.pid,other)
        other_job=self.store.start_job(self.pid,{'kind':'video','segment_id':other,'shot_id':other_shot,'request_key':'other-video'})
        self.assertEqual(self.store.begin_video_submission(self.pid,other_job,require_storyboard=False)['engine_id'],'S002')
        to_video(self.store,self.pid,self.seg)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'timeline-video'})
        with self.assertRaisesRegex(Conflict,'尚未同步'):
            self.store.begin_video_submission(self.pid,job,require_storyboard=False)
        prod=Path(self.p['path'])/'production';prod.mkdir(exist_ok=True)
        (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S999'}]}))
        with self.assertRaisesRegex(Conflict,'顺序不一致'):
            self.store.confirm_timeline_sync(self.pid,'已核对时间及镜头衔接')
        (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001'},{'id':'S002'}]}))
        self.store.confirm_timeline_sync(self.pid,'已核对时间及镜头衔接')
        self.assertFalse(self.store.events(self.pid,'timeline_sync_pending','pending'))
        self.assertEqual(self.store.begin_video_submission(self.pid,job,require_storyboard=False)['engine_id'],'S001')

    def test_timeline_sync_can_finish_one_segment_while_another_has_no_engine_id(self):
        import json
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
        other=self.store.add_segment(self.pid,{'position':2,'title':'另一段','start':15,'end':30})
        self.store.add_shot(self.pid,other,{'position':1,'title':'未绑定镜'})
        self.store.update_timeline(self.pid,[
            {'id':self.seg,'version':1,'script_id':self.v,'position':1,'title':'段一','start':0,'end':12},
            {'id':other,'version':1,'script_id':self.v,'position':2,'title':'段二','start':15,'end':29}])
        prod=Path(self.p['path'])/'production';prod.mkdir(exist_ok=True)
        (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001'}]}))
        with self.assertRaisesRegex(Conflict,'尚未完整绑定'):
            self.store.confirm_timeline_sync(self.pid,'先核对全部')
        self.store.confirm_timeline_sync(self.pid,'本段已核对',self.seg)
        with self.store.connect(self.store.path_for(self.pid)) as db:
            self.assertFalse(self.store.segment_needs_timeline_sync(db,self.seg))
            self.assertTrue(self.store.segment_needs_timeline_sync(db,other))
        self.assertEqual(len(self.store.events(self.pid,'timeline_sync_pending','pending')),1)
        with self.assertRaisesRegex(Conflict,'尚未完整绑定'):
            self.store.confirm_timeline_sync(self.pid,'另一段仍未绑定',other)

    def test_segment_order_matches_start_time_and_allows_transition_overlap(self):
        self.store.add_segment(self.pid, {'position': 3, 'title': '第三段', 'start': 25, 'end': 40})
        self.store.add_segment(self.pid, {'position': 2, 'title': '第二段', 'start': 14, 'end': 26})
        with self.assertRaisesRegex(Conflict, '序号与起始时间顺序不一致'):
            self.store.add_segment(self.pid, {'position': 4, 'title': '倒序', 'start': 20, 'end': 30})
        with self.assertRaisesRegex(Conflict, '序号与起始时间顺序不一致'):
            self.store.add_segment(self.pid, {'position': 5, 'title': '倒序', 'start': 10, 'end': 20})

    def test_duplicate_confirm_is_idempotent_and_draft_supersedes_pending(self):
        self.assertEqual(self.store.confirm_script(self.pid, self.v, 'event-1'), 'event-1')
        draft = self.store.save_draft(self.pid, '第二版')
        p = self.store.get(self.pid)
        self.assertEqual(p['state'], '讨论')
        self.assertEqual(next(x for x in p['events'] if x['id']=='event-1')['state'], 'superseded')
        with self.assertRaises(Conflict): self.store.claim_event(self.pid, 'event-1')
        self.store.confirm_script(self.pid, draft, 'event-2')
        self.assertEqual(self.store.claim_event(self.pid, 'event-2')['script_id'], draft)
        with self.assertRaises(Conflict): self.store.claim_event(self.pid, 'event-2')

    def test_status_keeps_old_pending_blockers_beyond_recent_activity_window(self):
        with self.store.connect(Path(self.p['path']),True) as db:
            blocker=self.store.event(db,'script_impact_pending',{'script_id':self.v,'base_script':'old'},'pending')
            rejected=self.store.event(db,'coordination_required',{'script_id':self.v},'delivery_rejected')
            for _ in range(45):self.store.event(db,'routine_activity',{})
            self.store.touch(db)
        events=self.store.get(self.pid)['events']
        ids={event['id'] for event in events}
        self.assertIn(blocker,ids);self.assertIn(rejected,ids)
        self.assertEqual(sum(e['kind']=='routine_activity' for e in events),40)

    def test_codex_exit_marks_only_its_unfinished_progress_unknown(self):
        codex=self.store.start_job(self.pid,{'kind':'codex','request_key':'test-parent'})
        make=lambda kind,key:self.store.start_job(self.pid,{'kind':kind,'segment_id':self.seg,'request_key':key})
        running=make('director','progress:'+codex+':director-1')
        done=make('review','progress:'+codex+':review-1')
        unrelated=make('art','progress:another:art-1')
        self.store.update_job(self.pid,running,'running',detail='设计镜头衔接')
        self.store.update_job(self.pid,done,'completed',detail='已完成实际检查')
        self.store.update_job(self.pid,unrelated,'running')
        self.store.update_job(self.pid,codex,'completed')
        jobs={j['id']:j for j in self.store.get(self.pid)['jobs']}
        self.assertEqual(jobs[running]['state'],'unknown')
        self.assertIn('待核实',jobs[running]['detail'])
        self.assertIn('最后记录：设计镜头衔接',jobs[running]['detail'])
        self.assertEqual(jobs[done]['state'],'completed')
        self.assertEqual(jobs[unrelated]['state'],'running')

    def test_restart_marks_owned_progress_unknown_with_codex(self):
        codex=self.store.start_job(self.pid,{'kind':'codex','request_key':'test-parent-restart'})
        progress=self.store.start_job(self.pid,{'kind':'art','segment_id':self.seg,'request_key':'progress:'+codex+':art'})
        self.store.update_job(self.pid,codex,'running')
        self.store.update_job(self.pid,progress,'running')
        self.store.recover_after_restart()
        jobs={j['id']:j for j in self.store.get(self.pid)['jobs']}
        self.assertEqual(jobs[codex]['state'],'unknown')
        self.assertEqual(jobs[progress]['state'],'unknown')

    def test_unknown_progress_requires_evidence_and_terminal_parent(self):
        codex=self.store.start_job(self.pid,{'kind':'codex','request_key':'parent-evidence'})
        art=self.store.start_job(self.pid,{'kind':'art','segment_id':self.seg,'request_key':'progress:'+codex+':art'})
        self.store.update_job(self.pid,codex,'running')
        self.store.update_job(self.pid,art,'running',detail='处理中')
        self.store.update_job(self.pid,codex,'unknown')
        with self.assertRaisesRegex(Conflict,'不能直接恢复运行'):
            self.store.update_job(self.pid,art,'running',detail='重新运行')
        with self.assertRaisesRegex(ValueError,'核对依据'):
            self.store.update_job(self.pid,art,'completed')
        with self.assertRaisesRegex(Conflict,'Codex.*状态不明'):
            self.store.update_job(self.pid,art,'failed',detail='核对日志和文件')
        self.store.update_job(self.pid,codex,'completed',detail='已确认退出回执')
        self.store.update_job(self.pid,art,'failed',detail='检查日志和候选目录，未找到完成结果')
        state=self.store.get(self.pid)
        self.assertEqual(next(j for j in state['jobs'] if j['id']==art)['state'],'failed')
        event=next(e for e in state['events'] if e['kind']=='progress_reconciled')
        self.assertIn('检查日志和候选目录',event['payload'])

    def test_review_bound_to_version_and_rollback(self):
        with self.assertRaises(Conflict): self.store.set_stage(self.pid, self.seg, '首帧', 1)
        self.store.review(self.pid, self.seg, '分镜', 'pass', '核对了分镜',version=1,script_id=self.v)
        self.store.set_stage(self.pid, self.seg, '首帧', 1)
        self.store.rollback(self.pid, self.seg, '分镜', 2)
        with self.assertRaises(Conflict): self.store.set_stage(self.pid, self.seg, '首帧', 3)
        with self.assertRaises(Conflict): self.store.rollback(self.pid, self.seg, '剧本', 2)

    def test_storyboard_without_shots_cannot_advance_even_with_review(self):
        empty=self.store.add_segment(self.pid,{'position':2,'title':'空段','start':15,'end':20})
        self.store.review(self.pid,empty,'分镜','pass','该段已经核对',version=1,script_id=self.v)
        with self.assertRaisesRegex(Conflict,'尚无镜头'):
            self.store.set_stage(self.pid,empty,'首帧',1)

    def test_asset_file_presence_updates_without_deleting_history(self):
        file=Path(self.p['path'])/'assets'/'test-frame.png';file.parent.mkdir(exist_ok=True)
        file.write_bytes(b'fixture')
        asset=self.store.add_asset(self.pid,{'kind':'image','path':'assets/test-frame.png',
            'segment_id':self.seg,'shot_id':self.shot,'segment_version':1,'script_id':self.v})
        self.assertTrue(next(a for a in self.store.get(self.pid)['assets'] if a['id']==asset)['file_present'])
        file.unlink()
        current=next(a for a in self.store.get(self.pid)['assets'] if a['id']==asset)
        self.assertFalse(current['file_present']);self.assertEqual(current['state'],'candidate')

    def test_automatic_first_frame_requires_current_segment_prompt_and_creative(self):
        import json,os,hashlib
        from unittest.mock import patch
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
            db.execute('UPDATE scripts SET content=? WHERE id=?',('B001 第一版',self.v))
        other=self.store.add_segment(self.pid,{'position':2,'title':'另一段','start':15,'end':25})
        self.store.add_shot(self.pid,other,{'position':1,'title':'尚未完成','engine_id':'S002'})
        prod=Path(self.p['path'])/'production';prod.mkdir();board=prod/'shots.json'
        (prod/'project.json').write_text('{}')  # This fixture exercises the non-enterprise input gate.
        shot={'id':'S001','purpose':'叙事目的','visual':'画面','action':'动作','camera':'机位',
              'start_state':'开始','end_state':'结束','prompt':'镜头提示词','beat_refs':['B001']}
        script_bytes='B001 第一版'.encode()
        digest=hashlib.sha256(script_bytes).hexdigest()
        board_data={'script_sha256':digest,'required_beats':['B001'],'shots':[shot,{'id':'S002'}]}
        board.write_text(json.dumps(board_data))
        self.store.review(self.pid,self.seg,'分镜','pass','测试文本',version=1,script_id=self.v,require_engine=True)
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}):
            with self.assertRaisesRegex(Conflict,'创作交接'):
                self.store.set_stage(self.pid,self.seg,'首帧',1,require_engine=True)
            (prod/'script.md').write_bytes(script_bytes)
            creative={'version':1,'script_sha256':digest,'beats':[{'id':'B001'}]}
            (prod/'creative.json').write_text(json.dumps(creative))
            shot['prompt']='';board.write_text(json.dumps(board_data))
            with self.assertRaisesRegex(Conflict,'prompt'):
                self.store.set_stage(self.pid,self.seg,'首帧',1,require_engine=True)
            shot['prompt']='镜头提示词';board.write_text(json.dumps(board_data))
            creative['beats']=[{'id':'B999'}];(prod/'creative.json').write_text(json.dumps(creative))
            with self.assertRaisesRegex(Conflict,'创作交接的节拍'):
                self.store.set_stage(self.pid,self.seg,'首帧',1,require_engine=True)
            creative['beats']=[{'id':'B001'}];(prod/'creative.json').write_text(json.dumps(creative))
            board_data['required_beats']=['B999'];board.write_text(json.dumps(board_data))
            with self.assertRaisesRegex(Conflict,'分镜的剧本摘要或节拍'):
                self.store.set_stage(self.pid,self.seg,'首帧',1,require_engine=True)
            board_data['required_beats']=['B001']
            for refs in (['B999'],['B001','B001']):
                shot['beat_refs']=refs;board.write_text(json.dumps(board_data))
                with self.assertRaisesRegex(Conflict,'节拍引用'):
                    self.store.set_stage(self.pid,self.seg,'首帧',1,require_engine=True)
            shot['beat_refs']=['B001'];board.write_text(json.dumps(board_data))
            with self.assertRaisesRegex(Conflict,'分镜审查.*S001'):
                self.store.set_stage(self.pid,self.seg,'首帧',1,require_engine=True)
            self.store.review(self.pid,self.seg,'分镜','pass','测试逐镜',shot_id=self.shot,version=1,script_id=self.v,require_engine=True)
            self.store.review(self.pid,self.seg,'分镜','pass','测试整段',version=1,script_id=self.v,require_engine=True)
            self.store.set_stage(self.pid,self.seg,'首帧',1,require_engine=True)
        self.assertEqual(next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)['stage'],'首帧')
        self.assertEqual(next(s for s in self.store.get(self.pid)['segments'] if s['id']==other)['stage'],'分镜')

    def test_unaffected_segment_uses_current_project_creative_metadata(self):
        import hashlib,json
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
        new=self.store.save_draft(self.pid,'B001 剧本新版，其他段落已更新')
        self.store.confirm_script(self.pid,new,'confirm-new')
        self.store.apply_script_impact(self.pid,new,[],'该段内容与接切均未变化')
        path=self.store.path_for(self.pid);prod=path/'production';prod.mkdir(exist_ok=True)
        (prod/'project.json').write_text('{}')  # Version binding is independent of enterprise-only fields.
        script='B001 剧本新版，其他段落已更新'.encode();digest=hashlib.sha256(script).hexdigest()
        (prod/'script.md').write_bytes(script)
        (prod/'creative.json').write_text(json.dumps({'version':1,'script_sha256':digest,'beats':[{'id':'B001'}]}))
        shot={'id':'S001','purpose':'目的','visual':'画面','action':'动作','camera':'机位',
              'start_state':'开始','end_state':'结束','prompt':'提示词','beat_refs':['B001']}
        (prod/'shots.json').write_text(json.dumps({'script_sha256':digest,'required_beats':['B001'],'shots':[shot]}))
        with self.store.connect(path) as db:
            project=db.execute('SELECT * FROM project').fetchone()
            segment=db.execute('SELECT * FROM segments WHERE id=?',(self.seg,)).fetchone()
            self.assertEqual(segment['script_id'],self.v);self.assertEqual(project['script_id'],new)
            self.store.require_automatic_storyboard_inputs(db,path,project,segment)

    def test_changed_engine_storyboard_requires_fresh_segment_and_shot_review(self):
        import json
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
        prod=Path(self.p['path'])/'production';prod.mkdir(exist_ok=True);file=prod/'shots.json'
        file.write_text(json.dumps({'shots':[{'id':'S001','action':'拿起水壶'}]},ensure_ascii=False))
        def reviewed():
            self.store.review(self.pid,self.seg,'分镜','pass','检查镜头动作',self.shot,1,self.v,require_engine=True)
            self.store.review(self.pid,self.seg,'分镜','pass','检查整段衔接',version=1,script_id=self.v,require_engine=True)
        reviewed()
        file.write_text(json.dumps({'shots':[{'id':'S001','action':'动作已改变'}]},ensure_ascii=False))
        with self.assertRaisesRegex(Conflict,'审查后发生变化'):
            self.store.set_stage(self.pid,self.seg,'首帧',1)
        reviewed();self.store.set_stage(self.pid,self.seg,'首帧',1)
        self.assertEqual(self.store.get(self.pid)['segments'][0]['stage'],'首帧')

    def test_other_segment_storyboard_edit_does_not_invalidate_review(self):
        import json
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
        other=self.store.add_segment(self.pid,{'position':2,'title':'其他段','start':15,'end':25})
        self.store.add_shot(self.pid,other,{'position':1,'title':'其他镜','engine_id':'S002'})
        self.store.add_shot(self.pid,other,{'position':2,'title':'远端镜头','engine_id':'S003'})
        prod=Path(self.p['path'])/'production';prod.mkdir(exist_ok=True);file=prod/'shots.json'
        shots=[{'id':'S001','action':'稳定'},{'id':'S002','action':'交接动作'},{'id':'S003','action':'原动作'}]
        file.write_text(json.dumps({'shots':shots},ensure_ascii=False))
        self.store.review(self.pid,self.seg,'分镜','pass','检查整段',version=1,script_id=self.v,require_engine=True)
        shots[2]['action']='其他段修改';file.write_text(json.dumps({'shots':shots},ensure_ascii=False))
        self.store.set_stage(self.pid,self.seg,'首帧',1)
        self.assertEqual(self.store.get(self.pid)['segments'][0]['stage'],'首帧')

    def test_adjacent_storyboard_edit_invalidates_segment_review(self):
        import json
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
        other=self.store.add_segment(self.pid,{'position':2,'title':'下一段','start':15,'end':25})
        self.store.add_shot(self.pid,other,{'position':1,'title':'交接镜','engine_id':'S002'})
        prod=Path(self.p['path'])/'production';prod.mkdir(exist_ok=True);file=prod/'shots.json'
        shots=[{'id':'S001','action':'交出水壶'},{'id':'S002','action':'接住水壶'}]
        file.write_text(json.dumps({'shots':shots},ensure_ascii=False))
        self.store.review(self.pid,self.seg,'分镜','pass','检查交接',version=1,script_id=self.v,require_engine=True)
        self.assertFalse(next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)['storyboard_review_stale'])
        shots[1]['action']='转身离开';file.write_text(json.dumps({'shots':shots},ensure_ascii=False))
        self.assertTrue(next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)['storyboard_review_stale'])
        with self.assertRaisesRegex(Conflict,'审查后发生变化'):
            self.store.set_stage(self.pid,self.seg,'首帧',1)
        self.store.review(self.pid,self.seg,'分镜','pass','复核新交接',version=1,script_id=self.v,require_engine=True)
        self.assertFalse(next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)['storyboard_review_stale'])

    def test_missing_storyboard_after_review_is_stale_in_status(self):
        import json
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
        prod=Path(self.p['path'])/'production';prod.mkdir(exist_ok=True);file=prod/'shots.json'
        file.write_text(json.dumps({'shots':[{'id':'S001','action':'动作'}]},ensure_ascii=False))
        self.store.review(self.pid,self.seg,'分镜','pass','已检查',version=1,script_id=self.v,require_engine=True)
        file.unlink()
        self.assertTrue(next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)['storyboard_review_stale'])

    def test_changed_adjacent_storyboard_blocks_downstream_submission_until_rereview(self):
        import json
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
        other=self.store.add_segment(self.pid,{'position':2,'title':'下一段','start':15,'end':25})
        self.store.add_shot(self.pid,other,{'position':1,'title':'交接镜','engine_id':'S002'})
        prod=Path(self.p['path'])/'production';prod.mkdir(exist_ok=True);file=prod/'shots.json'
        shots=[{'id':'S001','action':'交出水壶'},{'id':'S002','action':'接住水壶'}]
        def write():file.write_text(json.dumps({'shots':shots},ensure_ascii=False))
        def advance(version):
            from unittest.mock import patch
            self.store.review(self.pid,self.seg,'分镜','pass','检查交接',version=version,script_id=self.v,require_engine=True)
            self.store.set_stage(self.pid,self.seg,'首帧',version,require_engine=True)
            self.store.review(self.pid,self.seg,'首帧','pass','检查首帧',version=version+1,script_id=self.v)
            with patch.object(self.store,'first_frame_problem',return_value=''):
                self.store.set_stage(self.pid,self.seg,'视频',version+1,require_engine=True)
        write();advance(1)
        self.assertFalse(next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)['storyboard_review_stale'])
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'boundary-test'})
        shots[1]['action']='转身离开';write()
        self.assertTrue(next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)['storyboard_review_stale'])
        with self.assertRaisesRegex(Conflict,'相邻交接'):
            self.store.begin_video_submission(self.pid,job,require_storyboard=True)
        self.assertEqual(next(j for j in self.store.get(self.pid)['jobs'] if j['id']==job)['state'],'queued')
        self.store.rollback(self.pid,self.seg,'分镜',3)
        advance(4)
        self.assertFalse(next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)['storyboard_review_stale'])
        fresh=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'boundary-fresh'})
        self.assertEqual(self.store.begin_video_submission(self.pid,fresh,require_storyboard=True)['engine_id'],'S001')

    def test_media_output_fields_do_not_invalidate_storyboard_or_neighbor(self):
        import json
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
        other=self.store.add_segment(self.pid,{'position':2,'title':'下一段','start':15,'end':25})
        self.store.add_shot(self.pid,other,{'position':1,'title':'交接镜','engine_id':'S002'})
        prod=Path(self.p['path'])/'production';prod.mkdir(exist_ok=True);board=prod/'shots.json'
        shots=[{'id':'S001','action':'交出水壶'},{'id':'S002','action':'接住水壶'}]
        def write():board.write_text(json.dumps({'shots':shots},ensure_ascii=False))
        write();self.store.review(self.pid,self.seg,'分镜','pass','检查动作',self.shot,1,self.v,require_engine=True)
        self.store.review(self.pid,self.seg,'分镜','pass','检查交接',version=1,script_id=self.v,require_engine=True)
        self.store.set_stage(self.pid,self.seg,'首帧',1,require_engine=True)
        shots[0].update(first_frame='frames/new.png',frame_history=['frames/old.png'],art_refs=['F001'],
                        selected_take='T001',speech={'file':'voice.wav'},timeline={'start':0,'end':3})
        shots[1].update(first_frame='frames/next.png',selected_take='T002',art_refs=['F002'])
        write()
        self.assertFalse(next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)['storyboard_review_stale'])
        self.store.review(self.pid,self.seg,'首帧','pass','检查首帧',version=2,script_id=self.v)
        from unittest.mock import patch
        with patch.object(self.store,'first_frame_problem',return_value=''):
            self.store.set_stage(self.pid,self.seg,'视频',2,require_engine=True)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'media-fields'})
        self.assertEqual(self.store.begin_video_submission(self.pid,job)['engine_id'],'S001')
        shots[1]['action']='转身离开';write()
        self.assertTrue(next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)['storyboard_review_stale'])

    def test_downstream_missing_storyboard_evidence_blocks_strict_submission(self):
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
        to_video(self.store,self.pid,self.seg)
        self.assertTrue(next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)['storyboard_review_stale'])
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'no-review-binding'})
        with self.assertRaisesRegex(Conflict,'缺少可核对'):
            self.store.begin_video_submission(self.pid,job)

    @confirmed_reservations
    def test_blocked_queued_retake_keeps_pricing_and_reason(self):
        import json
        from video_flow.executor import submit
        with self.store.connect(self.store.path_for(self.pid),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
        prod=Path(self.p['path'])/'production';prod.mkdir(exist_ok=True);board=prod/'shots.json'
        board.write_text('{"shots":[{"id":"S001","action":"原动作"}]}')
        to_video(self.store,self.pid,self.seg,strict=True)
        job=self.store.start_job(self.pid,{'kind':'video_retake','segment_id':self.seg,'shot_id':self.shot,
              'issue_key':'eyes','request_key':'blocked-retake','model':'grok-imagine-video-1.5-lite',
              'resolution':'480p','duration':5,'image_count':1})
        board.write_text('{"shots":[{"id":"S001","action":"修改后"}]}')
        with self.assertRaisesRegex(Conflict,'相邻交接'):submit(self.store,self.pid,job)
        actual=next(j for j in self.store.get(self.pid)['jobs'] if j['id']==job)
        detail=json.loads(actual['detail'])
        self.assertEqual(actual['state'],'queued')
        self.assertIn('pricing',detail);self.assertIn('相邻交接',detail['blocked_reason'])

    def test_segment_script_is_verbatim_version_bound_and_invalidates_review(self):
        with self.assertRaisesRegex(ValueError,'必须来自'):
            self.store.set_segment_script(self.pid,self.seg,'编造内容',1,self.v)
        with self.assertRaises(Conflict):
            self.store.set_segment_script(self.pid,self.seg,'第一版',2,self.v)
        self.store.review(self.pid,self.seg,'分镜','pass','已核对',version=1,script_id=self.v)
        with self.store.connect(Path(self.p['path'])) as db:before=self.store.production_fingerprint(db)
        self.store.set_segment_script(self.pid,self.seg,'第一版',1,self.v)
        with self.store.connect(Path(self.p['path'])) as db:after=self.store.production_fingerprint(db)
        self.assertNotEqual(before,after)
        self.assertIn('> 第一版',(Path(self.p['path'])/'项目状态.md').read_text())
        self.assertEqual(self.store.get(self.pid)['segment_scripts'][self.seg],'第一版')
        with self.assertRaises(Conflict):self.store.set_stage(self.pid,self.seg,'首帧',1)
        self.store.review(self.pid,self.seg,'分镜','pass','已复审',version=1,script_id=self.v)
        with self.store.connect(Path(self.p['path'])) as db:before_repeat=self.store.production_fingerprint(db)
        self.store.set_segment_script(self.pid,self.seg,'第一版',1,self.v)
        with self.store.connect(Path(self.p['path'])) as db:self.assertEqual(before_repeat,self.store.production_fingerprint(db))
        self.store.set_stage(self.pid,self.seg,'首帧',1)
        draft=self.store.save_draft(self.pid,'全新版本')
        self.store.confirm_script(self.pid,draft,'new-script-for-excerpt')
        self.store.apply_script_impact(self.pid,draft,[self.seg],'本段内容改变')
        self.assertNotIn(self.seg,self.store.get(self.pid)['segment_scripts'])

    def test_new_shot_requires_fresh_review_and_later_stage_requires_rollback(self):
        self.store.review(self.pid,self.seg,'分镜','pass','已检查原镜头',version=1,script_id=self.v)
        self.store.add_shot(self.pid,self.seg,{'position':2,'title':'新增镜头'})
        with self.assertRaises(Conflict):self.store.set_stage(self.pid,self.seg,'首帧',1)
        self.store.review(self.pid,self.seg,'分镜','pass','已检查全部镜头',version=1,script_id=self.v)
        self.store.set_stage(self.pid,self.seg,'首帧',1)
        with self.assertRaisesRegex(Conflict,'先将段落回退'):
            self.store.add_shot(self.pid,self.seg,{'position':3,'title':'新增镜头'})

    def test_new_current_frame_invalidates_passed_frame_review(self):
        self.store.review(self.pid,self.seg,'分镜','pass','分镜已检查',version=1,script_id=self.v)
        self.store.set_stage(self.pid,self.seg,'首帧',1)
        self.store.review(self.pid,self.seg,'首帧','pass','首帧已检查',version=2,script_id=self.v)
        (Path(self.p['path'])/'assets'/'new.png').write_bytes(b'frame')
        self.store.add_asset(self.pid,{'kind':'image','path':'assets/new.png','segment_id':self.seg,'shot_id':self.shot,'segment_version':2,'script_id':self.v})
        with self.assertRaises(Conflict):self.store.set_stage(self.pid,self.seg,'视频',2)
        self.store.review(self.pid,self.seg,'首帧','pass','新首帧已检查',version=2,script_id=self.v)
        self.store.set_stage(self.pid,self.seg,'视频',2)

    def test_changed_review_issue_marks_existing_preview_historical(self):
        preview=self.store.start_job(self.pid,{'kind':'edit','request_key':'review-preview'})
        self.store.begin_local_job(self.pid,preview,'edit')
        output=Path(self.p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'fixture')
        asset=self.store.add_asset(self.pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':self.v})
        self.store.finish_preview(self.pid,preview,asset)
        self.store.review(self.pid,self.seg,'分镜','fail','人物位置不连续',version=1,script_id=self.v)
        project=self.store.get(self.pid)
        self.assertEqual(next(a for a in project['assets'] if a['id']==asset)['state'],'historical')
        self.assertEqual(project['state'],'制作中')
        self.assertEqual(next(s for s in project['segments'] if s['id']==self.seg)['issue'],'人物位置不连续')

    def test_shot_review_cannot_approve_segment_or_hide_unresolved_failure(self):
        review=lambda verdict,evidence,shot=None: self.store.review(self.pid,self.seg,'分镜',verdict,evidence,shot,1,self.v)
        review('pass','镜头一已检查',self.shot)
        with self.assertRaises(Conflict): self.store.set_stage(self.pid,self.seg,'首帧',1)
        review('fail','手部错误',self.shot)
        review('pass','整段构图已检查')
        self.assertEqual(self.store.get(self.pid)['segments'][0]['status'],'blocked')
        with self.assertRaises(Conflict): self.store.set_stage(self.pid,self.seg,'首帧',1)
        review('uninspected','等待检查',self.shot)
        self.assertEqual(self.store.get(self.pid)['segments'][0]['status'],'待检查')
        with self.assertRaises(Conflict): self.store.set_stage(self.pid,self.seg,'首帧',1)
        review('pass','修复后已检查',self.shot)
        with self.assertRaisesRegex(Conflict,'再次审查'): self.store.set_stage(self.pid,self.seg,'首帧',1)
        review('pass','修复后复核整个段落')
        self.store.set_stage(self.pid,self.seg,'首帧',1)

    def test_segment_issue_shows_all_unresolved_reviews_and_removes_resolved_ones(self):
        second=self.store.add_shot(self.pid,self.seg,{'position':2,'title':'第二镜'})
        review=lambda verdict,evidence,shot: self.store.review(self.pid,self.seg,'分镜',verdict,evidence,shot,1,self.v)
        review('fail','第一镜手部错误',self.shot)
        review('fail','第二镜人物错位',second)
        review('uninspected','整段衔接待检查',None)
        segment=self.store.get(self.pid)['segments'][0]
        self.assertEqual(segment['status'],'blocked')
        for problem in ('第一镜手部错误','第二镜人物错位','整段衔接待检查'):
            self.assertIn(problem,segment['issue'])
        review('pass','手部已修复',self.shot)
        segment=self.store.get(self.pid)['segments'][0]
        self.assertNotIn('第一镜手部错误',segment['issue'])
        self.assertIn('第二镜人物错位',segment['issue'])
        self.assertIn('整段衔接待检查',segment['issue'])

    def test_stale_or_foreign_review_is_rejected(self):
        with self.assertRaises(ValueError): self.store.review(self.pid,self.seg,'分镜','pass','未绑定版本')
        with self.assertRaises(ValueError): self.store.review(self.pid,self.seg,'分镜','pass','错误镜头','foreign',1,self.v)
        with self.assertRaises(Conflict): self.store.review(self.pid,self.seg,'分镜','pass','旧版本',version=2,script_id=self.v)
        with self.assertRaises(Conflict): self.store.review(self.pid,self.seg,'分镜','pass','旧剧本',version=1,script_id='old')

    def test_video_problem_can_move_to_edit_without_hiding_review(self):
        version=to_video(self.store,self.pid,self.seg)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'video-failed'})
        self.store.update_job(self.pid,job,'failed',detail='模拟结果不可用')
        self.store.review(self.pid,self.seg,'视频','fail','手部畸形',self.shot,version,self.v)
        self.store.review(self.pid,self.seg,'视频','uninspected','声音待听',version=version,script_id=self.v)
        self.store.set_stage(self.pid,self.seg,'剪辑',version)
        seg=next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)
        self.assertEqual(seg['stage'],'剪辑')
        self.assertEqual(seg['status'],'待检查')
        self.assertIn('手部畸形',seg['issue']);self.assertIn('声音待听',seg['issue'])
        self.assertTrue(any(r['verdict']=='fail' and r['stage']=='视频' for r in self.store.get(self.pid)['reviews']))
        self.store.review(self.pid,self.seg,'剪辑','pass','已检查剪辑顺序',version=seg['version'],script_id=self.v)
        self.store.set_stage(self.pid,self.seg,'完成',seg['version'])
        final=next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)
        self.assertEqual(final['stage'],'完成');self.assertEqual(final['status'],'待检查')
        self.assertIn('手部畸形',final['issue']);self.assertIn('声音待听',final['issue'])
        preview=self.store.start_job(self.pid,{'kind':'edit','request_key':'with-video-issues'})
        self.store.begin_local_job(self.pid,preview,'edit')
        output=Path(self.p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'fixture')
        asset=self.store.add_asset(self.pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':self.v,'issues':'缺少素材'})
        self.store.finish_preview(self.pid,preview,asset)
        issues=next(a['issues'] for a in self.store.get(self.pid)['assets'] if a['id']==asset)
        self.assertIn('缺少素材',issues);self.assertIn('手部畸形',issues);self.assertIn('声音待听',issues)

    def test_video_can_move_to_edit_after_later_shot_review_and_keeps_issue(self):
        version=to_video(self.store,self.pid,self.seg)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'later-review'})
        self.store.update_job(self.pid,job,'failed',detail='模拟生成失败')
        self.store.review(self.pid,self.seg,'视频','uninspected','整段声音待检查',version=version,script_id=self.v)
        self.store.review(self.pid,self.seg,'视频','fail','手部异常',self.shot,version,self.v)
        self.store.set_stage(self.pid,self.seg,'剪辑',version)
        segment=self.store.get(self.pid)['segments'][0]
        self.assertEqual((segment['stage'],segment['status']),('剪辑','待检查'))
        for detail in ('手部异常','整段声音待检查','整段视频需重新审查'):
            self.assertIn(detail,segment['video_issue'])

    def test_video_can_move_to_edit_without_segment_review_but_records_gap(self):
        version=to_video(self.store,self.pid,self.seg)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'missing-review'})
        self.store.update_job(self.pid,job,'failed',detail='模拟生成失败')
        self.store.review(self.pid,self.seg,'视频','fail','手部异常',self.shot,version,self.v)
        self.store.set_stage(self.pid,self.seg,'剪辑',version)
        segment=self.store.get(self.pid)['segments'][0]
        self.assertEqual((segment['stage'],segment['status']),('剪辑','待检查'))
        self.assertIn('整段视频尚无审查记录',segment['video_issue'])
        self.assertIn('手部异常',segment['video_issue'])
        preview=self.store.start_job(self.pid,{'kind':'edit','request_key':'missing-review-preview'})
        self.store.begin_local_job(self.pid,preview,'edit')
        (Path(self.p['path'])/'outputs'/'preview.mp4').write_bytes(b'fixture')
        asset=self.store.add_asset(self.pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':self.v})
        self.store.finish_preview(self.pid,preview,asset)
        issues=next(a['issues'] for a in self.store.get(self.pid)['assets'] if a['id']==asset)
        self.assertIn('整段视频尚无审查记录',issues)
        self.assertIn('手部异常',issues)

    def test_video_segment_pass_does_not_hide_unreviewed_shot(self):
        second=self.store.add_shot(self.pid,self.seg,{'position':2,'title':'镜头二','engine_id':'S002'})
        version=to_video(self.store,self.pid,self.seg)
        for number,shot in enumerate((self.shot,second)):
            job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':shot,'request_key':f'fixture-{number}'})
            self.store.update_job(self.pid,job,'completed')
        self.store.review(self.pid,self.seg,'视频','pass','测试：第一镜已检查',self.shot,version,self.v)
        self.store.review(self.pid,self.seg,'视频','pass','测试：段落审查',version=version,script_id=self.v)
        self.store.set_stage(self.pid,self.seg,'剪辑',version)
        segment=next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)
        self.assertEqual((segment['stage'],segment['status']),('剪辑','待检查'))
        self.assertIn('S002 的视频尚无逐镜审查记录',segment['issue'])
        self.assertEqual(segment['video_issue'],segment['issue'])

    def test_all_shot_and_segment_reviews_can_clear_video_issue(self):
        version=to_video(self.store,self.pid,self.seg)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'fixture-reviewed'})
        self.store.update_job(self.pid,job,'completed')
        fixture=Path(self.p['path'])/'assets'/'reviewed.mp4';fixture.write_bytes(b'fixture')
        self.store.add_asset(self.pid,{'kind':'video','path':'assets/reviewed.mp4','segment_id':self.seg,
                                      'shot_id':self.shot,'segment_version':version,'script_id':self.v})
        self.store.review(self.pid,self.seg,'视频','pass','测试：逐镜已检查',self.shot,version,self.v)
        self.store.review(self.pid,self.seg,'视频','pass','测试：段落已检查',version=version,script_id=self.v)
        self.store.set_stage(self.pid,self.seg,'剪辑',version)
        segment=next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)
        self.assertEqual((segment['stage'],segment['status'],segment['video_issue']),('剪辑','pending',''))

    def test_missing_video_file_cannot_be_hidden_by_pass_reviews(self):
        version=to_video(self.store,self.pid,self.seg)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'fixture-missing'})
        self.store.update_job(self.pid,job,'completed')
        fixture=Path(self.p['path'])/'assets'/'missing.mp4';fixture.write_bytes(b'fixture')
        self.store.add_asset(self.pid,{'kind':'video','path':'assets/missing.mp4','segment_id':self.seg,
                                      'shot_id':self.shot,'segment_version':version,'script_id':self.v})
        self.store.review(self.pid,self.seg,'视频','pass','测试：逐镜记录',self.shot,version,self.v)
        self.store.review(self.pid,self.seg,'视频','pass','测试：段落记录',version=version,script_id=self.v)
        fixture.unlink()
        self.store.set_stage(self.pid,self.seg,'剪辑',version)
        segment=next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)
        self.assertEqual((segment['stage'],segment['status']),('剪辑','待检查'))
        self.assertIn('缺少当前版本的视频文件',segment['video_issue'])

    def test_failed_video_without_asset_remains_unchecked(self):
        version=to_video(self.store,self.pid,self.seg)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'fixture-failed'})
        self.store.update_job(self.pid,job,'failed')
        self.store.review(self.pid,self.seg,'视频','pass','测试：逐镜记录',self.shot,version,self.v)
        self.store.review(self.pid,self.seg,'视频','pass','测试：段落记录',version=version,script_id=self.v)
        self.store.set_stage(self.pid,self.seg,'剪辑',version)
        segment=next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)
        self.assertEqual(segment['status'],'待检查')
        self.assertIn('预览需使用旧版或占位',segment['video_issue'])

    def test_replaced_video_file_invalidates_shot_review(self):
        version=to_video(self.store,self.pid,self.seg)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'fixture-changed'})
        self.store.update_job(self.pid,job,'completed')
        fixture=Path(self.p['path'])/'assets'/'changed.mp4';fixture.write_bytes(b'original')
        self.store.add_asset(self.pid,{'kind':'video','path':'assets/changed.mp4','segment_id':self.seg,
                                      'shot_id':self.shot,'segment_version':version,'script_id':self.v})
        self.store.review(self.pid,self.seg,'视频','pass','测试：逐镜记录',self.shot,version,self.v)
        self.store.review(self.pid,self.seg,'视频','pass','测试：段落记录',version=version,script_id=self.v)
        fixture.write_bytes(b'replaced')
        self.store.set_stage(self.pid,self.seg,'剪辑',version)
        segment=next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)
        self.assertEqual(segment['status'],'待检查')
        self.assertIn('审查后变化，需重新审查',segment['video_issue'])

    def test_new_candidate_invalidates_earlier_shot_review(self):
        version=to_video(self.store,self.pid,self.seg)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'fixture-new-candidate'})
        self.store.update_job(self.pid,job,'completed')
        for name in ('one.mp4','two.mp4'):(Path(self.p['path'])/'assets'/name).write_bytes(name.encode())
        def add(name):self.store.add_asset(self.pid,{'kind':'video','path':'assets/'+name,'segment_id':self.seg,
                                                    'shot_id':self.shot,'segment_version':version,'script_id':self.v})
        add('one.mp4')
        self.store.review(self.pid,self.seg,'视频','pass','测试：旧候选已检查',self.shot,version,self.v)
        add('two.mp4')
        self.store.review(self.pid,self.seg,'视频','pass','测试：段落记录',version=version,script_id=self.v)
        self.store.set_stage(self.pid,self.seg,'剪辑',version)
        segment=next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)
        self.assertEqual(segment['status'],'待检查')
        self.assertIn('候选在审查后变化',segment['video_issue'])

    def test_recheck_changed_video_clears_issue_without_new_video_job(self):
        version=to_video(self.store,self.pid,self.seg)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'fixture-recheck'})
        self.store.update_job(self.pid,job,'completed')
        fixture=Path(self.p['path'])/'assets'/'recheck.mp4';fixture.write_bytes(b'original')
        def add(version):
            return self.store.add_asset(self.pid,{'kind':'video','path':'assets/recheck.mp4','segment_id':self.seg,
                                                  'shot_id':self.shot,'segment_version':version,'script_id':self.v})
        add(version)
        self.store.review(self.pid,self.seg,'视频','pass','测试：原候选逐镜记录',self.shot,version,self.v)
        self.store.review(self.pid,self.seg,'视频','pass','测试：原段落记录',version=version,script_id=self.v)
        fixture.write_bytes(b'changed')
        self.store.set_stage(self.pid,self.seg,'剪辑',version)
        segment=self.store.get(self.pid)['segments'][0]
        self.assertIn('需重新审查',segment['video_issue'])
        self.store.rollback(self.pid,self.seg,'视频',segment['version'])
        current=self.store.get(self.pid)['segments'][0]['version']
        add(current)
        self.store.review(self.pid,self.seg,'视频','pass','测试：新文件逐镜复查',self.shot,current,self.v)
        self.store.review(self.pid,self.seg,'视频','pass','测试：段落复查',version=current,script_id=self.v)
        self.store.set_stage(self.pid,self.seg,'剪辑',current)
        state=self.store.get(self.pid);segment=state['segments'][0]
        self.assertEqual((segment['status'],segment['video_issue']),('pending',''))
        self.assertEqual([j['id'] for j in state['jobs'] if j['kind']=='video'],[job])

    def test_video_cannot_skip_unstarted_or_inflight_shot(self):
        version=to_video(self.store,self.pid,self.seg)
        self.store.review(self.pid,self.seg,'视频','uninspected','等待视频',version=version,script_id=self.v)
        with self.assertRaises(Conflict):self.store.set_stage(self.pid,self.seg,'剪辑',version)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'running-video'})
        self.store.update_job(self.pid,job,'submitted')
        with self.assertRaises(Conflict):self.store.set_stage(self.pid,self.seg,'剪辑',version)

    def test_rollback_requires_current_version_video_result_or_explicit_reuse(self):
        old_version=to_video(self.store,self.pid,self.seg)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'old-video'})
        self.store.update_job(self.pid,job,'failed',detail='旧版失败记录')
        media=Path(self.p['path'])/'assets'/'old-video.mp4';media.write_bytes(b'fixture')
        asset={'kind':'video','path':'assets/old-video.mp4','segment_id':self.seg,'shot_id':self.shot,
               'segment_version':old_version,'script_id':self.v}
        self.store.add_asset(self.pid,asset)
        self.store.rollback(self.pid,self.seg,'分镜',old_version)
        current_version=to_video(self.store,self.pid,self.seg)
        self.store.review(self.pid,self.seg,'视频','uninspected','旧版素材需核对',version=current_version,script_id=self.v)
        with self.assertRaisesRegex(Conflict,'当前版本'):
            self.store.set_stage(self.pid,self.seg,'剪辑',current_version)
        self.store.add_asset(self.pid,{**asset,'segment_version':current_version})
        self.store.review(self.pid,self.seg,'视频','uninspected','确认复用，动态和声音待检查',version=current_version,script_id=self.v)
        self.store.set_stage(self.pid,self.seg,'剪辑',current_version)
        segment=next(s for s in self.store.get(self.pid)['segments'] if s['id']==self.seg)
        self.assertEqual(segment['stage'],'剪辑')
        self.assertIn('动态和声音待检查',segment['issue'])

    def test_submission_start_time_comes_from_recorded_event_only(self):
        with self.store.connect(Path(self.p['path']),True) as db:
            db.execute("UPDATE shots SET engine_id='S001' WHERE id=?",(self.shot,))
        to_video(self.store,self.pid,self.seg)
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'time'})
        self.assertIsNone(next(j for j in self.store.get(self.pid)['jobs'] if j['id']==job)['submission_started_at'])
        self.store.begin_video_submission(self.pid,job,require_storyboard=False)
        result=self.store.get(self.pid)
        stamp=next(e['created'] for e in result['events'] if e['kind']=='video_submitting')
        self.assertEqual(next(j for j in result['jobs'] if j['id']==job)['submission_started_at'],stamp)

    def test_older_database_gets_video_issue_field_without_losing_segments(self):
        import sqlite3
        with sqlite3.connect(Path(self.p['path'])/'.video-flow.sqlite3') as db:
            db.execute('ALTER TABLE segments DROP COLUMN video_issue')
        result=self.store.get(self.pid)
        seg=next(s for s in result['segments'] if s['id']==self.seg)
        self.assertEqual(seg['video_issue'],'')

    def test_resume_keeps_project_paused_while_engine_hold_exists(self):
        import json
        production=Path(self.p['path'])/'production';production.mkdir()
        (production/'workflow.json').write_text(json.dumps({'hold':{'reason':'远端结果待核实'}}))
        self.store.set_paused(self.pid,True)
        with self.assertRaisesRegex(Conflict,'停止标记仍生效'):
            self.store.set_paused(self.pid,False)
        result=self.store.get(self.pid)
        self.assertTrue(result['paused'])
        self.assertFalse(any(e['kind']=='local_continuation' and e['state']=='pending' for e in result['events']))

    def test_pause_stops_new_work_but_allows_recording_finished_results(self):
        self.store.set_paused(self.pid,True)
        with self.assertRaises(Conflict):self.store.add_segment(self.pid,{'position':2,'title':'新段','start':15,'end':20})
        with self.assertRaises(Conflict):self.store.add_shot(self.pid,self.seg,{'position':2,'title':'新镜'})
        self.store.review(self.pid,self.seg,'分镜','pass','已完成的检查',version=1,script_id=self.v)
        with self.assertRaises(Conflict):self.store.set_stage(self.pid,self.seg,'首帧',1)
        root=Path(self.p['path']);(root/'assets'/'finished.png').write_bytes(b'test')
        aid=self.store.add_asset(self.pid,{'kind':'image','path':'assets/finished.png','segment_id':self.seg,'shot_id':self.shot,'segment_version':1,'script_id':self.v})
        self.assertTrue(any(a['id']==aid for a in self.store.get(self.pid)['assets']))

    def test_active_video_rollback_requires_confirmation(self):
        j=self.store.start_job(self.pid, {'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'req1'})
        self.store.update_job(self.pid,j,'submitted','remote1')
        for confirmation in (False,None,'false','true',1):
            with self.subTest(confirmation=confirmation),self.assertRaises(Conflict):
                self.store.rollback(self.pid,self.seg,'剧本',1,confirm=confirmation)
        self.store.rollback(self.pid,self.seg,'剧本',1,confirm=True)
        p=self.store.get(self.pid)
        self.assertEqual(p['segments'][0]['stage'],'剧本')
        self.assertEqual(p['jobs'][0]['state'],'submitted')
        with self.assertRaises(Conflict): self.store.update_job(self.pid,j,'cancelled')

    def test_inflight_rollback_confirmation_requires_dashboard_request(self):
        from types import SimpleNamespace
        from video_flow.server import Handler
        job=self.store.start_job(self.pid,{'kind':'video','segment_id':self.seg,'shot_id':self.shot,'request_key':'dashboard-confirm'})
        self.store.update_job(self.pid,job,'submitted','remote1')
        handler=Handler.__new__(Handler);handler.command='POST';handler.server=SimpleNamespace(store=self.store,server_port=8765)
        handler.path=f'/api/projects/{self.pid}/segments/{self.seg}/rollback'
        handler.body=lambda:{'stage':'剧本','version':1,'confirm':True};handler.reply=lambda status,body:(status,body)
        handler.headers={}
        with self.assertRaisesRegex(PermissionError,'请在本地看板确认'):handler.dispatch()
        self.assertEqual(self.store.get(self.pid)['segments'][0]['version'],1)
        handler.headers={'Origin':'http://127.0.0.1:8765'}
        self.assertEqual(handler.dispatch(),(200,{'ok':True}))
        state=self.store.get(self.pid)
        self.assertEqual(state['segments'][0]['stage'],'剧本')
        self.assertEqual(next(j for j in state['jobs'] if j['id']==job)['state'],'submitted')

    @confirmed_reservations
    def test_retake_budget_and_duplicate_or_unknown_task(self):
        one={'kind':'video_retake','segment_id':self.seg,'shot_id':self.shot,'request_key':'a','model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image_count':1,'issue_key':'hand'}
        j=self.store.start_job(self.pid,one)
        self.assertEqual(j,self.store.start_job(self.pid,one))
        with self.assertRaisesRegex(ValueError,'图片数量无效'):
            self.store.start_job(self.pid,{**one,'image_count':1.9})
        self.store.update_job(self.pid,j,'unknown')
        self.assertEqual(j,self.store.start_job(self.pid,one))
        with self.assertRaises(Conflict):self.store.start_job(self.pid,{**one,'duration':6})
        with self.assertRaises(Conflict):self.store.start_job(self.pid,{**one,'issue_key':'different'})
        with self.assertRaises(Conflict): self.store.start_job(self.pid,{**one,'request_key':'b'})
        shot2=self.store.add_shot(self.pid,self.seg,{'position':2,'title':'镜头二'})
        with self.assertRaises(Conflict): self.store.start_job(self.pid,{**one,'shot_id':shot2,'request_key':'c'})

    def test_asset_path_must_be_in_project_and_old_results_historical(self):
        with self.assertRaises(ValueError): self.store.add_asset(self.pid,{'kind':'image','path':'../secret'})
        path=Path(self.store.get(self.pid)['path'])
        (path/'assets'/'frame.png').write_bytes(b'test')
        self.store.rollback(self.pid,self.seg,'剧本',1)
        aid=self.store.add_asset(self.pid,{'kind':'image','path':'assets/frame.png','segment_id':self.seg,'segment_version':1,'script_id':self.v})
        self.assertEqual(next(a for a in self.store.get(self.pid)['assets'] if a['id']==aid)['state'],'historical')

    def test_shot_assets_are_version_bound_and_invalidated_on_rollback(self):
        root=Path(self.p['path']);(root/'assets'/'frame.png').write_bytes(b'test')
        asset={'kind':'image','path':'assets/frame.png','segment_id':self.seg,'shot_id':self.shot}
        with self.assertRaises(ValueError): self.store.add_asset(self.pid,asset)
        with self.assertRaises(ValueError): self.store.add_asset(self.pid,{**asset,'shot_id':'other','segment_version':1,'script_id':self.v})
        aid=self.store.add_asset(self.pid,{**asset,'segment_version':1,'script_id':self.v})
        self.assertEqual(next(a for a in self.store.get(self.pid)['assets'] if a['id']==aid)['state'],'candidate')
        self.store.rollback(self.pid,self.seg,'剧本',1)
        self.assertEqual(next(a for a in self.store.get(self.pid)['assets'] if a['id']==aid)['state'],'needs_review')
        late=self.store.add_asset(self.pid,{**asset,'segment_version':1,'script_id':self.v})
        self.assertEqual(next(a for a in self.store.get(self.pid)['assets'] if a['id']==late)['state'],'historical')

    def test_shared_images_require_versions_and_old_reference_is_not_current(self):
        root=Path(self.p['path']);(root/'assets'/'reference.png').write_bytes(b'test')
        shared={'kind':'reference','path':'assets/reference.png'}
        with self.assertRaises(ValueError):self.store.add_asset(self.pid,shared)
        with self.assertRaises(ValueError):self.store.add_asset(self.pid,{**shared,'segment_id':self.seg,'script_id':self.v})
        with self.assertRaises(ValueError):self.store.add_asset(self.pid,{**shared,'script_id':'unknown'})
        original=self.store.add_asset(self.pid,{**shared,'script_id':self.v})
        draft=self.store.save_draft(self.pid,'新版剧本')
        self.store.confirm_script(self.pid,draft,'new-script')
        late=self.store.add_asset(self.pid,{**shared,'script_id':self.v})
        assets={a['id']:a for a in self.store.get(self.pid)['assets']}
        self.assertEqual(assets[original]['state'],'needs_review')
        self.assertEqual(assets[late]['state'],'historical')

    @confirmed_reservations
    def test_parallel_retake_reservation_cannot_exceed_budget(self):
        shot2=self.store.add_shot(self.pid,self.seg,{'position':2,'title':'二'})
        results=[]
        def go(shot,key):
            try:
                self.store.start_job(self.pid,{'kind':'video_retake','segment_id':self.seg,'shot_id':shot,'request_key':key,'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image_count':1,'issue_key':'hand'})
                results.append('ok')
            except Conflict: results.append('blocked')
        threads=[threading.Thread(target=go,args=(self.shot,'a')),threading.Thread(target=go,args=(shot2,'b'))]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertCountEqual(results,['ok','blocked'])

    def test_pause_requires_boolean_and_does_not_silently_change_state(self):
        self.store.set_paused(self.pid,True)
        for invalid in ('false','true',0,1,None,[]):
            with self.subTest(value=invalid),self.assertRaisesRegex(ValueError,'布尔值'):
                self.store.set_paused(self.pid,invalid)
            self.assertTrue(self.store.get(self.pid)['paused'])
        self.store.set_paused(self.pid,False)
        self.assertFalse(self.store.get(self.pid)['paused'])

    def test_engine_busy_retries_claimed_handoff_without_starting_codex(self):
        import os, sys
        from unittest.mock import patch
        from video_flow.worker import start
        with self.store.connect(Path(self.p['path']),True) as db:
            db.execute("UPDATE project SET state='剧本确定'")
        claim=self.store.claim_event(self.pid,'event-1')
        with patch.dict(os.environ, {'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_CODEX':sys.executable}):
            with patch('video_flow.engine.prepare',side_effect=ValueError('短剧引擎正在执行操作，稍后重试')):
                with patch('video_flow.worker.subprocess.Popen') as popen:
                    for attempt in range(3):
                        start(self.store,self.pid,claim['job_id'])
                        event=next(x for x in self.store.get(self.pid)['events'] if x['id']=='event-1')
                        self.assertEqual(event['launch_attempts'],attempt+1)
                        if attempt < 2:
                            self.assertEqual(event['state'],'queued_local')
                            self.assertIsNone(self.store.claim_waiting_handoff(self.pid))
                            with self.store.connect(Path(self.p['path']),True) as db:
                                db.execute('UPDATE events SET next_attempt=0 WHERE id=?',('event-1',))
                            claim=self.store.claim_waiting_handoff(self.pid)
                            self.assertIsNotNone(claim)
                        else:
                            self.assertEqual(event['state'],'failed')
                            self.assertIn('重试上限',event['error'])
                    popen.assert_not_called()
        self.assertTrue(any(x['kind']=='coordination_required' for x in self.store.get(self.pid)['events']))

    def test_dead_engine_lock_does_not_loop_as_busy(self):
        import os,sys,json
        from unittest.mock import patch
        from video_flow.worker import start
        with self.store.connect(Path(self.p['path']),True) as db:
            db.execute("UPDATE project SET state='剧本确定'")
        claim=self.store.claim_event(self.pid,'event-1')
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_CODEX':sys.executable}), \
             patch('video_flow.engine.prepare',side_effect=ValueError('短剧引擎操作锁的进程无法找到，需核对中断写入和锁文件')), \
             patch('video_flow.worker.subprocess.Popen') as popen:
            start(self.store,self.pid,claim['job_id'])
        job=next(j for j in self.store.get(self.pid)['jobs'] if j['id']==claim['job_id'])
        self.assertEqual(job['state'],'failed');self.assertIn('无法找到引擎操作锁的进程',job['detail'])
        notice=next(e for e in self.store.get(self.pid)['events'] if e['kind']=='coordination_required')
        self.assertIn('无法找到引擎操作锁的进程',json.loads(notice['payload'])['reason'])
        popen.assert_not_called()

    def test_started_codex_is_never_deferred(self):
        with self.store.connect(Path(self.p['path']),True) as db:
            db.execute("UPDATE project SET state='剧本确定'")
        job=self.store.claim_event(self.pid,'event-1')['job_id']
        self.store.update_job(self.pid,job,'running')
        with self.assertRaises(Conflict): self.store.defer_codex_launch(self.pid,job,'临时故障')

    def test_segment_retry_keeps_original_event_and_version(self):
        self.store.rollback(self.pid,self.seg,'剧本',1,note='调整对白')
        claim=self.store.claim_rollback(self.pid)
        event_id=claim['event_id']
        self.assertEqual(self.store.defer_codex_launch(self.pid,claim['job_id'],'引擎占用',delay=0),'pending')
        retry=self.store.claim_rollback(self.pid)
        self.assertEqual(retry['event_id'],event_id)
        self.assertNotEqual(retry['job_id'],claim['job_id'])
        self.assertEqual(self.store.defer_codex_launch(self.pid,retry['job_id'],'引擎占用',delay=0),'pending')
        event=next(x for x in self.store.get(self.pid)['events'] if x['id']==event_id)
        self.assertEqual(event['launch_attempts'],2)

    def test_codex_child_does_not_receive_provider_or_bot_credentials(self):
        import os, sys
        from unittest.mock import patch
        from video_flow.worker import start, redact
        with self.store.connect(Path(self.p['path']),True) as db:
            db.execute("UPDATE project SET state='剧本确定'")
        job=self.store.claim_event(self.pid,'event-1')['job_id']
        secrets={'XAI_API_KEY':'video-secret-value', 'VIDEO_FLOW_BOT_WEBHOOK_URL':'https://example.test/private',
                 'VIDEO_FLOW_BOT_WEBHOOK_KEY':'webhook-secret-value'}
        child_env={**os.environ, **secrets}
        with patch.dict(os.environ, {'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_CODEX':sys.executable}):
            with patch('video_flow.engine.prepare',return_value=Path(self.p['path'])):
                with patch('video_flow.engine.environment',return_value=child_env):
                    with patch('video_flow.worker.subprocess.Popen',side_effect=OSError('模拟启动失败')) as popen:
                        start(self.store,self.pid,job)
        env=popen.call_args.kwargs['env']
        for name in secrets: self.assertNotIn(name,env)
        self.assertNotIn(secrets['VIDEO_FLOW_BOT_WEBHOOK_KEY'],redact(secrets['VIDEO_FLOW_BOT_WEBHOOK_KEY'],secrets))

if __name__=='__main__': unittest.main()

class EngineIntegrationTests(unittest.TestCase):
    def test_art_reads_inputs_after_acquiring_operation_lock(self):
        import contextlib
        import importlib.util
        import io
        import sys
        from unittest.mock import patch
        from video_flow.engine import ENGINE
        scripts=ENGINE/'skills/nc-drama/scripts'
        with patch.object(sys,'path',[str(scripts)]+sys.path):
            spec=importlib.util.spec_from_file_location('video_flow_art_lock_test',scripts/'art.py')
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            with tempfile.TemporaryDirectory() as root:
                path=Path(root);(path/'assets.json').write_text('{"items":[]}')
                def locked_load(arg):
                    self.assertTrue((path/'.operation.lock').is_file())
                    return path,{}, {'shots':[]}
                with patch.object(module,'load',side_effect=locked_load), \
                     patch.object(sys,'argv',['art.py','status',root]),contextlib.redirect_stdout(io.StringIO()):
                    module.main()
                self.assertFalse((path/'.operation.lock').exists())

    def test_engine_init_from_confirmed_script_does_not_generate_media(self):
        from video_flow.engine import prepare, ENGINE
        if not (ENGINE / 'skills/nc-drama/scripts/auto_flow.py').exists():
            self.skipTest('automatic engine unavailable')
        import json
        with tempfile.TemporaryDirectory() as root:
            store=Store(root); p=store.create('整合测试',60,'9:16','1')
            sid=store.save_draft(p['id'],'# 完整剧本\n一段对白。')
            store.confirm_script(p['id'],sid,'e-confirm')
            production=prepare(store.get(p['id']))
            self.assertEqual((production/'script.md').read_text(), 'B001 # 完整剧本\n一段对白。\n')
            self.assertEqual(store.get(p['id'])['scripts'][0]['content'],'# 完整剧本\n一段对白。')
            config=json.loads((production/'project.json').read_text())
            self.assertTrue(config['auto_flow']['authorized'])
            self.assertEqual(config['auto_flow']['retake_budget_usd'],'1')
            self.assertEqual(json.loads((production/'tasks.json').read_text())['takes'],[])

    def test_existing_image_fixture_import_bind_and_register(self):
        import hashlib,json, os, subprocess
        from video_flow.art_bind import bind
        from video_flow.art_plan import create as art_plan
        from video_flow.engine import prepare, ENGINE, python_binary
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'; art=ENGINE/'skills/nc-drama/scripts/art.py'
        if not ffmpeg.is_file() or not art.is_file(): self.skipTest('engine media tools unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('图片绑定测试',10,'9:16',1)
            sid=store.save_draft(p['id'],'测试用镜头');store.confirm_script(p['id'],sid,'test')
            seg=store.add_segment(p['id'],{'position':1,'title':'段','start':0,'end':5})
            shot=store.add_shot(p['id'],seg,{'position':1,'title':'镜头','engine_id':'S001'})
            production=prepare(store.get(p['id']))
            (production/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':5,'art_refs':[]}]}))
            (production/'assets.json').write_text(json.dumps({'items':[{'id':'F001','kind':'frame','prompt':'测试图','references':[]}]}))
            store.review(p['id'],seg,'分镜','pass','已检查测试分镜',version=1,script_id=sid,require_engine=True)
            store.set_stage(p['id'],seg,'首帧',1,require_engine=True)
            source=production/'fixture.png'
            subprocess.run([str(ffmpeg),'-v','error','-f','lavfi','-i','color=c=blue:s=32x32',
                            '-frames:v','1','-y',str(source)],check=True,capture_output=True)
            env=os.environ.copy();env['FFMPEG_BIN']=str(ffmpeg)
            def run(*args):
                return subprocess.run([python_binary(),str(art),*map(str,args)],cwd=production,env=env,
                                      check=True,text=True,capture_output=True).stdout
            plan=art_plan(store,p['id'],seg,shot,2,sid,'F001','frame-plan')
            # This is an existing local test fixture, not a claim it was generated after the plan.
            with self.assertRaises(subprocess.CalledProcessError):
                run('import',production,'F001',source,'--fingerprint',plan['fingerprint'])
            with self.assertRaises(subprocess.CalledProcessError):
                run('import',production,'F001',source,'--fingerprint',plan['fingerprint'],'--flow-plan-id','art-plan-'+'0'*64)
            run('import',production,'F001',source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
            from video_flow.visual_observation import observe_bound_frame
            imported=json.loads((production/'assets.json').read_text())['items'][0]['candidates'][0]
            selection={'engine_asset_id':'F001','candidate_id':imported['id'],'plan_id':plan['id']}
            def observer(root,path,sha,**kwargs):
                return {'image_path':path,'sha256':sha,'result':'observation_only',
                        'observations':['测试图为蓝色','画面中无人物'],'uncertainties':[]}
            observation=observe_bound_frame(store,p['id'],seg,shot,2,sid,candidate=selection,observer=observer)
            self.assertEqual(observation['candidate'],selection)
            self.assertNotIn('first_frame',json.loads((production/'shots.json').read_text())['shots'][0])
            self.assertEqual(json.loads((production/'assets.json').read_text())['items'][0]['candidates'][0]['status'],'downloaded')
            original_assets=(production/'assets.json').read_text()
            changed_assets=json.loads(original_assets);changed_assets['items'][0]['prompt']='修改后的不同画面'
            (production/'assets.json').write_text(json.dumps(changed_assets))
            with self.assertRaises(Conflict):
                observe_bound_frame(store,p['id'],seg,shot,2,sid,candidate=selection,observer=observer)
            (production/'assets.json').write_text(original_assets)
            another=art_plan(store,p['id'],seg,shot,2,sid,'F001','second-frame-plan')
            with self.assertRaises(subprocess.CalledProcessError):
                run('import',production,'F001',source,'--fingerprint',another['fingerprint'],'--flow-plan-id',another['id'])
            run('approve',production,'F001','--note','测试夹具：已核对蓝色像素')
            with self.assertRaises(subprocess.CalledProcessError):run('bind',production,'F001','S001')
            expected=hashlib.sha256((production/'shots.json').read_bytes()).hexdigest()
            with self.assertRaisesRegex(Conflict,'版本已变化'):
                bind(store,p['id'],seg,shot,1,sid,'F001',expected,'stale-bind',plan['id'])
            result=bind(store,p['id'],seg,shot,2,sid,'F001',expected,'bind-fixture',plan['id'])
            self.assertEqual(bind(store,p['id'],seg,shot,2,sid,'F001',expected,'bind-fixture',plan['id']),result)
            self.assertFalse(store.get(p['id'])['segments'][0]['storyboard_review_stale'])
            bound=json.loads((production/'shots.json').read_text())['shots'][0]['first_frame']
            aid=result['asset_id']
            asset=next(a for a in store.get(p['id'])['assets'] if a['id']==aid)
            self.assertEqual(asset['state'],'candidate');self.assertEqual(asset['review'],'uninspected')
            self.assertTrue((Path(p['path'])/asset['path']).is_file())
            observe_bound_frame(store,p['id'],seg,shot,2,sid,observer=observer)
            config_file=production/'project.json';original_config=config_file.read_text()
            changed_config=json.loads(original_config);changed_config['style']='另一种风格'
            config_file.write_text(json.dumps(changed_config))
            with self.assertRaises(Conflict):observe_bound_frame(store,p['id'],seg,shot,2,sid,observer=observer)
            config_file.write_text(original_config)
            self.assertEqual(json.loads((production/'tasks.json').read_text())['takes'],[])

    def test_local_character_reference_flows_into_frame_plan_and_registration(self):
        import hashlib,json,os,subprocess
        from video_flow.art_bind import bind
        from video_flow.art_plan import create as art_plan
        from video_flow.art_reference import create_plan as ref_plan,accept as ref_accept
        from video_flow.context_write import apply as configure
        from video_flow.engine import prepare,ENGINE,python_binary
        ffmpeg=ENGINE/'.venv/bin/ffmpeg';art=ENGINE/'skills/nc-drama/scripts/art.py'
        if not ffmpeg.is_file() or not art.is_file():self.skipTest('engine media tools unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('参考图隔离测试',5,'9:16',1);pid=p['id']
            sid=store.save_draft(pid,'B001 艾米等车。');store.confirm_script(pid,sid,'confirm')
            seg=store.add_segment(pid,{'position':1,'title':'等车','start':0,'end':5})
            shot=store.add_shot(pid,seg,{'position':1,'title':'站台','engine_id':'S001'})
            prod=prepare(store.get(pid));config=prod/'project.json'
            configure(store,pid,sid,hashlib.sha256(config.read_bytes()).hexdigest(),
                      {'characters':[{'id':'C001','name':'艾米','voice':'测试声音'}]},'测试人物','cast-fixture')
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':5,'art_refs':[]}]}))
            (prod/'assets.json').write_text(json.dumps({'items':[{'id':'C001','kind':'character','prompt':'蓝色测试图','references':[]},
                {'id':'F001','kind':'frame','prompt':'引用角色的测试首帧','references':['C001']}]}))
            store.review(pid,seg,'分镜','pass','隔离测试分镜',version=1,script_id=sid,require_engine=True)
            store.set_stage(pid,seg,'首帧',1,require_engine=True)
            image=prod/'fixture.png';subprocess.run([str(ffmpeg),'-v','error','-f','lavfi','-i','color=c=blue:s=32x32',
                '-frames:v','1','-y',str(image)],check=True,capture_output=True)
            env=os.environ.copy();env['FFMPEG_BIN']=str(ffmpeg)
            def run(*args):
                return subprocess.run([python_binary(),str(art),*map(str,args)],cwd=prod,env=env,
                                      check=True,text=True,capture_output=True).stdout
            reference_plan=ref_plan(store,pid,sid,'C001','reference-plan')
            with self.assertRaises(subprocess.CalledProcessError):
                run('import',prod,'C001',image,'--fingerprint',reference_plan['fingerprint'])
            run('import',prod,'C001',image,'--fingerprint',reference_plan['fingerprint'],'--flow-plan-id',reference_plan['id'])
            from unittest.mock import patch
            from video_flow.visual_observation import request_reference_observation,observe_bound_frame
            candidate=json.loads((prod/'assets.json').read_text())['items'][0]['candidates'][0]
            tasks=[]
            def fake(root,path,sha,**kwargs):
                return {'image_path':path,'sha256':sha,'result':'observation_only','observations':['蓝色','无人物'],'uncertainties':[]}
            with patch('video_flow.visual_observation.observe_bound_frame',side_effect=lambda *a,**k:observe_bound_frame(*a,**k,observer=fake)):
                request=request_reference_observation(store,pid,sid,'C001',candidate['id'],reference_plan['id'],'reference-observation',launch=tasks.append)
                tasks[0]()
            self.assertEqual(store.event_by_id(pid,request['id'])['state'],'completed')
            self.assertEqual(store.get(pid)['visual_observations'][0]['scope'],'reference')
            duplicate=request_reference_observation(store,pid,sid,'C001',candidate['id'],reference_plan['id'],'reference-repeat',launch=tasks.append)
            self.assertTrue(duplicate['reused']);self.assertEqual(len(tasks),1)
            self.assertEqual(json.loads((prod/'assets.json').read_text())['items'][0]['candidates'][0]['status'],'downloaded')
            self.assertNotIn('reference',json.loads(config.read_text())['characters'][0])
            original=(prod/'assets.json').read_text();modified=json.loads(original)
            modified['items'][0]['prompt']='修改后的角色描述';(prod/'assets.json').write_text(json.dumps(modified))
            with self.assertRaises(Conflict):
                request_reference_observation(store,pid,sid,'C001',candidate['id'],reference_plan['id'],'stale-reference',launch=tasks.append)
            (prod/'assets.json').write_text(original)
            run('approve',prod,'C001','--note','仅核对蓝色测试图，不代表人物质量')
            self.assertNotIn('reference',json.loads(config.read_text())['characters'][0])
            accepted=ref_accept(store,pid,sid,'C001',reference_plan['id'],hashlib.sha256(config.read_bytes()).hexdigest(),'reference-accept')
            reference=json.loads(config.read_text())['characters'][0]['reference']
            frame_plan=art_plan(store,pid,seg,shot,2,sid,'F001','frame-plan')
            self.assertEqual(frame_plan['references'][0]['asset_id'],'C001')
            self.assertEqual(frame_plan['references'][0]['sha256'],hashlib.sha256((prod/reference).read_bytes()).hexdigest())
            run('import',prod,'F001',image,'--fingerprint',frame_plan['fingerprint'],'--flow-plan-id',frame_plan['id'])
            run('approve',prod,'F001','--note','仅核对蓝色测试图，不代表首帧质量')
            expected=hashlib.sha256((prod/'shots.json').read_bytes()).hexdigest()
            result=bind(store,pid,seg,shot,2,sid,'F001',expected,'bind-reference-fixture',frame_plan['id'])
            frame=json.loads((prod/'shots.json').read_text())['shots'][0]['first_frame']
            ref_id=accepted['asset_id']
            frame_id=result['asset_id']
            state=store.get(pid);assets={a['id']:a for a in state['assets']}
            self.assertEqual((assets[ref_id]['state'],assets[frame_id]['state']),('candidate','candidate'))
            self.assertEqual((assets[ref_id]['review'],assets[frame_id]['review']),('uninspected','uninspected'))
            self.assertFalse(state['segments'][0]['storyboard_review_stale'])
            self.assertFalse(any(j['kind'] in ('video','video_retake') for j in state['jobs']))

class WorkerTests(unittest.TestCase):
    def test_claim_starts_only_one_fake_codex_without_paid_calls(self):
        from unittest.mock import patch
        import os, time, json
        from video_flow.worker import start
        with tempfile.TemporaryDirectory() as root:
            store=Store(root); p=store.create('任务测试',60,'9:16','1')
            sid=store.save_draft(p['id'],'一段剧本')
            eid=store.confirm_script(p['id'],sid,'event-one')
            fake=Path(root)/'fake-codex'
            fake.write_text('#!/bin/sh\ncat >/dev/null\nprintf \'{"type":"thread.started","thread_id":"test-thread"}\\n\'\n')
            fake.chmod(0o755)
            with patch.dict(os.environ, {'VIDEO_FLOW_CODEX':str(fake),'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}):
                claim=store.claim_event(p['id'],eid)
                with self.assertRaises(Conflict): store.claim_event(p['id'],eid)
                start(store,p['id'],claim['job_id'])
                for _ in range(100):
                    job=next(j for j in store.get(p['id'])['jobs'] if j['id']==claim['job_id'])
                    if job['state'] in ('completed','failed','unknown'): break
                    time.sleep(.02)
                # The supervisor proved exit. Release the process slot, but keep
                # the production outcome unknown and never schedule a replay.
                self.assertEqual(job['state'],'failed',job['detail'])
                self.assertEqual(store.event_by_id(p['id'],'result-'+job['id'])['state'],'unknown')
                self.assertEqual(store.event_by_id(p['id'],'exit-'+job['id'])['state'],'recorded')
                self.assertIn('结构化',job['detail'])
                result=json.loads((Path(p['path'])/'drafts'/('codex-'+job['id']+'.result.json')).read_text())
                self.assertEqual((result['started'],result['exit_code'],result['result']),(True,0,None))
                self.assertIsNone(store.claim_rollback(p['id']))
                self.assertFalse(store.events(p['id'],'local_continuation','pending'))
                self.assertTrue((Path(p['path'])/'drafts'/('codex-'+job['id']+'.jsonl')).exists())
                self.assertEqual(len(store.get(p['id'])['jobs']),1)

class HandoffTests(unittest.TestCase):
    def test_invalid_unrelated_continuation_does_not_block_preview_notification(self):
        for invalid in ('{broken','[]'):
            with self.subTest(invalid=invalid),tempfile.TemporaryDirectory() as root:
                store=Store(root);p=store.create('损坏记录隔离',5,'9:16',1);pid=p['id']
                script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
                (Path(p['path'])/'outputs'/'preview.mp4').write_bytes(b'fixture')
                asset=store.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script})
                with store.connect(store.path_for(pid),True) as db:
                    bad=store.event(db,'local_continuation',{'script_id':script},'pending')
                    db.execute('UPDATE events SET payload=? WHERE id=?',(invalid,bad))
                    notice=store.event(db,'preview_ready',{'script_id':script,'asset_id':asset},'pending')
                self.assertTrue(store.begin_handoff_delivery(pid,notice))
                self.assertEqual(store.event_by_id(pid,bad)['payload'],invalid)
                self.assertIsNone(store.claim_rollback(pid))
                self.assertEqual(store.event_by_id(pid,bad)['state'],'conflict')
                self.assertTrue(store.events(pid,'local_continuation','pending'))

    def test_preview_notice_waits_for_current_video_but_not_unknown(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('预览通知',5,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(store,pid,seg)
            video=store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'video'})
            store.update_job(pid,video,'submitted')
            (Path(p['path'])/'outputs'/'preview.mp4').write_bytes(b'fixture')
            asset=store.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script})
            with store.connect(store.path_for(pid),True) as db:
                notice=store.event(db,'preview_ready',{'script_id':script,'asset_id':asset},'pending')
            self.assertFalse(store.begin_handoff_delivery(pid,notice))
            self.assertEqual(store.event_by_id(pid,notice)['state'],'pending')
            with patch.dict('os.environ',{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}):store.snapshot(store.path_for(pid))
            self.assertIn('预览可查看，等待当前视频结束后通知',(Path(p['path'])/'项目状态.md').read_text())
            store.update_job(pid,video,'unknown',detail='结果待核实')
            self.assertTrue(store.begin_handoff_delivery(pid,notice))

    def test_old_version_video_does_not_delay_current_preview_notice(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('旧版本通知',5,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(store,pid,seg)
            video=store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'video'})
            store.update_job(pid,video,'submitted')
            (Path(p['path'])/'outputs'/'preview.mp4').write_bytes(b'fixture')
            asset=store.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script})
            with store.connect(store.path_for(pid),True) as db:
                db.execute('UPDATE segments SET version=version+1 WHERE id=?',(seg,))
                notice=store.event(db,'preview_ready',{'script_id':script,'asset_id':asset},'pending')
            self.assertTrue(store.begin_handoff_delivery(pid,notice))

    def test_missing_preview_file_delays_notification_until_restored(self):
        import json
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('预览文件丢失',5,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            file=Path(p['path'])/'outputs'/'preview.mp4';file.write_bytes(b'fixture')
            asset=store.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script})
            with store.connect(store.path_for(pid),True) as db:
                notice=store.event(db,'preview_ready',{'script_id':script,'asset_id':asset},'pending')
            file.unlink();self.assertFalse(store.begin_handoff_delivery(pid,notice))
            self.assertFalse(store.begin_handoff_delivery(pid,notice))
            diagnostics=store.events(pid,'local_continuation','pending');self.assertEqual(len(diagnostics),1)
            self.assertEqual(json.loads(diagnostics[0]['payload'])['reason'],'预览文件不可用')
            store.snapshot(store.path_for(pid))
            self.assertIn('预览文件不可用，通知等待核对',(Path(p['path'])/'项目状态.md').read_text())
            self.assertEqual(store.event_by_id(pid,notice)['state'],'pending')
            file.write_bytes(b'fixture');self.assertIsNone(store.claim_rollback(pid))
            self.assertEqual(store.event_by_id(pid,diagnostics[0]['id'])['state'],'superseded')
            self.assertTrue(store.begin_handoff_delivery(pid,notice))

    def test_missing_preview_schedules_codex_with_no_video_resubmission(self):
        import json,os
        from types import SimpleNamespace
        from unittest.mock import patch
        from video_flow.worker import start
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('预览诊断',5,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            file=Path(p['path'])/'outputs'/'preview.mp4';file.write_bytes(b'fixture')
            asset=store.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':script})
            with store.connect(store.path_for(pid),True) as db:
                notice=store.event(db,'preview_ready',{'script_id':script,'asset_id':asset},'pending')
            file.unlink();self.assertFalse(store.begin_handoff_delivery(pid,notice))
            claim=store.claim_rollback(pid);self.assertIsNotNone(claim)
            fake=Path(p['path'])/'fake-codex';fake.write_text('fixture')
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0','VIDEO_FLOW_CODEX':str(fake)}), \
                 patch('video_flow.engine.prepare',return_value=Path(p['path'])/'production'), \
                 patch('video_flow.worker.subprocess.Popen',return_value=SimpleNamespace(pid=12345)), \
                 patch('video_flow.worker.threading.Thread'):
                start(store,pid,claim['job_id'])
            spec=json.loads((Path(p['path'])/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
            self.assertIn(asset,spec['prompt']);self.assertIn('不生成或重发视频',spec['prompt'])

    def test_bot_claim_before_202_receipt_preserves_claimed_state(self):
        from unittest.mock import patch
        from video_flow.handoff import deliver_once
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('并发交接',5,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'剧本');confirm_legacy(store,pid,script,'confirm')
            class Response:
                status=202
                def __enter__(self):return self
                def __exit__(self,*args):pass
            class Opener:
                calls=0
                def open(self,req,timeout):
                    self.calls+=1;store.claim_event(pid,'confirm');return Response()
            opener=Opener()
            with patch('urllib.request.build_opener',return_value=opener):
                deliver_once(store,'https://example.test/webhook','fake-key')
                deliver_once(store,'https://example.test/webhook','fake-key')
            self.assertEqual(opener.calls,1)
            self.assertEqual(store.event_by_id(pid,'confirm')['state'],'claimed')
            self.assertEqual(sum(j['kind']=='codex' for j in store.get(pid)['jobs']),1)

    def test_successful_2xx_handoff_is_accepted_without_duplicate_delivery(self):
        from unittest.mock import patch
        from video_flow.handoff import deliver_once
        for status in (200,201,202,204):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as root:
                store=Store(root);p=store.create('交接',5,'9:16',1);pid=p['id']
                script=store.save_draft(pid,'剧本');confirm_legacy(store,pid,script,'confirm')
                class Response:
                    def __enter__(self):return self
                    def __exit__(self,*args):pass
                response=Response();response.status=status
                class Opener:
                    calls=0
                    def open(self,req,timeout):self.calls+=1;return response
                opener=Opener()
                with patch('urllib.request.build_opener',return_value=opener):
                    deliver_once(store,'https://example.test/webhook','fake-key')
                    deliver_once(store,'https://example.test/webhook','fake-key')
                self.assertEqual(opener.calls,1)
                self.assertEqual(store.event_by_id(pid,'confirm')['state'],'accepted')
                self.assertFalse(any(j['kind']=='codex' for j in store.get(pid)['jobs']))

    def test_begin_delivery_failure_does_not_block_other_project(self):
        import sqlite3
        from unittest.mock import patch
        from video_flow.handoff import deliver_once
        class Response:
            status=200
            def __enter__(self):return self
            def __exit__(self,*args):pass
        class Opener:
            calls=0
            def open(self,req,timeout):self.calls+=1;return Response()
        with tempfile.TemporaryDirectory() as root:
            store=Store(root)
            for title in ('领取异常','可交接'):
                p=store.create(title,10,'9:16',1);sid=store.save_draft(p['id'],'测试');confirm_legacy(store,p['id'],sid,'event')
            order=[pid for pid,_ in store.pending_handoffs()];original=store.begin_handoff_delivery;opener=Opener()
            def begin(pid,event_id):
                if pid==order[0]:raise sqlite3.OperationalError('simulated lock')
                return original(pid,event_id)
            with patch('urllib.request.build_opener',return_value=opener),patch.object(store,'begin_handoff_delivery',side_effect=begin):
                deliver_once(store,'https://example.test/webhook','fake-key')
            self.assertEqual(opener.calls,1)
            self.assertEqual(store.event_by_id(order[0],'event')['state'],'pending')
            self.assertEqual(store.event_by_id(order[1],'event')['state'],'accepted')

    def test_receipt_write_failure_keeps_original_send_and_other_project_continues(self):
        import sqlite3
        from unittest.mock import patch
        from video_flow.handoff import deliver_once
        class Response:
            status=200
            def __enter__(self):return self
            def __exit__(self,*args):pass
        class Opener:
            calls=0
            def open(self,req,timeout):self.calls+=1;return Response()
        with tempfile.TemporaryDirectory() as root:
            store=Store(root)
            for title in ('回执写入失败','另一个项目'):
                p=store.create(title,10,'9:16',1);sid=store.save_draft(p['id'],'测试');confirm_legacy(store,p['id'],sid,'event')
            order=[pid for pid,_ in store.pending_handoffs()];original=store.handoff_state;opener=Opener()
            def save(pid,*args,**kwargs):
                if pid==order[0]:raise sqlite3.OperationalError('simulated lock')
                return original(pid,*args,**kwargs)
            with patch('urllib.request.build_opener',return_value=opener),patch.object(store,'handoff_state',side_effect=save):
                deliver_once(store,'https://example.test/webhook','fake-key')
                deliver_once(store,'https://example.test/webhook','fake-key')
            self.assertEqual(opener.calls,2)
            self.assertEqual(store.event_by_id(order[0],'event')['state'],'sending')
            self.assertEqual(store.event_by_id(order[1],'event')['state'],'accepted')
            with store.connect(store.path_for(order[0]),True) as db:
                db.execute("UPDATE events SET updated='2000-01-01T00:00:00+00:00' WHERE id='event'")
            self.assertEqual(store.pending_handoffs(),[])
            recovered=store.event_by_id(order[0],'event')
            self.assertEqual(recovered['state'],'delivery_unknown');self.assertIn('不会自动重发',recovered['error'])
            with patch('urllib.request.build_opener',return_value=opener):
                deliver_once(store,'https://example.test/webhook','fake-key')
            self.assertEqual(opener.calls,2)
            store.handoff_state(order[0],'event','accepted')
            self.assertEqual(store.event_by_id(order[0],'event')['state'],'accepted')

    def test_unavailable_project_does_not_hide_other_pending_handoffs(self):
        import sqlite3
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);projects=[]
            for title in ('暂不可读','正常项目'):
                p=store.create(title,10,'9:16',1);sid=store.save_draft(p['id'],'测试')
                confirm_legacy(store,p['id'],sid,'event');projects.append(p)
            original=store.connect
            def connect(path,*args,**kwargs):
                if Path(path)==Path(projects[0]['path']):raise sqlite3.OperationalError('simulated lock')
                return original(path,*args,**kwargs)
            with patch.object(store,'connect',side_effect=connect):pending=store.pending_handoffs()
            self.assertEqual([pid for pid,_ in pending],[projects[1]['id']])
            self.assertEqual(store.event_by_id(projects[0]['id'],'event')['state'],'pending')

    def test_malformed_event_does_not_block_other_project_or_get_sent(self):
        from unittest.mock import patch
        from video_flow.handoff import deliver_once
        class Response:
            status=200
            def __enter__(self):return self
            def __exit__(self,*args):pass
        class Opener:
            calls=0
            def open(self,req,timeout):self.calls+=1;return Response()
        for invalid in ('{bad json','"not an object"'):
            with self.subTest(invalid=invalid),tempfile.TemporaryDirectory() as root:
                store=Store(root)
                for title in ('损坏交接','正常交接'):
                    p=store.create(title,10,'9:16',1);sid=store.save_draft(p['id'],'测试')
                    confirm_legacy(store,p['id'],sid,'event')
                order=[pid for pid,_ in store.pending_handoffs()]
                with store.connect(store.path_for(order[0]),True) as db:
                    db.execute("UPDATE events SET payload=? WHERE id='event'",(invalid,))
                opener=Opener()
                with patch('urllib.request.build_opener',return_value=opener):
                    deliver_once(store,'https://example.test/webhook','fake-key')
                    deliver_once(store,'https://example.test/webhook','fake-key')
                bad=store.event_by_id(order[0],'event');good=store.event_by_id(order[1],'event')
                self.assertEqual(bad['state'],'delivery_rejected');self.assertIn('未发送',bad['error'])
                self.assertEqual(good['state'],'accepted');self.assertEqual(opener.calls,1)
                with self.assertRaisesRegex(Conflict,'事件数据无效'):store.retry_handoff(order[0],'event')

    def test_unexpected_delivery_error_keeps_unknown_and_continues_other_project(self):
        from unittest.mock import patch
        from video_flow.handoff import deliver_once
        class Response:
            status=200
            def __enter__(self):return self
            def __exit__(self,*args):pass
        class Opener:
            calls=0
            def open(self,req,timeout):
                self.calls+=1
                if self.calls==1:raise RuntimeError('fake secret must not be exposed')
                return Response()
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);projects=[]
            for title in ('第一个项目','第二个项目'):
                p=store.create(title,10,'9:16',1);sid=store.save_draft(p['id'],'测试')
                confirm_legacy(store,p['id'],sid,'event');projects.append(p['id'])
            order=[pid for pid,_ in store.pending_handoffs()];opener=Opener()
            with patch('urllib.request.build_opener',return_value=opener):
                deliver_once(store,'https://example.test/webhook','fake-key')
                deliver_once(store,'https://example.test/webhook','fake-key')
            first=store.event_by_id(order[0],'event');second=store.event_by_id(order[1],'event')
            self.assertEqual(first['state'],'delivery_unknown');self.assertEqual(second['state'],'accepted')
            self.assertNotIn('fake secret',first['error']);self.assertEqual(opener.calls,2)

    def test_ambiguous_delivery_does_not_wake_bot_again(self):
        from unittest.mock import patch
        from urllib.error import URLError
        from video_flow.handoff import deliver_once
        class Opener:
            calls=0
            def open(self,req,timeout):self.calls+=1;raise URLError('timeout')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('未知交接',10,'9:16',1);pid=p['id']
            sid=store.save_draft(pid,'测试');confirm_legacy(store,pid,sid,'event')
            opener=Opener()
            with patch('urllib.request.build_opener',return_value=opener):
                deliver_once(store,'https://example.test/webhook','fake-key')
                deliver_once(store,'https://example.test/webhook','fake-key')
            event=next(e for e in store.get(pid)['events'] if e['id']=='event')
            self.assertEqual((event['state'],opener.calls),('delivery_unknown',1))
            self.assertTrue(store.claim_event(pid,'event')['job_id'])

    def test_parallel_delivery_workers_send_event_once(self):
        import time
        from unittest.mock import patch
        from video_flow.handoff import deliver_once
        class Response:
            status=200
            def __enter__(self):return self
            def __exit__(self,*args):pass
        class Opener:
            calls=0
            def open(self,req,timeout):
                self.calls+=1;time.sleep(.1);return Response()
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('并发交接',10,'9:16',1)
            sid=store.save_draft(p['id'],'测试');confirm_legacy(store,p['id'],sid,'event')
            opener=Opener()
            with patch('urllib.request.build_opener',return_value=opener):
                threads=[threading.Thread(target=deliver_once,args=(store,'https://example.test/webhook','fake-key')) for _ in range(2)]
                for t in threads:t.start()
                for t in threads:t.join()
            self.assertEqual(opener.calls,1)
            event=next(e for e in store.get(p['id'])['events'] if e['id']=='event')
            self.assertEqual((event['state'],event['attempts']),('accepted',1))

    def test_webhook_client_rejection_stops_retries_until_manual_requeue(self):
        from unittest.mock import patch
        from urllib.error import HTTPError
        from video_flow.handoff import deliver_once
        class Opener:
            calls=0
            def open(self,req,timeout):
                self.calls+=1
                raise HTTPError('https://example.test/webhook',401,'unauthorized',{},None)
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('拒绝测试',10,'9:16',1);pid=p['id']
            sid=store.save_draft(pid,'测试');confirm_legacy(store,pid,sid,'event')
            opener=Opener()
            with patch('urllib.request.build_opener',return_value=opener):
                deliver_once(store,'https://example.test/webhook','fake-key')
                deliver_once(store,'https://example.test/webhook','fake-key')
            event=next(e for e in store.get(pid)['events'] if e['id']=='event')
            self.assertEqual((event['state'],opener.calls),('delivery_rejected',1))
            self.assertIn('HTTP 401',event['error'])
            store.retry_handoff(pid,'event')
            self.assertEqual(next(e for e in store.get(pid)['events'] if e['id']=='event')['state'],'pending')
            with self.assertRaises(Conflict):store.retry_handoff(pid,'event')

    def test_rejected_notifications_can_be_requeued_only_when_still_current(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('通知恢复',10,'9:16',1);pid=p['id']
            sid=store.save_draft(pid,'测试');store.confirm_script(pid,sid,'event')
            output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'fixture')
            asset=store.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':sid})
            with store.connect(Path(p['path']),True) as db:
                preview=store.event(db,'preview_ready',{'script_id':sid,'asset_id':asset},'delivery_rejected')
                current_preview=store.event(db,'preview_ready',{'script_id':sid,'asset_id':asset},'delivery_rejected')
                coordination=store.event(db,'coordination_required',{'project_id':pid,'reason':'需要排查'},'delivery_rejected')
                budget=store.event(db,'budget_blocked',{'script_id':sid},'delivery_rejected')
            store.retry_handoff(pid,coordination)
            store.retry_handoff(pid,current_preview)
            self.assertEqual(store.event_by_id(pid,coordination)['state'],'pending')
            self.assertEqual(store.event_by_id(pid,current_preview)['state'],'pending')
            store.set_budget(pid,2)
            self.assertEqual(store.event_by_id(pid,budget)['state'],'superseded')
            with self.assertRaises(Conflict):store.retry_handoff(pid,budget)
            with store.connect(Path(p['path']),True) as db:db.execute("UPDATE assets SET state='historical' WHERE id=?",(asset,))
            with self.assertRaisesRegex(Conflict,'预览已过期'):store.retry_handoff(pid,preview)
            self.assertEqual(store.event_by_id(pid,preview)['state'],'delivery_rejected')

    def test_preview_notification_is_not_sent_during_discussion_or_after_expiry(self):
        from unittest.mock import Mock,patch
        from video_flow.handoff import deliver_once
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('预览交接',10,'9:16',1);pid=p['id']
            sid=store.save_draft(pid,'初稿');store.confirm_script(pid,sid,'confirm')
            output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'fixture')
            asset=store.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':sid})
            with store.connect(Path(p['path']),True) as db:
                db.execute("UPDATE events SET state='claimed' WHERE id='confirm'")
                event=store.event(db,'preview_ready',{'script_id':sid,'asset_id':asset},'pending')
            store.save_draft(pid,'讨论新版')
            opener=Mock()
            with patch('urllib.request.build_opener',return_value=opener):
                deliver_once(store,'https://example.test/webhook','key')
            opener.open.assert_not_called()
            self.assertEqual(store.event_by_id(pid,event)['state'],'pending')
            with store.connect(Path(p['path']),True) as db:
                db.execute("UPDATE project SET state='制作中'")
                db.execute("UPDATE assets SET state='historical' WHERE id=?",(asset,))
            with patch('urllib.request.build_opener',return_value=opener):
                deliver_once(store,'https://example.test/webhook','key')
            opener.open.assert_not_called()
            self.assertEqual(store.event_by_id(pid,event)['state'],'superseded')

    def test_http_acceptance_is_not_local_claim_and_duplicate_claim_is_blocked(self):
        from unittest.mock import patch
        from video_flow.handoff import deliver_once
        class Response:
            status=200
            def __enter__(self): return self
            def __exit__(self,*args): pass
        class Opener:
            def open(self, req, timeout): return Response()
        with tempfile.TemporaryDirectory() as root:
            store=Store(root); p=store.create('交接测试',60,'9:16',1)
            sid=store.save_draft(p['id'],'剧本'); confirm_legacy(store,p['id'],sid,'handoff-1')
            with patch('urllib.request.build_opener',return_value=Opener()):
                deliver_once(store,'https://example.test/webhook','not-a-real-key')
            event=next(e for e in store.get(p['id'])['events'] if e['id']=='handoff-1')
            self.assertEqual(event['state'],'accepted')
            self.assertEqual(store.get(p['id'])['jobs'],[])
            first=store.claim_event(p['id'],'handoff-1')
            with self.assertRaises(Conflict): store.claim_event(p['id'],'handoff-1')
            self.assertTrue(first['job_id'])

class ExecutorTests(unittest.TestCase):
    def test_engine_reads_storyboard_after_acquiring_operation_lock(self):
        import contextlib
        import importlib.util
        import io
        import sys
        from unittest.mock import patch
        from video_flow.engine import ENGINE
        scripts=ENGINE/'skills/nc-drama/scripts'
        with patch.object(sys,'path',[str(scripts)]+sys.path):
            spec=importlib.util.spec_from_file_location('video_flow_lock_test',scripts/'video.py')
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            with tempfile.TemporaryDirectory() as root:
                path=Path(root);(path/'tasks.json').write_text('{"takes":[]}')
                def locked_load(arg):
                    self.assertTrue((path/'.operation.lock').is_file())
                    return path,{}, {'shots':[]}
                with patch.object(module,'load',side_effect=locked_load), \
                     patch.object(sys,'argv',['video.py','status',root]),contextlib.redirect_stdout(io.StringIO()):
                    module.main()
                self.assertFalse((path/'.operation.lock').exists())

    def test_version_fence_and_durable_receipt_with_simulated_provider(self):
        import json
        from unittest.mock import patch
        from types import SimpleNamespace
        from video_flow.executor import submit
        with tempfile.TemporaryDirectory() as root:
            store=Store(root); p=store.create('提交测试',60,'9:16',1)
            v=store.save_draft(p['id'],'剧本');store.confirm_script(p['id'],v,'event')
            seg=store.add_segment(p['id'],{'position':1,'title':'段','start':0,'end':15})
            shot=store.add_shot(p['id'],seg,{'position':1,'title':'镜头','engine_id':'S001'})
            production=Path(p['path'])/'production';production.mkdir();tasks=production/'tasks.json';tasks.write_text('{"takes":[]}')
            (production/'shots.json').write_text('{"shots":[{"id":"S001"}]}')
            version=to_video(store,p['id'],seg,strict=True)
            fakeengine=Path(root)/'engine';(fakeengine/'skills/nc-drama/scripts').mkdir(parents=True)
            (fakeengine/'skills/nc-drama/scripts/video.py').write_text('')
            def run(*args,**kwargs):
                from offline_video_transport import fake_plan, fake_receipt
                if args[0][2] == 'plan':
                    return SimpleNamespace(returncode=0,stdout=fake_plan(p['video_model'],p['video_resolution']),stderr='')
                tasks.write_text(json.dumps({'takes':[{**fake_receipt(production),'id':'take1','shot_id':'S001','status':'submitted','remote_id':'remote1'}]}))
                return SimpleNamespace(returncode=0,stdout='submitted',stderr='')
            job=store.start_job(p['id'],{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'a'})
            # This test isolates submission receipts; frame-binding is covered in test_art_bind.
            from offline_video_transport import owned_service
            with owned_service(store), isolated_authorization(store), patch.object(store,'first_frame_problem',return_value=''), \
                 patch('video_flow.executor.ENGINE',fakeengine), patch('video_flow.executor.subprocess.run',side_effect=run) as runner:
                submit(store,p['id'],job)
                state=next(j for j in store.get(p['id'])['jobs'] if j['id']==job)
                self.assertEqual((state['state'],state['engine_take'],state['remote_id']),('submitted','take1','remote1'))
                with self.assertRaises(Conflict): submit(store,p['id'],job)
                self.assertEqual([x.args[0][2] for x in runner.call_args_list],['plan','submit'])
                self.assertIn('VIDEO_FLOW_SUBMISSION_TOKEN', runner.call_args.kwargs['env'])
                self.assertFalse(list((production/'.video-flow-permits').glob('*.json')))
            store.rollback(p['id'],seg,'剧本',version,confirm=True)
            second=store.add_shot(p['id'],seg,{'position':2,'title':'镜头二','engine_id':'S002'})
            stale=store.start_job(p['id'],{'kind':'video','segment_id':seg,'shot_id':second,'request_key':'b'})
            with store.connect(Path(p['path']),True) as db:
                db.execute('UPDATE segments SET version=version+1 WHERE id=?',(seg,))
            with patch('video_flow.executor.subprocess.run') as runner:
                with self.assertRaises(Conflict): submit(store,p['id'],stale)
                runner.assert_not_called()

    def test_managed_engine_requires_and_consumes_matching_permit(self):
        import importlib.util
        import json
        import os
        import sys
        from unittest.mock import patch
        from video_flow.engine import ENGINE
        scripts = ENGINE/'skills/nc-drama/scripts'
        with patch.object(sys, 'path', [str(scripts)] + sys.path):
            spec = importlib.util.spec_from_file_location('video_flow_guard_test', scripts/'video.py')
            module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
            with tempfile.TemporaryDirectory() as root:
                store=Store(root); p=store.create('许可测试',60,'9:16',1)
                version=store.save_draft(p['id'],'剧本');store.confirm_script(p['id'],version,'event')
                seg=store.add_segment(p['id'],{'position':1,'title':'段','start':0,'end':15})
                shot=store.add_shot(p['id'],seg,{'position':1,'title':'镜头','engine_id':'S001'})
                production=Path(p['path'])/'production';production.mkdir()
                board=production/'shots.json';board.write_text('{"shots":[{"id":"S001","action":"原动作"}]}')
                to_video(store,p['id'],seg,strict=True)
                job=store.start_job(p['id'],{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'a'})
                project={'auto_flow':{'version':1,'authorized':True}}
                from video_flow.submission_permit import _key, DIRECTORY
                auth=dict(issuer={'instance_id':'test'},project_id=p['id'],run_id=p['id'],job_id=job)
                key=_key(auth)
                (production/DIRECTORY).mkdir()
                permit=production/DIRECTORY/(key+'.json')
                # The permit contract is independent of the separately tested frame-binding gate.
                with patch.object(Store,'first_frame_problem',return_value=''), \
                     patch.dict(os.environ, {'VIDEO_FLOW_SUBMISSION_TOKEN':'token','VIDEO_FLOW_PERMIT_ID':key}):
                    with self.assertRaises(ValueError): module.require_managed_submission(production,project,'S001',False,None)
                    permit.write_text(json.dumps({'token':'token','authorization':auth,'job_id':job,'shot_id':'S001','retake':False,'issue_key':None}))
                    with self.assertRaises(ValueError): module.require_managed_submission(production,project,'S001',False,None)
                    self.assertFalse(permit.exists())  # queued task cannot be submitted
                    store.begin_video_submission(p['id'],job,require_storyboard=False)
                    permit.write_text(json.dumps({'token':'token','authorization':auth,'job_id':job,'shot_id':'S001','retake':False,'issue_key':None}))
                    with self.assertRaises(ValueError): module.require_managed_submission(production,project,'S002',False,None)
                    self.assertFalse(permit.exists())
                    permit.write_text(json.dumps({'token':'token','authorization':auth,'job_id':job,'shot_id':'S001','retake':False,'issue_key':None}))
                    module.require_managed_submission(production,project,'S001',False,None)
                    self.assertFalse(permit.exists())
                    board.write_text('{"shots":[{"id":"S001","action":"变化"}]}')
                    permit.write_text(json.dumps({'token':'token','authorization':auth,'job_id':job,'shot_id':'S001','retake':False,'issue_key':None}))
                    with self.assertRaisesRegex(ValueError,'相邻交接'):
                        module.require_managed_submission(production,project,'S001',False,None)
                    self.assertFalse(permit.exists())
                    board.write_text('{"shots":[{"id":"S001","action":"原动作"}]}')
                    with self.assertRaises(ValueError): module.require_managed_submission(production,project,'S001',False,None)
                    # A migrated engine may live directly in the project root.
                    engine_root=Path(p['path']);(engine_root/DIRECTORY).mkdir();root_permit=engine_root/DIRECTORY/(key+'.json')
                    (engine_root/'shots.json').write_text(board.read_text())
                    with store.connect(engine_root,True) as db:db.execute("UPDATE project SET engine_dir='.'")
                    with self.assertRaises(ValueError): module.require_managed_submission(engine_root,project,'S001',False,None)
                    root_permit.write_text(json.dumps({'token':'token','authorization':auth,'job_id':job,'shot_id':'S001','retake':False,'issue_key':None}))
                    module.require_managed_submission(engine_root,project,'S001',False,None)
                    self.assertFalse(root_permit.exists())
                # Standalone projects continue to use the existing engine workflow.
                with patch.dict(os.environ,{'VIDEO_FLOW_MANAGED_ENGINE':'0'}):
                    module.require_managed_submission(Path(root),project,'S001',False,None)

class PollingTests(unittest.TestCase):
    def test_same_path_registered_for_new_version_does_not_hide_original_result(self):
        import json, hashlib
        from unittest.mock import patch
        from video_flow.executor import poll
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('共享路径版本',10,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'event')
            seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            version=to_video(store,pid,seg)
            production=Path(p['path'])/'production';(production/'videos').mkdir(parents=True)
            (production/'videos'/'same.mp4').write_bytes(b'fixture')
            (production/'tasks.json').write_text(json.dumps({'takes':[{'id':'take1','shot_id':'S001',
                'status':'downloaded','file':'videos/same.mp4','remote_id':'remote1',
                'sha256':hashlib.sha256(b'fixture').hexdigest()}]}))
            job=store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'video'})
            store.begin_video_submission(pid,job,require_storyboard=False);store.video_receipt(pid,job,'submitted','take1','remote1')
            store.rollback(pid,seg,'剧本',version,confirm=True)
            current=next(x for x in store.get(pid)['segments'] if x['id']==seg)['version']
            store.add_asset(pid,{'kind':'video','path':'production/videos/same.mp4','segment_id':seg,
                                 'shot_id':shot,'segment_version':current,'script_id':script})
            with patch('video_flow.payment._decodable',return_value=True):
                poll(store,pid,job);poll(store,pid,job)
            result=store.get(pid)
            videos=[a for a in result['assets'] if a['kind']=='video']
            self.assertEqual(len(videos),2)
            self.assertEqual({(a['segment_version'],a['state']) for a in videos},
                             {(current,'candidate'),(version,'historical')})
            self.assertEqual(next(j for j in result['jobs'] if j['id']==job)['state'],'completed')

    def test_poll_download_registers_original_version_and_never_resubmits(self):
        import json, hashlib
        from types import SimpleNamespace
        from unittest.mock import patch
        from video_flow.executor import poll
        with tempfile.TemporaryDirectory() as root:
            store=Store(root); p=store.create('轮询测试',60,'9:16',1)
            v=store.save_draft(p['id'],'剧本');store.confirm_script(p['id'],v,'event')
            seg=store.add_segment(p['id'],{'position':1,'title':'段','start':0,'end':15})
            shot=store.add_shot(p['id'],seg,{'position':1,'title':'镜头','engine_id':'S001'})
            version=to_video(store,p['id'],seg)
            production=Path(p['path'])/'production'; (production/'videos').mkdir(parents=True)
            tasks=production/'tasks.json'; take={'id':'take1','shot_id':'S001','status':'submitted','remote_id':'remote1'}
            tasks.write_text(json.dumps({'takes':[take]}))
            job=store.start_job(p['id'],{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'a'})
            store.begin_video_submission(p['id'],job,require_storyboard=False);store.video_receipt(p['id'],job,'submitted','take1','remote1')
            store.rollback(p['id'],seg,'剧本',version,confirm=True)
            actions=[]
            def run(cmd,**kwargs):
                action={'video_flow.poll_remote':'poll','video_flow.download_remote':'download'}.get(cmd[2],cmd[2]);actions.append(action)
                if action=='poll': take['status']='remote_succeeded'
                elif action=='download':
                    take.update(status='downloaded',file='videos/take1.mp4',sha256=hashlib.sha256(b'fake').hexdigest())
                    (production/'videos/take1.mp4').write_bytes(b'fake')
                tasks.write_text(json.dumps({'takes':[take]}))
                return SimpleNamespace(returncode=0,stdout='',stderr='')
            with patch('video_flow.executor.subprocess.run',side_effect=run), \
                 patch('video_flow.payment._decodable',return_value=True), patch('video_flow.executor.environment',return_value={}):
                poll(store,p['id'],job)
            result=store.get(p['id']);self.assertEqual(actions,['poll','download'])
            self.assertEqual(result['jobs'][0]['state'],'completed')
            self.assertEqual(result['assets'][0]['state'],'historical')

class RetryCapTests(unittest.TestCase):
    def test_identical_manual_retry_returns_existing_without_replanning(self):
        from unittest.mock import patch
        from video_flow.executor import retry
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('重试幂等',10,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜'})
            old=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'old'})
            s.update_job(pid,old,'failed')
            with s.connect(s.path_for(pid),True) as db:
                db.execute("UPDATE jobs SET acceptance='not_accepted' WHERE id=?",(old,))
            plan={'kind':'video','segment_id':seg,'shot_id':shot,'automatic':False,'previous_job':old,
                  'script_id':v,'segment_version':1,'plan_id':'a'*64,'pricing':{'amount':'0.11'}}
            with patch('video_flow.executor.retry_plan',return_value=plan):
                new=retry(s,pid,old,'same-retry',expected_plan=plan['plan_id'])
            s.update_job(pid,new,'completed')
            with patch('video_flow.executor.retry_plan',side_effect=AssertionError('不能重复核价')):
                self.assertEqual(retry(s,pid,old,'same-retry'),new)
            with self.assertRaisesRegex(Conflict,'其他重试任务'):
                s.find_retry(pid,'another-original','same-retry')
            self.assertEqual(len([j for j in s.get(pid)['jobs'] if j['kind']=='video']),2)

    @confirmed_reservations
    def test_retry_of_old_failure_is_refused_after_newer_video_completed(self):
        from video_flow.executor import retry_plan
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('旧失败',60,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':10})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜头','engine_id':'S001'})
            old=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'old'})
            s.update_job(pid,old,'failed',detail='旧失败')
            spec={'kind':'video_retake','segment_id':seg,'shot_id':shot,'issue_key':'hands',
                  'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image_count':1}
            new=s.start_job(pid,{**spec,'request_key':'new'});s.update_job(pid,new,'completed')
            with self.assertRaisesRegex(Conflict,'已有更新的视频结果'):retry_plan(s,pid,old)
            with self.assertRaisesRegex(Conflict,'已有更新的视频结果'):
                s.start_job(pid,{**spec,'request_key':'race','retry_of':old,'automatic':False})

    @confirmed_reservations
    def test_same_issue_limit_is_shared_by_manual_and_automatic_retries(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('重做上限',60,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':10})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜头','engine_id':'S001'})
            request={'kind':'video_retake','segment_id':seg,'shot_id':shot,'issue_key':'hands','model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image_count':1}
            for key in ('one','two'):
                j=s.start_job(pid,{**request,'request_key':key});s.update_job(pid,j,'completed')
            with self.assertRaisesRegex(Conflict,'两次'):s.start_job(pid,{**request,'request_key':'three'})
            with self.assertRaisesRegex(Conflict,'两次'):
                s.start_job(pid,{**request,'request_key':'manual','automatic':False})
            j=s.start_job(pid,{**request,'issue_key':'different','request_key':'manual-different','automatic':False})
            self.assertEqual(next(x for x in s.get(pid)['jobs'] if x['id']==j)['cost'],'0.11')

@confirmed_reservations
class PricingFenceTests(unittest.TestCase):
    def test_storyboard_changed_during_price_check_never_reaches_provider(self):
        import json
        from unittest.mock import patch
        from types import SimpleNamespace
        from video_flow.executor import submit
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('报价期间分镜变更',10,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':10})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            prod=Path(p['path'])/'production';prod.mkdir();(prod/'tasks.json').write_text('{"takes":[]}')
            board=prod/'shots.json';board.write_text('{"shots":[{"id":"S001","action":"原动作"}]}')
            to_video(s,pid,seg,strict=True)
            engine=Path(root)/'engine';(engine/'skills/nc-drama/scripts').mkdir(parents=True);(engine/'skills/nc-drama/scripts/video.py').touch()
            job=s.start_job(pid,{'kind':'video_retake','segment_id':seg,'shot_id':shot,'issue_key':'eyes','request_key':'change-during-price',
                                  'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image_count':1})
            actual={'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image':{'url':'redacted'}}
            def change_then_quote(*args):
                board.write_text('{"shots":[{"id":"S001","action":"已修改"}]}')
                return {'amount':'0.11'}
            with isolated_authorization(s), patch('video_flow.executor.ENGINE',engine), \
                 patch('video_flow.executor.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(actual),stderr='')) as run, \
                 patch('video_flow.pricing.quote',side_effect=change_then_quote):
                submit(s,pid,job)
                self.assertEqual(run.call_count,1) # plan only, no provider submission
            result=next(x for x in s.get(pid)['jobs'] if x['id']==job)
            self.assertEqual((result['state'],result['acceptance'],result['cost']),('failed','not_accepted','0'))
            self.assertIn('相邻交接',result['detail']);self.assertIn('未提交',result['detail'])

    def test_pause_during_price_check_prevents_engine_submission(self):
        import json
        from unittest.mock import patch
        from types import SimpleNamespace
        from video_flow.executor import submit
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('查询中暂停',60,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':10})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            prod=Path(p['path'])/'production';prod.mkdir();(prod/'tasks.json').write_text('{"takes":[]}')
            (prod/'shots.json').write_text('{"shots":[{"id":"S001"}]}');to_video(s,pid,seg,strict=True)
            engine=Path(root)/'engine';(engine/'skills/nc-drama/scripts').mkdir(parents=True);(engine/'skills/nc-drama/scripts/video.py').touch()
            job=s.start_job(pid,{'kind':'video_retake','segment_id':seg,'shot_id':shot,'issue_key':'eyes','request_key':'pause-check',
                                  'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image_count':1})
            actual={'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image':{'url':'redacted'}}
            def pause_then_quote(*args):
                s.set_paused(pid,True)
                return {'amount':'0.11'}
            with isolated_authorization(s), patch('video_flow.executor.ENGINE',engine), \
                 patch('video_flow.executor.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(actual),stderr='')) as run, \
                 patch('video_flow.pricing.quote',side_effect=pause_then_quote):
                submit(s,pid,job)
                self.assertEqual(run.call_count,1)
            result=next(x for x in s.get(pid)['jobs'] if x['id']==job)
            self.assertEqual(result['state'],'failed');self.assertEqual(result['acceptance'],'not_accepted')
            self.assertIn('未提交',result['detail'])

    def test_queued_retake_with_higher_fresh_price_is_not_submitted(self):
        import json
        from unittest.mock import patch
        from types import SimpleNamespace
        from video_flow.executor import submit
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('过期价格',60,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':10})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            prod=Path(p['path'])/'production';prod.mkdir();(prod/'tasks.json').write_text('{"takes":[]}')
            (prod/'shots.json').write_text('{"shots":[{"id":"S001"}]}');to_video(s,pid,seg,strict=True)
            engine=Path(root)/'engine';(engine/'skills/nc-drama/scripts').mkdir(parents=True);(engine/'skills/nc-drama/scripts/video.py').touch()
            job=s.start_job(pid,{'kind':'video_retake','segment_id':seg,'shot_id':shot,'issue_key':'eyes','request_key':'price-rise',
                                  'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image_count':1})
            actual={'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image':{'url':'redacted'}}
            with isolated_authorization(s), patch('video_flow.executor.ENGINE',engine), \
                 patch('video_flow.executor.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(actual),stderr='')) as run, \
                 patch('video_flow.pricing.quote',return_value={'amount':'0.50'}):
                submit(s,pid,job)
                self.assertEqual(run.call_count,1)
            result=next(x for x in s.get(pid)['jobs'] if x['id']==job)
            self.assertEqual(result['state'],'failed');self.assertEqual(result['acceptance'],'not_accepted')
            self.assertIn('未提交',result['detail']);self.assertEqual(result['cost'],'0')

    def test_retake_with_changed_model_is_never_submitted(self):
        import json
        from unittest.mock import patch
        from types import SimpleNamespace
        from video_flow.executor import submit
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('价格核验',60,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':10})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜头','engine_id':'S001'})
            prod=Path(p['path'])/'production';prod.mkdir();(prod/'tasks.json').write_text('{"takes":[]}')
            (prod/'shots.json').write_text('{"shots":[{"id":"S001"}]}');version=to_video(s,pid,seg,strict=True)
            engine=Path(root)/'engine';(engine/'skills/nc-drama/scripts').mkdir(parents=True);(engine/'skills/nc-drama/scripts/video.py').touch()
            job=s.start_job(pid,{'kind':'video_retake','segment_id':seg,'shot_id':shot,'issue_key':'eyes','request_key':'a',
                                  'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image_count':1})
            actual={'model':'grok-imagine-video-1.5','resolution':'480p','duration':5,'image':{'url':'redacted'}}
            with isolated_authorization(s), patch('video_flow.executor.ENGINE',engine), patch('video_flow.executor.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(actual),stderr='')) as run:
                submit(s,pid,job)
                self.assertEqual(run.call_count,1)
            state=next(x for x in s.get(pid)['jobs'] if x['id']==job)
            self.assertEqual(state['state'],'failed');self.assertIn('未提交',state['detail'])

class HandoffQueueTests(unittest.TestCase):
    def test_new_script_waits_for_running_codex_then_resumes_once(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('交接队列',60,'9:16',1);pid=p['id']
            v1=s.save_draft(pid,'第一版');s.confirm_script(pid,v1,'e1');first=s.claim_event(pid,'e1')['job_id']
            s.update_job(pid,first,'running',detail='执行旧版')
            v2=s.save_draft(pid,'第二版');s.confirm_script(pid,v2,'e2')
            self.assertTrue(s.claim_event(pid,'e2')['queued'])
            self.assertIsNone(s.claim_waiting_handoff(pid))
            s.update_job(pid,first,'completed',detail='旧版完成')
            second=s.claim_waiting_handoff(pid)
            self.assertIsNotNone(second);self.assertIsNone(s.claim_waiting_handoff(pid))
            job=next(j for j in s.get(pid)['jobs'] if j['id']==second['job_id'])
            self.assertEqual(job['script_id'],v2)

class RevisionTests(unittest.TestCase):
    def test_impact_analysis_blocks_new_production_but_allows_video_preview_progress(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('影响分析等待',10,'9:16',1);pid=p['id']
            old=s.save_draft(pid,'原版');s.confirm_script(pid,old,'first')
            a=s.add_segment(pid,{'position':1,'title':'待分镜','start':0,'end':5})
            b=s.add_segment(pid,{'position':2,'title':'已有视频','start':5,'end':10})
            s.add_shot(pid,a,{'position':1,'title':'镜一','engine_id':'S001'})
            shot=s.add_shot(pid,b,{'position':1,'title':'镜二','engine_id':'S002'})
            s.review(pid,a,'分镜','pass','测试分镜审查',version=1,script_id=old)
            vb=to_video(s,pid,b)
            file=Path(p['path'])/'assets'/'video.mp4';file.write_bytes(b'fixture')
            s.add_asset(pid,{'kind':'video','path':'assets/video.mp4','segment_id':b,'shot_id':shot,'segment_version':vb,'script_id':old})
            s.review(pid,b,'视频','uninspected','等待实际视听',version=vb,script_id=old)
            new=s.save_draft(pid,'新版');s.confirm_script(pid,new,'second')
            with self.assertRaisesRegex(Conflict,'影响范围尚未核对'):
                s.add_segment(pid,{'position':3,'title':'新段','start':9,'end':10})
            with self.assertRaisesRegex(Conflict,'影响范围尚未核对'):
                s.add_shot(pid,a,{'position':2,'title':'新镜','engine_id':'S003'})
            with self.assertRaisesRegex(Conflict,'影响范围尚未核对'):
                s.set_stage(pid,a,'首帧',1)
            s.set_stage(pid,b,'剪辑',vb)
            self.assertEqual(next(x for x in s.get(pid)['segments'] if x['id']==b)['stage'],'剪辑')
            s.apply_script_impact(pid,new,[],'两段比较后均无需变更')
            s.set_stage(pid,a,'首帧',1)
            self.assertEqual(next(x for x in s.get(pid)['segments'] if x['id']==a)['stage'],'首帧')

    def test_script_revision_does_not_skip_a_user_rollback_to_script(self):
        for mode in ('confirmed','autonomous'):
            with self.subTest(mode=mode),tempfile.TemporaryDirectory() as root:
                s=Store(root);p=s.create('保留剧本阶段',10,'9:16',1);pid=p['id']
                old=s.save_draft(pid,'原版');s.confirm_script(pid,old,'first')
                seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
                s.rollback(pid,seg,'剧本',1,'重新设计对白')
                if mode=='confirmed':
                    new=s.save_draft(pid,'新版');s.confirm_script(pid,new,'second')
                    s.apply_script_impact(pid,new,[seg],'对白变化')
                else:
                    new=s.revise_script(pid,old,'新版','修复对白',[seg])
                segment=s.get(pid)['segments'][0]
                self.assertEqual((segment['stage'],segment['script_id'],segment['version']),('剧本',new,3))
                with self.assertRaisesRegex(Conflict,'尚未审核通过'):
                    s.set_stage(pid,seg,'分镜',3)
                s.review(pid,seg,'剧本','pass','测试：已检查新版对白',version=3,script_id=new)
                s.set_stage(pid,seg,'分镜',3)
                self.assertEqual(s.get(pid)['segments'][0]['stage'],'分镜')

    def test_multiple_confirmations_compare_to_last_analyzed_version(self):
        import json
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('连续修改',20,'9:16',1);pid=p['id']
            old=s.save_draft(pid,'原版');s.confirm_script(pid,old,'first')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            middle=s.save_draft(pid,'中间版');s.confirm_script(pid,middle,'second')
            latest=s.save_draft(pid,'最新版');s.confirm_script(pid,latest,'third')
            pending=[e for e in s.get(pid)['events'] if e['kind']=='script_impact_pending' and e['state']=='pending']
            self.assertEqual(len(pending),1)
            self.assertEqual(json.loads(pending[0]['payload']),{'base_script':old,'script_id':latest})
            with self.assertRaises(Conflict):s.apply_script_impact(pid,middle,[seg],'旧比较结果')
            s.apply_script_impact(pid,latest,[seg],'核对原版到最新版')
            self.assertEqual(s.get(pid)['segments'][0]['script_id'],latest)

    def test_user_confirmed_revision_waits_for_impact_and_preserves_unaffected_video(self):
        import json,os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('确认修订',20,'9:16',1);pid=p['id']
            old=s.save_draft(pid,'原版');s.confirm_script(pid,old,'first')
            a=s.add_segment(pid,{'position':1,'title':'改动段','start':0,'end':5})
            b=s.add_segment(pid,{'position':2,'title':'未改动段','start':5,'end':10})
            shot_a=s.add_shot(pid,a,{'position':1,'title':'一','engine_id':'S001'})
            shot_b=s.add_shot(pid,b,{'position':1,'title':'二','engine_id':'S002'})
            va=to_video(s,pid,a);vb=to_video(s,pid,b)
            queued=s.start_job(pid,{'kind':'video','segment_id':a,'shot_id':shot_a,'request_key':'queued'})
            running=s.start_job(pid,{'kind':'video','segment_id':b,'shot_id':shot_b,'request_key':'running'})
            s.begin_video_submission(pid,running,require_storyboard=False);s.video_receipt(pid,running,'submitted','take','remote')
            new=s.save_draft(pid,'新版')
            with self.assertRaisesRegex(Conflict,'讨论'):
                s.begin_video_submission(pid,queued,require_storyboard=False)
            s.update_job(pid,running,'completed',detail='讨论期间旧版视频已下载')
            self.assertIsNone(s.claim_rollback(pid))
            self.assertEqual(next(x for x in s.get(pid)['jobs'] if x['id']==running)['state'],'completed')
            s.confirm_script(pid,new,'second')
            with self.assertRaisesRegex(Conflict,'影响范围'):s.begin_video_submission(pid,queued,require_storyboard=False)
            self.assertIsNone(s.claim_rollback(pid))
            s.apply_script_impact(pid,new,[a],'第一段对白变化；第二段及接切未变化')
            state=s.get(pid); segments={x['id']:x for x in state['segments']}
            self.assertEqual((segments[a]['script_id'],segments[a]['version'],segments[a]['stage']),(new,va+1,'分镜'))
            self.assertEqual((segments[b]['script_id'],segments[b]['version']),(old,vb))
            self.assertEqual(next(x for x in state['jobs'] if x['id']==queued)['state'],'cancelled')
            self.assertEqual(next(x for x in state['jobs'] if x['id']==running)['state'],'completed')
            self.assertIsNone(s.claim_rollback(pid))
            from video_flow.synchronize import sync_scripts
            sync_scripts(s,pid)
            claim=s.claim_rollback(pid);self.assertIsNotNone(claim)
            event=s.event_by_id(pid,claim['event_id'])
            self.assertEqual((event['kind'],json.loads(event['payload'])['script_id']),('video_result',old))
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==claim['job_id'])['script_id'],new)
            fake=Path(p['path'])/'fake-codex';fake.write_text('fixture')
            from video_flow.worker import start
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1','VIDEO_FLOW_CODEX':str(fake)}), \
                 patch('video_flow.engine.environment',return_value={}), \
                 patch('video_flow.worker.subprocess.Popen',side_effect=OSError('模拟不启动')):
                start(s,pid,claim['job_id'])
            spec=json.loads((Path(p['path'])/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
            self.assertIn('该段剧本版本：'+old,spec['prompt'])
            self.assertIn('不得仅因它们不同于项目正式剧本就跳过或重做',spec['prompt'])
            image=Path(p['path'])/'assets'/'frame.png';image.write_bytes(b'fixture')
            aid=s.add_asset(pid,{'kind':'image','path':'assets/frame.png','segment_id':b,'shot_id':shot_b,
                                 'segment_version':vb,'script_id':old})
            self.assertEqual(next(x for x in s.get(pid)['assets'] if x['id']==aid)['state'],'candidate')

    def test_autonomous_revision_updates_only_affected_and_syncs_before_submission(self):
        from video_flow.engine import prepare
        from video_flow.synchronize import sync_scripts
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('修订测试',60,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'原版剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'第一段','start':0,'end':5})
            other=s.add_segment(pid,{'position':2,'title':'第二段','start':5,'end':10})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜头','engine_id':'S001'})
            production=prepare(s.get(pid))
            new=s.revise_script(pid,v,'修订剧本','调整第一段对白',[seg])
            p=s.get(pid)
            self.assertEqual(next(x for x in p['segments'] if x['id']==seg)['version'],2)
            self.assertEqual(next(x for x in p['segments'] if x['id']==other)['version'],1)
            self.assertEqual(len([e for e in p['events'] if e['kind']=='script_confirmed']),1)
            job=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'video'})
            with self.assertRaisesRegex(Conflict,'尚未同步'):s.begin_video_submission(pid,job,require_storyboard=False)
            sync_scripts(s,pid)
            self.assertEqual((production/'script.md').read_text(),'B001 修订剧本\n')
            self.assertEqual(next(e for e in s.get(pid)['events'] if e['kind']=='script_sync_pending')['state'],'completed')
            self.assertEqual(s.get(pid)['script_id'],new)
            s.update_job(pid,job,'cancelled')
            to_video(s,pid,seg)
            fresh=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'fresh-video'})
            self.assertEqual(s.begin_video_submission(pid,fresh,require_storyboard=False)['engine_id'],'S001')

    def test_autonomous_revision_queues_new_version_after_old_job_and_sync(self):
        import json
        from video_flow.engine import prepare
        from video_flow.synchronize import sync_scripts
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('修订后接续',10,'9:16',1);pid=p['id']
            old=s.save_draft(pid,'原稿');s.confirm_script(pid,old,'confirm')
            claim=s.claim_event(pid,'confirm')
            segment=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':10})
            prepare(s.get(pid))
            new=s.revise_script(pid,old,'B001 原稿','补节拍编号',[segment])
            pending=[e for e in s.events(pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='自主修订后续作']
            self.assertEqual(len(pending),1)
            self.assertIsNone(s.claim_rollback(pid))
            s.update_job(pid,claim['job_id'],'completed')
            # Even after the old Codex has exited, the new job must wait until
            # the engine script is synchronized to the confirmed revision.
            self.assertIsNone(s.claim_rollback(pid))
            sync_scripts(s,pid)
            next_claim=s.claim_rollback(pid)
            self.assertEqual(next_claim['event_id'],pending[0]['id'])
            job=next(j for j in s.get(pid)['jobs'] if j['id']==next_claim['job_id'])
            self.assertEqual(job['script_id'],new)
            self.assertIsNone(s.claim_rollback(pid))

    def test_multiple_autonomous_revisions_never_start_an_old_version(self):
        import json
        from video_flow.engine import prepare
        from video_flow.synchronize import sync_scripts
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('连续自主修订',10,'9:16',1);pid=p['id']
            old=s.save_draft(pid,'原稿');s.confirm_script(pid,old,'confirm')
            segment=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':10})
            prepare(s.get(pid))
            middle=s.revise_script(pid,old,'B001 中稿','补节拍',[segment]);sync_scripts(s,pid)
            latest=s.revise_script(pid,middle,'B001 最新稿','修订对白',[segment]);sync_scripts(s,pid)
            events=s.events(pid,'local_continuation','pending')
            self.assertEqual({json.loads(e['payload'])['script_id'] for e in events},{middle,latest})
            self.assertIsNone(s.claim_rollback(pid))
            claim=s.claim_rollback(pid)
            self.assertIsNotNone(claim)
            job=next(j for j in s.get(pid)['jobs'] if j['id']==claim['job_id'])
            self.assertEqual(job['script_id'],latest)
            self.assertEqual(s.event_by_id(pid,'revision-continuation-'+middle)['state'],'superseded')

class RestartRecoveryTests(unittest.TestCase):
    def test_restart_returns_unstarted_preview_for_local_recovery_but_keeps_pause(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('未启动预览恢复',10,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'event')
            codex=s.claim_event(pid,'event')['job_id'];s.update_job(pid,codex,'completed')
            preview=s.start_job(pid,{'kind':'edit','request_key':'preview'})
            s.set_paused(pid,True);s.recover_after_restart();s.recover_after_restart()
            current=s.get(pid);job=next(j for j in current['jobs'] if j['id']==preview)
            self.assertEqual(job['state'],'failed');self.assertIn('尚未启动',job['detail'])
            self.assertEqual(len(s.events(pid,'preview_failed','pending')),1)
            self.assertIsNone(s.claim_rollback(pid))
            s.set_paused(pid,False)
            claim=s.claim_rollback(pid);self.assertIsNotNone(claim)
            self.assertEqual(s.event_by_id(pid,claim['event_id'])['kind'],'preview_failed')
            self.assertIsNone(s.claim_rollback(pid))

    def test_restart_keeps_started_preview_unknown_without_retry(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('已启动预览恢复',10,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'event')
            preview=s.start_job(pid,{'kind':'edit','request_key':'preview'});s.begin_local_job(pid,preview,'edit')
            s.recover_after_restart()
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==preview)['state'],'unknown')
            self.assertFalse(s.events(pid,'preview_failed','pending'))
            with self.assertRaises(Conflict):s.start_job(pid,{'kind':'edit','request_key':'again'})

    def test_unstarted_claim_is_returned_and_paused_project_stays_paused(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('重启前未启动',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'event')
            old=s.claim_event(pid,'event')['job_id']
            s.set_paused(pid,True);s.recover_after_restart()
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==old)['state'],'cancelled')
            self.assertEqual(s.event_by_id(pid,'event')['state'],'queued_local')
            self.assertIsNone(s.claim_waiting_handoff(pid))
            s.set_paused(pid,False)
            new=s.claim_waiting_handoff(pid)['job_id']
            self.assertNotEqual(old,new)
            self.assertIsNone(s.claim_waiting_handoff(pid))
            with self.assertRaises(Conflict):s.begin_codex_launch(pid,old)

    def test_unstarted_local_continuation_returns_to_original_event(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('本地续作重启',10,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'剧本');s.confirm_script(pid,script,'event')
            first=s.claim_event(pid,'event')['job_id'];s.update_job(pid,first,'completed')
            old=s.claim_rollback(pid);s.recover_after_restart()
            self.assertEqual(s.event_by_id(pid,old['event_id'])['state'],'pending')
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==old['job_id'])['state'],'cancelled')
            new=s.claim_rollback(pid)
            self.assertEqual(new['event_id'],old['event_id']);self.assertNotEqual(new['job_id'],old['job_id'])
            self.assertIsNone(s.claim_rollback(pid))

    def test_detached_codex_survives_recovery_and_reports_actual_exit(self):
        import os,time,json
        from unittest.mock import patch
        from video_flow.worker import start,reconcile
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('后台恢复测试',10,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'测试剧本');s.confirm_script(pid,v,'event')
            started=Path(root)/'started';finish=Path(root)/'finish'; fake=Path(root)/'fake-codex'
            from fake_codex_fixture import install_fake
            install_fake(fake,f'''
                ref=reference()
                Path({str(started)!r}).write_text(ref)
                print(json.dumps({{"type":"item.completed","item":{{"type":"agent_message","text":"继续处理"}}}}),flush=True)
                release=Path({str(finish)!r})
                deadline=time.monotonic()+12
                while not release.exists() and time.monotonic()<deadline:time.sleep(.05)
                done((stage/'asset-id').read_text(),'美术','恢复后已登记参考图')
            ''')
            with patch.dict(os.environ,{'VIDEO_FLOW_CODEX':str(fake),'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}):
                job=s.claim_event(pid,'event')['job_id'];start(s,pid,job)
                try:
                    for _ in range(100):
                        if started.exists():break
                        time.sleep(.05)
                    self.assertTrue(started.exists())
                    segment=s.add_segment(pid,{'position':1,'title':'处理中','start':0,'end':5})
                    progress=s.start_job(pid,{'kind':'art','segment_id':segment,'request_key':'progress:'+job+':art'})
                    s.update_job(pid,progress,'running',detail='正在制作测试素材')
                    s.recover_after_restart()
                    reconcile(s,pid,job)
                    current=next(j for j in s.get(pid)['jobs'] if j['id']==job)
                    self.assertEqual(current['state'],'running')
                    self.assertTrue(current['supervisor_pid'])
                    restored=next(j for j in s.get(pid)['jobs'] if j['id']==progress)
                    self.assertEqual(restored['state'],'running')
                    self.assertIn('制作测试素材',restored['detail'])
                    ref=started.read_text()
                    self.assertEqual(ref,'drafts/work-'+job+'/reference.png')
                    asset=s.add_asset(pid,{'kind':'reference','path':ref,'script_id':v})
                    (Path(p['path'])/ref).with_name('asset-id').write_text(asset)
                    s.update_job(pid,progress,'completed',detail='模拟任务已结束')
                    finish.touch()
                    for _ in range(120):
                        reconcile(s,pid,job)
                        current=next(j for j in s.get(pid)['jobs'] if j['id']==job)
                        if current['state']=='completed':break
                        time.sleep(.05)
                    self.assertEqual(current['state'],'completed')
                    self.assertEqual(len([j for j in s.get(pid)['jobs'] if j['kind']=='codex']),1)
                    result=json.loads((Path(p['path'])/'drafts'/('codex-'+job+'.result.json')).read_text())
                    self.assertEqual((result['exit_code'],result['started']),(0,True))
                    self.assertEqual(result['result']['evidence_ids'],[asset])
                    self.assertEqual(s.event_by_id(pid,'result-'+job)['state'],'done')
                finally:finish.touch()

    def test_inflight_requests_become_unknown_not_restarted(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('恢复测试',30,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'event')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜头','engine_id':'S001'})
            version=to_video(s,pid,seg)
            job=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'x'})
            s.begin_video_submission(pid,job,require_storyboard=False)
            s.recover_after_restart()
            state=next(j for j in s.get(pid)['jobs'] if j['id']==job)
            self.assertEqual(state['state'],'unknown')
            with self.assertRaises(Conflict): s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'retry'})

class PreviewIntegrationTests(unittest.TestCase):
    def test_repeated_order_failure_waits_for_repair_without_blocking_other_work(self):
        import json
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('预览错序',5,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':4})
            s.add_shot(pid,seg,{'position':1,'title':'镜一','engine_id':'S001'})
            s.add_shot(pid,seg,{'position':2,'title':'镜二','engine_id':'S002'})
            production=Path(p['path'])/'production';production.mkdir(exist_ok=True)
            board=production/'shots.json';board.write_text(json.dumps({'shots':[{'id':'S002'},{'id':'S001'}]}))
            reason='本地预览未完成：看板段落／镜头顺序与引擎分镜不一致，请先核对并同步，未导出预览'
            for n in range(3):
                job=s.start_job(pid,{'kind':'edit','request_key':'bad-'+str(n)})
                s.update_job(pid,job,'failed',detail=reason)
            retry=s.start_job(pid,{'kind':'edit','request_key':'retry'})
            with self.assertRaisesRegex(Conflict,'预览镜头顺序仍不一致'):
                s.begin_local_job(pid,retry,'edit')
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==retry)['state'],'queued')
            s.add_segment(pid,{'position':2,'title':'其他段','start':4,'end':5})
            board.write_text(json.dumps({'shots':[{'id':'S001'},{'id':'S002'}]}))
            self.assertEqual(s.begin_local_job(pid,retry,'edit')['id'],retry)

    def test_completed_preview_becomes_historical_after_rollback(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('回退后的预览',4,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':4})
            s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            job=s.start_job(pid,{'kind':'edit','request_key':'preview'});s.begin_local_job(pid,job,'edit')
            output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'fixture')
            asset=s.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':v})
            s.finish_preview(pid,job,asset)
            self.assertEqual(s.get(pid)['state'],'预览完成')
            s.rollback(pid,seg,'剧本',1)
            result=s.get(pid)
            self.assertEqual(result['state'],'制作中')
            self.assertEqual(next(a for a in result['assets'] if a['id']==asset)['state'],'historical')
            self.assertEqual(next(e for e in result['events'] if e['kind']=='preview_ready')['state'],'superseded')
            self.assertTrue(output.exists())

    def test_new_current_video_invalidates_previous_preview(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('新素材后的预览',4,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':4})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            job=s.start_job(pid,{'kind':'edit','request_key':'preview'});s.begin_local_job(pid,job,'edit')
            output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'fixture')
            asset=s.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':v});s.finish_preview(pid,job,asset)
            video=Path(p['path'])/'assets'/'video.mp4';video.write_bytes(b'fixture')
            s.add_asset(pid,{'kind':'video','path':'assets/video.mp4','segment_id':seg,'shot_id':shot,'segment_version':1,'script_id':v})
            self.assertEqual(next(a for a in s.get(pid)['assets'] if a['id']==asset)['state'],'historical')

    def test_preview_finishing_during_script_discussion_cannot_resume_old_video(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('讨论期间预览',4,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'原版剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':4})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            to_video(s,pid,seg)
            video=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'old-video'})
            preview=s.start_job(pid,{'kind':'edit','request_key':'old-preview'})
            s.begin_local_job(pid,preview,'edit')
            s.save_draft(pid,'正在讨论的新剧本')
            output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'local fixture')
            asset=s.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':v})
            s.finish_preview(pid,preview,asset)
            result=s.get(pid)
            self.assertEqual(result['state'],'讨论')
            self.assertEqual(next(a for a in result['assets'] if a['id']==asset)['state'],'historical')
            self.assertFalse(any(e['kind']=='preview_ready' for e in result['events']))
            with self.assertRaises(Conflict):s.begin_video_submission(pid,video,require_storyboard=False)

    def test_preview_failure_is_sent_to_codex_and_bounded(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('预览恢复',4,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            s.add_segment(pid,{'position':1,'title':'段','start':0,'end':4})
            for n in range(3):
                job=s.start_job(pid,{'kind':'edit','request_key':'preview-'+str(n)})
                s.update_job(pid,job,'failed',detail='看板与分镜顺序不一致')
                claim=s.claim_rollback(pid)
                if n<2:
                    self.assertIsNotNone(claim)
                    s.update_job(pid,claim['job_id'],'completed',detail='模拟修复')
                else:
                    # The third identical preview failure stops that failure's
                    # automatic retry, but unrelated production continuations
                    # must remain eligible for work.
                    if claim:
                        event=s.event_by_id(pid,claim['event_id'])
                        self.assertNotEqual(event['kind'],'preview_failed')
            self.assertTrue(any(e['kind']=='coordination_required' and '三次' in e['payload'] for e in s.get(pid)['events']))

    def test_successful_preview_resets_consecutive_failure_count(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('预览重试重置',4,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':4})
            s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            for n in range(2):
                job=s.start_job(pid,{'kind':'edit','request_key':'fail-'+str(n)})
                s.update_job(pid,job,'failed',detail='同一问题')
            good=s.start_job(pid,{'kind':'edit','request_key':'success'});s.begin_local_job(pid,good,'edit')
            output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'fixture')
            asset=s.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':v});s.finish_preview(pid,good,asset)
            later=s.start_job(pid,{'kind':'edit','request_key':'later'})
            s.update_job(pid,later,'failed',detail='同一问题')
            self.assertTrue(any(e['kind']=='preview_failed' and e['state']=='pending' for e in s.get(pid)['events']))
            self.assertFalse(any(e['kind']=='coordination_required' for e in s.get(pid)['events']))

    def test_preview_finishing_after_rollback_is_historical(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('过期预览测试',4,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':4})
            s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            job=s.start_job(pid,{'kind':'edit','request_key':'stale'});s.begin_local_job(pid,job,'edit')
            s.rollback(pid,seg,'剧本',1)
            output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'local fixture')
            asset=s.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':v})
            s.finish_preview(pid,job,asset)
            result=s.get(pid)
            self.assertEqual(next(a for a in result['assets'] if a['id']==asset)['state'],'historical')
            self.assertNotEqual(result['state'],'预览完成')
            self.assertFalse(any(e['kind']=='preview_ready' for e in result['events']))
            self.assertTrue(any(e['kind']=='preview_stale' for e in result['events']))

    def test_preview_with_changed_engine_shots_is_historical(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('引擎变更预览',4,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':4})
            s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            job=s.start_job(pid,{'kind':'edit','request_key':'stale-engine'});s.begin_local_job(pid,job,'edit')
            output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'local fixture')
            asset=s.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':v})
            s.finish_preview(pid,job,asset,engine_unchanged=False)
            self.assertEqual(next(a for a in s.get(pid)['assets'] if a['id']==asset)['state'],'historical')

    def test_preview_finishing_after_new_video_arrives_is_historical(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('剪辑中新素材',4,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':4})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            job=s.start_job(pid,{'kind':'edit','request_key':'preview-race'});s.begin_local_job(pid,job,'edit')
            video=Path(p['path'])/'assets'/'new.mp4';video.write_bytes(b'fixture')
            s.add_asset(pid,{'kind':'video','path':'assets/new.mp4','segment_id':seg,'shot_id':shot,'segment_version':1,'script_id':v})
            output=Path(p['path'])/'outputs'/'preview.mp4';output.write_bytes(b'fixture')
            asset=s.add_asset(pid,{'kind':'preview','path':'outputs/preview.mp4','script_id':v})
            s.finish_preview(pid,job,asset)
            result=s.get(pid)
            self.assertEqual(next(a for a in result['assets'] if a['id']==asset)['state'],'historical')
            self.assertNotEqual(result['state'],'预览完成')

    def test_preview_refuses_engine_order_that_differs_from_board(self):
        import json
        from unittest.mock import patch
        from video_flow.engine import prepare
        from video_flow.executor import render_preview
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('顺序测试',4,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'测试剧本');s.confirm_script(pid,v,'confirm')
            a=s.add_segment(pid,{'position':1,'title':'第一段','start':0,'end':2})
            b=s.add_segment(pid,{'position':2,'title':'第二段','start':2,'end':4})
            s.add_shot(pid,a,{'position':1,'title':'镜一','engine_id':'S001'})
            s.add_shot(pid,b,{'position':1,'title':'镜二','engine_id':'S002'})
            prod=prepare(s.get(pid));(prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S002'},{'id':'S001'}]}))
            job=s.start_job(pid,{'kind':'edit','request_key':'wrong-order'})
            with patch('video_flow.executor.subprocess.run') as runner:
                render_preview(s,pid,job);runner.assert_not_called()
            record=next(j for j in s.get(pid)['jobs'] if j['id']==job)
            self.assertEqual(record['state'],'failed');self.assertIn('顺序',record['detail'])
            self.assertFalse(any(a['kind']=='preview' for a in s.get(pid)['assets']))

    def test_real_local_preview_creates_visible_asset_and_notification_without_generation(self):
        import json
        from video_flow.engine import prepare, ENGINE
        from video_flow.executor import render_preview
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('预览测试',2,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'测试剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'开场','start':0,'end':2})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜一','engine_id':'S001'})
            s.add_shot(pid,seg,{'position':2,'title':'镜二','engine_id':'S002'})
            version=to_video(s,pid,seg)
            s.review(pid,seg,'视频','uninspected','动态和声音待检查',shot,version,v)
            with self.assertRaises(Conflict): s.set_stage(pid,seg,'剪辑',version)
            prod=prepare(s.get(pid))
            # Purely local synthetic footage; no provider or image API is invoked.
            shots=[{'id':'S001','seconds':1,'dialogue':[],'edit':{'in':0,'out':1}},
                   {'id':'S002','seconds':1,'dialogue':[],'edit':{'in':0,'out':1}}]
            (prod/'shots.json').write_text(json.dumps({'shots':shots}),encoding='utf-8')
            job=s.start_job(pid,{'kind':'edit','request_key':'render-test'})
            render_preview(s,pid,job)
            p=s.get(pid); record=next(x for x in p['jobs'] if x['id']==job)
            self.assertEqual(record['state'],'completed',record['detail'])
            asset=next(x for x in p['assets'] if x['kind']=='preview')
            self.assertTrue((Path(p['path'])/asset['path']).is_file())
            manifest=json.loads((Path(p['path'])/asset['path']).with_suffix('.json').read_text())
            self.assertEqual([clip['shot'] for clip in manifest['clips']],['S001','S002'])
            self.assertEqual(asset['review'],'uninspected');self.assertIn('素材缺失',asset['issues'])
            self.assertTrue(any(e['kind']=='preview_ready' and e['state']=='pending' for e in p['events']))

class ManualRetryTests(unittest.TestCase):
    def test_retry_planner_distinguishes_rejection_from_accepted_failure(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from video_flow.executor import retry, retry_plan
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('重试测试',10,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜头','engine_id':'S001'})
            production=Path(p['path'])/'production';production.mkdir()
            (production/'shots.json').write_text('{"shots":[{"id":"S001"}]}');to_video(s,pid,seg,strict=True)
            job=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'one'})
            s.begin_video_submission(pid,job,require_storyboard=False);s.video_receipt(pid,job,'failed',detail='本地预审失败')
            body={'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image':{'url':'redacted'}}
            with patch('video_flow.executor.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(body),stderr='')):
                plan=retry_plan(s,pid,job);self.assertEqual(plan['kind'],'video');self.assertEqual(plan['pricing']['amount'],'0.11')
                second=retry(s,pid,job,'two',expected_plan=plan['plan_id']);s.begin_video_submission(pid,second,require_storyboard=False);s.video_receipt(pid,second,'submitted','T1','remote')
                s.update_job(pid,second,'failed',detail='供应商报告失败')
                (production/'tasks.json').write_text('{"takes":[{"id":"T1","shot_id":"S001","status":"failed"}]}')
                plan=retry_plan(s,pid,second);self.assertEqual(plan['kind'],'video_retake')
                self.assertEqual(retry_plan(s,pid,job)['kind'],'video_retake')
                third=retry(s,pid,second,'three',expected_plan=plan['plan_id'])
                self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==third)['cost'],'0.11')

    def test_retry_of_unaccepted_request_with_imported_video_is_retake(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import patch
        from video_flow.executor import retry, retry_plan
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('导入视频重试',10,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜头','engine_id':'S001'})
            production=Path(p['path'])/'production';production.mkdir()
            (production/'shots.json').write_text('{"shots":[{"id":"S001"}]}');to_video(s,pid,seg,strict=True)
            job=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'one'})
            s.begin_video_submission(pid,job,require_storyboard=False);s.video_receipt(pid,job,'failed',detail='本地预审失败')
            (Path(p['path'])/'assets'/'imported.mp4').write_bytes(b'fixture')
            s.add_asset(pid,{'kind':'video','path':'assets/imported.mp4','segment_id':seg,'shot_id':shot,'segment_version':1,'script_id':v})
            body={'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image':{'url':'redacted'}}
            (production/'tasks.json').write_text('{"takes":[]}')
            with patch('video_flow.payment._decodable',return_value=True), patch('video_flow.executor.subprocess.run',return_value=SimpleNamespace(returncode=0,stdout=json.dumps(body),stderr='')):
                self.assertEqual(retry_plan(s,pid,job)['kind'],'video_retake')
                new=retry(s,pid,job,'two',expected_plan=retry_plan(s,pid,job)['plan_id'])
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==new)['cost'],'0.11')

class VideoContinuationTests(unittest.TestCase):
    def test_video_receipt_redacts_known_credentials_before_persisting(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('回执脱敏',5,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(s,pid,seg)
            job=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'video'})
            s.begin_video_submission(pid,job,require_storyboard=False)
            secret='test-only-video-key-12345'
            with patch('video_flow.worker.redaction_environment',return_value={'XAI_API_KEY':secret}):
                s.video_receipt(pid,job,'failed',detail='模拟供应商错误 '+secret)
            stored=next(j for j in s.get(pid)['jobs'] if j['id']==job)
            self.assertNotIn(secret,stored['detail']);self.assertIn('[已隐藏]',stored['detail'])
            self.assertNotIn(secret,(Path(p['path'])/'项目状态.md').read_text())

    def test_monitor_message_preserves_terminal_result_and_video_state(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('查询提示',5,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'});to_video(s,pid,seg)
            job=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'v'})
            s.begin_video_submission(pid,job,require_storyboard=False);s.video_receipt(pid,job,'submitted','T1','remote')
            s.note_video_monitor(pid,job,'查询暂时失败')
            row=next(j for j in s.get(pid)['jobs'] if j['id']==job)
            self.assertEqual((row['state'],row['detail']),('submitted','查询暂时失败'))
            s.update_job(pid,job,'completed',detail='结果已下载')
            s.note_video_monitor(pid,job,'过期的查询失败提示')
            row=next(j for j in s.get(pid)['jobs'] if j['id']==job)
            self.assertEqual((row['state'],row['detail']),('completed','结果已下载'))

    def test_video_result_queues_local_codex_once_without_bot_notification(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('接续测试',10,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜头','engine_id':'S001'});to_video(s,pid,seg)
            job=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'v'})
            s.begin_video_submission(pid,job,require_storyboard=False);s.video_receipt(pid,job,'submitted','T1','remote')
            s.update_job(pid,job,'completed',detail='已下载，待检查')
            s.update_job(pid,job,'completed',detail='已下载，待检查')
            p=s.get(pid);events=[e for e in p['events'] if e['kind']=='video_result']
            self.assertEqual(len(events),1);self.assertEqual(events[0]['state'],'pending')
            work=s.claim_rollback(pid);self.assertIsNotNone(work);self.assertIsNone(s.claim_rollback(pid))
            self.assertTrue(next(j for j in s.get(pid)['jobs'] if j['id']==work['job_id'])['request_key'].startswith('local:'))

class BudgetSyncTests(unittest.TestCase):
    @confirmed_reservations
    def test_budget_change_blocks_retake_until_engine_setting_is_synchronized(self):
        import json
        from video_flow.engine import prepare
        from video_flow.synchronize import sync_budgets
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('预算变更',10,'9:16',1);pid=p['id'];v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5});shot=s.add_shot(pid,seg,{'position':1,'title':'镜头','engine_id':'S001'});to_video(s,pid,seg)
            prod=prepare(s.get(pid));s.set_budget(pid,2)
            job=s.start_job(pid,{'kind':'video_retake','segment_id':seg,'shot_id':shot,'issue_key':'eyes','request_key':'budget-sync',
                                  'model':'grok-imagine-video-1.5-lite','resolution':'480p','duration':5,'image_count':1})
            with self.assertRaisesRegex(Conflict,'预算尚未同步'):s.begin_video_submission(pid,job,require_storyboard=False)
            sync_budgets(s,pid)
            self.assertEqual(json.loads((prod/'project.json').read_text())['auto_flow']['retake_budget_usd'],'2')
            self.assertEqual(s.begin_video_submission(pid,job,require_storyboard=False)['engine_id'],'S001')
