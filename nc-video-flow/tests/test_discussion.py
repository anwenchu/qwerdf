"""Browser discussion against a disposable loopback server. No monitors or real models."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from video_flow import discussion_writer, single_run
from video_flow.server import Server
from video_flow.store import Store


class DiscussionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = patch.dict(os.environ, VIDEO_FLOW_ENABLE_AUTOMATION='1', VIDEO_FLOW_SIMULATION='1')
        env.start()
        self.addCleanup(env.stop)
        stub = patch.object(discussion_writer, 'run_writer')
        self.writer = stub.start()
        self.addCleanup(stub.stop)
        self.writer.return_value = dict(reply='先让她拿走唯一的伞。', draft='')
        self.store = Store(folder.name)
        self.pid = self.store.create('临时剧本', 20, '9:16', 0)['id']
        self.question = dict(message='开场怎么更有悬念？', request_id='discussion_001',
                             source_id=None, base_script=None, last_id=None)
        self.start_server()
        self.addCleanup(self.stop_server)

    def start_server(self):
        self.server = Server(('127.0.0.1', 0), self.store)
        self.port = self.server.server_port
        self.origin = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.server.serve_forever, args=(.01,), daemon=True)
        self.thread.start()

    def stop_server(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def api(self, action='discussion', payload=None, *, pid=None, origin=True, headers=None, status=200):
        options = {'Content-Type': 'application/json', **(headers or {})}
        if origin:
            options['Origin'] = self.origin if origin is True else origin
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('GET' if payload is None else 'POST', f'/api/projects/{pid or self.pid}/{action}',
                         None if payload is None else json.dumps(payload), options)
            response = conn.getresponse()
            result = json.load(response)
            self.assertEqual(response.status, status, result)
            return result
        finally:
            conn.close()

    def finished(self, pid=None):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            room = self.api(pid=pid)
            if not room['running']:
                return room
            time.sleep(.01)
        self.fail('fake discussion did not finish')

    def hold_writer(self):
        started, resume = threading.Event(), threading.Event()
        self.addCleanup(resume.set)

        def wait(*args, **kwargs):
            started.set()
            resume.wait(5)
            return dict(reply='改好了', draft='迟到的稿件')

        self.writer.side_effect = wait
        self.api(payload=self.question, status=202)
        self.assertTrue(started.wait(2))
        return resume

    def test_questions_then_complete_script_no_implicit_handoff(self):
        project = self.store.get(self.pid)
        self.assertTrue(project['automation_enabled'])
        self.assertEqual(self.api(origin=False), dict(turns=[], running=None, source_id=None))
        self.api(payload=self.question, status=202)
        item, = self.finished()['turns']
        self.assertEqual(item['reply'], self.writer.return_value['reply'])
        self.assertEqual(self.store.get(self.pid)['version'], project['version'])
        self.assertNotIn(self.question['message'], str(self.store.get(self.pid)))
        self.assertFalse(self.store.get(self.pid)['scripts'])

        self.writer.return_value = dict(reply='这是新版开场。', draft='她合上伞，转身。')
        follow = dict(self.question, request_id='discussion_002', last_id=item['id'], message='按这个改，直接定稿')
        self.api(payload=follow, status=202)
        room = self.finished()
        reply = room['turns'][-1]
        self.assertEqual(self.writer.call_args.args[0], [
            dict(role='user', content=self.question['message']), dict(role='assistant', content=item['reply']),
            dict(role='user', content=follow['message'])])
        self.assertEqual(set(self.writer.call_args.args[2]), {'name', 'duration', 'api_seconds', 'aspect'})
        p = self.store.get(self.pid)
        script, = p['scripts']
        self.assertEqual((script['content'], script['id'], script['state']),
                         ('她合上伞，转身。', reply['draft_id'], 'draft'))
        self.assertEqual(room['source_id'], script['id'])
        self.assertEqual((p['state'], p['script_id'], p['jobs'], p['assets']), ('讨论', None, [], []))
        self.assertFalse(self.store.events(self.pid, 'script_confirmed'))
        self.stop_server()
        self.start_server()
        self.assertEqual(self.api(), room)
        self.assertEqual(self.writer.call_count, 2)

    def test_duplicate_concurrent_requests_are_one_turn_and_one_version(self):
        self.writer.return_value = dict(reply='已修改', draft='只保存一版。')
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(lambda _: self.api(payload=self.question, status=202), range(2))
        self.assertEqual(first, second)
        self.assertEqual(len(self.finished()['turns']), 1)
        self.assertEqual(len(self.store.get(self.pid)['scripts']), 1)
        self.api(payload=dict(self.question, message='替换内容'), status=409)
        self.assertEqual(self.writer.call_count, 1)

    def test_cancel_late_result_and_protect_current_version(self):
        sid = self.store.save_draft(self.pid, '原稿')
        self.question['source_id'] = sid
        version = self.store.get(self.pid)['version']
        resume = self.hold_writer()
        self.assertEqual(self.api()['running'], self.question['request_id'])
        self.api(payload=dict(self.question, request_id='discussion_002'), status=409)
        self.api('save-script', dict(source_id=sid, base_script=None, content='抢写'), status=409)
        self.api('adopt-script', dict(script_id=sid, version=version, automation_enabled=True), status=409)
        self.api('stop-discussion', {'request_id': 'discussion_002'}, status=409)
        self.api('stop-discussion', self.question, status=202)
        self.assertTrue(self.writer.call_args.kwargs['cancel'].is_set())
        resume.set()
        row, = self.finished()['turns']
        self.assertIn('停止', row['error'])
        self.assertFalse(row['draft_id'] or row['proposal'] or row['reply'])
        self.assertEqual(self.store.get(self.pid)['version'], version)
        self.assertFalse(self.store.events(self.pid, 'script_confirmed'))

    def test_late_results_cannot_replace_a_newer_draft_or_be_silently_rebased(self):
        resume = self.hold_writer()
        current = self.store.save_draft(self.pid, '另一位作者的新稿')
        resume.set()
        room = self.finished()
        row, = room['turns']
        self.assertEqual((room['source_id'], row['proposal'], row['draft_id']), (current, '迟到的稿件', None))
        self.api('save-script', dict(content='过期编辑', source_id=None, base_script=None), status=409)
        self.api(payload=dict(self.question, request_id='discussion_002', last_id=row['id']), status=409)
        self.api(payload=dict(self.question, request_id='discussion_003', source_id=current), status=409)
        self.assertEqual(len(self.store.get(self.pid)['scripts']), 1)
        self.assertEqual(self.writer.call_count, 1)

    def test_confirmed_script_keeps_production_until_explicit_revision_save(self):
        edit = dict(content='原稿', source_id=None, base_script=None)
        sid = self.api('save-script', edit)['id']
        state = self.store.get(self.pid)
        self.api('adopt-script', dict(script_id=sid, version=state['version'], automation_enabled=True))
        before = self.store.get(self.pid)
        self.writer.return_value = dict(reply='建议换一个开场。', draft='换开场的新版本')
        self.api(payload=dict(self.question, source_id=sid, base_script=sid), status=202)
        row, = self.finished()['turns']
        self.assertEqual(self.writer.call_args.args[1], '原稿')
        self.assertIsNone(row['draft_id'])
        self.assertEqual(row['proposal'], '换开场的新版本')
        proposed = dict(content=row['proposal'], source_id=sid, base_script=sid)
        self.api('save-script', proposed, status=409)
        self.api('save-script', dict(proposed, revise=1), status=409)
        self.assertEqual(self.store.get(self.pid)['version'], before['version'])
        self.assertEqual(len(self.store.events(self.pid, 'script_confirmed', 'pending')), 1)
        new = self.api('save-script', dict(proposed, revise=True))['id']
        self.assertEqual(self.api('save-script', dict(proposed, source_id=new)), dict(id=new, unchanged=True))
        after = self.store.get(self.pid)
        self.assertEqual((after['state'], after['script_id']), ('讨论', sid))
        self.assertEqual(after['scripts'][-1]['base_script'], sid)
        self.assertFalse(self.store.events(self.pid, 'script_confirmed', 'pending'))

    def test_interrupted_request_is_visible_and_never_replayed_on_restart(self):
        # Simulate the process disappearing after the request has been recorded.
        with patch.object(self.server.discussion, '_respond', return_value=None):
            self.api(payload=self.question, status=202)
        self.stop_server()
        self.start_server()
        room = self.api()
        self.assertIsNone(room['running'])
        self.assertIn('中断', room['turns'][0]['error'])
        self.api(payload=self.question, status=202)
        self.writer.assert_not_called()
        self.assertEqual(self.api(), room)

    def test_failed_turn_is_not_resent_or_included_as_successful_context(self):
        self.writer.side_effect = RuntimeError('private details')
        self.api(payload=self.question, status=202)
        row, = self.finished()['turns']
        self.assertTrue(row['error'])
        self.assertNotIn('private details', str(row))
        self.api(payload=self.question, status=202)
        self.assertEqual(self.writer.call_count, 1)
        self.writer.side_effect = None
        retry = dict(self.question, request_id='discussion_002', last_id=row['id'])
        self.api(payload=retry, status=202)
        self.assertTrue(self.finished()['turns'][-1]['reply'])
        self.assertEqual(self.writer.call_args.args[0], [dict(role='user', content=retry['message'])])
        self.assertFalse(self.store.get(self.pid)['scripts'])

    def test_same_request_id_is_local_to_project(self):
        other = self.store.create('另一个项目', 10, '9:16', 0)['id']
        self.api(payload=self.question, status=202)
        self.finished()
        self.assertEqual(self.api(pid=other)['turns'], [])
        self.api(payload=dict(self.question, message='另一场戏'), pid=other, status=202)
        self.assertEqual(self.finished(other)['turns'][0]['message'], '另一场戏')
        self.assertEqual(self.writer.call_args.args[0], [dict(role='user', content='另一场戏')])
        self.assertEqual(self.api()['turns'][0]['message'], self.question['message'])

    def test_untrusted_writes_ipc_and_restricted_scope_are_rejected(self):
        self.store.service_identity = {'instance_id': 'test-instance'}
        ipc = {'X-Video-Flow-Instance': 'test-instance', 'X-Video-Flow-User-Ipc': '1'}
        self.api(headers=ipc, status=403)
        for route in ('discussion', 'stop-discussion', 'save-script', 'adopt-script'):
            for origin in (False, f'http://localhost:{self.port}', 'https://other.test'):
                self.api(route, self.question, origin=origin, status=403)
            self.api(route, self.question, headers=ipc, status=403)
        for bad in (' ', '字'*30001):
            self.api(payload=dict(self.question, message=bad), status=400)
        single_run.configure(self.store, self.pid, 1)
        self.api(status=409)
        self.api(payload=self.question, status=409)
        self.api('save-script', dict(self.question, content='试写'), status=409)
        self.writer.assert_not_called()
