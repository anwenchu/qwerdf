"""No providers, engine calls, media writes or model scores."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_flow import performance_windows as replay, rehearsal
from video_flow.production_prompt import creative_instructions


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)/'production'
        self.path.mkdir()
        (self.path/'project.json').write_text('{"fps":24}')
        self.project=dict(path=str(self.path.parent),shots=[dict(engine_id='A',segment_id='seg')])
        self.shot=dict(id='A',seconds=4,edit={'in':.5,'out':3.5},cinema=dict(focus='她的视线'),
                       execution=dict(cues=[dict(at=1,until=1.8,cue='把信塞回去')]),
                       dialogue=[dict(at=1.5,until=3,speaker='他',text='看过了？',listener_reaction='她移开视线')])

    def read(self):
        (self.path/'shots.json').write_text(json.dumps({'shots':[self.shot]}))
        return rehearsal.segment(self.project,dict(id='seg',start=10,end=13))

    def test_rehearsal_distinguishes_trim_handles_and_in_shot_reaction(self):
        report=self.read()
        self.assertEqual((report['target_frames'],report['planned_frames'],report['source_spare_frames']),(72,72,24))
        shot=report['shots'][0]
        self.assertEqual((shot['handles'],shot['tail_frames']),([12,12],12))
        self.assertIn('重叠',shot['check'][0])
        self.assertIn('移开视线',shot['beats'][1][2])
        self.assertIn('反应互换',creative_instructions('剧本','p'))
        self.assertIn('优先同镜',creative_instructions('分镜','p'))

    def test_per_source_rounding_and_explicit_null_out(self):
        self.project.update(api_seconds=10)
        self.project['shots'].append(dict(engine_id='B',segment_id='seg'))
        self.shot.update(seconds=10,edit={'in':1,'out':3.12},dialogue=[],execution={})
        other = dict(id='B',seconds=10,edit={'in':0,'out':None})
        (self.path/'shots.json').write_text(json.dumps({'shots':[self.shot,other]}))
        report = rehearsal.segment(self.project,dict(id='seg',start=5,end=17.12))
        self.assertEqual((report['target_frames'],report['planned_frames']),(290,290))
        self.assertAlmostEqual(report['shots'][0]['keep'][1],1+50/24)
        self.assertNotIn('check',report)

    def test_no_spare_and_no_room_after_last_word(self):
        self.shot.update(seconds=3,edit={})
        data=self.read()
        self.assertIn('无额外',data['check'])
        self.assertEqual(data['shots'][0]['tail_frames'],0)
        self.shot['dialogue'][0]['until']=float('nan')
        self.assertNotIn('source_spare_frames',self.read())

    def test_wrong_shot_or_cut_does_not_invent_slack(self):
        self.shot['edit']['out']=5
        self.assertIn('check',self.read())
        self.shot.update(id='B',edit={})
        self.assertNotIn('shots',self.read())

    def test_response_can_follow_a_cut_but_never_run_past_the_movie(self):
        clip={'in':1,'out':3,'decision':{'lines':[{'start':2,'end':3}]}}
        rows=replay.locate(self.shot,clip,4,5,5.25)
        self.assertEqual(rows,[dict(label='动作与反馈',start=3.8,end=4.95),
                               dict(label='收声与反应',start=4.35,end=5.25)])
        for key in ('placeholder','padding'):
            self.assertFalse(replay.locate(self.shot,dict(clip,**{key:True}),4,5,6))
        self.assertFalse(replay.locate({},clip,4,5,6))

    def test_audio_and_movement_are_technical_only_and_require_same_media(self):
        movie=self.path/'fixture.mp4'
        movie.write_bytes(b'inert')
        source=dict(movie=str(movie),duration=4,source_sha256=replay.av_media.sha(movie),
                    audio_track=True,shot=self.shot)
        with patch.object(replay.av_media,'motion_samples',return_value=[{'samples':8,'near_still_seconds':.25}]*2), \
             patch.object(replay.dialogue_audio,'_decode',return_value=('measured',([-18.]*134,[-9.]*134,4))):
            result=replay.take(source)
            for text in ('收声与反应','动作与反馈','-18 dBFS','0.25 秒','口型留待核'):
                self.assertIn(text,result)
            self.assertNotIn('通过',result)
            movie.write_bytes(b'changed')
            self.assertIn('失效',replay.take(source))

    def test_replay_plan_is_bounded_even_for_long_films(self):
        sample=dict(movie=self.path/'fixture.mp4',duration=80,fps=24,
                    clips=[dict(shot=str(i),frame_count=96) for i in range(20)],
                    shots={str(i):self.shot for i in range(20)})
        text=replay.cut(sample)
        self.assertLessEqual(text.count('–'),4)
        self.assertIn('动作与反馈',text)
        self.assertIn('收声与反应',text)
        self.assertIn('79.65',text)
