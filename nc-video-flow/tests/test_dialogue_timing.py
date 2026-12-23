"""Source, edit and listening clocks. No media, external engine or network."""
import unittest
from unittest.mock import patch

from video_flow import av_review, dialogue_audio, film_timeline, local_performance
from video_flow.av_evidence import apply_evidence
from video_flow.dialogue_timing import dialogue_windows
from video_flow.executor import preview_silent_dialogue_issues


class DialogueTimingTests(unittest.TestCase):
    def setUp(self):
        self.clip = {'shot': 'A', 'in': 1, 'out': 5, 'duration': 2, 'frame_count': 48}
        self.line = dict(at=3, until=4, text='到家了', speaker='奶奶', delivery='on_screen')
        self.shot = dict(id='A', seconds=5, dialogue=[self.line], cinema=dict(reveal=dict(turn='到家了')))

    def review(self, lead=0):
        items = [dict(shot='前镜', duration=lead)] if lead else []
        c = av_review.timeline([*items, self.clip])[-1]
        c['dialogue'] = av_review._dialogue(self.shot, c)
        c['signature'] = 'A'
        return c

    def audio(self):
        # First second is quiet. The only sound is at edited time 1–1.5.
        levels = [-90] * 33 + [-10] * 17 + [-90] * 17
        return patch.object(dialogue_audio, '_decode', return_value=('measured', (levels, levels, 2)))

    def test_same_landing_for_guide_audio_lips_and_preview(self):
        self.assertEqual(film_timeline.reveal_windows(self.clip, self.shot, 2), [('转折', '到家了', (1, 1.5))])
        c = self.review()
        line = c['dialogue'][0]
        self.assertEqual((line['start'], line['end'], line['timing_source'], line['trimmed']),
                         (1, 1.5, 'planned', False))
        with self.audio():
            row = dialogue_audio.analyze_audio(None, [c])[0]
            issues = preview_silent_dialogue_issues(None, [self.shot], [self.clip], None)
        self.assertEqual(row['issues'], [])
        self.assertEqual(row['reaction_gap_seconds'], .5)
        self.assertEqual(row['dialogue_windows'][0]['silence_ratio'], 0)
        self.assertEqual(issues, [])
        self.check_performance(c, 1.1)

    def check_performance(self, c, t):
        speech = dict(state='measured', words=[dict(word='到家了', start=t, end=t+.2, confidence=.9)])
        frames = [dict(time=s, faces=[dict(x=.4, y=.4, w=.2, open=v)])
                  for s, v in [(t-.5, .1), (t-.4, .9), (t, .1), (t+.1, .3)]]
        local_performance.annotate([c], speech, dict(state='measured', frames=frames))
        self.assertEqual([i['code'] for i in c['issues']], ['local_mouth_replay'])
        self.assertEqual(c['dialogue'][0]['mouth_cue']['start'], t)

    def test_mark_has_priority_and_actual_listening_times_are_never_scaled_twice(self):
        self.clip['decision'] = dict(lines=[dict(start=2, end=3)])
        c = self.review(8)
        line = c['dialogue'][0]
        self.assertEqual((line['at'], line['until'], line['marked_start'], line['marked_end']), (3, 4, 2, 3))
        self.assertEqual((line['start'], line['end'], line['timing_source']), (8.5, 9, 'marked'))
        self.check_performance(c, 8.6)
        guide = film_timeline.build([self.clip], 24, {'A': self.shot})
        self.assertIn('对白标注 0.50–1.00', guide)
        self.assertIn('拟转折0.50–1.00', guide)
        with self.audio():
            row = dialogue_audio.analyze_audio(None, [self.review()])[0]
            issues = preview_silent_dialogue_issues(None, [self.shot], [self.clip], None)
        self.assertEqual(row['dialogue_windows'][0]['timing_source'], 'marked')
        self.assertEqual(row['issues'][0]['code'], 'silent_dialogue')
        self.assertIn('A：对白标注区间近乎静音，需试听核对', issues)
        observed = dict(start=.6, end=.8, heard='到家了', speaker='奶奶', delivery='on_screen')
        evidence = dict(clips=[dict(shot='A', signature='A', lines=[observed])])
        def timings():
            result = apply_evidence(dict(clips=[c], cuts=[]), evidence)
            return [i['time'] for i in result['clips'][0]['issues'] if i['code'] == 'evidence_timing']
        self.assertEqual(timings(), [])
        observed.update(start=1.1, end=1.4)
        self.assertEqual(timings(), [9.1])

    def test_missing_or_ambiguous_marks_cannot_be_used_to_claim_a_trim_or_mouth_motion(self):
        self.line.update(at=7, until=8)
        for marks in (None, [], [{}], [dict(start=False, end=2)], [dict(start=2, end=1)],
                      [dict(start=1, end=2), dict(start=3, end=4)]):
            with self.subTest(marks=marks):
                self.clip['decision'] = dict(lines=marks)
                c = self.review()
                line = c['dialogue'][0]
                self.assertEqual((line['timing_source'], line['trimmed'], line['start']), ('unknown', None, None))
                with self.audio():
                    row = dialogue_audio.analyze_audio(None, [c])[0]
                self.assertEqual([i['code'] for i in row['issues']], ['dialogue_timing_missing'])
                self.assertIn('对白时窗缺损', film_timeline.build([self.clip], 24, {'A': self.shot}))
                frames = [dict(time=t, faces=[dict(x=.4, y=.4, w=.2, open=t)]) for t in (.5, .6)]
                local_performance.annotate([c], None, dict(state='measured', frames=frames))
                self.assertNotIn('mouth_cue', line)

    def test_slowdown_true_trim_and_padding(self):
        self.clip.update({'in': 2, 'out': 3})
        lines = [dict(at=1, until=1.8), dict(at=1.9, until=2.25), dict(at=2.5, until=2.9)]
        first, middle, last = dialogue_windows(lines, self.clip, 6, 8)
        self.assertEqual((first['start'], first['trimmed'], first['cut_at']), (None, True, 6))
        self.assertEqual((middle['start'], middle['end'], middle['trimmed']), (6, 6.5, True))
        self.assertEqual((last['start'], last['end'], last['trimmed']), (7, 7.8, False))
        self.clip.update(padding=[dict(start=1, end=2)])
        self.assertTrue(all(w['trimmed'] is None for w in dialogue_windows(lines, self.clip, 6, 8)))

    def test_cross_cut_pause_uses_retained_windows_only(self):
        other = dict(self.clip, shot='B', decision=dict(lines=[dict(start=1.1, end=2)]))
        left, right = av_review.timeline([self.clip, other])
        for c in [left, right]:
            c.update(dialogue=av_review._dialogue(self.shot, c), signature=c['shot'], audio={}, verifiable=True)
        gap = av_review._cut(left, right, [])['pause_seconds']
        self.assertEqual(gap, .55)
        self.line.update(until=5.02)
        left['dialogue'] = av_review._dialogue(self.shot, left)
        self.assertIsNone(av_review._cut(left, right, [])['pause_seconds'])

    def test_untimed_line_cannot_inherit_other_speakers_mouth_or_words(self):
        self.line.pop('until')
        c = self.review()
        speech = dict(state='measured', words=[dict(word='今天周几', start=1, end=1.2, confidence=.9)])
        frames = [dict(time=t, faces=[dict(x=.4, y=.4, w=.2, open=t)]) for t in (.5, .6)]
        local_performance.annotate([c], speech, dict(state='measured', frames=frames))
        self.assertEqual(c['transcript'], '今天周几')
        self.assertEqual(c['issues'], [])
        self.assertNotIn('mouth_cue', c['dialogue'][0])
