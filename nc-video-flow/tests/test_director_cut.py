"""Real workbench binding with a temporary project. No network or paid jobs."""
import hashlib
import json
import test_api_seconds
import unittest

import test_cut_length
from video_flow import dialogue_timing, duration_plan, source_edit


class DirectorCutTests(unittest.TestCase):
    def test_one_take_per_paper_setup_and_long_lines_keep_their_duration(self):
        plan = dict(shots=[dict(action=a, cut=b, seconds=c) for a,b,c in
                          [('女孩答','说完才切',2.5),('鸟飞起','留净画面',3),('独白','气口拆开',16)]])
        clips = duration_plan.take_list(dict(duration_mode='dynamic',api_seconds=15),plan)
        self.assertEqual([x.get('seconds') for x in clips],[4,4,None])
        self.assertEqual(clips[2]['kept_seconds'],16)
        self.assertTrue(clips[2]['split_at_pause'])
        self.assertEqual(clips[1]['edit'],{'in':0,'out':3})

    def test_director_windows_go_straight_from_paper_to_new_shots(self):
        from video_flow import paper_cut, storyboard_write
        f = test_api_seconds.ApiSecondsTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        pid, version, root, plan = f.project(dynamic=True)
        paper = paper_cut.apply(f.store, pid, version, plan)
        f.handoff(pid, version)
        sid = paper['segments'][0]['id']
        f.store.add_shots(pid, sid, dict(version=1,script_id=version,shots=[
            dict(position=n,title=name,engine_id=name) for n,name in enumerate(('A','B'),1)]))
        file = root/'shots.json'
        saved = hashlib.sha256(file.read_bytes()).hexdigest()
        fields = dict(B=dict(beat_refs=['B002']), A=dict(beat_refs=['B001']))
        storyboard_write.apply(f.store,pid,sid,1,version,saved,fields,'原片分配','inherit')
        shots = json.loads(file.read_text())['shots']
        self.assertEqual([(s['id'],s['edit']['out'],s['seconds']) for s in shots], [('A',4.5,5),('B',2,3)])
        self.assertNotIn('edit',fields['A'])

    def test_source_picture_and_voice_have_distinct_origins(self):
        clip = {'audio_in':.25,'source_in':3,'source_out':5,
                'decision':dict(lines=[dict(start=.5,end=1.25)])}
        row, = dialogue_timing.dialogue_windows([dict(at=2,until=2.5)],clip,10,12)
        self.assertEqual((row['start'],row['end'],row['complete']), (10.25,11,True))

    def test_short_marked_reaction_does_not_schedule_a_missing_time_review(self):
        from video_flow.executor import preview_silent_dialogue_issues
        clip = dict(shot='S',duration=2,decision=dict(lines=[dict(start=.15,end=.45)]))
        shot = dict(id='S',dialogue=[dict(text='诶！',at=.2,until=.6)])
        self.assertEqual(preview_silent_dialogue_issues(None,[shot],[clip],'ffmpeg'),[])

    def test_v2_can_trade_frames_within_full_runtime_only(self):
        f = test_cut_length.CutLengthTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        file = f.root/'project.json'
        cfg = dict(json.loads(file.read_text()), audio_mode='native')
        file.write_text(json.dumps(cfg))
        board = json.loads((f.root/'shots.json').read_text())
        clips = [test_cut_length.clip(1, 0, 9.75),test_cut_length.clip(2, 0, 6.25)]
        with f.store.connect(f.path) as db:
            project = dict(db.execute('SELECT * FROM project').fetchone())
            source_edit.validate_cut(db,project,cfg,board,clips,rendered=True,version=2)
            with self.assertRaises(ValueError):
                source_edit.validate_cut(db,project,cfg,board,clips)
            with self.assertRaisesRegex(ValueError,'目标时长'):
                source_edit.validate_cut(db,project,cfg,board,[clips[0],test_cut_length.clip(2,0,6)],version=2)
        job = f.store.start_job(f.pid, dict(kind='edit',request_key='test-v2',cut_decisions=dict(version=2,clips=clips)))
        self.assertTrue(job)
