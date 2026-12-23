"""Pure offline tests for timestamped ASR and mouth-motion hints."""
import copy
import json
import unittest

from video_flow.local_performance import annotate


def word(text, start, end, confidence=.9):
    return dict(word=text, start=start, end=end, confidence=confidence)


def frame(time, opening, x=.5):
    return dict(time=time, faces=[dict(x=x, y=.4, w=.2, open=opening)])


def codes(clip):
    return {item['code'] for item in clip['issues']}


class LocalPerformanceTests(unittest.TestCase):
    def test_unconfirmed_final_clause_has_replay_time_but_never_blocks(self):
        clip = dict(start=10, end=16, status='uninspected', issues=[dict(code='original')],
                    dialogue=[dict(text='钱我已经还了。不是这次。', delivery='on_screen', at=.3, until=6.3)])
        speech = dict(state='measured', words=[word('钱我已经', 10.14, 13.89), word('还了', 13.89, 15.24, .476)])
        faces = dict(state='measured', frames=[frame(10.32, .12), frame(10.40, .63)])
        original = copy.deepcopy((speech, faces))
        result = annotate([clip], speech, faces)
        self.assertIs(result[0], clip)
        self.assertEqual(clip['transcript'], '钱我已经还了')
        self.assertEqual(clip['speech_segments'][-1]['confidence'], .476)
        self.assertEqual(clip['status'], 'uninspected')
        self.assertEqual(clip['mouth_samples'][0]['time'], 10.32)
        self.assertIn('10.32', clip['mouth_note'])
        self.assertEqual(codes(clip), {'original', 'local_speech_uncertain', 'local_speech_tail_unconfirmed',
                                       'local_mouth_replay'})
        tail = next(i for i in clip['issues'] if i['code'].endswith('tail_unconfirmed'))
        self.assertEqual(tail['time'], 13.89)
        self.assertIn('不是这次', tail['message'])
        self.assertEqual(tail['level'], 'warning')
        before = copy.deepcopy(clip)
        annotate([clip], speech, faces)
        self.assertEqual(clip, before)
        self.assertEqual(original, (speech, faces))
        speech['words'].append(word('不是这次', 15.24, 15.8))
        annotate([clip], speech, faces)
        self.assertNotIn('local_speech_tail_unconfirmed', codes(clip))
        self.assertTrue(all(i.get('level') != 'blocker' for i in clip['issues']))

    def test_cross_cut_segment_is_not_duplicated_and_offscreen_requires_no_lips(self):
        left = dict(start=0, end=2, dialogue=[])
        right = dict(start=2, end=3, dialogue=[dict(text='Good now', delivery='offscreen_in_scene')])
        speech = dict(state='measured', words=[word('now', 2.5, 2.8), word('Good', 1.8, 2.4), word('Hey', .4, 1)])
        faces = dict(state='measured', frames=[frame(1.9, .1), frame(2, .2), frame(2.1, .7)])
        annotate([left, right], speech, faces)
        self.assertEqual(left['transcript'], 'Hey')
        self.assertEqual(right['transcript'], 'Good now')
        self.assertEqual(codes(left), {'local_unexpected_speech'})
        self.assertEqual(codes(right), {'local_speech_cross_cut'})
        self.assertEqual(right['issues'][0]['time'], 2)
        self.assertEqual(right['mouth_samples'][0]['time'], 2)
        self.assertIn('画外声', right['mouth_note'])

    def test_source_trim_missing_coverage_and_discontinuous_faces(self):
        clip = dict(start=10, end=12, source_in=2, dialogue=[
            dict(delivery='on_screen', at=2.2, until=2.9, text='hello'),
            dict(delivery='on_screen', start=11, end=11.8, text='goodbye')])
        faces = dict(state='measured', frames=[frame(10.22, .1, .1), frame(10.32, .7, .9), frame(11.1, .2, .9)])
        annotate([clip], dict(state='measured', words=[word('goodbye', 11.12, 11.7)]), faces)
        self.assertEqual(codes(clip), {'local_speech_unconfirmed'})
        self.assertEqual(clip['issues'][0]['time'], 10.2)
        self.assertIn('未定位', clip['mouth_note'])

    def test_unavailable_malformed_or_placeholder_never_becomes_a_verdict(self):
        clip = dict(start=0, end=2, dialogue=[dict(delivery='on_screen', text='hello')])
        placeholder = dict(start=2, end=3, placeholder=True)
        annotate([clip, placeholder], dict(state='unavailable', words=[word('old', 0, 1)]), None)
        self.assertEqual(clip['transcript'], '')
        self.assertIn('local_speech_unavailable', codes(clip))
        self.assertIn('不足', clip['mouth_note'])
        self.assertNotIn('status', clip)
        speech = dict(state='measured', words=[word('bad', float('nan'), 1), word('old', 2.1, 2.9)])
        faces = dict(state='measured', frames=[frame(.4, float('inf')), frame(2.4, .4)])
        annotate([clip, placeholder], speech, faces)
        self.assertEqual(codes(clip), {'local_speech_unconfirmed'})
        self.assertEqual(placeholder['speech_segments'], [])
        self.assertEqual(placeholder['mouth_samples'], [])
        self.assertEqual(placeholder['issues'], [])
        json.dumps([clip, placeholder], allow_nan=False)

    def test_mouth_motion_is_local_to_each_on_screen_line(self):
        clip = dict(start=0,end=3,dialogue=[
            dict(start=0,end=1,delivery='on_screen'),dict(start=1,end=2,delivery='offscreen_in_scene'),
            dict(start=2,end=3,delivery='on_screen')])
        frames=[frame(.1,.1,.24),frame(.2,.8,.24),frame(1.5,.1,.5),frame(1.6,1,.5),
                frame(2.75,.4,.78),frame(2.85,.1,.78)]
        annotate([clip],None,dict(state='measured',frames=frames))
        a,b,c=clip['dialogue']
        self.assertEqual(a['mouth_cue']['position'],'左侧')
        self.assertEqual(a['mouth_cue']['replay_start'],0)
        self.assertNotIn('mouth_cue',b)
        self.assertEqual(c['mouth_cue']['position'],'右侧')
        self.assertEqual(c['mouth_cue']['replay_end'],3)
        annotate([clip],None,None)
        self.assertTrue(all('mouth_cue' not in line for line in clip['dialogue']))


if __name__ == '__main__':
    unittest.main()
