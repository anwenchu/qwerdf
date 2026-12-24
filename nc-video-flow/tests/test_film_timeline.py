import unittest

from video_flow.film_timeline import build, music_guide, reveal_windows


def clip(sid, n=48, **extra):
    return dict(shot=sid, frame_count=n, **extra)


def shot(scene, lines=(), cue=None):
    return dict(cinema=dict(scene=scene), dialogue=list(lines),
                execution=dict(cues=[cue] if cue else []))


class FilmTimelineTests(unittest.TestCase):
    def setUp(self):
        self.clips = [clip('A'), clip('B'), clip('C')]
        self.shots = {
            'A': dict(shot('车站', [dict(at=.25, until=1.75, speaker='甲',
                                         listener_reaction='孩子望向空座')]),
                      sound=dict(bridge='站内广播被海浪声盖过')),
            'B': shot('次日海边', cue=dict(at=.5, until=1, cue='捡起湿车票')),
            'C': shot('船舱', [dict(at=.5, until=1, speaker='乙')]),
        }
        self.sha = 'a'*64
        self.summary = dict(video_sha256=self.sha, shots=3, cuts=2, failed=0, unverified=1,
                            findings=[dict(level='warning', time=1.9, message='核查广播音量')])

    def test_cross_scene_countershot_and_tail_are_locators_not_silence(self):
        guide = build(self.clips, 24, self.shots, target_seconds=6.25)
        for text in ('144帧，6.00秒，目标6.25秒，相差-0.25秒', '站内广播被海浪声盖过',
                     '孩子望向空座', '2.00–4.00 B 次日海边', '排演2.50–3.00「捡起湿车票」',
                     '跨镜 1.75→4.50（+2.75秒）', '末句窗尾 5.00 到收尾余 1.00 秒',
                     '句间不等于静音', '缺同版音画检查'):
            self.assertIn(text, guide)

    def test_plans_do_not_claim_measured_tone_or_music(self):
        self.shots['A']['dialogue'][0]['delivery_notes'] = '尾音收住'
        self.assertIn('拟语气「尾音收住」', build(self.clips,24,self.shots))
        self.assertNotIn('尾音收住', build([clip('A',placeholder=True)],24,self.shots))
        self.assertEqual(music_guide(None,4),'')
        self.assertIn('0.300–1.500',music_guide([dict(start=.3,duration=1.2)],4))
        self.assertIn('待核',music_guide([dict(start=3,duration=1.2)],4))
        self.assertIn('待核',music_guide([{}],4))

    def test_independent_bridges_can_overlap_and_keep_private_paths_out(self):
        parts=[dict(start=.5,duration=2,file='secret.wav'),dict(start=1.5,duration=1.5)]
        note=music_guide(parts,3,bridges=True)
        self.assertIn('跨镜声计划',note)
        self.assertIn('0.500–2.500、1.500–3.000',note)
        self.assertNotIn('secret',note)
        self.assertIn('待核',music_guide(parts,2,bridges=True))
        self.assertIn('待核',music_guide(parts,3))

    def test_fps_source_trim_retime_and_editor_marks(self):
        c = clip('A', 60, **{'in': 1, 'out': 5},
                 decision=dict(keep=[dict(start=2, end=4, action='把手放开')],
                               lines=[dict(start=1.5, end=3.5)]))
        guide = build([c], 30, self.shots)
        self.assertIn('选剪0.50–1.50「把手放开」', guide)
        self.assertIn('对白标注 0.25–1.25', guide)
        self.assertNotIn('拟对白', guide)
        self.assertIn('到收尾余 0.75 秒', guide)

    def test_intentional_hold_and_selected_motion_are_separate_from_plans(self):
        self.shots['A']['dialogue'][0]['text'] = '还回来吗？'
        self.shots['A']['execution']['hold'] = '保持空座入画'
        self.clips[1]['decision'] = dict(keep=[dict(start=.45, end=1.25, action='手指离开车票')])
        guide = build(self.clips, 24, self.shots)
        for text in ('拟保持「保持空座入画」', '拟对白甲 0.25–1.75「还回来吗？」',
                     '排演2.50–3.00「捡起湿车票」', '选剪2.45–3.25「手指离开车票」'):
            self.assertIn(text, guide)

    def test_no_inference_through_stale_padded_or_missing_source(self):
        for mid, shot_b in ((clip('B'), {}), (clip('B', placeholder=True), self.shots['B']),
                            (clip('B', padding=[{}]), self.shots['B']),
                            (clip('B', out=float('nan')), self.shots['B'])):
            guide = build([clip('A'), mid, clip('C')], 24, dict(self.shots, B=shot_b))
            self.assertNotIn('捡起湿车票', guide)
            self.assertNotIn('跨镜 1.75', guide)
            self.assertIn('1镜缺有效对白或来源时窗', guide)
        guide = build(self.clips, 24, dict(self.shots, C={}))
        self.assertNotIn('末句窗尾', guide)

    def test_truncated_actions_and_malformed_lines_do_not_become_evidence(self):
        bad = shot('黄昏', cue=dict(at=1, until=3, cue='被裁掉的动作'))
        bad.update(dialogue=[dict(at=True, until=1)])
        guide = build(self.clips, 24, dict(self.shots, B=bad))
        self.assertIn('动作时窗缺损', guide)
        self.assertIn('对白时窗缺损', guide)
        self.assertNotIn('被裁掉的动作', guide)
        self.assertNotIn('跨镜 1.75', guide)

    def test_av_summary_requires_same_output_and_counts(self):
        for sha, summary in ((None, self.summary), ('b'*64, self.summary),
                             (self.sha, dict(self.summary, cuts=4))):
            guide = build(self.clips, 24, self.shots, video_sha256=sha, av=summary)
            self.assertNotIn('核查广播音量', guide)
        guide = build(self.clips, 24, self.shots, video_sha256=self.sha, av=self.summary)
        self.assertIn('待核1项', guide)
        self.assertIn('1.90 秒「核查广播音量」', guide)
        self.assertNotIn('实测低电平', guide)

    def test_full_report_only_reports_measured_quiet_spans(self):
        rows = [dict(shot=c['shot'], audio=dict(status='unavailable',
                silence_intervals=[dict(start=0, end=2)])) for c in self.clips]
        rows[1]['audio'] = dict(status='measured', silence_intervals=[dict(start=2.25, end=2.75)])
        av = dict(video_sha256=self.sha, summary=self.summary, clips=rows)
        guide = build(self.clips, 24, self.shots, av=av, video_sha256=self.sha)
        self.assertIn('实测低电平片段 2.25–2.75', guide)
        rows.reverse()
        self.assertNotIn('实测低电平', build(self.clips, 24, self.shots, av=av, video_sha256=self.sha))

    def test_long_film_keeps_edges_and_caps_prompt(self):
        clips = [clip(f'S{i}') for i in range(500)]
        shots = {c['shot']: shot('夜\n' * 500, cue=dict(at=.2, until=.7, cue='动作' * 500)) for c in clips}
        guide = build(clips, 24, shots)
        self.assertIn('节选8镜', guide)
        self.assertIn('0.00–2.00 S0', guide)
        self.assertIn('998.00–1000.00 S499', guide)
        self.assertLess(len(guide), 2000)
        self.assertNotIn('末句窗尾', guide)
        self.assertNotIn('夜\n夜', guide)

    def test_key_line_uses_editor_mark_in_retimed_cut_and_survives_long_summary(self):
        clips = [clip(f'S{i}') for i in range(25)]
        shots = {c['shot']: shot('饭桌') for c in clips}
        clips[11].update({'in': 1, 'out': 5, 'decision': {'lines': [dict(start=2, end=3)]}})
        turn = shots['S11']
        turn['cinema']['reveal'] = dict(turn='这次')
        turn['dialogue'] = [dict(at=3, until=4, text='妈，这次我真回来吃')]
        guide = build(clips, 24, shots)
        self.assertIn('节选8镜', guide)
        self.assertIn('22.00–24.00 S11', guide)
        self.assertIn('拟转折22.50–23.00「这次」', guide)

    def test_missing_ambiguous_or_unretained_reveal_cannot_claim_exact_time(self):
        target = shot('站台', [dict(at=0, until=.8, text='末班车'), dict(at=1, until=2, text='末班车')])
        target['cinema']['reveal'] = dict(turn='末班车', payoff='广播', hook=42)
        for c in (clip('A'), clip('A', **{'in': 2, 'out': 4}), clip('A', decision={'lines':[{}]})):
            self.assertEqual(reveal_windows(c, target, 2), [('转折','末班车',None), ('回报','广播',None)])
        self.assertEqual(reveal_windows(clip('A', padding=[{}]), target, 2), [])
        self.assertEqual(reveal_windows(clip('A', placeholder=True), target, 2), [])


if __name__ == '__main__':
    unittest.main()
