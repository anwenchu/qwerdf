"""Offline checks with the local engine and temporary projects."""
import copy
import hashlib
import json
import tempfile
import unittest

from video_flow import api_timing, paper_cut, production_prompt, production_script, source_edit, storyboard_write
from video_flow.engine import prepare
from video_flow.scoped_preflight import check_segment
from video_flow.store import Store


class ApiSecondsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)

    def test_invalid_settings(self):
        for seconds in [0, -1, 16, True, 1.5, '60']:
            with self.assertRaises(ValueError):
                self.store.create('测试', None, '9:16', 0, api_seconds=seconds)
        with self.assertRaises(ValueError):
            self.store.create('测试', 60, '9:16', 0, api_seconds=10)

    def project(self, source='门外有人敲门。\n\n他问：“谁？”\n\n无人应答。\n\n他慢慢收回手。', *, dynamic=False):
        timing = dict(duration_mode='dynamic') if dynamic else dict(api_seconds=10)
        pid = self.store.create('敲门', None, '9:16', 0, **timing)['id']
        version = self.store.save_draft(pid, source)
        self.store.confirm_script(pid, version, '确认')
        root = prepare(self.store.get(pid))
        script = production_script.describe(self.store, pid, version)
        plan = dict(script_sha256=script['sha256'],
                    review=dict(performance='他先听再问，等一拍才收手', pace='敲击切至脸，静场切回手'),
                    segments=[dict(title='敲门', first='B001', last='B002', shots=[
                        dict(action='推近门锁，敲门', cut='切向门内', seconds=4.5),
                        dict(action='他问谁', cut='听回应', seconds=2)]),
                        dict(title='门外', first='B003', last='B004', shots=[
                        dict(action='无人应答，手缩回', cut='停在手上', seconds=4.5)])])
        return pid, version, root, plan

    def handoff(self, pid, version):
        from video_flow import creative_write
        marker = production_script.describe(self.store,pid,version)
        refs = marker['required_beats']
        story = dict(viewing_promise='敲门的是谁',expectation='来人会回答',effect='沉默让人紧张',
                     arc=dict(hook=refs[0],turn=refs[2],payoff=refs[-1]))
        creative = dict(version=1,script_sha256=marker['sha256'],characters=[],story=story,
                        beats=[dict(id=ref) for ref in refs])
        creative_write.apply(self.store,pid,version,'missing',creative,'核对节拍顺序','handoff')

    def test_paper_to_four_sources_and_eleven_seconds_of_picture(self):
        pid, version, root, plan = self.project()
        store = self.store
        with self.assertRaisesRegex(ValueError,'paper-cut'):
            store.add_segment(pid, dict(position=1,title='先按十秒拆',start=0,end=10))
        result = paper_cut.apply(store, pid, version, plan)
        self.assertEqual(result['duration'], 11)
        before = store.get(pid)
        self.assertEqual(paper_cut.apply(store, pid, version, plan), result)
        self.assertEqual(store.get(pid)['version'], before['version'])
        self.assertEqual(before['paper_cut']['shot_count'], 3)
        current = production_script.describe(store, pid, version)
        self.assertEqual(current['manifest_error'], '')
        self.assertEqual(current['paper_cut'], result)
        self.assertEqual([(s['start'], s['end']) for s in current['manifest']], [(0,6.5),(6.5,11)])
        with self.assertRaisesRegex(ValueError,'creative'):
            store.add_shot(pid,result['segments'][0]['id'],dict(position=1,title='敲门',engine_id='S001'))
        self.handoff(pid, version)
        self.assertTrue(store.get(pid)['creative_ready'])
        windows = [(1,5.5),(3,5),(4,7),(5,6.5)]
        for i, scope in enumerate(current['manifest']):
            sid = scope['id']
            ids = [f'S{j:03d}' for j in (i*2+1,i*2+2)]
            store.add_shots(pid,sid,dict(version=1,script_id=version,shots=[
                dict(position=n,title=name,engine_id=name) for n,name in enumerate(ids,1)]))
            fields = {name:dict(seconds=10,beat_refs=[beat],edit={'in':a,'out':b})
                      for name, beat, (a,b) in zip(ids,scope['required_beats'],windows[2*i:])}
            sha = hashlib.sha256((root/'shots.json').read_bytes()).hexdigest()
            def write(values):
                storyboard_write.apply(store,pid,sid,1,version,sha,values,'实剪',f'cut{i}')
            if i == 0:
                fields[ids[1]]['dialogue']=[dict(at=3.25,until=4.5,text='谁？',speaker='A')]
                with self.assertRaisesRegex(ValueError,'原片'):
                    write({**fields, ids[0]:dict(fields[ids[0]],seconds=4.5)})
                with self.assertRaisesRegex(ValueError,'剪入时长'):
                    write({**fields, ids[1]:dict(fields[ids[1]],edit={'in':3,'out':6})})
            write(fields)
        cfg = json.loads((root/'project.json').read_text())
        self.assertEqual((cfg['target_seconds'],cfg['api_seconds']), (11,10))
        board = json.loads((root/'shots.json').read_text())
        self.assertEqual(sum(s['seconds'] for s in board['shots']), 40)
        for i, scope in enumerate(current['manifest']):
            check_segment(board['shots'][2*i:2*i+2],scope)
        clips = [dict(shot=s['id'], frame_count=int((b-a)*24), **{'in':a,'out':b})
                 for s,(a,b) in zip(board['shots'], windows)]
        self.assertEqual(sum(c['frame_count'] for c in clips),264)
        with store.connect(store.path_for(pid)) as db:
            source_edit.validate_cut(db,store.get(pid),cfg,board,clips,rendered=True)
        broken = copy.deepcopy(board['shots'][:2])
        broken[1]['edit'] = {'in':4,'out':6}
        with self.assertRaisesRegex(ValueError,'截断'):
            check_segment(broken,current['manifest'][0])
        self.assertFalse(store.get(pid)['jobs'])

    def test_dynamic_seconds_are_derived_from_the_source_clock(self):
        shot = dict(edit={'in':1, 'out':4.5}, dialogue=[dict(at=2, until=3.5)])
        self.assertEqual(api_timing.recommend_seconds(shot), 5)
        self.assertEqual(api_timing.recommend_seconds(shot, native=False), 6)
        shot['execution'] = dict(cues=[dict(at=3, until=4.25)])
        self.assertEqual(api_timing.recommend_seconds(shot), 6)
        self.assertEqual(api_timing.recommend_seconds(dict(edit={'in':0, 'out':.5})), 3)
        for bad in (True, 4, 5, 6.0, 16, '6'):
            with self.assertRaises(ValueError):
                api_timing.validate_shot(15, dict(shot, seconds=bad), dynamic=True)
        for end in (14.6, float('nan'), -1, None):
            with self.assertRaises(ValueError):
                api_timing.recommend_seconds(dict(edit={'in':0, 'out':end}))
        self.assertEqual(api_timing.validate_shot(15, dict(shot, seconds=9), dynamic=True), 3.5)
        self.assertEqual(api_timing.validate_shot(2, dict(seconds=2)), 2)
        guide = production_prompt.guide('p', '分镜', api_seconds=15, duration_mode='dynamic')
        self.assertIn('动态原片', guide)
        self.assertNotIn('每次 API 生成 15 秒', guide)

    def test_dynamic_board_retains_the_same_frames_and_prices_each_request(self):
        from unittest.mock import patch
        from video_flow import pricing, work_context
        store = self.store
        pid, script, root, plan = self.project(dynamic=True)
        paper = paper_cut.apply(store, pid, script, plan)
        self.handoff(pid, script)
        cfg = json.loads((root/'project.json').read_bytes())
        self.assertEqual((cfg['duration_mode'], cfg['api_seconds'], cfg['max_shot_seconds'], cfg['target_seconds']),
                         ('dynamic', 15, 15, 11))
        with self.assertRaises(ValueError):
            api_timing.validate_config(store.get(pid), dict(cfg, duration_mode='fixed'))
        for i, group in enumerate(paper['segments']):
            sid = group['id']
            ids = ['S001','S002'] if not i else ['S003']
            store.add_shots(pid,sid,dict(version=1,script_id=script,shots=[
                dict(position=n,title=name,engine_id=name) for n,name in enumerate(ids,1)]))
            fields = dict(S001=dict(beat_refs=['B001'], edit={'in':.5,'out':5}),
                          S002=dict(beat_refs=['B002'], edit={'in':.5,'out':2.5}, seconds='auto',
                                    dialogue=[dict(at=.6, until=2.4, text='谁？')])) if not i else {
                'S003':dict(beat_refs=['B003','B004'], edit={'in':.5,'out':5}, seconds=8)}
            sha = hashlib.sha256((root/'shots.json').read_bytes()).hexdigest()
            args = (store,pid,sid,1,script,sha,fields,'动作与对话',f'dynamic-{i}')
            receipt = storyboard_write.apply(*args)
            self.assertEqual(receipt, storyboard_write.apply(*args))
            if not i:
                self.assertNotIn('seconds', fields['S001'])
            partial = store.get(pid)['duration_plan']
            self.assertEqual((partial['source'],len(partial['segments'])), ('storyboard', i+1))
        board = json.loads((root/'shots.json').read_bytes())
        self.assertEqual([s['seconds'] for s in board['shots']], [6,4,8])
        self.assertEqual(work_context.read(store,pid)['duration_mode'], 'dynamic')
        with patch.object(pricing, 'is_fresh', return_value=True), patch.object(pricing, 'fetch_official') as fetch:
            info = store.get(pid)['duration_plan']
            self.assertEqual((info['count'], info['total_seconds'], info['kept_seconds']), (3,18,11))
            project = store.get(pid)
            from decimal import Decimal
            cost = Decimal(pricing.RATES[project['video_model']][project['video_resolution']])*18 + 3*pricing.IMAGE_INPUT
            self.assertEqual(Decimal(info['estimated_cost']), cost)
            fetch.assert_not_called()
        with patch.object(pricing, 'VERIFIED_AT', '2000-01-01'), patch.object(pricing, '_live', None), patch.object(pricing, 'fetch_official') as fetch:
            self.assertIsNone(store.get(pid)['duration_plan']['estimated_cost'])
            fetch.assert_not_called()
        clips = [dict(shot=s['id'], **s['edit']) for s in board['shots']]
        with store.connect(store.path_for(pid)) as db:
            source_edit.validate_cut(db,project,cfg,board,clips)
            clips[1].update({'in':3, 'out':5})
            with self.assertRaisesRegex(ValueError, '4 秒原片'):
                source_edit.validate_cut(db,project,cfg,board,clips)

    def test_paused_paper_allocation_does_not_create_jobs_or_pass_reviews(self):
        from video_flow import duration_plan, work_context
        store = self.store
        pid, script, root, plan = self.project()
        paper = paper_cut.apply(store,pid,script,plan)
        store.set_paused(pid, True)
        first, second = [s['id'] for s in paper['segments']]
        groups = [dict(id=first, clips=[dict(id='R001', seconds=9, edit={'in':.5,'out':7},beat_refs=['B001','B002'])]),
                  dict(id=second,clips=[dict(id='R002',seconds=6,edit={'in':.5,'out':5})])]
        data = dict(script_id=script, approval_for_generation=False, paper_cut_fingerprint=paper['fingerprint'],segments=groups)
        with store.connect(store.path_for(pid), True) as db:
            db.execute("UPDATE events SET state='claimed' WHERE kind='script_confirmed'")
        with self.assertRaisesRegex(ValueError, '已有任务'):
            duration_plan.adopt(store,pid,store.get(pid)['version'],data)
        with store.connect(store.path_for(pid), True) as db:
            db.execute("UPDATE events SET state='completed' WHERE kind='script_confirmed'")
        before = store.get(pid)
        with self.assertRaises(ValueError):
            duration_plan.adopt(store,pid,before['version'],dict(data,paper_cut_fingerprint='stale'))
        self.assertEqual(store.get(pid)['duration_mode'], 'fixed')
        duration_plan.adopt(store,pid,before['version'],data)
        project = store.get(pid)
        self.assertEqual((project['paused'], project['duration'],project['duration_mode']), (1,11,'dynamic'))
        self.assertEqual(project['duration_plan']['baseline_seconds'], 20)
        self.assertEqual(project['duration_plan']['total_seconds'], 15)
        self.assertEqual(work_context.read(store,pid,first)['duration_plan'],groups)
        self.assertEqual(production_script.describe(store,pid,script)['duration_plan'],groups)
        self.assertEqual(json.loads((root/'project.json').read_bytes())['duration_mode'], 'dynamic')
        for key in ('segments','jobs','assets','reviews','shots'):
            self.assertEqual(before[key],project[key])
        # In this isolated fixture only, continue to the first real storyboard write.
        store.set_paused(pid,False)
        self.handoff(pid,script)
        store.add_shot(pid,first,dict(position=1,title='敲门',engine_id='S001'))
        fields = dict(S001=dict(edit=groups[0]['clips'][0]['edit'],beat_refs=['B001','B002']))
        digest = hashlib.sha256((root/'shots.json').read_bytes()).hexdigest()
        receipt = storyboard_write.apply(store,pid,first,1,script,digest,fields,'保留导演余量','from-plan')
        self.assertEqual(json.loads((root/'shots.json').read_bytes())['shots'][0]['seconds'], 9)
        storyboard_write.apply(store,pid,first,1,script,receipt['sha256'],dict(S001={'seconds':'auto'}),
                               '重新估时','recalculate')
        self.assertEqual(json.loads((root/'shots.json').read_bytes())['shots'][0]['seconds'], 8)
        with store.connect(store.path_for(pid), True) as db:
            db.execute('UPDATE segments SET end=end+1 WHERE id=?', (first,))
        self.assertIsNone(store.get(pid)['duration_plan'])

    def test_old_28_empty_slots_must_go_back_to_direction_before_allocating(self):
        store = self.store
        pid, version, root, plan = self.project()
        with store.connect(store.path_for(pid),True) as db:
            db.execute('UPDATE project SET duration=280')
            db.executemany("""INSERT INTO segments(id,position,title,start,end,stage,status,script_id)
                              VALUES(?,?,'旧时间格',?,?,'分镜','pending',?)""",
                           [(f's{i}',i,(i-1)*10,i*10,version) for i in range(1,29)])
        old = store.get(pid)
        self.assertNotIn('paper_cut',old)
        task = production_prompt.build(old, dict(id='job',script_id=version),root,'/engine')
        self.assertIn('paper-cut',task)
        self.assertIn('--replace-version',task)
        with self.assertRaisesRegex(ValueError,'paper-cut'):
            store.add_shot(pid,'s1',dict(position=1,title='不应登记',engine_id='S001'))
        with self.assertRaisesRegex(ValueError,'paper-cut'):
            self.handoff(pid,version)
        with self.assertRaisesRegex(ValueError,'replace-version'):
            paper_cut.apply(store,pid,version,plan)
        self.assertEqual(len(store.get(pid)['segments']),28)
        replacement = paper_cut.apply(store,pid,version,plan,old['version'])
        archived = store.events(pid,'paper_cut_replaced')[0]['payload']
        self.assertEqual(len(json.loads(archived)['segments']),28)
        self.assertEqual(replacement['duration'],11)
        revised = store.get(pid)
        self.assertEqual(revised['segments'][0]['paper_shots'],plan['segments'][0]['shots'])
        self.assertEqual(len(revised['segments']),2)
        self.assertEqual(revised['scripts'],old['scripts'])
        self.assertFalse(revised['jobs'] or revised['shots'] or revised['assets'])

    def test_fail_closed_before_registering_any_segments(self):
        pid, version, root, plan = self.project()
        for patch in [dict(script_sha256='outdated'), dict(review=dict(performance='',pace='')),
                      dict(segments=plan['segments'][:1]), dict(segments=plan['segments'][::-1]),
                      dict(segments=[dict(plan['segments'][0],shots=[])]), dict(segments=[
                      dict(plan['segments'][0],shots=[dict(action='停',cut='看',seconds=float('nan'))])])]:
            with self.assertRaises(ValueError):
                paper_cut.apply(self.store,pid,version,{**plan,**patch})
        self.assertEqual(self.store.get(pid)['segments'], [])
        self.assertEqual(json.loads((root/'project.json').read_text())['target_seconds'], 0)
        self.assertFalse(self.store.events(pid, 'paper_cut'))

    def test_cannot_group_across_chapters(self):
        pid, version, root, plan = self.project('第1章 叩门\n门外有人。\n\n第2章 转身\n门外没人。')
        plan['segments'] = [plan['segments'][0]]
        with self.assertRaisesRegex(ValueError, '章'):
            paper_cut.apply(self.store,pid,version,plan)
        self.assertFalse(self.store.get(pid)['segments'])
        self.assertFalse(self.store.events(pid,'segment_script'))

    def test_replan_checks_version_paused_and_sources(self):
        store = self.store
        pid, version, root, plan = self.project()
        first = paper_cut.apply(store,pid,version,plan)
        plan['segments'][0]['shots'][0]['seconds'] = 3.75
        v = store.get(pid)['version']
        for old in [None, v - 1, True]:
            with self.assertRaisesRegex(ValueError,'replace-version'):
                paper_cut.apply(store,pid,version,plan,old)
        with store.connect(store.path_for(pid),True) as db:
            db.execute('UPDATE project SET paused=1')
        with self.assertRaisesRegex(ValueError,'暂停'):
            paper_cut.apply(store,pid,version,plan,v)
        with store.connect(store.path_for(pid),True) as db:
            db.execute('UPDATE project SET paused=0')
        second = paper_cut.apply(store,pid,version,plan,v)
        self.assertNotEqual(first['segments'][0]['id'], second['segments'][0]['id'])
        self.assertEqual(store.get(pid)['duration'],10.25)
        self.assertEqual(len(store.events(pid,'paper_cut_replaced')),1)
        self.handoff(pid, version)
        sid = second['segments'][0]['id']
        store.add_shot(pid,sid,dict(position=1,title='敲门',engine_id='S001'))
        plan['segments'][0]['shots'][0]['seconds'] = 4
        with self.assertRaisesRegex(ValueError,'已有镜头'):
            paper_cut.apply(store,pid,version,plan,store.get(pid)['version'])
        self.assertEqual(store.get(pid)['shots'][0]['segment_id'],sid)

    def four_parts(self, pid, version, titles):
        result = paper_cut.apply(self.store,pid,version,dict(
            script_sha256=production_script.describe(self.store,pid,version)['sha256'],
            review=dict(performance='四人轮流表演',pace='反应落在尾镜'),
            segments=[dict(title=t, first=f'B{i:03d}', last=f'B{i:03d}',shots=[
                dict(action=t,cut='接下一个动作',seconds=7 if i==4 else 10)])
                for i,t in enumerate(titles,1)]))['segments']
        self.handoff(pid,version)
        return result

    def test_four_requests_for_37_seconds_through_engine_plan(self):
        from video_flow import production_plan, api_timing
        store = self.store
        pid = store.create('单场连续试演', None, '9:16', 0, api_seconds=10)['id']
        lines = ['亮出证件，弹幕催结拜。','点赞到五十万。','三人念誓。','抬头互望。']
        version = store.save_draft(pid, '\n\n'.join(lines))
        store.confirm_script(pid, version, '确认')
        root = prepare(store.get(pid))
        def sha():
            return hashlib.sha256((root/'shots.json').read_bytes()).hexdigest()
        parts = self.four_parts(pid,version,lines)
        for i, line in enumerate(lines, 1):
            sid = parts[i-1]['id']
            name = f'S{i:03d}'
            store.add_shot(pid, sid, dict(position=1, title=line, engine_id=name))
            fields = dict(seconds=10, beat_refs=[f'B{i:03d}'], edit={'in':0,'out':None})
            if i == len(lines):
                fields['edit'] = {'in':1,'out':8}
            storyboard_write.apply(store, pid, sid, 1, version, sha(), {name:fields}, '核对时长', f'write{i}')
        self.assertEqual(store.progress(pid)['api_seconds'], 10)
        self.assertEqual(store.progress(pid)['duration'], 37)
        scopes = production_script.describe(store, pid, version)['manifest']
        board = json.loads((root/'shots.json').read_text())
        cfg = json.loads((root/'project.json').read_text())
        p = store.get(pid)
        with store.connect(store.path_for(pid)) as db:
            api_timing.validate_board(db, p, cfg, scopes, board)
            with self.assertRaisesRegex(ValueError,'看板不一致'):
                api_timing.validate_board(db, p, dict(cfg,api_seconds=7), scopes, board)
            board['shots'][1]['edit'] = {'in':1,'out':11}
            with self.assertRaisesRegex(ValueError,'剪辑窗口'):
                api_timing.validate_board(db, p, cfg, scopes, board)
        handoffs = [{'from':f'S{i:03d}', 'to':f'S{i+1:03d}', 'type':'continuous',
                     'time_space':'宿舍', 'character_eyeline':'看向镜头', 'action_props':'接动作',
                     'visual_bridge':'镜头前的手', 'sound_bridge':'环境声', 'orientation_cue':'桌子在左'}
                    for i in range(1,4)]
        brief = dict(format='离线', audience='测试', promise='时长', dramatic_engine='结拜',
                     review_route='离线测试', must_have=['无漏拍'], forbidden=['真实请求'])
        result = production_plan.apply(store,pid,version,dict(brief=brief,handoffs=handoffs),sha(),'timing')
        self.assertEqual(result['state'],'completed')
        self.assertFalse(store.get(pid)['jobs'])

    def test_real_offline_edit_has_37_seconds_and_correct_cuts(self):
        """Use four locally encoded color cards and verify the actual decoded frames."""
        from pathlib import Path
        import os
        import shutil
        import subprocess
        from unittest.mock import patch
        from video_flow import executor
        from video_flow.engine import ENGINE
        def tool(name):
            path = ENGINE/'.venv/bin'/name
            binary = str(path) if path.is_file() else shutil.which(name)
            if not binary:
                self.skipTest(f'{name} 不可用')
            return binary
        ff, probe = tool('ffmpeg'), tool('ffprobe')
        store = self.store
        pid = store.create('剪辑测试', None, '9:16', 0, api_seconds=10)['id']
        colors = ['red','green','blue','white']
        version = store.save_draft(pid, '\n\n'.join(colors))
        store.confirm_script(pid, version, '确认')
        root = prepare(store.get(pid))
        takes = []
        parts = self.four_parts(pid,version,colors)
        for i, color in enumerate(colors, 1):
            sid = parts[i-1]['id']
            name = f'S{i:03d}'
            store.add_shot(pid,sid,dict(position=1,title=color,engine_id=name))
            fields = dict(seconds=10, beat_refs=[f'B{i:03d}'], dialogue=[])
            if i == 4:
                fields['edit'] = {'in':1,'out':8}
            digest = hashlib.sha256((root/'shots.json').read_bytes()).hexdigest()
            storyboard_write.apply(store,pid,sid,1,version,digest,{name:fields},color,name)
            clip = root/'videos'/f'{name}.mp4'
            subprocess.run([ff,'-v','error','-f','lavfi','-i',f'color={color}:s=144x256:r=24:d=10',
                            '-c:v','libx264','-pix_fmt','yuv420p',str(clip)],check=True)
            takes.append(dict(id='T'+str(i),shot_id=name,status='downloaded',fingerprint='offline',
                              file=str(clip.relative_to(root)),sha256=hashlib.sha256(clip.read_bytes()).hexdigest()))
        (root/'tasks.json').write_text(json.dumps(dict(takes=takes)))
        cfg = root/'project.json'
        cfg.write_text(json.dumps(dict(json.loads(cfg.read_text()),width=144,height=256)))
        with store.connect(store.path_for(pid), True) as db:
            db.execute("UPDATE segments SET stage='剪辑'")
            db.execute("UPDATE events SET state='completed' WHERE kind='script_sync_pending'")
        job = store.start_job(pid,dict(kind='edit',request_key='local-only'))
        with patch.dict(os.environ, FFMPEG_BIN=ff, FFPROBE_BIN=probe):
            executor.render_preview(store,pid,job)
        result = store.get(pid)
        self.assertEqual(result['jobs'][0]['state'],'completed',result['jobs'][0]['detail'])
        output = root/'outputs'/f'preview-{job}.mp4'
        manifest = json.loads(output.with_suffix('.json').read_text())
        self.assertEqual([c['frame_count'] for c in manifest['clips']],[240,240,240,168])
        self.assertFalse(any(c['placeholder'] for c in manifest['clips']))
        frames = subprocess.check_output([ff,'-v','error','-i',str(output),'-vf','scale=1:1',
                                          '-f','rawvideo','-pix_fmt','rgb24','-'])
        self.assertEqual(len(frames), 37*24*3)
        for frame in range(37*24):
            rgb = frames[frame*3:frame*3+3]
            color = frame // 240
            self.assertEqual([v > 80 for v in rgb], [k == color or color == 3 for k in range(3)], frame)
