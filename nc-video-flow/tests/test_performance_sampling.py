"""Offline checks for one take, without creating or submitting video."""
import hashlib
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from video_flow.video_frames import _frame_indices, frame_times, sample_targets, snapshot, source_bounds
from video_flow.visual_attachments import cleanup


class PerformanceSampling(unittest.TestCase):
    def test_source_edges_contact_and_line_reaction_within_one_sheet(self):
        shot = {'edit': {'in': 1, 'out': 5},
                'cinema': {'reveal': {'turn': '撕开信封'}},
                'execution': {'cues': [dict(at=1.25, until=1.6, cue='撕开信封'),
                                       dict(at=3.5, until=4, cue='低头')]},
                'dialogue': [dict(at=2, until=3, text='寄错了。')]}
        self.assertEqual(sample_targets(shot, 6), [1, 1.6, 1.8, 2.5, 3.2, 5])
        times = [i / 24 for i in range(144)]
        indices = _frame_indices(times, sample_targets(shot, 6))
        self.assertEqual(indices, [24, 38, 43, 60, 77, 119])

    def test_old_or_broken_plans_do_not_prevent_review(self):
        old = {'edit': {'in': True, 'out': 3}, 'execution': {'cues': [None, dict(at=2, until=7)]},
               'dialogue': [dict(at=1, until=float('nan')), dict(at=False, until=1)]}
        for shot in (None, {}, old):
            self.assertEqual(sample_targets(shot, 5), [0, 1, 2, 3, 4, 5])

    def test_generator_tail_is_excluded_when_the_edit_has_no_out(self):
        self.assertEqual(source_bounds(dict(seconds=2, edit={'in': .25}), 2.041667), (.25, 2))
        self.assertEqual(source_bounds(dict(seconds=2, edit={'out': 2.1}), 2.041667), (0, 2.041667))
        self.assertEqual(source_bounds(dict(seconds=6), 4.25), (0, 4.25))

    def test_irregular_frame_times_short_takes_and_exclusive_out(self):
        times = [0, .01, .25, .28, .37, 1.5, 1.72, 1.76, 1.99]
        targets = sample_targets({'edit': {'in': .26, 'out': 1.76}}, 2)
        self.assertEqual(_frame_indices(times, targets), [3, 4, 5, 6])
        self.assertEqual(_frame_indices([0], sample_targets({}, .2)), [0])

    def test_invalid_pts_are_not_replaced_with_plan_times(self):
        for raw in ([0, .3, .2], [0, 'N/A'], [], [0, 'inf']):
            data = dict(format={}, frames=[dict(best_effort_timestamp_time=t) for t in raw])
            result = CompletedProcess([], 0, json.dumps(data))
            with patch('video_flow.video_frames.subprocess.run', return_value=result), self.assertRaises(ValueError):
                frame_times('take.mp4')

    def test_sheet_is_bound_to_decoded_pts_after_board_change(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'take.mp4'
            source.write_bytes(b'mock')
            take = dict(id='t', shot_id='S1', file=source.name, status='downloaded', fingerprint='old',
                        sha256=hashlib.sha256(source.read_bytes()).hexdigest())
            (root / 'tasks.json').write_text(json.dumps({'takes': [take]}))
            (root / 'project.json').write_text('{"audio_mode":"native"}')
            (root / 'shots.json').write_text('{"shots":[{"id":"S1","edit":{"in":1,"out":2}}]}')
            keys = dict(segment_id='s', shot_id='h', segment_version=1, script_id='v')
            project = dict(path=tmp, engine_dir='.', shots=[dict(id='h', segment_id='s', engine_id='S1')],
                           segments=[dict(id='s', script_id='v', version=1)],
                           jobs=[dict(id='j', kind='video', state='completed', engine_take='t', **keys)],
                           assets=[dict(path=source.name, state='candidate', kind='video', **keys)])

            def decode(command, **kwargs):
                if '-vf' in command:
                    self.assertIn("select='eq(n,0)+eq(n,1)+eq(n,2)'", command[command.index('-vf') + 1])
                    Path(command[-1]).write_bytes(b'sheet')
                    return CompletedProcess(command, 0)
                if '-select_streams' in command:
                    data = dict(format=dict(start_time=2),
                                frames=[dict(best_effort_timestamp_time=t) for t in (2, 3.05, 3.91)])
                else:
                    data = dict(format=dict(start_time=2, duration=2), streams=[dict(codec_type='video')])
                return CompletedProcess(command, 0, json.dumps(data))

            with patch('video_flow.av_inputs.current', return_value={'S1': 'new'}), \
                 patch('video_flow.video_frames.subprocess.run', side_effect=decode):
                directory, _, meta = snapshot(project, root, 'j')
                try:
                    self.assertEqual(meta['sample_times'], [0, 1.05, 1.91])
                    self.assertEqual(meta['movie'], str(source.resolve()))
                    self.assertEqual(meta['shot'], {})
                finally:
                    cleanup(directory)
