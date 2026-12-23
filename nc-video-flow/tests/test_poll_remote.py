import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from video_flow import poll_remote


class RemotePollTests(unittest.TestCase):
    def test_two_real_poll_processes_query_concurrently_without_lost_updates(self):
        arrivals=threading.Barrier(2)
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                try:arrivals.wait(timeout=3);body=b'{"status":"running"}'
                except threading.BrokenBarrierError:body=b'{"status":"failed"}'
                self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
            def log_message(self,*_args):pass
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with tempfile.TemporaryDirectory() as directory:
                root=Path(directory);path=root/'tasks.json'
                config={'poll_url':f'http://127.0.0.1:{server.server_port}/{{task_id}}','api_key_env':'NC_TEST_KEY',
                        'status_path':'status','success_values':['ok'],'failure_values':['failed']}
                path.write_text(json.dumps({'takes':[{'id':'T1','shot_id':'S1','status':'submitted','remote_id':'1','provider':config},
                                                      {'id':'T2','shot_id':'S2','status':'submitted','remote_id':'2','provider':config}]}))
                env=os.environ.copy();env['NC_TEST_KEY']='local-test';env['PYTHONPATH']=str(Path(__file__).resolve().parents[1]);env['PYTHONDONTWRITEBYTECODE']='1'
                command=[poll_remote.sys.executable,'-m','video_flow.poll_remote',str(root)]
                processes=[subprocess.Popen(command+[shot,take],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for shot,take in [('S1','T1'),('S2','T2')]]
                results=[process.communicate(timeout=10) for process in processes]
                self.assertEqual([p.returncode for p in processes],[0,0],results)
                self.assertEqual([t['status'] for t in json.loads(path.read_text())['takes']],['running','running'])
        finally:server.shutdown();server.server_close();thread.join(3)

    def test_releases_lock_during_request_and_preserves_other_take(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path=root/'tasks.json'
            take={'id':'T1','shot_id':'S1','status':'submitted','remote_id':'remote',
                  'provider':{'poll_url':'https://example.test/{task_id}','status_path':'status',
                              'success_values':['ok'],'failure_values':['failed'],'video_url_path':'url'}}
            path.write_text(json.dumps({'takes':[take,{'id':'T2','status':'running'}]}))
            def request(url,config):
                self.assertFalse((root/'.operation.lock').exists())
                data=json.loads(path.read_text());data['takes'][1]['status']='downloaded';path.write_text(json.dumps(data))
                return {'status':'ok','url':'https://example.test/result.mp4'}
            with patch.object(poll_remote,'request',side_effect=request):poll_remote.poll(root,'S1','T1')
            result=json.loads(path.read_text())['takes']
            self.assertEqual(result[0]['status'],'remote_succeeded')
            self.assertEqual(result[1]['status'],'downloaded')

    def test_does_not_overwrite_changed_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);path=root/'tasks.json'
            take={'id':'T1','shot_id':'S1','status':'running','remote_id':'remote',
                  'provider':{'poll_url':'https://example.test/{task_id}','status_path':'status',
                              'success_values':['ok'],'failure_values':['failed']}}
            path.write_text(json.dumps({'takes':[take]}))
            def request(url,config):
                data=json.loads(path.read_text());data['takes'][0]['status']='failed';path.write_text(json.dumps(data))
                return {'status':'running'}
            with patch.object(poll_remote,'request',side_effect=request):
                with self.assertRaisesRegex(ValueError,'未覆盖'):poll_remote.poll(root,'S1','T1')
            self.assertEqual(json.loads(path.read_text())['takes'][0]['status'],'failed')
