import hashlib
import json
import subprocess
import tempfile
import unittest
from offline_video_transport import current_permit, isolated_authorization
from pathlib import Path
from unittest.mock import patch

from video_flow.engine import ENGINE, prepare
from video_flow.executor import preview_media_snapshot, render_preview, skipped_newer_take_issues, failed_video_issues, waiting_video_issues, preview_timeline_issues, preview_silent_dialogue_issues
from video_flow.store import Store


class PreviewSelectionTests(unittest.TestCase):
    def test_blocked_early_segment_automatically_schedules_preview_with_existing_video(self):
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('阻断先预览',2,'9:16',1);pid=p['id']
            script=s.save_draft(pid,'测试');s.confirm_script(pid,script,'confirm')
            codex=s.claim_event(pid,'confirm')['job_id']
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':2})
            shot=s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            prod=prepare(s.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native');(prod/'project.json').write_text(json.dumps(config))
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':2,'dialogue':[],
                'edit':{'in':0,'out':2}}]}))
            video=prod/'videos'/'old.mp4'
            subprocess.run([str(ffmpeg),'-v','error','-y','-f','lavfi','-i','color=red:s=160x284:r=24:d=2',
                '-c:v','libx264','-pix_fmt','yuv420p',str(video)],check=True,capture_output=True)
            take={'id':'old-take','shot_id':'S001','status':'downloaded','fingerprint':'fixture',
                  'file':'videos/old.mp4','sha256':hashlib.sha256(video.read_bytes()).hexdigest()}
            (prod/'tasks.json').write_text(json.dumps({'takes':[take]}))
            s.review(pid,seg,'分镜','pass','旧分镜文本已检查',version=1,script_id=script)
            s.set_stage(pid,seg,'首帧',1)
            old=s.add_asset(pid,{'kind':'video','path':str(video.relative_to(Path(p['path']))),'segment_id':seg,
                             'shot_id':shot,'segment_version':2,'script_id':script})
            s.rollback(pid,seg,'分镜',2,note='调整动作')
            with s.connect(Path(p['path']),True) as db:
                db.execute("UPDATE events SET state='completed' WHERE kind='rollback_requested'")
            s.review(pid,seg,'分镜','fail','动作衔接有阻断',version=3,script_id=script)
            s.update_job(pid,codex,'completed')
            event=s.events(pid,'local_continuation','pending')[0]
            self.assertEqual(json.loads(event['payload'])['reason'],'阻断期间制作预览')
            claim=s.claim_rollback(pid)
            with patch.dict('os.environ',{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}):
                render_preview(s,pid,claim['job_id'],claim['edit'])
            state=s.get(pid);preview=next(a for a in state['assets'] if a['kind']=='preview' and a['state']=='candidate')
            clips=json.loads((Path(p['path'])/preview['path']).with_suffix('.json').read_text())['clips']
            self.assertEqual(clips[0]['take'],'old-take');self.assertEqual(preview['issues'].count('动作衔接有阻断'),1)
            self.assertEqual(preview['review'],'uninspected')
            self.assertEqual(next(x for x in state['segments'] if x['id']==seg)['status'],'blocked')
            self.assertEqual(next(x for x in state['assets'] if x['id']==old)['state'],'needs_review')

    def test_waiting_video_continuation_can_render_real_placeholder_preview(self):
        """The continuation goes straight to the real local editor."""
        from test_store import to_video
        if not (ENGINE/'.venv/bin/ffmpeg').is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('等待视频预览',2,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'隔离测试');store.confirm_script(pid,script,'confirm')
            codex=store.claim_event(pid,'confirm')['job_id']
            seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':2})
            shot=store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native')
            (prod/'project.json').write_text(json.dumps(config))
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':2,'dialogue':[],
                'edit':{'in':0,'out':2}}]}))
            to_video(store,pid,seg)
            video=store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'in-flight'})
            store.update_job(pid,video,'submitted');store.update_job(pid,codex,'completed')
            continuation=store.claim_rollback(pid);self.assertIsNotNone(continuation)
            self.assertEqual(json.loads(store.event_by_id(pid,continuation['event_id'])['payload'])['reason'],'视频等待期间制作预览')
            edit=continuation['job_id']
            with patch.dict('os.environ',{'VIDEO_FLOW_ENABLE_AUTOMATION':'1'}):
                render_preview(store,pid,edit,continuation['edit'])
            state=store.get(pid);self.assertEqual(next(j['state'] for j in state['jobs'] if j['id']==edit),'completed')
            asset=next(a for a in state['assets'] if a['kind']=='preview' and a['state']=='candidate')
            manifest=json.loads((Path(p['path'])/asset['path']).with_suffix('.json').read_text())
            self.assertEqual(manifest['clips'][0]['placeholder_kind'],'missing')
            self.assertIn('视频任务仍在处理',asset['issues'])
            self.assertEqual(next(j['state'] for j in state['jobs'] if j['id']==video),'submitted')
            self.assertFalse(any(json.loads(e['payload']).get('reason')=='视频等待期间制作预览'
                                 for e in store.events(pid,'local_continuation','pending')))

    def test_waiting_video_issues_distinguishes_current_and_old_versions(self):
        project={'segments':[{'id':'s','version':2,'script_id':'v'}],
                 'shots':[{'id':'h','engine_id':'S001','segment_id':'s'}],
                 'jobs':[{'kind':'video','shot_id':'h','state':'unknown','segment_version':1,'script_id':'old'},
                         {'kind':'video','shot_id':'h','state':'queued','segment_version':2,'script_id':'v'},
                         {'kind':'video','shot_id':None,'state':'running','segment_version':2,'script_id':'v'}]}
        issues=waiting_video_issues(project,[{'shot':'S001','take':'current'},{'shot':'unmapped'}],[])
        self.assertEqual(len(issues),2)
        self.assertIn('视频任务等待提交',issues[0]);self.assertNotIn('旧版本',issues[0])
        self.assertIn('旧版本视频任务状态待核实',issues[1]);self.assertIn('预览使用已有视频',issues[1])
        existing=['S001：较新视频仍在处理或状态待核实，预览沿用上一版']
        self.assertTrue(any('视频任务等待提交' in issue for issue in waiting_video_issues(project,[{'shot':'S001','take':'current'}],existing)))
    def test_failed_job_without_engine_take_is_explained_when_using_previous_video(self):
        project={'segments':[{'id':'s','version':2,'script_id':'v'}],
                 'shots':[{'id':'h','engine_id':'S001','segment_id':'s'}],
                 'jobs':[{'kind':'video_retake','shot_id':'h','state':'failed','segment_version':2,'script_id':'v',
                          'engine_take':None,'detail':'首帧校验失败，未提交'},
                         {'kind':'video','shot_id':'h','state':'completed','segment_version':1,'script_id':'old',
                          'engine_take':'prior'}]}
        clip={'shot':'S001','take':'prior'}
        issues=failed_video_issues(project,[clip],[])
        self.assertEqual(len(issues),1);self.assertIn('首帧校验失败',issues[0]);self.assertIn('预览使用已有视频',issues[0])
        # A later successful selected take supersedes the older failed job.
        newer={'kind':'video_retake','shot_id':'h','state':'completed','segment_version':2,'script_id':'v','engine_take':'new'}
        self.assertEqual(failed_video_issues({**project,'jobs':[newer,*project['jobs']]},[{'shot':'S001','take':'new'}],[]),[])
        self.assertEqual(failed_video_issues(project,[clip],['S001：较新视频生成失败或被拒绝，预览沿用上一版']),[])
        project['jobs'][0]['segment_version']=1
        self.assertEqual(failed_video_issues(project,[clip],[]),[])

    def test_confirm_to_simulated_video_receipt_and_real_preview_in_one_project(self):
        """Offline state/engine integration; the provider and Codex are simulated."""
        from types import SimpleNamespace
        from test_store import to_video
        from video_flow.executor import submit, poll
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('完整模拟',2,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'测试剧本')
            self.assertFalse(store.pending_handoffs())
            store.confirm_script(pid,script,'confirm')
            claim=store.claim_event(pid,'confirm')
            store.update_job(pid,claim['job_id'],'completed',detail='模拟 Codex 创建分镜')
            seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':2})
            shot=store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native')
            (prod/'project.json').write_text(json.dumps(config))
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':2,'dialogue':[],
                'edit':{'in':0,'out':2}}]}))
            fixture=prod/'videos'/'local-fixture.mp4'
            subprocess.run([str(ffmpeg),'-v','error','-y','-f','lavfi','-i','color=blue:s=160x284:r=24:d=2',
                '-c:v','libx264','-pix_fmt','yuv420p',str(fixture)],check=True,capture_output=True)
            tasks=prod/'tasks.json';tasks.write_text('{"takes":[]}')
            to_video(store,pid,seg,strict=True)
            job=store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'simulated-video'})
            calls=[]
            real_run=subprocess.run
            submitted={}
            def fake_engine(cmd,**kwargs):
                if '-progress' in cmd:return real_run(cmd,**kwargs)
                action={'video_flow.poll_remote':'poll','video_flow.download_remote':'download'}.get(cmd[2],cmd[2]);calls.append(action)
                from offline_video_transport import fake_plan, fake_receipt
                if action=='plan':
                    return SimpleNamespace(returncode=0,stdout=fake_plan(p['video_model'],p['video_resolution']),stderr='')
                take={'id':'local-take','shot_id':'S001','remote_id':'local-only','status':'submitted'}
                if action=='submit':
                    submitted.update(fake_receipt(prod))
                    manifest=current_permit(prod)['authorization']
                    (prod/'charges.json').write_text(json.dumps({'entries':[dict(id=take['id'],kind='video',
                        managed_job_id=submitted['managed_job_id'],request_sha256=submitted['request_sha256'],
                        reserved_usd=manifest['max_amount'],auto_retake=False,state='reserved')]}))
                take.update(submitted)
                if action=='poll':take['status']='remote_succeeded'
                if action=='download':
                    take.update(status='downloaded',file='videos/local-fixture.mp4',
                                sha256=hashlib.sha256(fixture.read_bytes()).hexdigest())
                tasks.write_text(json.dumps({'takes':[take]}))
                return SimpleNamespace(returncode=0,stdout='',stderr='')
            from offline_video_transport import owned_service
            with owned_service(store), isolated_authorization(store), patch.object(store,'first_frame_problem',return_value=''), \
                 patch('video_flow.executor.subprocess.run',side_effect=fake_engine):
                submit(store,pid,job);poll(store,pid,job)
            self.assertEqual(calls,['plan','submit','poll','download'])
            self.assertEqual(next(j for j in store.get(pid)['jobs'] if j['id']==job)['state'],'completed')
            edit=store.start_job(pid,{'kind':'edit','request_key':'local-preview'})
            render_preview(store,pid,edit)
            state=store.get(pid)
            self.assertEqual(next(j for j in state['jobs'] if j['id']==edit)['state'],'completed')
            asset=next(a for a in state['assets'] if a['kind']=='preview')
            manifest=json.loads((Path(p['path'])/asset['path']).with_suffix('.json').read_text())
            self.assertEqual([(c['shot'],c['take']) for c in manifest['clips']],[('S001','local-take')])
            self.assertEqual(asset['review'],'uninspected')

    def test_wrong_export_manifest_order_is_saved_as_history_without_notice(self):
        if not (ENGINE/'.venv/bin/ffmpeg').is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('输出顺序核对',4,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'测试');store.confirm_script(pid,script,'confirm')
            segment=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':4})
            for index in (1,2):
                store.add_shot(pid,segment,{'position':index,'title':f'镜头{index}','engine_id':f'S00{index}'})
            prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native');(prod/'project.json').write_text(json.dumps(config))
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':f'S00{i}','seconds':2,'dialogue':[],
                'edit':{'in':0,'out':2}} for i in (1,2)]}))
            real_run=subprocess.run
            def corrupt_manifest(*args,**kwargs):
                result=real_run(*args,**kwargs)
                if result.returncode==0:
                    file=next((prod/'outputs').glob('preview-*.json'));data=json.loads(file.read_text())
                    data['clips'].reverse();file.write_text(json.dumps(data))
                    # Model a renderer that *returned* the wrong order. A change
                    # after its receipt is a different failure and is never indexed.
                    from video_flow.preview_runner import record_exit
                    record_exit(job,prod,Path(p['path'])/'drafts',0)
                return result
            job=store.start_job(pid,{'kind':'edit','request_key':'bad-manifest'})
            with patch('video_flow.executor.subprocess.run',side_effect=corrupt_manifest):render_preview(store,pid,job)
            state=store.get(pid);asset=next(a for a in state['assets'] if a['kind']=='preview')
            self.assertEqual(asset['state'],'historical');self.assertEqual(asset['review'],'uninspected')
            self.assertIn('剪辑清单与看板镜头顺序不一致',asset['issues'])
            self.assertTrue((Path(p['path'])/asset['path']).is_file())
            self.assertFalse(store.events(pid,'preview_ready','pending'))
            self.assertTrue(store.events(pid,'preview_stale'))
            self.assertEqual(next(j for j in state['jobs'] if j['id']==job)['state'],'failed')
            failure=store.events(pid,'preview_failed','pending')
            self.assertEqual(len(failure),1);self.assertIn('镜头顺序不一致',json.loads(failure[0]['payload'])['reason'])
            self.assertEqual(json.loads(failure[0]['payload'])['asset_id'],asset['id'])
            claim=store.claim_rollback(pid);self.assertEqual(claim['event_id'],failure[0]['id'])
            import os
            from video_flow.worker import start
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
                 patch('video_flow.engine.prepare',return_value=prod), \
                 patch('video_flow.engine.environment',return_value={}), \
                 patch('video_flow.worker.subprocess.Popen',side_effect=OSError('no launch')):
                start(store,pid,claim['job_id'])
            spec=json.loads((Path(p['path'])/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
            self.assertIn(asset['id'],spec['prompt']);self.assertIn('镜头顺序不一致',spec['prompt'])

    def test_planned_dialogue_silence_is_flagged_without_claiming_speech_quality(self):
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            audio=Path(root)/'audio.wav'
            subprocess.run([str(ffmpeg),'-v','error','-y','-f','lavfi','-i','sine=frequency=440:duration=4',
                            '-af',"volume=0:enable='lt(t,2)'",str(audio)],check=True,capture_output=True)
            shots=[{'id':'S001','dialogue':[{'at':.2,'until':1.8}]},
                   {'id':'S002','dialogue':[{'at':.2,'until':1.8}]}]
            clips=[{'shot':'S001','duration':2},{'shot':'S002','duration':2}]
            issues=preview_silent_dialogue_issues(audio,shots,clips,ffmpeg)
            self.assertEqual(issues,['S001：对白规划区间近乎静音，需试听核对'])
            self.assertEqual(preview_silent_dialogue_issues(Path(root)/'missing.wav',shots,clips,ffmpeg),
                             ['对白音量检查未完成，需试听核对'])
            no_window=[{'id':'S001','dialogue':[{'text':'没有时间窗口'}]},
                       {'id':'S002','dialogue':[{'at':.2,'until':1.8}]}]
            self.assertEqual(preview_silent_dialogue_issues(audio,no_window,clips,ffmpeg),
                             ['S001：对白缺少可用时间窗口，静音检查未覆盖'])
            self.assertEqual(preview_silent_dialogue_issues(audio,[{'id':'S001','dialogue':[{'text':'短句'}]}],
                                                            [{'shot':'S001','duration':2}],ffmpeg),
                             ['S001：对白缺少可用时间窗口，静音检查未覆盖'])
            trimmed=preview_silent_dialogue_issues(audio,[{'id':'S001','dialogue':[{'at':.2,'until':1.8}]}],
                                                    [{'shot':'S001','in':1,'duration':2}],ffmpeg)
            self.assertIn('S001：镜头已裁切，对白规划时间需重新核对',trimmed)
            self.assertIn('S001：对白规划区间近乎静音，需试听核对',trimmed)
            shortened=preview_silent_dialogue_issues(audio,[{'id':'S001','seconds':3,'dialogue':[{'at':.2,'until':1.8}]}],
                                                      [{'shot':'S001','in':0,'duration':2}],ffmpeg)
            self.assertIn('S001：镜头已裁切，对白规划时间需重新核对',shortened)

    def test_silence_windows_follow_trimmed_source_timestamps(self):
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            audio=Path(root)/'trimmed.wav'
            subprocess.run([str(ffmpeg),'-v','error','-y','-f','lavfi','-i','sine=frequency=440:duration=2',
                            '-af',"volume=0:enable='lt(t,1)'",str(audio)],check=True,capture_output=True)
            clip=[{'shot':'S001','in':1,'duration':2}]
            issues=preview_silent_dialogue_issues(audio,[{'id':'S001','seconds':3,'dialogue':[{'at':1.2,'until':1.8}]}],clip,ffmpeg)
            self.assertIn('S001：对白规划区间近乎静音，需试听核对',issues)
            outside=preview_silent_dialogue_issues(audio,[{'id':'S001','seconds':3,'dialogue':[{'at':.2,'until':.8}]}],clip,ffmpeg)
            self.assertIn('S001：对白规划区间被裁切，需试听核对',outside)
            self.assertIn('S001：对白缺少可用时间窗口，静音检查未覆盖',outside)
            self.assertNotIn('S001：对白规划区间近乎静音，需试听核对',outside)

    def test_trimmed_dialogue_warning_reaches_preview_and_followup(self):
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('裁切对白预览',2,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'测试');store.confirm_script(pid,script,'confirm')
            segment=store.add_segment(pid,{'position':1,'title':'一段','start':0,'end':2})
            store.add_shot(pid,segment,{'position':1,'title':'一镜','engine_id':'S001'})
            prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native');(prod/'project.json').write_text(json.dumps(config))
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':3,
                'dialogue':[{'text':'测试对白','at':1.2,'until':1.8}],'edit':{'in':1,'out':3}}]}))
            video=prod/'videos'/'trimmed.mp4'
            subprocess.run([str(ffmpeg),'-v','error','-y','-f','lavfi','-i','color=blue:s=160x284:r=24:d=3',
                '-f','lavfi','-i','sine=frequency=440:duration=3','-af',"volume=0:enable='lt(t,2)'",
                '-c:v','libx264','-pix_fmt','yuv420p','-c:a','aac','-shortest',str(video)],check=True,capture_output=True)
            (prod/'tasks.json').write_text(json.dumps({'takes':[{'id':'old','shot_id':'S001','status':'downloaded',
                'fingerprint':'old','file':'videos/trimmed.mp4','sha256':hashlib.sha256(video.read_bytes()).hexdigest()}]}))
            job=store.start_job(pid,{'kind':'edit','request_key':'trimmed-preview'});render_preview(store,pid,job)
            state=store.get(pid);self.assertEqual(next(j for j in state['jobs'] if j['id']==job)['state'],'completed')
            asset=next(a for a in state['assets'] if a['kind']=='preview')
            self.assertIn('S001：对白规划区间近乎静音，需试听核对',asset['issues'])
            self.assertEqual(asset['review'],'uninspected')
            events=[e for e in store.events(pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='预览对白需核对']
            self.assertEqual(len(events),1)
            self.assertEqual(json.loads(events[0]['payload'])['preview_asset_id'],asset['id'])

    def test_preview_reports_failed_unsubmitted_job_and_uses_previous_video(self):
        from test_store import to_video
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('失败后沿用旧版',2,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'测试');store.confirm_script(pid,script,'confirm')
            segment=store.add_segment(pid,{'position':1,'title':'一段','start':0,'end':2})
            shot=store.add_shot(pid,segment,{'position':1,'title':'一镜','engine_id':'S001'})
            prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native');(prod/'project.json').write_text(json.dumps(config))
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':2,'dialogue':[],'edit':{'in':0,'out':2}}]}))
            video=prod/'videos'/'old.mp4'
            subprocess.run([str(ffmpeg),'-v','error','-y','-f','lavfi','-i','color=blue:s=160x284:r=24:d=2',
                            '-c:v','libx264','-pix_fmt','yuv420p',str(video)],check=True,capture_output=True)
            (prod/'tasks.json').write_text(json.dumps({'takes':[{'id':'old','shot_id':'S001','status':'downloaded',
                'file':'videos/old.mp4','sha256':hashlib.sha256(video.read_bytes()).hexdigest()}]}))
            to_video(store,pid,segment)
            failed=store.start_job(pid,{'kind':'video','segment_id':segment,'shot_id':shot,'request_key':'failed-before-engine'})
            store.update_job(pid,failed,'failed',detail='首帧校验失败，未提交')
            edit=store.start_job(pid,{'kind':'edit','request_key':'fallback-preview'});render_preview(store,pid,edit)
            state=store.get(pid);self.assertEqual(next(j for j in state['jobs'] if j['id']==edit)['state'],'completed')
            asset=next(a for a in state['assets'] if a['kind']=='preview')
            clips=json.loads((Path(p['path'])/asset['path']).with_suffix('.json').read_text())['clips']
            self.assertEqual(clips[0]['take'],'old');self.assertIn('首帧校验失败，未提交',asset['issues'])
            self.assertIn('预览使用已有视频',asset['issues']);self.assertEqual(asset['review'],'uninspected')
            self.assertEqual(sum(j['kind'] in ('video','video_retake') for j in state['jobs']),1)

    def test_short_historical_video_is_padded_and_reported_in_preview(self):
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('短素材预览',3,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'测试');store.confirm_script(pid,script,'confirm')
            segment=store.add_segment(pid,{'position':1,'title':'一段','start':0,'end':3})
            store.add_shot(pid,segment,{'position':1,'title':'一镜','engine_id':'S001'})
            prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native');(prod/'project.json').write_text(json.dumps(config))
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':3,
                'dialogue':[{'text':'测试对白','at':.2,'until':2.8}],'edit':{'in':0,'out':3}}]}))
            video=prod/'videos'/'short.mp4'
            subprocess.run([str(ffmpeg),'-v','error','-y','-f','lavfi','-i','color=blue:s=160x284:r=24:d=1',
                            '-c:v','libx264','-pix_fmt','yuv420p',str(video)],check=True,capture_output=True)
            (prod/'tasks.json').write_text(json.dumps({'takes':[{'id':'old','shot_id':'S001','status':'downloaded',
                'fingerprint':'old','file':'videos/short.mp4','sha256':hashlib.sha256(video.read_bytes()).hexdigest()}]}))
            job=store.start_job(pid,{'kind':'edit','request_key':'short-preview'});render_preview(store,pid,job)
            state=store.get(pid);self.assertEqual(next(j for j in state['jobs'] if j['id']==job)['state'],'completed')
            asset=next(a for a in state['assets'] if a['kind']=='preview')
            self.assertIn('S001：',asset['issues']);self.assertIn('视频短于计划，预览以末帧占位补足',asset['issues'])
            # Silence added by the renderer is not the missing original dialogue.
            self.assertIn('对白镜头没有原声音轨',asset['issues'])
            self.assertIn('S001：对白缺少可用时间窗口，静音检查未覆盖',asset['issues'])
            self.assertNotIn('对白规划区间近乎静音',asset['issues'])
            self.assertEqual(asset['review'],'uninspected')
            manifest=json.loads((Path(p['path'])/asset['path']).with_suffix('.json').read_text())
            self.assertEqual(manifest['clips'][0]['take'],'old');self.assertAlmostEqual(manifest['timeline_duration'],3,delta=.1)
            events=[e for e in store.events(pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='预览对白需核对']
            self.assertEqual(len(events),1);self.assertEqual(json.loads(events[0]['payload'])['preview_asset_id'],asset['id'])
            self.assertIn('预览对白问题待核对',(Path(p['path'])/'项目状态.md').read_text())
            another=store.start_job(pid,{'kind':'edit','request_key':'same-silent-preview'});render_preview(store,pid,another)
            events2=[e for e in store.events(pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='预览对白需核对']
            self.assertEqual([e['id'] for e in events2],[events[0]['id']])
            current_preview=next(a for a in store.get(pid)['assets'] if a['kind']=='preview' and a['id']!=asset['id'])
            self.assertEqual(json.loads(events2[0]['payload'])['preview_asset_id'],current_preview['id'])
            claim=store.claim_rollback(pid);self.assertEqual(claim['event_id'],events[0]['id'])
            import os
            from video_flow.worker import start
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'1'}), \
                 patch('video_flow.engine.prepare',return_value=prod), \
                 patch('video_flow.engine.environment',return_value={}), \
                 patch('video_flow.worker.subprocess.Popen',side_effect=OSError('no launch')):
                start(store,pid,claim['job_id'])
            spec=json.loads((Path(p['path'])/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
            self.assertIn('对白规划区间近乎静音',spec['prompt']);self.assertIn(current_preview['id'],spec['prompt'])
            self.assertIn('不得编造真实时间戳',spec['prompt'])
            self.assertIn('不得声称已试听',spec['prompt'])
            self.assertFalse(any(j['kind'] in ('video','video_retake') for j in store.get(pid)['jobs']))

    def test_preview_reports_video_changed_after_entering_edit(self):
        from test_store import to_video
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('剪辑后文件变化',2,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'测试剧本');store.confirm_script(pid,script,'confirm')
            seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':2})
            shot=store.add_shot(pid,seg,{'position':1,'title':'镜头','engine_id':'S001'})
            prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native');(prod/'project.json').write_text(json.dumps(config))
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':2,'dialogue':[],'edit':{'in':0,'out':2}}]}))
            video=prod/'videos'/'fixture.mp4'
            def make(color):
                subprocess.run([str(ffmpeg),'-v','error','-y','-f','lavfi','-i',f'color={color}:s=160x284:r=24:d=2',
                                '-c:v','libx264','-pix_fmt','yuv420p',str(video)],check=True,capture_output=True)
                take={'id':'fixture','shot_id':'S001','status':'downloaded','fingerprint':'fixture',
                      'file':'videos/fixture.mp4','sha256':hashlib.sha256(video.read_bytes()).hexdigest()}
                (prod/'tasks.json').write_text(json.dumps({'takes':[take]}))
            make('red');version=to_video(store,pid,seg)
            store.add_asset(pid,{'kind':'video','path':str(video.relative_to(Path(p['path']))),'segment_id':seg,
                                 'shot_id':shot,'segment_version':version,'script_id':script})
            store.review(pid,seg,'视频','pass','测试：逐镜已检查',shot,version,script)
            store.review(pid,seg,'视频','pass','测试：段落已检查',version=version,script_id=script)
            store.set_stage(pid,seg,'剪辑',version)
            self.assertEqual(store.video_review_integrity_issues(pid),[])
            make('blue')
            job=store.start_job(pid,{'kind':'edit','request_key':'changed-preview'});render_preview(store,pid,job)
            state=store.get(pid);preview=next(a for a in state['assets'] if a['kind']=='preview')
            self.assertIn('S001：视频文件或候选在审查后变化',preview['issues'])
            self.assertEqual(preview['review'],'uninspected')
            review_events=[e for e in store.events(pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='视频审查需复核']
            self.assertEqual(len(review_events),1)
            self.assertEqual(json.loads(review_events[0]['payload'])['preview_asset_id'],preview['id'])
            notice=store.events(pid,'preview_ready','pending')[0]['id']
            self.assertTrue(store.begin_handoff_delivery(pid,notice))
            store.handoff_state(pid,notice,'accepted')
            again=store.start_job(pid,{'kind':'edit','request_key':'same-review-issue'});render_preview(store,pid,again)
            state=store.get(pid);latest=next(a for a in state['assets'] if a['kind']=='preview' and a['id']!=preview['id'])
            review_events2=[e for e in store.events(pid,'local_continuation','pending') if json.loads(e['payload']).get('reason')=='视频审查需复核']
            self.assertEqual([e['id'] for e in review_events2],[review_events[0]['id']])
            self.assertEqual(json.loads(review_events2[0]['payload'])['preview_asset_id'],latest['id'])
            store.set_paused(pid,True);self.assertIsNone(store.claim_rollback(pid));store.set_paused(pid,False)
            initial_claim=store.claim_rollback(pid);self.assertEqual(initial_claim['event_id'],review_events2[0]['id'])
            store.recover_after_restart()
            self.assertEqual(store.event_by_id(pid,initial_claim['event_id'])['state'],'pending')
            self.assertEqual(next(j for j in store.get(pid)['jobs'] if j['id']==initial_claim['job_id'])['state'],'cancelled')
            claim=store.claim_rollback(pid);self.assertEqual(claim['event_id'],initial_claim['event_id'])
            self.assertNotEqual(claim['job_id'],initial_claim['job_id'])
            import os
            from types import SimpleNamespace
            from video_flow.worker import start
            fake=Path(p['path'])/'fake-codex';fake.write_text('fixture')
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0','VIDEO_FLOW_CODEX':str(fake)}), \
                 patch('video_flow.engine.prepare',return_value=prod), \
                 patch('video_flow.worker.subprocess.Popen',return_value=SimpleNamespace(pid=12345)), \
                 patch('video_flow.worker.threading.Thread'):
                start(store,pid,claim['job_id'])
            spec=json.loads((Path(p['path'])/'drafts'/('codex-'+claim['job_id']+'.spec.json')).read_text())
            self.assertIn('视频文件或候选发生变化',spec['prompt'])
            self.assertIn(latest['id'],spec['prompt'])
            store.recover_after_restart()
            self.assertEqual(next(j for j in store.get(pid)['jobs'] if j['id']==claim['job_id'])['state'],'unknown')
            self.assertIsNone(store.claim_rollback(pid))
            later=store.start_job(pid,{'kind':'edit','request_key':'changed-during-render'})
            with patch.object(store,'video_review_integrity_snapshot',side_effect=[([],None),(['S001：审查状态变化'],'fingerprint')]):
                render_preview(store,pid,later)
            state=store.get(pid)
            newest=next(a for a in state['assets'] if a['kind']=='preview' and a['id'] not in (preview['id'],latest['id']))
            self.assertEqual(newest['state'],'historical')

    def test_preview_warns_if_sequential_cut_does_not_match_timeline(self):
        project={'duration':10,'segments':[{'position':1,'start':0,'end':4},
                                          {'position':2,'start':5,'end':8},
                                          {'position':3,'start':7,'end':10}]}
        issues=preview_timeline_issues(project,{'timeline_duration':9})
        self.assertTrue(any('拼接时长 9 秒' in x for x in issues))
        self.assertTrue(any('段落 2 前有时间空隙' in x for x in issues))
        self.assertTrue(any('段落 3 与前段时间重叠' in x for x in issues))
        self.assertFalse(preview_timeline_issues({'duration':10,'segments':[{'position':1,'start':0,'end':10}]},
                                                {'timeline_duration':10.02}))

    def test_missing_path_on_newer_download_is_visible_in_preview_issues(self):
        with tempfile.TemporaryDirectory() as root:
            production=Path(root)
            (production/'tasks.json').write_text(json.dumps({'takes':[
                {'id':'old','shot_id':'S001','status':'downloaded','file':'old.mp4'},
                {'id':'new','shot_id':'S001','status':'downloaded'}]}))
            issues=skipped_newer_take_issues(production,[{'shot':'S001','take':'old'}])
            self.assertEqual(len(issues),1)
            self.assertIn('较新视频文件缺失或校验失败',issues[0])
            self.assertIn('预览沿用上一版',issues[0])

    def test_two_segments_out_of_order_then_rollback_keep_cut_order_and_history(self):
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('多段回退剪辑',4,'9:16',1);pid=p['id']
            store.save_draft(pid,'讨论稿：第一段和第二段。')
            self.assertEqual(store.get(pid)['state'],'讨论')
            self.assertFalse(store.pending_handoffs())
            script=store.save_draft(pid,'第一段。第二段。')
            self.assertEqual(store.confirm_script(pid,script,'confirm'),'confirm')
            self.assertEqual(store.confirm_script(pid,script,'confirm'),'confirm')
            handoff=store.claim_event(pid,'confirm')
            from video_flow.store import Conflict
            with self.assertRaises(Conflict):store.claim_event(pid,'confirm')
            store.update_job(pid,handoff['job_id'],'cancelled',detail='隔离测试：不启动 Codex')
            a=store.add_segment(pid,{'position':1,'title':'第一段','start':0,'end':2})
            b=store.add_segment(pid,{'position':2,'title':'第二段','start':2,'end':4})
            sa=store.add_shot(pid,a,{'position':1,'title':'镜一','engine_id':'S001'})
            sb=store.add_shot(pid,b,{'position':1,'title':'镜二','engine_id':'S002'})
            prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native');(prod/'project.json').write_text(json.dumps(config))
            board=prod/'shots.json';board.write_text(json.dumps({'shots':[{'id':'S001','seconds':2,'action':'原动作','dialogue':[],'edit':{'in':0,'out':2}},
                {'id':'S002','seconds':2,'action':'结束','dialogue':[],'edit':{'in':0,'out':2}}]}))
            store.review(pid,a,'分镜','pass','合成测试：检查镜头顺序',version=1,script_id=script,require_engine=True)
            store.set_stage(pid,a,'首帧',1,require_engine=True)
            store.review(pid,b,'分镜','fail','第二段衔接仍需人工查看',version=1,script_id=script)
            takes=[]
            def add_take(name,shot_id,color,segment,shot,version):
                video=prod/'videos'/(name+'.mp4')
                subprocess.run([str(ffmpeg),'-v','error','-y','-f','lavfi','-i',f'color={color}:s=160x284:r=24:d=2',
                    '-c:v','libx264','-pix_fmt','yuv420p',str(video)],check=True,capture_output=True)
                takes.append({'id':name,'shot_id':shot_id,'status':'downloaded','fingerprint':'fixture',
                    'file':'videos/'+video.name,'sha256':hashlib.sha256(video.read_bytes()).hexdigest()})
                (prod/'tasks.json').write_text(json.dumps({'takes':takes}))
                return store.add_asset(pid,{'kind':'video','path':str(video.relative_to(Path(p['path']))),
                    'segment_id':segment,'shot_id':shot,'segment_version':version,'script_id':script})
            second_asset=add_take('second-first','S002','blue',b,sb,1)
            first_asset=add_take('first-later','S001','red',a,sa,2)
            job=store.start_job(pid,{'kind':'edit','request_key':'before'});render_preview(store,pid,job)
            before=store.get(pid);old_preview=next(x for x in before['assets'] if x['kind']=='preview')
            clips=json.loads((Path(p['path'])/old_preview['path']).with_suffix('.json').read_text())['clips']
            self.assertEqual([(x['shot'],x['take']) for x in clips],[('S001','first-later'),('S002','second-first')])
            store.rollback(pid,a,'分镜',2,note='修改第一镜动作')
            from video_flow.storyboard_write import apply
            apply(store,pid,a,3,script,hashlib.sha256(board.read_bytes()).hexdigest(),
                  {'S001':{'action':'修订动作'}},'隔离测试修改','change-first')
            replacement=add_take('first-new','S001','green',a,sa,3)
            job2=store.start_job(pid,{'kind':'edit','request_key':'after'});render_preview(store,pid,job2)
            after=store.get(pid);assets={x['id']:x for x in after['assets']}
            preview=next(x for x in after['assets'] if x['kind']=='preview' and x['state']!='historical')
            clips=json.loads((Path(p['path'])/preview['path']).with_suffix('.json').read_text())['clips']
            self.assertEqual([(x['shot'],x['take']) for x in clips],[('S001','first-new'),('S002','second-first')])
            self.assertEqual(assets[old_preview['id']]['state'],'historical')
            self.assertEqual(assets[first_asset]['state'],'needs_review')
            self.assertEqual(assets[second_asset]['state'],'candidate')
            self.assertEqual(assets[replacement]['segment_version'],3)
            self.assertIn('第二段衔接仍需人工查看',preview['issues'])
            self.assertEqual(preview['review'],'uninspected')
            Store(root).recover_after_restart()
            restored=store.get(pid)
            self.assertEqual([x['engine_id'] for x in restored['shots']],['S001','S002'])
            self.assertEqual(next(x for x in restored['assets'] if x['id']==old_preview['id'])['state'],'historical')
            self.assertEqual(next(x for x in restored['assets'] if x['id']==replacement)['segment_version'],3)
            self.assertFalse(any(j['kind'] in ('video','video_retake') for j in restored['jobs']))

    def test_video_queued_during_render_is_reported_on_preview(self):
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('剪辑期间新任务',2,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'测试');store.confirm_script(pid,script,'confirm')
            seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':2})
            shot=store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native')
            (prod/'project.json').write_text(json.dumps(config))
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':2,'dialogue':[],
                'edit':{'in':0,'out':2}}]}))
            real_run=subprocess.run
            def run_and_queue(*args,**kwargs):
                result=real_run(*args,**kwargs)
                store.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':shot,'request_key':'late-video'})
                return result
            job=store.start_job(pid,{'kind':'edit','request_key':'preview'})
            with patch('video_flow.executor.subprocess.run',side_effect=run_and_queue):
                render_preview(store,pid,job)
            state=store.get(pid);asset=next(a for a in state['assets'] if a['kind']=='preview')
            self.assertEqual(next(j for j in state['jobs'] if j['id']==job)['state'],'completed')
            self.assertIn('S001：导出时视频任务等待提交',asset['issues'])
            self.assertEqual(sum(j['kind']=='video' for j in state['jobs']),1)

    def test_snapshot_covers_referenced_media_and_detects_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            for name in ('frame.png','video.mp4','effect.wav','voice.wav','words.json','music.wav'):
                (root/name).write_bytes(b'original')
            shots=[{'first_frame':'frame.png','sfx':[{'file':'effect.wav'}],
                    'speech':{'file':'voice.wav','words_file':'words.json'}}]
            takes=[{'file':'video.mp4'}];config={'bgm':{'file':'music.wav'}}
            before=preview_media_snapshot(root,shots,takes,config)
            self.assertEqual(len(before),6)
            for name in before:
                with self.subTest(name=name):
                    (root/name).write_bytes(b'replaced')
                    self.assertNotEqual(before,preview_media_snapshot(root,shots,takes,config))
                    (root/name).write_bytes(b'original')

    def test_media_appearing_during_render_makes_preview_historical(self):
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('预览素材并发变化',2,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'测试');store.confirm_script(pid,script,'confirm')
            seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':2})
            store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native')
            (prod/'project.json').write_text(json.dumps(config))
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':2,'dialogue':[],
                'first_frame':'new-frame.png','edit':{'in':0,'out':2}}]}))
            real_run=subprocess.run
            def run_and_add_frame(*args,**kwargs):
                result=real_run(*args,**kwargs)
                (prod/'new-frame.png').write_bytes(b'frame appeared during render')
                return result
            job=store.start_job(pid,{'kind':'edit','request_key':'preview'})
            with patch('video_flow.executor.subprocess.run',side_effect=run_and_add_frame):
                render_preview(store,pid,job)
            result=store.get(pid)
            self.assertEqual(next(j for j in result['jobs'] if j['id']==job)['state'],'completed')
            self.assertEqual(next(a for a in result['assets'] if a['kind']=='preview')['state'],'historical')
            self.assertFalse(store.events(pid,'preview_ready','pending'))

    def test_engine_inputs_changing_during_render_make_preview_historical(self):
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        real_run=subprocess.run
        for changed_name in ('tasks.json','project.json'):
            with self.subTest(changed_name=changed_name), tempfile.TemporaryDirectory() as root:
                store=Store(root);p=store.create('剪辑并发变化',2,'9:16',1);pid=p['id']
                script=store.save_draft(pid,'测试');store.confirm_script(pid,script,'confirm')
                seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':2})
                store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
                prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
                config.update(width=160,height=284,audio_mode='native')
                (prod/'project.json').write_text(json.dumps(config,ensure_ascii=False))
                (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':2,'dialogue':[],
                                                                     'edit':{'in':0,'out':2}}]}))
                def run_and_change(*args,**kwargs):
                    result=real_run(*args,**kwargs)
                    path=prod/changed_name;data=json.loads(path.read_text());data['test_concurrent_change']=True
                    path.write_text(json.dumps(data,ensure_ascii=False))
                    return result
                job=store.start_job(pid,{'kind':'edit','request_key':'preview'})
                with patch('video_flow.executor.subprocess.run',side_effect=run_and_change):
                    render_preview(store,pid,job)
                result=store.get(pid)
                self.assertEqual(next(j for j in result['jobs'] if j['id']==job)['state'],'completed')
                self.assertEqual(next(a for a in result['assets'] if a['kind']=='preview')['state'],'historical')
                self.assertNotEqual(result['state'],'预览完成')
                self.assertFalse(store.events(pid,'preview_ready','pending'))

    def test_multisegment_preview_continues_with_missing_video_and_records_problem(self):
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('多段预览',4,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'两段测试');store.confirm_script(pid,script,'confirm')
            first=store.add_segment(pid,{'position':1,'title':'第一段','start':0,'end':2})
            second=store.add_segment(pid,{'position':2,'title':'第二段','start':2.5,'end':4})
            first_shot=store.add_shot(pid,first,{'position':1,'title':'第一镜','engine_id':'S001'})
            store.add_shot(pid,second,{'position':1,'title':'第二镜','engine_id':'S002'})
            store.review(pid,second,'分镜','fail','第二段人物动作需要修复',version=1,script_id=script)
            prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native')
            (prod/'project.json').write_text(json.dumps(config,ensure_ascii=False))
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':2,'dialogue':[],'edit':{'in':0,'out':2}},
                                                               {'id':'S002','seconds':2,'dialogue':[],'edit':{'in':0,'out':2}}]}))
            video=prod/'videos'/'first.mp4'
            subprocess.run([str(ffmpeg),'-v','error','-y','-f','lavfi','-i','color=blue:s=160x284:r=24:d=2',
                            '-c:v','libx264','-pix_fmt','yuv420p',str(video)],check=True,capture_output=True)
            (prod/'tasks.json').write_text(json.dumps({'takes':[{'id':'take1','shot_id':'S001','status':'downloaded',
                'fingerprint':'old','file':'videos/first.mp4','sha256':hashlib.sha256(video.read_bytes()).hexdigest()},
                {'id':'take2','shot_id':'S002','status':'submitted','remote_id':'fixture-remote'}]}))
            store.start_job(pid,{'kind':'video','segment_id':first,'shot_id':first_shot,'request_key':'queued-test'})
            job=store.start_job(pid,{'kind':'edit','request_key':'preview-two'});render_preview(store,pid,job)
            result=store.get(pid);actual=next(j for j in result['jobs'] if j['id']==job)
            self.assertEqual(actual['state'],'completed',actual['detail'])
            asset=next(a for a in result['assets'] if a['kind']=='preview')
            clips=json.loads((Path(p['path'])/asset['path']).with_suffix('.json').read_text())['clips']
            self.assertEqual([c['shot'] for c in clips],['S001','S002'])
            self.assertEqual(clips[0]['take'],'take1');self.assertEqual(clips[1]['placeholder_kind'],'missing')
            self.assertIn('第二段人物动作需要修复',asset['issues'])
            self.assertIn('素材缺失',asset['issues'])
            self.assertIn('视频仍在处理或状态待核实',asset['issues'])
            self.assertIn('预览使用占位画面',asset['issues'])
            self.assertIn('视频任务等待提交，预览使用已有视频',asset['issues'])
            self.assertIn('段落 2 前有时间空隙',asset['issues'])

    def test_latest_intact_video_is_used_after_rejected_and_corrupt_retakes(self):
        ffmpeg=ENGINE/'.venv/bin/ffmpeg'
        if not ffmpeg.is_file():self.skipTest('engine FFmpeg unavailable')
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);p=store.create('最后可用版本',2,'9:16',1);pid=p['id']
            script=store.save_draft(pid,'测试');store.confirm_script(pid,script,'confirm')
            seg=store.add_segment(pid,{'position':1,'title':'段','start':0,'end':2})
            store.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
            prod=prepare(store.get(pid));config=json.loads((prod/'project.json').read_text())
            config.update(width=160,height=284,audio_mode='native')
            (prod/'project.json').write_text(json.dumps(config,ensure_ascii=False))
            (prod/'shots.json').write_text(json.dumps({'shots':[{'id':'S001','seconds':2,'dialogue':[],
                                                                 'edit':{'in':0,'out':2}}]}))
            takes=[]
            for name,color in [('first','red'),('latest','blue'),('broken','green')]:
                path=prod/'videos'/(name+'.mp4')
                subprocess.run([str(ffmpeg),'-v','error','-y','-f','lavfi','-i',f'color={color}:s=160x284:r=24:d=2',
                                '-c:v','libx264','-pix_fmt','yuv420p',str(path)],check=True,capture_output=True)
                digest=hashlib.sha256(path.read_bytes()).hexdigest()
                takes.append({'id':name,'shot_id':'S001','status':'downloaded','fingerprint':'old',
                              'file':'videos/'+path.name,'sha256':'invalid' if name=='broken' else digest})
            failed_file=prod/'videos'/'broken.mp4'
            takes.append({'id':'failed-with-file','shot_id':'S001','status':'failed','fingerprint':'old',
                          'file':'videos/broken.mp4','sha256':hashlib.sha256(failed_file.read_bytes()).hexdigest()})
            corrupt=prod/'videos'/'decode-error.mp4'
            subprocess.run([str(ffmpeg),'-v','error','-y','-f','lavfi','-i','testsrc2=s=160x284:r=24:d=2',
                            '-c:v','libx264','-pix_fmt','yuv420p',str(corrupt)],check=True,capture_output=True)
            data=bytearray(corrupt.read_bytes());start=data.index(b'mdat')+100
            data[start:start+3000]=b'\xff'*3000;corrupt.write_bytes(data)
            takes.append({'id':'corrupt-stream','shot_id':'S001','status':'downloaded','fingerprint':'old',
                          'file':'videos/decode-error.mp4','sha256':hashlib.sha256(data).hexdigest()})
            takes.insert(2,{'id':'rejected','shot_id':'S001','status':'submission_rejected'})
            # Broken historical candidates must not prevent use of the last intact file.
            takes.extend([{'id':'outside','shot_id':'S001','status':'downloaded',
                           'file':'../outside.mp4','sha256':'invalid'},
                          {'id':'directory','shot_id':'S001','status':'downloaded',
                           'file':'videos','sha256':'invalid'}])
            (prod/'tasks.json').write_text(json.dumps({'takes':takes}))
            job=store.start_job(pid,{'kind':'edit','request_key':'preview'});render_preview(store,pid,job)
            result=store.get(pid);actual=next(j for j in result['jobs'] if j['id']==job)
            self.assertEqual(actual['state'],'completed',actual['detail'])
            asset=next(a for a in result['assets'] if a['kind']=='preview')
            manifest=json.loads((Path(p['path'])/asset['path']).with_suffix('.json').read_text())
            self.assertEqual(manifest['clips'][0]['take'],'latest')
            self.assertIn('素材不属于当前输入版本',asset['issues'])
            self.assertIn('较新视频生成失败或被拒绝',asset['issues'])
            self.assertIn('较新视频文件缺失或校验失败',asset['issues'])
            self.assertIn('预览沿用上一版',asset['issues'])
            self.assertIn('较新视频解码失败',asset['issues'])
            self.assertEqual(asset['review'],'uninspected')
            (prod/'tasks.json').write_text(json.dumps({'takes':[next(t for t in takes if t['id']=='corrupt-stream')]}))
            missing_job=store.start_job(pid,{'kind':'edit','request_key':'corrupt-only-preview'});render_preview(store,pid,missing_job)
            state=store.get(pid);self.assertEqual(next(j for j in state['jobs'] if j['id']==missing_job)['state'],'completed')
            fallback=next(a for a in state['assets'] if a['kind']=='preview' and a['id']!=asset['id'])
            self.assertIn('视频解码失败，预览使用占位画面',fallback['issues'])
            self.assertEqual(fallback['review'],'uninspected')
