"""No real movie, speech engine, network or compiler is used here."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow.av_media import local_probe, packet_hashes


class OptionalProbeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.movie = Path(folder.name) / 'test movie.mp4'
        self.movie.write_bytes(b'fixture')
        self.clips = [dict(shot='A', start=3, end=5, placeholder=False)]

    @patch('video_flow.av_media.subprocess.run')
    def test_no_compiler_bad_path_or_placeholder_degrades(self, run):
        run.side_effect = FileNotFoundError()
        skipped = [dict(self.clips[0], placeholder=True)]
        local_probe(self.movie, skipped, 'zh-CN')
        local_probe(self.movie.with_suffix('.missing'), self.clips, 'zh-CN')
        run.assert_not_called()
        self.assertEqual(local_probe(self.movie, self.clips, 'zh-CN')['unavailable'], ['A'])

    @patch('video_flow.av_media.subprocess.run')
    def test_unavailable_permission_skips_audio_but_keeps_in_range_frames(self, run):
        run.side_effect = [subprocess.CompletedProcess([], 0, b'{"state":"unavailable"}'),
                           subprocess.CompletedProcess([], 0, json.dumps(dict(state='measured', frames=[
                               dict(time=t, faces=[]) for t in (2.99, 3, 4.99, 5)])))]
        result = local_probe(self.movie, self.clips, 'en-GB', binary='fake')
        self.assertEqual([x.args[0][1] for x in run.call_args_list], ['check', 'faces'])
        self.assertEqual([f['time'] for f in result['faces']['frames']], [3, 4.99])
        self.assertEqual(result['speech']['state'], 'unavailable')

    def test_audio_spool_removed_timestamps_clamped_and_timeout_isolated(self):
        audio_paths = []
        def invoke(cmd, **kw):
            self.assertNotIn('XAI_API_KEY', kw['env'])
            if cmd[1] == 'check':
                data = dict(state='ready')
            elif cmd[1] == 'speech':
                data = dict(state='measured', locale='zh-CN', on_device=True, words=[
                    dict(word='test', start=.5, end=2.1), dict(word='spill', start=2, end=3)])
            elif cmd[1] == 'faces':
                self.assertFalse(audio_paths[-1].exists())
                data = dict(state='measured', frames=[dict(time=float(cmd[3]), faces=[])])
            else:
                self.assertIn('-n', cmd)
                self.assertIn('0:a:0', cmd)
                audio_paths.append(Path(cmd[-1]))
                audio_paths[-1].touch()
                if len(audio_paths) > 1:
                    raise subprocess.TimeoutExpired(cmd, 40)
                data = {}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(data))
        self.clips.append(dict(shot='B', start=5, end=6, placeholder=False))
        with patch('video_flow.av_media.subprocess.run', side_effect=invoke):
            result = local_probe(self.movie, self.clips, 'zh-CN', binary='fake')
        self.assertNotEqual(*audio_paths)
        self.assertEqual(result['unavailable'], ['B'])
        self.assertEqual(result['speech']['words'], [dict(word='test', confidence=None, start=3.5, end=5)])
        self.assertEqual(self.movie.read_bytes(), b'fixture')

    def test_exclude_packets_at_and_after_last_cut(self):
        def invoke(cmd, **kw):
            for t in ('3.000000', '4.999999', '5.000000', '5.040000'):
                kw['stdout'].write(f'video|{t}|SHA256:{"a"*64}\n'.encode())
            return subprocess.CompletedProcess(cmd, 0)
        with patch('video_flow.av_media.subprocess.run', side_effect=invoke):
            self.assertEqual(packet_hashes(self.movie, self.clips)[0]['video'], 2)
