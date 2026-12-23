import json
import errno
import os
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch
from video_flow.ipc import client, monitor, recover
from video_flow.server import Server
from video_flow.store import Store


class CliFallbackTests(unittest.TestCase):
    def test_connect_permission_failure_falls_back_to_file_queue(self):
        from video_flow.cli import call
        pid='p'+'a'*32
        with patch.dict(os.environ,{'VIDEO_FLOW_PROJECT_PATH':'/tmp/project'}), \
             patch('urllib.request.urlopen',side_effect=urllib.error.URLError(PermissionError(errno.EPERM,'sandbox'))), \
             patch('video_flow.ipc.client',return_value={'ok':True}) as ipc:
            self.assertEqual(call('/projects/'+pid+'/drafts',{'content':'test'}),{'ok':True})
            ipc.assert_called_once()

    def test_ambiguous_network_failure_never_replays_write(self):
        from video_flow.cli import call
        pid='p'+'a'*32
        for failure in (urllib.error.URLError(TimeoutError('timed out')),
                        ConnectionResetError(errno.ECONNRESET,'reset')):
            with self.subTest(failure=failure), patch.dict(os.environ,{'VIDEO_FLOW_PROJECT_PATH':'/tmp/project'}), \
                 patch('urllib.request.urlopen',side_effect=failure), patch('video_flow.ipc.client') as ipc:
                with self.assertRaisesRegex(SystemExit,'结果不明'):
                    call('/projects/'+pid+'/drafts',{'content':'test'})
                ipc.assert_not_called()

class FileIpcTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.s=Store(self.tmp.name);self.p=self.s.create('沙箱项目',10,'9:16',0)
        self.server=Server(('127.0.0.1',0),self.s);self.stop=threading.Event()
        self.http=threading.Thread(target=self.server.serve_forever,daemon=True);self.http.start()
        self.thread=threading.Thread(target=monitor,args=(self.s,self.server.server_port,self.stop),daemon=True);self.thread.start()
    def tearDown(self):
        self.stop.set();self.thread.join();self.server.shutdown();self.server.server_close();self.http.join();self.tmp.cleanup()
    def test_file_queue_reads_and_records_script_without_client_socket(self):
        root=self.p['path'];pid=self.p['id'];path='/projects/'+pid
        p=client(root,pid,path,timeout=5);self.assertEqual(p['state'],'讨论')
        sid=client(root,pid,path+'/drafts',{'content':'本地草稿'},timeout=5)['id']
        self.assertEqual(next(s for s in self.s.get(pid)['scripts'] if s['id']==sid)['content'],'本地草稿')
        queue=Path(root)/'.video-flow-ipc';self.assertFalse(list(queue.glob('*.request')))
    def test_file_queue_supports_revision_context_and_revision(self):
        root=self.p['path'];pid=self.p['id'];path='/projects/'+pid
        old=self.s.save_draft(pid,'旧剧本');self.s.confirm_script(pid,old,'confirm')
        seg=self.s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        context=client(root,pid,path+'/revision-context',timeout=5)
        self.assertEqual(context['base_script'],old)
        new=client(root,pid,path+'/revise',{'base_script':old,'content':'修订剧本','note':'修复对白',
                   'affected':[seg],'context':context},timeout=5)['id']
        self.assertEqual(self.s.get(pid)['script_id'],new)
    def test_file_queue_can_capture_and_apply_segment_storyboard_snapshot(self):
        root=self.p['path'];pid=self.p['id'];path='/projects/'+pid
        script=self.s.save_draft(pid,'剧本');self.s.confirm_script(pid,script,'confirm')
        seg=self.s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
        self.s.add_shot(pid,seg,{'position':1,'title':'镜','engine_id':'S001'})
        production=Path(root)/'production';production.mkdir()
        board=production/'shots.json';board.write_text('{"shots":[{"id":"S001","action":"等待"}]}')
        base=path+'/segments/'+seg
        snap=client(root,pid,base+'/storyboard-snapshot',{'version':1,'script_id':script},timeout=5)
        self.assertEqual((snap['project_id'],snap['segment_id'],snap['shot_ids']),(pid,seg,['S001']))
        result=client(root,pid,base+'/storyboard',{'version':1,'script_id':script,
            'expected_sha256':snap['board_sha256'],'base_storyboard':snap['base_storyboard'],
            'changes':{'S001':{'action':'走近车门'}},'note':'测试隔离基准','request_key':'file-queue-write'},timeout=5)
        self.assertEqual(result['state'],'completed')
        self.assertEqual(json.loads(board.read_text())['shots'][0]['action'],'走近车门')
        with self.assertRaisesRegex(ValueError,'本段或相邻镜头已变化'):
            client(root,pid,base+'/storyboard',{'version':1,'script_id':script,
                'expected_sha256':snap['board_sha256'],'base_storyboard':snap['base_storyboard'],
                'changes':{'S001':{'action':'旧快照不应覆盖'}},'note':'旧提案','request_key':'stale-queue-write'},timeout=5)
    def test_retry_queue_preserves_simulation_rejection_without_submission(self):
        pid=self.p['id'];path='/projects/'+pid+'/jobs/j'+'1'*32+'/retry'
        with patch.dict(os.environ,{'VIDEO_FLOW_ENABLE_AUTOMATION':'0','VIDEO_FLOW_SIMULATION':'1'}):
            with self.assertRaisesRegex(ValueError,'模拟模式禁止重试视频'):
                client(self.p['path'],pid,path,{'request_key':'test-retry'},timeout=5)
        self.assertFalse(self.s.get(pid)['jobs'])
    def test_other_project_request_rejected(self):
        with self.assertRaises(ValueError):client(self.p['path'],self.p['id'],'/projects/p'+'0'*32,timeout=.1)
    def test_crashed_work_is_not_replayed(self):
        queue=Path(self.p['path'])/'.video-flow-ipc';queue.mkdir()
        work=queue/('a'*32+'.work');work.write_text('{"body":"test"}')
        recover(self.s)
        self.assertFalse(work.exists());response=json.loads((queue/('a'*32+'.response')).read_text())
        self.assertEqual(response['status'],409);self.assertIn('不能盲目重试',response['error'])

if __name__=='__main__':unittest.main()
