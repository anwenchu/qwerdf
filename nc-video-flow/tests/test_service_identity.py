"""Isolated startup, routing and durable scope checks. No production service or provider."""
import json
import os
import socket
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from video_flow import healthcheck, ipc, pricing, service_identity, single_run
from video_flow.server import managed_service, serve
from video_flow.store import Store


class ServiceIdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for module in ('worker','settings','handoff','engine'):
            guard = patch('video_flow.'+module+'.ROOT', self.root)
            guard.start()
            self.addCleanup(guard.stop)
        legacy = patch('video_flow.service_identity._check_standard_port')
        legacy.start()
        self.addCleanup(legacy.stop)
        self.s = Store(self.root)
        self.p = self.s.create('隔离项目',10,'9:16',0)
        self.pid = self.p['id']
        self.args = SimpleNamespace(root=self.root, port=0, only_project=self.pid, single_run_limit='1')

    def test_failed_bind_never_installs_run_policy(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            sock.listen()
            self.args.port = sock.getsockname()[1]
            with self.assertRaises(OSError), managed_service(self.args):
                self.fail('重复绑定不应成功')
        self.assertIsNone(self.s.get(self.pid)['single_run'])

    def test_lock_spans_ports_and_modes_restart_changes_instance(self):
        with service_identity.own_root(self.root, 45670) as first:
            with self.assertRaisesRegex(RuntimeError,'重复启动'), managed_service(self.args):
                self.fail('第二个服务不应取得项目目录')
            self.assertIsNone(self.s.get(self.pid)['single_run'])
            self.assertEqual(service_identity.active_identity(self.p['path']),first)
            with self.assertRaisesRegex(ValueError,'执行范围'):
                ipc.client(self.p['path'],self.pid,'/projects/'+self.pid,port=45671)
        with managed_service(self.args) as service:
            identity = service.store.service_identity
            self.assertNotEqual(identity['instance_id'],first['instance_id'])
            self.assertEqual(os.environ['VIDEO_FLOW_PORT'],str(service.server_port))
            self.assertEqual(os.environ['VIDEO_FLOW_INSTANCE'],identity['instance_id'])
            self.assertEqual(service_identity.public_scope(service.store)['scope'],'single_run')
            self.assertEqual(service.store.get(self.pid)['single_run']['used_submissions'],0)
        with self.assertRaisesRegex(ValueError,'未运行'):
            service_identity.active_identity(self.p['path'])

    def test_status_keeps_limit_and_terminal_after_activity_window_and_reopen(self):
        from video_flow.run_control import finish_single
        single_run.configure(self.s,self.pid,'1')
        with self.s.connect(self.s.path_for(self.pid),True) as db:
            self.s.event(db, 'single_run_reservation', {'job_id':'j', 'pricing':{'amount':'0.21'}},
                         'reserved', single_run.RESERVATION)
            finish_single(self.s,db,'unknown','尚未核实')
            for _ in range(41):
                self.s.event(db,'noise',{})
        info=Store(self.root).get(self.pid)['single_run']
        self.assertEqual((info['limit'],info['reserved'],info['used_submissions']),('1','0.21',1))
        self.assertEqual(info['terminal'],{'outcome':'unknown','reason':'尚未核实'})

    def test_health_rejects_legacy_simulation_and_scoped_instances(self):
        data={'service':'video-flow','project_root':str(self.root),'version':service_identity.HEALTH_VERSION,
              'scope':'workspace','only_project':None,'simulation':False}
        for change, expected in [({},0),({'scope':'single_run'},1),({'simulation':True},1),
                                 ({'only_project':self.pid},1),({'version':1},1)]:
            with patch('urllib.request.urlopen') as fetch:
                response=fetch.return_value.__enter__.return_value
                response.status=200
                response.read.return_value=json.dumps({**data,**change}).encode()
                self.assertEqual(healthcheck.check('http://127.0.0.1:1/api/health',self.root),expected)

    def test_managed_ipc_rejects_previous_instance_wrong_port_and_user_controls(self):
        for action,port,instance in [('jobs',1234,'old'),('jobs',1233,'new'),
            ('confirm',1234,'new'),('budget',1234,'new'),('video-settings',1234,'new'),
            ('pause',1234,'new'),('hold-reconcile',1234,'new'),('events/x/claim',1234,'new'),
            ('jobs/x/retry',1234,'new'),('segments/s/rollback',1234,'new')]:
            with self.subTest(action=action),patch('urllib.request.urlopen') as post:
                status=self._process(action,port,instance)
                self.assertEqual(status,403)
                post.assert_not_called()

    def _process(self, action, port, instance):
        work=self.root/'test.work'
        work.write_text(json.dumps({'project_id':self.pid,'port':port,'instance_id':instance,
            'path':'/projects/'+self.pid+'/'+action,'body':{},'expires':time.time()+5}))
        ipc._process(self.root,self.pid,work,1234,'new')
        return json.loads(work.with_suffix('.response').read_text())['status']

    def test_managed_ipc_allows_production_and_never_promises_no_write_after_bad_reply(self):
        with patch('urllib.request.urlopen') as post:
            reply=post.return_value.__enter__.return_value
            reply.status=200
            reply.read.return_value=b'{"ok":true}'
            self.assertEqual(self._process('segments/s/review',1234,'new'),200)
            self.assertEqual(post.call_args.args[0].get_header('X-video-flow-instance'),'new')
            reply.read.return_value=b'{'
            self.assertEqual(self._process('jobs/j/submit',1234,'new'),409)

    def test_production_cli_does_not_send_to_a_legacy_http_service(self):
        from video_flow.cli import call
        instance = 'b'*32
        with patch.dict(os.environ,{'VIDEO_FLOW_INSTANCE':instance,
                                   'VIDEO_FLOW_PROJECT_ID':self.pid,'VIDEO_FLOW_PROJECT_PATH':self.p['path']}), \
             patch('urllib.request.urlopen') as http,patch('video_flow.ipc.client',return_value={'ok':True}) as file:
            self.assertEqual(call('/projects/'+self.pid,port=1234),{'ok':True})
            self.assertEqual(file.call_args.kwargs['instance_id'],instance)
            self.assertEqual(file.call_args.kwargs['port'],1234)
            with self.assertRaisesRegex(SystemExit,'当前项目'):
                call('/projects/p'+'0'*32+'/jobs',{},1234)
            http.assert_not_called()

    def test_scoped_queue_allows_only_current_project_work_and_reports_visible_limit(self):
        import threading
        from video_flow.cli import call
        with managed_service(self.args) as server, patch.dict(os.environ,{
                'VIDEO_FLOW_PROJECT_ID':self.pid, 'VIDEO_FLOW_PROJECT_PATH':self.p['path']}):
            stop=threading.Event()
            threads=[threading.Thread(target=server.serve_forever,daemon=True),
                     threading.Thread(target=ipc.monitor,args=(server.store,server.server_port,stop),daemon=True)]
            for thread in threads:thread.start()
            try:
                root='/projects/'+self.pid
                p=call(root,port=server.server_port)
                self.assertEqual(p['single_run']['limit'],'1')
                with self.assertRaisesRegex(SystemExit,'无权操作'):
                    call(root+'/budget',{'budget':'20'},server.server_port)
                self.assertEqual(self.s.get(self.pid)['budget'],'0')
                with self.assertRaisesRegex(SystemExit,'无权操作'):
                    call(root+'/drafts',{'content':'禁止生产助手代替用户讨论'},server.server_port)
                draft=ipc.client(self.p['path'],self.pid,root+'/drafts',{'content':'用户讨论稿'},
                                 port=server.server_port,timeout=5)
                self.assertIn('id',draft)
                self.assertTrue((Path(self.p['path'])/'.video-flow-user-ipc').is_dir())
                with self.assertRaisesRegex(SystemExit,'端口已变化'):
                    call(root,port=server.server_port+1)
                self.assertEqual(healthcheck.check(f'http://127.0.0.1:{server.server_port}/api/health',self.root),1)
            finally:
                stop.set()
                server.shutdown()
                for thread in threads:thread.join(timeout=2)

    def test_targeted_filename_is_invisible_to_unscoped_legacy_monitor(self):
        import re
        with patch('video_flow.ipc._write_atomic',wraps=ipc._write_atomic) as write:
            with self.assertRaises(TimeoutError):
                ipc.client(self.p['path'],self.pid,'/projects/'+self.pid,timeout=0,port=1234,instance_id='a'*32)
        filename=write.call_args.args[0].name
        self.assertIsNone(re.fullmatch(r'[0-9a-f]{32}\.request',filename))
        self.assertTrue(filename.startswith('a'*32+'.'))


class UpgradeGuardTests(unittest.TestCase):
    def test_recovery_finishes_before_any_monitors_and_scoped_service_has_no_bot(self):
        from contextlib import ExitStack
        from unittest.mock import Mock
        for scoped in (True,False):
            calls=[]
            store=SimpleNamespace(only_project='project' if scoped else None,monitor_snapshots=Mock(),
                                  recover_after_restart=lambda:calls.append('store'))
            server=SimpleNamespace(store=store,server_port=1234,serve_forever=Mock())
            with ExitStack() as stack:
                for name in ('payment','video_dispatch','storyboard_write','asset_restore','ipc'):
                    stack.enter_context(patch('video_flow.'+name+'.recover',side_effect=lambda s,n=name:calls.append(n)))
                thread=stack.enter_context(patch('video_flow.server.threading.Thread'))
                thread.return_value.start.side_effect=lambda:calls.append('start')
                stack.enter_context(patch('builtins.print'))
                serve(server)
                self.assertEqual(calls[:7],['store','payment','video_dispatch','storyboard_write','asset_restore','ipc','start'])
                self.assertEqual('bot-handoff' in [x.kwargs['name'] for x in thread.call_args_list],not scoped)
                self.assertTrue(thread.call_args_list[0].kwargs['args'][1].is_set())

    def test_old_standard_port_service_prevents_second_owner_before_recovery(self):
        with tempfile.TemporaryDirectory() as tmp, patch('http.client.HTTPConnection') as connect:
            root=Path(tmp).resolve()
            response=connect.return_value.getresponse.return_value
            response.status=200
            response.read.return_value=json.dumps({'service':'video-flow','version':1,'project_root':str(root)}).encode()
            with self.assertRaisesRegex(RuntimeError,'旧服务'), service_identity.own_root(root,18765):
                self.fail('不得恢复仍由旧版工作台持有的项目')
            response.read.return_value=json.dumps({'service':'video-flow','version':1,'project_root':str(root/'other')}).encode()
            with service_identity.own_root(root,18765) as identity:
                self.assertEqual(identity['scope'],'workspace')


class OfficialPriceTests(unittest.TestCase):
    def test_snapshot_and_model_age_offline(self):
        with patch.object(pricing,'VERIFIED_AT',pricing.datetime.now(pricing.timezone.utc).date().isoformat()), \
             patch.object(pricing,'fetch_official') as fetch:
            self.assertEqual(pricing.quote('grok-imagine-video-1.5-lite','480p',10,1)['amount'],'0.21')
            self.assertEqual(pricing.quote('grok-imagine-video-1.5','720p',10,1)['amount'],'1.41')
            fetch.assert_not_called()
        for day in ('2000-01-01','2999-12-31',None,''):
            self.assertFalse(pricing.is_fresh(day))

    def test_current_document_layout_and_fail_closed_variants(self):
        label='grok-imagine-video-1.5-lite'
        rows=('<table><tr><td><a>'+label+'</a>Text, Image → Video</td><td>$0.01 / img</td>'
              '<td>480p</td><td>$0.02 / sec</td></tr><tr><td>720p</td><td>$0.03 / sec</td></tr>'
              '<tr><td>1080p</td><td>$0.14 / sec</td></tr></table>')
        with patch('urllib.request.build_opener') as factory:
            reply=factory.return_value.open.return_value.__enter__.return_value
            reply.read.return_value=rows.encode()
            self.assertEqual(str(pricing.fetch_official(label)['rates'][label]['720p']),'0.03')
            factory.return_value.open.assert_called_with('https://docs.grok.com/developers/pricing',timeout=12)
            for bad in (rows*2, rows.replace(label,label+'-preview'),rows.replace('1080p','720p'),
                        rows.replace('$0.01','$0'),rows.replace('/ sec','/ min'), rows.replace('$0.02','$0')):
                reply.read.return_value=bad.encode()
                with self.assertRaisesRegex(ValueError,'价格待核实'):
                    pricing.fetch_official(label)


if __name__=='__main__':
    unittest.main()
