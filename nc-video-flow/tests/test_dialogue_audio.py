"""Offline preview evidence tests. Fixtures are short local PCM files only."""
import json
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from video_flow.dialogue_audio import analyze_audio
from video_flow.engine import environment


FFMPEG = shutil.which(environment(provider=False).get('FFMPEG_BIN') or 'ffmpeg')


def clip(start, end, *windows, source_in=0, placeholder=False):
    return dict(shot=f'S{start}', start=start, end=end, source_in=source_in, placeholder=placeholder,
                dialogue=[dict(text='测试', speaker='甲', delivery='on_screen', at=a, until=b) for a, b in windows])


def codes(row):
    return {item['code'] for item in row['issues']}


class DialogueAudioTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / '测试 空格.wav'

    def audio(self, *chunks):
        if not FFMPEG:
            self.skipTest('requires local ffmpeg with astats')
        with wave.open(str(self.path), 'wb') as wav:
            wav.setparams((2, 2, 48000, 0, 'NONE', ''))
            for duration, amplitude in chunks:
                # Opposite channels must not cancel to silence on measurement.
                samples = struct.pack('<hhhh', amplitude, -amplitude, -amplitude, amplitude)
                wav.writeframes(samples * round(duration * 24000))
        return self.path

    def test_one_decode_absolute_windows_antiphase_and_no_speech_verdict(self):
        audio = self.audio((.6, 8000), (.6, 0), (.6, 8000))
        clips = [clip(0, .6), clip(.6, 1.8, (2, 2.6), (2.6, 3.15), source_in=2)]
        with patch.dict('os.environ', {'XAI_API_KEY': 'test-only', 'VIDEO_FLOW_BOT_WEBHOOK_KEY': 'test-only'}), \
             patch('video_flow.dialogue_audio.subprocess.run', wraps=subprocess.run) as run:
            first, second = analyze_audio(audio, clips, ffmpeg=FFMPEG)
        run.assert_called_once()
        self.assertNotIn('XAI_API_KEY', run.call_args.kwargs['env'])
        self.assertNotIn('VIDEO_FLOW_BOT_WEBHOOK_KEY', run.call_args.kwargs['env'])
        self.assertEqual(first['status'], 'measured')
        self.assertTrue(first['tail_active'])
        self.assertFalse(second['head_active'])
        self.assertTrue(second['tail_active'])
        self.assertAlmostEqual(second['silence_ratio'], .5, places=2)
        self.assertEqual(second['silence_intervals'], [dict(start=.6, end=1.2)])
        self.assertEqual(second['dialogue_windows'][0]['start'], .6)
        self.assertEqual(second['dialogue_windows'][1]['silence_ratio'], 0)
        self.assertEqual(second['reaction_gap_seconds'], .05)
        self.assertEqual(codes(second), {'silent_dialogue', 'dialogue_near_cut'})
        self.assertEqual([issue['time'] for issue in second['issues']], [.6, 1.75])
        self.assertNotIn('通过', json.dumps(second, ensure_ascii=False, allow_nan=False))

    def test_trimmed_missing_and_invalid_source_windows(self):
        audio = self.audio((1.2, 7000))
        rows = analyze_audio(audio, [clip(.3, 1.2, (.1, .8), (.9, 1.5), (1.8, 2.3),
                                                 (None, 1.9), (1.8, float('nan')), source_in=1)])
        self.assertEqual(codes(rows[0]), {'dialogue_trimmed', 'dialogue_timing_missing'})
        self.assertEqual([i['level'] for i in rows[0]['issues']], ['blocker', 'warning', 'warning', 'info'])
        self.assertEqual([i['time'] for i in rows[0]['issues']], [.3, .3, 1.2, .3])
        self.assertIsNone(rows[0]['dialogue_windows'][0]['start'])
        self.assertEqual(rows[0]['dialogue_windows'][1]['end'], .8)
        self.assertIsNone(rows[0]['reaction_gap_seconds'])
        json.dumps(rows, allow_nan=False)

    def test_peaks_cut_and_reaction_gap(self):
        audio = self.audio((.6, 800), (.3, 16000), (.3, 32767))
        first, second = analyze_audio(audio, [clip(0, .6, (0, .4)), clip(.6, 1.2)])
        self.assertEqual(codes(first), {'short_reaction_gap'})
        self.assertAlmostEqual(first['reaction_gap_seconds'], .2)
        self.assertEqual(codes(second), {'audio_peak', 'cut_level_jump'})
        self.assertEqual({i['code']: i['time'] for i in second['issues']},
                         {'audio_peak': .9, 'cut_level_jump': .6})

    def test_short_track_is_not_silence_and_placeholder_is_not_audio(self):
        audio = self.audio((.6, 5000), (.3, 0))
        pending, partial, absent = analyze_audio(audio, [
            clip(0, .6, (0, .6), placeholder=True), clip(.6, 1.8, (0, .9)), clip(1.8, 2.1)])
        self.assertEqual(pending['status'], 'placeholder')
        self.assertIsNone(pending['rms_dbfs'])
        self.assertEqual(partial['status'], 'partial')
        self.assertEqual(codes(partial), {'audio_incomplete'})
        self.assertEqual(partial['coverage_seconds'], .3)
        self.assertIsNone(partial['tail_active'])
        self.assertIsNone(partial['dialogue_windows'][0]['silence_ratio'])
        self.assertEqual(absent['coverage_seconds'], 0)
        self.assertIsNone(absent['silence_ratio'])

    def test_empty_invalid_placeholder_and_excessive_duration_never_decode(self):
        with patch('video_flow.dialogue_audio.subprocess.run') as run:
            self.assertEqual(analyze_audio(self.path, []), [])
            rows = analyze_audio(self.path, [clip(0, .6, placeholder=True), clip(1, float('nan'))])
            self.assertEqual([r['status'] for r in rows], ['placeholder', 'unavailable'])
            self.assertEqual(analyze_audio(self.path, [clip(0, 1e10)])[0]['status'], 'unavailable')
            run.assert_not_called()

    def test_absent_stream_differs_from_decoder_failure(self):
        def missing(cmd, **kwargs):
            kwargs['stderr'].write(b"Stream map '0:a:0' matches no streams.")
            return subprocess.CompletedProcess(cmd, 1)
        with patch('video_flow.dialogue_audio.subprocess.run', side_effect=missing):
            rows = analyze_audio(self.path, [clip(0, 1, (.1, .5)), clip(1, 2)])
        self.assertEqual([r['status'] for r in rows], ['no_audio', 'no_audio'])
        self.assertEqual([r['issues'][0]['level'] for r in rows], ['blocker', 'warning'])
        self.assertIsNone(rows[0]['dialogue_windows'][0]['silence_ratio'])
        failed = analyze_audio(self.path, [clip(0, 1)], ffmpeg=self.path.parent / 'missing')[0]
        self.assertEqual(failed['status'], 'unavailable')
        self.assertEqual(codes(failed), {'audio_unavailable'})
        self.assertIsNone(failed['tail_active'])

    def test_intervals_are_bounded_and_missing_dialogue_window_keeps_warning(self):
        audio = self.audio(*([(.21, 0), (.09, 5000)] * 50), (.6, 0))
        first, last = analyze_audio(audio, [clip(0, 15), clip(15, 15.6, (None, None))])
        self.assertEqual(len(first['silence_intervals']), 32)
        self.assertTrue(first['silence_truncated'])
        self.assertAlmostEqual(first['silence_ratio'], .7)
        self.assertEqual(codes(last), {'dialogue_timing_missing', 'silent_dialogue'})


if __name__ == '__main__':
    unittest.main()
