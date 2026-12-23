import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow import engine


class EngineEnvironmentTests(unittest.TestCase):
    def test_dead_lock_owner_is_reported_without_removing_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);lock=root/'.operation.lock';lock.write_text('12345')
            with patch('video_flow.engine.os.kill',side_effect=ProcessLookupError):
                with self.assertRaisesRegex(ValueError,'进程无法找到'):
                    with engine.engine_lock(root):pass
            self.assertEqual(lock.read_text(),'12345')
            with patch('video_flow.engine.os.kill',side_effect=PermissionError):
                with self.assertRaisesRegex(ValueError,'正在执行操作'):
                    with engine.engine_lock(root):pass
            self.assertTrue(lock.exists())

    def test_bundled_media_tools_are_available_and_explicit_override_wins(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);binary=root/'.venv/bin';binary.mkdir(parents=True)
            for name in ('ffmpeg','ffprobe'):
                tool=binary/name;tool.write_text('#!/bin/sh\n');tool.chmod(0o755)
            with patch.object(engine,'ENGINE',root), patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'1','FFMPEG_BIN':'/custom/ffmpeg'},clear=True):
                env=engine.environment()
            self.assertEqual(env['FFMPEG_BIN'],'/custom/ffmpeg')
            self.assertEqual(env['FFPROBE_BIN'],str(binary/'ffprobe'))

    def test_missing_or_nonexecutable_bundled_tool_is_not_selected(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);binary=root/'.venv/bin';binary.mkdir(parents=True)
            tool=binary/'ffmpeg';tool.write_text('not executable');tool.chmod(0o644)
            with patch.object(engine,'ENGINE',root), patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'1'},clear=True):
                env=engine.environment()
            self.assertNotIn('FFMPEG_BIN',env)
            self.assertNotIn('FFPROBE_BIN',env)
