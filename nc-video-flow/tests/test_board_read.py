"""Isolated local read-model tests. No engine execution or remote requests."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from video_flow import run_control, single_run
from video_flow.store import Store, Conflict


class BoardReadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for module in ('settings', 'worker', 'engine', 'handoff'):
            target = patch('video_flow.' + module + '.ROOT', root)
            target.start()
            self.addCleanup(target.stop)
        env = patch.dict(os.environ, {'VIDEO_FLOW_SIMULATION': '1', 'VIDEO_FLOW_ENABLE_AUTOMATION': '0'})
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(root)
        project = self.store.create('测试', 10, '9:16', '1')
        self.pid, self.path = project['id'], Path(project['path'])
        self.script = self.store.save_draft(self.pid, '第一版')
        self.store.confirm_script(self.pid, self.script, 'initial')
        self.seg = self.store.add_segment(self.pid, {'position':1,'title':'第一段','start':0,'end':10})
        self.shot = self.store.add_shot(self.pid, self.seg, {'position':1,'title':'一'})

    def video(self):
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE segments SET stage='视频', version=3")
        source = self.path / 'assets' / 'fixture'
        source.touch()
        self.store.add_asset(self.pid, {'kind':'video','path':'assets/fixture','shot_id':self.shot,
                                      'segment_id':self.seg,'script_id':self.script,'segment_version':3})
        return source

    def test_manual_retry_checks_displayed_plan_and_preserves_replay(self):
        from video_flow.executor import retry, retry_plan, _submit_claimed
        from video_flow.server import Handler
        from test_store import to_video
        production = self.path/'production'
        production.mkdir()
        (production/'shots.json').write_text('{"shots":[{"id":"S001"}]}')
        (production/'tasks.json').write_text('{"takes":[{"id":"T01","shot_id":"S001","status":"failed"}]}')
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE shots SET engine_id='S001'")
        version = to_video(self.store,self.pid,self.seg,strict=True)
        with self.store.connect(self.path, True) as db:
            db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,
                       created,updated,request_key,acceptance)
                       VALUES ('old',?,?,'video','failed',?,?,'t','t','original','accepted')""",
                       (self.seg, self.shot, self.script, version))
        body = {'model':'grok-imagine-video-1.5-lite','resolution':'720p','duration':5,'image':{'url':'redacted'}}
        price = {'amount':'0.11'}
        def confirm(plan_id):
            return retry(self.store,self.pid,'old','manual-key',expected_plan=plan_id)
        request = object.__new__(Handler)
        request.server = SimpleNamespace(store=self.store,server_port=12345)
        request.headers = {'Origin':'http://127.0.0.1:12345'}
        request.command,request.path = 'POST',f'/api/projects/{self.pid}/jobs/old/retry'
        request.body = lambda:{'request_key':'manual-key'}
        with patch('video_flow.executor._managed_plan', return_value=(body,price)) as planner:
            token = retry_plan(self.store,self.pid,'old')['plan_id']
            for proposed in ((body,{'amount':'0.22'}),({**body,'duration':6},price)):
                planner.return_value = proposed
                with self.assertRaisesRegex(Conflict,'刷新后重新确认'):
                    confirm(token)
            planner.return_value = (body,price)
            with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'1','VIDEO_FLOW_SIMULATION':'0'}), \
                 patch('video_flow.server.compatibility.require_compatible'), \
                 self.assertRaisesRegex(Conflict,'缺少重试确认'):
                request.dispatch()
            with patch('video_flow.pricing.quote', return_value={'amount':'0.22'}), self.assertRaisesRegex(Conflict,'刷新后重新确认'):
                confirm(token)
            planner.return_value = (body,{'amount':'1.01'})
            expensive = retry_plan(self.store,self.pid,'old')['plan_id']
            with patch('video_flow.pricing.quote',return_value={'amount':'1.01'}), self.assertRaisesRegex(Conflict,'视频重做预算不足'):
                confirm(expensive)
            planner.return_value = (body,price)
            self.assertEqual(len(self.store.get(self.pid)['jobs']),1)
            with patch('video_flow.pricing.quote', return_value=price):
                new = confirm(token)
            planner.side_effect = AssertionError('重放不应重新报价')
            self.assertEqual(confirm(''),new)
            self.assertEqual(confirm('old-plan'),new)
        project = self.store.get(self.pid)
        self.assertEqual(len(project['jobs']),2)
        self.assertEqual(project['jobs'][0]['cost'],'0.11')
        script = self.path/'skills/nc-drama/scripts/video.py'
        script.parent.mkdir(parents=True)
        script.touch()
        job = self.store.begin_video_submission(self.pid,new,require_storyboard=False)
        with patch('video_flow.executor.ENGINE',self.path), \
             patch('video_flow.executor._managed_plan',return_value=(body,{'amount':'0.12'})), \
             patch('video_flow.payment.authorize',side_effect=AssertionError('变价不允许签发付款许可')):
            _submit_claimed(self.store,self.pid,new,project,self.path,job)
        result = self.store.get(self.pid)['jobs'][0]
        self.assertEqual((result['state'],result['acceptance']),('failed','not_accepted'))
        self.assertIn('刷新后重新确认',result['detail'])

    def test_terminal_blocks_rollback_without_changing_any_rows(self):
        single_run.configure(self.store, self.pid, '1')
        self.video()
        self.store.set_stage(self.pid, self.seg, '剪辑', 3, require_engine=True)
        with self.store.connect(self.path, True) as db:
            db.execute("INSERT INTO assets(id,kind,path,script_id,state,created) VALUES('prev','preview','assets/fixture',?,'candidate','t')",(self.script,))
            db.execute("UPDATE project SET state='预览完成'")
            run_control.finish_single(self.store, db, 'completed', '预览已交付')
        def snapshot():
            with self.store.connect(self.path) as db:
                return list(db.iterdump())
        before = snapshot()
        actions = self.store.get(self.pid)['allowed_actions']
        self.assertFalse(actions['rollback'])
        with self.assertRaisesRegex(Conflict, '单次执行已结束'):
            self.store.rollback(self.pid, self.seg, '分镜', 4, '不应写入', confirm=True)
        self.assertEqual(snapshot(), before)

    def test_paused_project_can_rollback_and_active_video_still_requires_confirmation(self):
        self.video()
        self.store.set_paused(self.pid, True)
        self.assertTrue(self.store.get(self.pid)['allowed_actions']['rollback'])
        with self.store.connect(self.path, True) as db:
            db.execute("INSERT INTO jobs(id,kind,state,segment_id,created,updated) VALUES('j','video','unknown',?,'t','t')",(self.seg,))
        with self.assertRaisesRegex(Conflict, '请确认后回退'):
            self.store.rollback(self.pid, self.seg, '分镜', 3)
        self.store.rollback(self.pid, self.seg, '分镜', 3, confirm=True)
        self.assertEqual(self.store.get(self.pid)['segments'][0]['stage'], '分镜')

    def test_single_run_payable_is_not_historical_reservation(self):
        single_run.configure(self.store, self.pid, '1')
        with self.store.connect(self.path, True) as db:
            db.execute("INSERT INTO jobs(id,kind,state,created,updated) VALUES('j','video','unknown','t','t')")
            single_run.reserve(self.store, db, {'kind':'video','id':'j'}, dict(single_run.policy(db),amount='0.26'))
        self.assertEqual(self.store.get(self.pid)['single_run']['payable'], '0.26')
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE jobs SET cost='0',state='failed',acceptance='not_accepted' WHERE id='j'")
        run = self.store.get(self.pid)['single_run']
        self.assertEqual((run['payable'], run['reserved'], run['used_submissions']), ('0','0.26',1))
        self.assertIn('原预留 $0.26｜当前应付 $0', (self.path / '项目状态.md').read_text())

    def test_advance_carries_source_but_rollback_and_late_arrivals_do_not(self):
        file = self.video()
        self.store.set_stage(self.pid, self.seg, '剪辑', 3, require_engine=True)
        state = self.store.get(self.pid)
        asset = state['assets'][0]
        self.assertEqual((asset['segment_version'], asset['effective_version']), (3, 4))
        self.assertTrue(asset['current'] and asset['usable'])
        self.assertEqual(state['segments'][0]['media']['videos'], 1)
        self.assertIn('视频 1/1', (self.path / '项目状态.md').read_text())
        file.unlink()
        missing = self.store.get(self.pid)
        self.assertTrue(missing['assets'][0]['current'])
        self.assertFalse(missing['assets'][0]['usable'])
        self.store.snapshot(self.path)
        self.assertIn('素材文件缺失 1 个', (self.path / '项目状态.md').read_text())
        file.touch()
        self.store.rollback(self.pid, self.seg, '分镜', 4)
        self.store.add_asset(self.pid, {'kind':'video','path':'assets/fixture','shot_id':self.shot,
                                      'segment_id':self.seg,'script_id':self.script,'segment_version':3})
        state = self.store.get(self.pid)
        self.assertTrue(all(not a['current'] and not a['usable'] for a in state['assets']))
        self.assertEqual(state['segments'][0]['media']['videos'], 0)

    def test_only_latest_frame_binding_is_current_and_survives_normal_advance(self):
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE segments SET stage='首帧',version=2")
        for filename in ('older','active'):
            (self.path/'assets'/filename).touch()
            aid = self.store.add_asset(self.pid, {'kind':'image','path':'assets/'+filename,'shot_id':self.shot,
                                                 'segment_id':self.seg,'script_id':self.script,'segment_version':2})
            with self.store.connect(self.path, True) as db:
                self.store.event(db,'art_bind',{'asset_record_id':aid},'completed')
        (self.path/'assets'/'older').unlink()
        self.store.review(self.pid, self.seg, '首帧','pass','测试依据',version=2,script_id=self.script)
        self.store.set_stage(self.pid, self.seg, '视频', 2)
        state = self.store.get(self.pid)
        self.assertEqual([a['current'] for a in state['assets']], [True,False])
        self.assertEqual(state['segments'][0]['media']['images'], 1)
        self.assertEqual(state['segments'][0]['media']['missing'], 0)
        self.assertIn('已改用其他首帧', state['assets'][1]['current_reason'])

    def test_confirm_uses_saved_draft_base_and_restoration_creates_new_history(self):
        slow = self.store.save_draft(self.pid, '旧会话')
        fast = self.store.save_draft(self.pid, '新定稿')
        self.store.confirm_script(self.pid, fast, 'new')
        before = self.store.get(self.pid)
        with self.assertRaisesRegex(Conflict, '定稿已变化'):
            self.store.confirm_script(self.pid, slow, 'late')
        self.assertEqual(self.store.confirm_script(self.pid, fast, 'new'), 'new')
        after = self.store.get(self.pid)
        self.assertEqual((after['script_id'], after['version'], after['events']),
                         (fast, before['version'], before['events']))
        restored = self.store.save_draft(self.pid, '', restore_from=slow)
        draft = self.store.get(self.pid)
        self.assertEqual((draft['state'],draft['script_id']),('讨论',fast))
        self.assertEqual(draft['scripts'][-1]['base_script'],fast)
        self.assertEqual(draft['scripts'][-1]['content'],'旧会话')
        self.assertEqual(json.loads(draft['events'][0]['payload'])['restored_from'],slow)
        self.store.confirm_script(self.pid, restored, 'approve-restored')
        self.assertNotEqual(restored,slow)
        self.assertEqual(self.store.get(self.pid)['script_id'],restored)

    def test_migration_preserves_only_evidence_of_normal_advance(self):
        import sqlite3
        self.video()
        old = self.store.save_draft(self.pid, '旧稿')
        self.store.confirm_script(self.pid, old, 'old')
        current = self.store.save_draft(self.pid, '可继续确认')
        with sqlite3.connect(self.path/'.video-flow.sqlite3') as db:
            db.execute("UPDATE segments SET stage='剪辑', version=4")
            db.execute("INSERT INTO assets(id,kind,path,script_id,segment_id,segment_version,state,created) VALUES('late','video','assets/fixture',?,?,3,'historical','t')",(self.script,self.seg))
            db.execute("ALTER TABLE assets DROP COLUMN effective_version")
            db.execute("ALTER TABLE scripts DROP COLUMN base_script")
        state = self.store.get(self.pid)
        self.assertEqual([a['current'] for a in state['assets']], [False,True])
        self.assertEqual(state['scripts'][-1]['base_script'],old)
        self.store.confirm_script(self.pid, current, 'approved')

    def test_progress_route_is_lightweight_and_matches_full_response(self):
        from video_flow.server import Handler
        source = self.video()
        self.store.set_stage(self.pid,self.seg,'剪辑',3,require_engine=True)
        with self.store.connect(self.path,True) as db:
            db.execute("INSERT INTO jobs(id,kind,state,segment_id,created,updated,detail) VALUES('j','edit','unknown',?,'t','t','private run log')",(self.seg,))
            self.store.event(db, 'noise', {'secret':'arbitrary private input'})
        def request(suffix):
            # Use the real route methods without opening a listening socket.
            handler = object.__new__(Handler)
            handler.path = '/api/projects/'+self.pid+suffix
            handler.command = 'GET'
            handler.server = SimpleNamespace(store=self.store)
            handler.reply = lambda code,body:(code,body)
            code, result = handler.dispatch()
            self.assertEqual(code,200)
            return result
        full = request('')
        with patch.object(self.store,'get',side_effect=AssertionError('unexpected full read')), \
             patch('video_flow.frame_candidates.list_candidates', side_effect=AssertionError('unexpected engine scan')):
            progress = request('/progress')
        self.assertEqual(progress,full['progress'])
        self.assertEqual(progress['latest']['kind'],'video')
        self.assertEqual(progress['segments'][0]['media']['videos'],1)
        self.assertEqual(progress['jobs'][0]['kind'],'edit')
        self.assertIn('待核实',progress['waiting'])
        for text in ('private run log','arbitrary private input','第一版',str(self.path),'payload','detail'):
            self.assertNotIn(text,json.dumps(progress,ensure_ascii=False))
        source.unlink()
        missing = request('/progress')
        self.assertEqual(missing['version'],progress['version'])
        self.assertNotEqual(missing['revision'],progress['revision'])
        self.assertEqual(missing['segments'][0]['media']['missing'],1)
        self.assertIsNone(missing['latest'])
        self.assertEqual(missing,request('')['progress'])

    def test_imported_fragment_does_not_force_full_reads_on_every_poll(self):
        with self.store.connect(self.path,True) as db:
            db.execute("""INSERT INTO assets(id,kind,path,state,created)
                          VALUES('imported','fragment','assets/imported','historical','t')""")
        def revision():
            full=self.store.get(self.pid,include_progress=True)['progress']
            poll=self.store.progress(self.pid)
            self.assertEqual(full['revision'],poll['revision'])
            self.assertIsNone(poll['latest'])
            self.assertNotIn('assets/imported',json.dumps(poll))
            return poll['revision']
        missing=revision()
        (self.path/'assets'/'imported').touch()
        restored=revision()
        self.assertNotEqual(missing,restored)
        self.assertEqual(restored,revision())

    def test_progress_detects_external_board_and_unregistered_candidate(self):
        root = self.path/'production'
        root.mkdir()
        def current():
            return self.store.progress(self.pid)['revision']
        before = current()
        (root/'shots.json').write_text('{"shots":[]}')
        board = current()
        self.assertNotEqual(before,board)
        (root/'assets.json').write_text(json.dumps({'items':[{}, {'candidates':[{'flow_plan_id':'A','file':'frame'}]}]}))
        library = current()
        self.assertNotEqual(library,board)
        (root/'frame').touch()
        self.assertNotEqual(library,current())
        (root/'workflow.json').write_text('{"hold":{"reason":"stop"}}')
        self.assertIn('停止标记',self.store.progress(self.pid)['waiting'])

    def test_saved_review_is_transient_bound_to_manifest_and_changes_progress(self):
        (self.path/'outputs'/'fixture').touch()
        aid = self.store.add_asset(self.pid, {'kind':'preview','path':'outputs/fixture','script_id':self.script})
        sha = 'a'*64
        with self.store.connect(self.path, True) as db:
            self.store.event(db,'preview_manifest',{'output_sha256':sha,'manifest_sha256':'c'*64},'recorded','manifest-'+aid)
        summary = {'video_sha256':sha,'issues':1,'failed':1,'unverified':2,'shots':2,'cuts':1,
                   'findings':[{'from_shot':'S1','to_shot':'S2','time':2.1,'message':'方向变化','level':'warning'}]}
        with patch('video_flow.av_review.saved_summary',create=True,return_value=None) as saved:
            before = self.store.progress(self.pid)
            self.assertIsNone(before['av_review'])
            saved.return_value=summary
            full = self.store.get(self.pid,include_progress=True)
            saved.assert_called_with(self.path/'production',self.path/'outputs'/'fixture',expected_sha256=sha,
                                     expected_manifest='c'*64)
            self.assertEqual(full['av_review'], {**summary,'asset_id':aid})
            self.assertNotIn('方向变化',full['assets'][0]['issues'])
            after = self.store.progress(self.pid)
            self.assertEqual(full['progress'],after)
            self.assertNotEqual(before['revision'],after['revision'])
            self.assertNotIn('findings',after['av_review'])
            saved.return_value={**summary,'video_sha256':'b'*64}
            self.assertIsNone(self.store.get(self.pid)['av_review'])
            saved.return_value=summary
            self.store.rollback(self.pid,self.seg,'剧本',1)
            saved.reset_mock()
            self.assertIsNone(self.store.get(self.pid)['av_review'])
            saved.assert_not_called()

    def test_cli_progress_and_restore_draft_routes(self):
        from video_flow import cli
        for command, args, route, body in (
            ('progress', [], '/progress', None),
            ('restore-draft', ['old'], '/restore-draft', {'script_id':'old','note':''}),
        ):
            with patch('sys.argv',['cli',command,self.pid,*args]),patch.object(cli,'call',return_value={}) as call,patch('builtins.print'):
                cli.main()
                self.assertEqual(call.call_args.args[0],'/projects/'+self.pid+route)
                if body is not None:self.assertEqual(call.call_args.args[1],body)

    def test_real_saved_summary_is_ignored_after_movie_or_source_context_changes(self):
        from video_flow import av_review
        root = self.path/'production'
        (root/'outputs').mkdir(parents=True)
        movie = root/'outputs'/'fixture'
        movie.touch()
        self.store.add_asset(self.pid,{'kind':'preview','path':'production/outputs/fixture','script_id':self.script})
        report = dict(video_sha256='a'*64,summary=dict(shots=1,cuts=0,issues=1,failed=1,unverified=0),
                      clips=[dict(shot='S1',issues=[dict(level='blocker',code='action',time=1,message='动作中断')])],cuts=[])
        with patch.object(av_review,'CACHE',self.path/'isolated-cache'), \
             patch.object(av_review,'build_report',side_effect=AssertionError('no decoding on read')):
            av_review._cache(root).mkdir(parents=True)
            av_review._save_summary(root,movie,report)
            self.assertEqual(self.store.get(self.pid)['av_review']['findings'][0]['message'],'动作中断')
            self.assertEqual(self.store.progress(self.pid)['av_review']['issues'],1)
            (root/'shots.json').write_text('{}')
            self.assertIsNone(self.store.progress(self.pid)['av_review'])
            av_review._save_summary(root,movie,report)
            movie.write_text('replacement')
            self.assertIsNone(self.store.get(self.pid)['av_review'])
