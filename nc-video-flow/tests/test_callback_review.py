"""Trace an optional pair from script handoff through an anonymous first view."""
import unittest
from unittest.mock import patch

import test_film_review as fixtures
from video_flow import creative_write, edit_review, film_timeline, screening
from video_flow.store import Conflict


class CallbackReviewTests(unittest.TestCase):
    def setUp(self):
        self.clips = [{'shot': f'S{i}', 'frame_count': 100, 'in': 1, 'out': 11}
                      for i in range(25)]
        self.shots = {clip['shot']: dict(execution=dict(cues=[
            dict(at=2, until=3, cue='白鞋先靠近'), dict(at=4, until=5, cue='停下')]),
            dialogue=[dict(at=4, until=5, text='明天我开店。')]) for clip in self.clips}
        self.clips[21]['decision'] = dict(lines=[dict(start=7, end=9)])
        self.plan = [dict(setup=dict(shot='S3', track='action', cue='白鞋', at=0),
                          payoff=dict(shot='S21', track='dialogue', cue='我开店', at=1),
                          change='弟弟主动接手')]

    def pairs(self):
        return film_timeline.callback_windows(self.plan, self.clips, 20, self.shots)

    def test_output_clock_follows_editor_not_old_plan(self):
        pair, = self.pairs()
        self.assertEqual(pair['setup']['window'], (15.5, 16))
        self.assertEqual(pair['payoff']['window'], (108, 109))
        del self.clips[21]['decision']
        self.assertEqual(self.pairs()[0]['payoff']['window'], (106.5, 107))
        self.clips[21]['decision'] = dict(lines=[])
        self.assertEqual(self.pairs(), [None])
        self.clips[21]['decision'] = dict(lines=[dict(start=.99, end=3)])
        self.assertEqual(self.pairs(), [None])

    def test_both_samples_fit_with_seams_even_on_long_cuts(self):
        frames = edit_review.story_instants(self.clips, 20, self.shots, callbacks=self.pairs())
        self.assertEqual(len(frames), 48)
        self.assertTrue({0, 2499, 315, 2170}.issubset(frames))
        for group in edit_review.instants(self.clips, 20):
            self.assertTrue(set(group[2:4]).issubset(frames))

    def test_no_time_for_stale_cut_missing_audio_or_duplicate_event(self):
        for change in [dict(placeholder=True), dict(padding=[{}]), dict(risks=['stale_input']),
                       dict(risks=['unverified_input']), {'in': 2.01}, {'out': 2.99}]:
            with self.subTest(change=change), patch.dict(self.clips[3], change):
                self.assertEqual(self.pairs(), [None])
        with patch.dict(self.clips[21], risks=['missing_audio']):
            self.assertEqual(self.pairs(), [None])
        with patch.dict(self.shots, clear=True):
            self.assertEqual(self.pairs(), [None])
        self.shots['S3']['execution']['cues'][1]['cue'] = '白鞋离开'
        self.assertEqual(self.pairs(), [None])
        self.assertNotIn('弟弟', film_timeline.callback_guide(self.pairs()))

    def test_empty_legacy_incomplete_and_untimed_pairs(self):
        self.assertEqual(film_timeline.callback_guide([]), '')
        self.assertIn('待复看', film_timeline.callback_guide(None))
        for track in ('hold', 'sound', 'sfx', 'narration'):
            with patch.dict(self.plan[0]['setup'], track=track):
                self.assertIsNone(self.pairs()[0]['setup']['window'])
                self.assertIn('落点待核', film_timeline.callback_guide(self.pairs()))
        guide = film_timeline.callback_guide(self.pairs() * 10)
        self.assertEqual(guide.count('弟弟主动接手'), 4)
        self.assertIn('其余 6 组', guide)
        self.plan.append(None)
        self.assertIsNone(self.pairs()[1])
        self.clips.append(self.clips[-1])
        self.assertIsNone(self.pairs())

    def test_only_second_pass_sees_intended_meaning(self):
        f = fixtures.FilmReviewTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.sample.update(callbacks=self.pairs(), clips=self.clips, shots=self.shots, fps=20)
        with patch.object(screening, 'run', side_effect=f.observe) as run:
            f.call()
        for phrase in ('弟弟主动接手', '白鞋', '我开店'):
            self.assertNotIn(phrase, str(run.call_args))
            self.assertIn(phrase, f.task.prompt)
        self.assertLess(f.task.prompt.index('先让门口的人入画'), f.task.prompt.index('弟弟主动接手'))
        self.assertNotIn('弟弟主动接手', str(f.view()['screening']))

    def test_real_engine_contract_before_creative_write(self):
        project = dict(film_review=1, creative_policy='enterprise-v1', creative_version=2)
        pair = dict(setup='B001', payoff='B003', setup_cue='敲门', payoff_cue='开门', change='终于肯见面')
        story = dict(viewing_promise='会不会见面', expectation='不见', effect='破冰',
                     arc=dict(hook='B001', turn='B002', payoff='B003'), callbacks=[pair])
        beats = ['B001', 'B002', 'B003']
        creative_write._story(project, story, beats)
        pair.update(payoff='B001')
        with self.assertRaisesRegex(Conflict, 'callbacks'):
            creative_write._story(project, story, beats)
        creative_write._story({}, story, beats)
