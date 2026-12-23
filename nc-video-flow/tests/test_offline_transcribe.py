import json
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from tools.offline_transcribe import transcribe


class OfflineTranscriptionSafetyTests(unittest.TestCase):
    def test_missing_permission_does_not_read_video_or_extract_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'video.mp4').touch()
            check = CompletedProcess([], 0, json.dumps({
                'authorization': 'not_determined', 'available': True, 'on_device': True,
            }), '')
            with patch('tools.offline_transcribe.subprocess.run', return_value=check) as run, \
                 patch('tools.offline_transcribe._sha256', side_effect=AssertionError('video was read')):
                with self.assertRaisesRegex(ValueError, '尚未获得本机语音识别权限'):
                    transcribe(root, 'video.mp4', 'zh-CN')
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][1:], ['check', 'zh-CN'])

    def test_non_device_result_is_rejected_and_temporary_audio_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'video.mp4').write_bytes(b'local fixture')
            ffmpeg = root / 'ffmpeg'
            ffmpeg.touch()
            temporary_audio = []

            def run(command, **kwargs):
                if command[1] == 'check':
                    return CompletedProcess(command, 0, json.dumps({
                        'authorization': 'authorized', 'available': True, 'on_device': True,
                    }), '')
                if command[0] == str(ffmpeg):
                    audio = Path(command[-1])
                    audio.write_bytes(b'audio fixture')
                    temporary_audio.append(audio)
                    return CompletedProcess(command, 0, b'', b'')
                return CompletedProcess(command, 0, json.dumps({
                    'on_device': False, 'locale': 'zh-CN', 'text': 'fixture', 'segments': [],
                }), '')

            with patch('tools.offline_transcribe.subprocess.run', side_effect=run):
                with self.assertRaisesRegex(ValueError, '无法确认转录结果'):
                    transcribe(root, 'video.mp4', 'zh-CN', ffmpeg=ffmpeg)
            self.assertEqual(len(temporary_audio), 1)
            self.assertFalse(temporary_audio[0].exists())


if __name__ == '__main__':
    unittest.main()
