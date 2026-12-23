import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from video_flow.preview_cuts import cuts


class CutNavigationTests(unittest.TestCase):
    def test_source_windows_remain_separate_from_output_seek(self):
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'preview.mp4'
            path.write_bytes(b'fixture')
            store=SimpleNamespace(get=lambda _:dict(path=temp, assets=[
                dict(id='movie',kind='preview',path=path.name)]))
            rows=[{'shot':'A','take':'first','duration':2,'in':1,'out':3},
                  {'shot':'B','take':'last','duration':1,'in':.5,'out':1.5}]
            data={'preview':True,'clips':rows}
            def read():
                path.with_suffix('.json').write_text(json.dumps(data))
                return cuts(store,'p','movie')
            result=read()
            self.assertEqual(result['cut_mode'],'rough')
            c=result['cuts'][0]
            self.assertEqual((c['time'],c['source_out'],c['source_in']),(2,3,.5))
            data['cut_mode']='source_decisions'
            with self.assertRaises(ValueError):read()
            for row in rows:
                row['decision']=dict(reason='保留动作',keep=[dict(start=1,end=1.2,action='抬眼')])
            self.assertEqual(read()['cut_mode'],'source_decisions')
            rows[0]['padding']=[{'start':1.9,'end':2}]
            with self.assertRaises(ValueError):read()
