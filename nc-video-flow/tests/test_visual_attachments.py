import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow.visual_attachments import snapshot,cleanup,validate_launch


class AttachmentTests(unittest.TestCase):
    def test_snapshots_exact_images_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as root:
            p=Path(root);(p/'frame.png').write_bytes(b'frame');(p/'reference.png').write_bytes(b'reference')
            item=lambda path,data:{'image_path':path,'sha256':hashlib.sha256(data).hexdigest()}
            record={**item('frame.png',b'frame'),'references':[item('reference.png',b'reference')]}
            with patch('video_flow.visual_observation.observation_inputs_current',return_value=True):
                directory,images=snapshot(root,root,record)
            self.assertEqual([Path(x).read_bytes() for x in images],[b'frame',b'reference'])
            manifest=[{'path':images[0],'sha256':record['sha256']},{'path':images[1],'sha256':record['references'][0]['sha256']}]
            spec={'command':['codex','--image',*images,'-'],'visual_attachment_dirs':[directory],
                  'visual_attachment_manifest':manifest}
            validate_launch(spec)
            with self.assertRaises(ValueError):validate_launch({**spec,'command':['codex','--image',images[1],images[0],'-']})
            (p/'frame.png').write_bytes(b'changed')
            self.assertEqual(Path(images[0]).read_bytes(),b'frame')
            Path(images[0]).write_bytes(b'tampered')
            with self.assertRaisesRegex(ValueError,'附图已变化'):validate_launch(spec)
            cleanup(directory);self.assertFalse(Path(directory).exists())

    def test_changed_or_outside_inputs_are_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            p=Path(root);(p/'frame.png').write_bytes(b'changed')
            record={'image_path':'frame.png','sha256':hashlib.sha256(b'original').hexdigest(),'references':[]}
            with patch('video_flow.visual_observation.observation_inputs_current',return_value=True):
                with self.assertRaises(ValueError):snapshot(root,root,record)
                record['image_path']='../outside.png'
                with self.assertRaises(ValueError):snapshot(root,root,record)

    def test_change_during_snapshot_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            p=Path(root);(p/'frame.png').write_bytes(b'frame')
            record={'image_path':'frame.png','sha256':hashlib.sha256(b'frame').hexdigest(),'references':[]}
            with patch('video_flow.visual_observation.observation_inputs_current',side_effect=[True,False]):
                with self.assertRaises(ValueError):snapshot(root,root,record)
