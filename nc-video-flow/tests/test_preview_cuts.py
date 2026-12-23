import json
import tempfile
import unittest
from pathlib import Path
from video_flow.preview_cuts import cuts


class CutNavigatorTests(unittest.TestCase):
    def test_real_manifest_offsets_and_placeholder(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'preview.mp4').write_bytes(b'fixture')
            manifest={'preview':True,'clips':[{'shot':'S001','duration':2.5},
                     {'shot':'S002','duration':.5,'placeholder':True},{'shot':'S003','duration':3}]}
            (root/'preview.json').write_text(json.dumps(manifest))
            class Store:
                def get(self,_):return {'path':str(root),'assets':[{'id':'a','kind':'preview','path':'preview.mp4'}]}
            result=cuts(Store(),'p','a')['cuts']
            self.assertEqual([(c['from_shot'],c['to_shot'],c['time'],c['seek'],c['placeholder']) for c in result],
                [('S001','S002',2.5,1.5,True),('S002','S003',3.0,2.5,True)])
            manifest['clips'][0]['duration']=float('nan');(root/'preview.json').write_text(json.dumps(manifest))
            with self.assertRaises(ValueError):cuts(Store(),'p','a')

    def test_manifest_must_stay_inside_project(self):
        with tempfile.TemporaryDirectory() as directory,tempfile.TemporaryDirectory() as outside:
            root=Path(directory);external=Path(outside)/'preview.mp4';external.write_bytes(b'x')
            (root/'preview.mp4').symlink_to(external)
            class Store:
                def get(self,_):return {'path':str(root),'assets':[{'id':'a','kind':'preview','path':'preview.mp4'}]}
            with self.assertRaises(FileNotFoundError):cuts(Store(),'p','a')
