import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from video_flow.store import Store


class ConsistentReadTests(unittest.TestCase):
    def test_project_and_segments_come_from_same_commit_during_concurrent_write(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root);project=store.create('一致性',10,'9:16',1);pid=project['id']
            script=store.save_draft(pid,'剧本');store.confirm_script(pid,script,'confirm')
            before=store.get(pid);path=Path(project['path']);original=store.connect;changed=[]
            @contextmanager
            def traced(folder,write=False):
                with original(folder,write) as db:
                    if not write:
                        def trace(sql):
                            if sql.startswith('SELECT * FROM scripts') and not changed:
                                changed.append(True)
                                with sqlite3.connect(path/'.video-flow.sqlite3') as writer:
                                    writer.execute("INSERT INTO segments(id,position,title,start,end,stage,status,script_id) VALUES('test-segment',1,'段',0,5,'分镜','pending',?)",(script,))
                                    writer.execute('UPDATE project SET version=version+1')
                        db.set_trace_callback(trace)
                    yield db
            with patch.object(store,'connect',side_effect=traced):observed=store.get(pid)
            self.assertTrue(changed)
            self.assertEqual(observed['version'],before['version'])
            self.assertEqual(observed['segments'],[])
            after=store.get(pid)
            self.assertEqual(after['version'],before['version']+1)
            self.assertEqual(len(after['segments']),1)
