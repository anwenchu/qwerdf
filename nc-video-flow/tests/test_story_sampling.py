"""Read-only frame scheduling. No decoder, encoder, provider or project writes."""
import unittest
from unittest.mock import patch

from video_flow import edit_review


class StorySamplingTests(unittest.TestCase):
    def test_opening_seams_payoff_and_last_reaction(self):
        clips=[dict(shot=s,frame_count=n) for s,n in zip('ABC',(120,48,72))]
        shots={'C':dict(dialogue=[dict(at=1.15,until=1.8)])}
        points=edit_review.story_instants(clips,24,shots)
        self.assertEqual(points,sorted(set(points)))
        self.assertTrue({0,8,118,119,120,121,166,167,168,169,192,203,211,216,231,239}<=set(points))
        self.assertLessEqual(len(points),48)

    def test_source_trim_and_constant_speed_decisions(self):
        # Four source seconds play in two seconds, after a one-second intro.
        cut=dict(shot='B',frame_count=50,decision=dict(
            keep=[dict(start=2.4,end=3.2)],lines=[dict(start=4,end=4.8)]),
            **{'in':2,'out':6})
        points=edit_review.story_instants([dict(frame_count=25),cut],25)
        self.assertTrue({25+10,25+14,25+20,25+30,25+34,25+40}<=set(points))
        self.assertEqual(points[-1],74)

    def test_marked_line_does_not_consume_a_second_slot_for_old_plan(self):
        clip={'in':1,'out':5,'frame_count':48,'decision':{'lines':[dict(start=2,end=3)]}}
        shot=dict(dialogue=[dict(at=3,until=4)])
        self.assertEqual(list(edit_review._beat_frames(clip,shot,24)),[18,23,29])

    def test_rehearsal_bounds_do_not_spill_into_adjacent_shots(self):
        clip=dict(shot='A',frame_count=75,**{'in':2,'out':5})
        action=dict(execution=dict(cues=[dict(at=1,until=1.5),dict(at=2.4,until=2.8),
                                          dict(at=4.88,until=5.3),dict(at=5.1,until=6)]))
        self.assertEqual(list(edit_review._beat_frames(clip,action,25)),[15,19,25,73,74,74])

    def test_long_and_tiny_cuts_keep_selected_neighbours_within_budget(self):
        clips=[dict(shot=str(i),frame_count=60) for i in range(110)]
        shots={c['shot']:dict(dialogue=[dict(at=.75,until=1.12)]) for c in clips}
        points=edit_review.story_instants(clips,24,shots)
        self.assertEqual(len(points),48)
        self.assertEqual((points[0],points[-1]),(0,6599))
        for group in edit_review.instants(clips,24):
            self.assertTrue(set(group[2:4])<=set(points))
        self.assertEqual(edit_review.story_instants([dict(frame_count=1)]*3,24),[0,1,2])

    def test_long_cut_reserves_the_turn_before_spreading_other_beats(self):
        clips=[dict(shot=str(i),frame_count=100) for i in range(25)]
        shots={c['shot']:dict(execution=dict(cues=[dict(at=1,until=1.5,cue='放下筷子')]))
               for c in clips}
        shots['11']['cinema']=dict(reveal=dict(turn='放下筷子'))
        points=edit_review.story_instants(clips,20,shots)
        self.assertTrue({1116,1125,1129,1134}<=set(points))
        self.assertEqual(len(points),48)
        for group in edit_review.instants(clips,20):
            self.assertTrue(set(group[2:4])<=set(points))

    def test_legacy_and_malformed_optional_anchors_keep_interior_samples(self):
        plain=[dict(shot='x',frame_count=n) for n in (24,72)]
        fallback=edit_review.story_instants(plain,24)
        self.assertTrue({0,23,24,48,60,72,95}<=set(fallback))
        shots={'x':dict(execution=None,dialogue=[{},dict(at=.4,until=float('nan'))])}
        damaged=[dict(c,decision={'lines':['?'],'keep':None}) for c in plain]
        self.assertEqual(edit_review.story_instants(damaged,24,shots),fallback)
        with self.assertRaises(ValueError):edit_review.story_instants([],24)
        with self.assertRaises(ValueError):edit_review.story_instants(plain,0)

    def test_only_current_rehearsal_and_native_lines_guide_the_sampler(self):
        project=dict(path='/tmp/unused')
        line=dict(at=.1,until=.5)
        shots=dict(shots=[dict(id=x,dialogue=[line]) for x in 'abc'])
        clips=[dict(shot='a',input_fingerprint='A'),dict(shot='b',input_fingerprint='old'),dict(shot='c')]
        for mode in ('native','external'):
            with patch('video_flow.av_inputs.current',return_value=dict(a='A',b='B')), \
                 patch('video_flow.av_media.read_json',side_effect=[shots,dict(audio_mode=mode)]):
                result=edit_review._current_shots(project,clips)
                self.assertEqual(list(result),['a'])
                self.assertEqual(result['a']['dialogue'],[line] if mode=='native' else [])
