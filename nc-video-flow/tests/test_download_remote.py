import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow import download_remote


class DownloadRemoteTests(unittest.TestCase):
    def test_existing_matching_file_is_reused_after_interrupted_save(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'videos').mkdir();dest=root/'videos/T1.mp4';dest.write_bytes(b'video')
            (root/'tasks.json').write_text(json.dumps({'takes':[{'id':'T1','shot_id':'S1','status':'remote_succeeded','url':'https://example.test/v'}]}))
            def request(*_args,**_kwargs):
                self.assertFalse((root/'.operation.lock').exists())
                return io.BytesIO(b'video')
            with patch.object(download_remote.urllib.request,'urlopen',side_effect=request),patch.object(download_remote,'probe',return_value={'duration':1,'audio':False}):
                download_remote.download(root,'S1','T1')
            self.assertEqual(dest.read_bytes(),b'video')
            self.assertEqual(json.loads((root/'tasks.json').read_text())['takes'][0]['status'],'downloaded')

    def test_does_not_overwrite_changed_task_or_existing_file(self):
        for changed in ('task','file'):
            with self.subTest(changed=changed),tempfile.TemporaryDirectory() as directory:
                root=Path(directory);(root/'videos').mkdir();path=root/'tasks.json';dest=root/'videos/T1.mp4'
                path.write_text(json.dumps({'takes':[{'id':'T1','shot_id':'S1','status':'remote_succeeded','url':'https://example.test/v'}]}))
                if changed=='file':dest.write_bytes(b'original')
                def request(*_args,**_kwargs):
                    if changed=='task':
                        data=json.loads(path.read_text());data['takes'][0]['status']='failed';path.write_text(json.dumps(data))
                    return io.BytesIO(b'new')
                with patch.object(download_remote.urllib.request,'urlopen',side_effect=request),patch.object(download_remote,'probe',return_value={'duration':1,'audio':False}):
                    with self.assertRaises(ValueError):download_remote.download(root,'S1','T1')
                if changed=='file':self.assertEqual(dest.read_bytes(),b'original')
                else:self.assertEqual(json.loads(path.read_text())['takes'][0]['status'],'failed')
