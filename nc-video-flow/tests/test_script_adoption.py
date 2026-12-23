"""Browser adoption on a temporary loopback server with no workers or monitors."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from video_flow import runtime_settings, single_run
from video_flow.server import Server
from video_flow.store import Store


class ScriptAdoptionTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, VIDEO_FLOW_ENABLE_AUTOMATION='0')
        env.start()
        self.addCleanup(env.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(folder.name)
        self.pid = self.store.create('离线讨论', 10, '9:16', 0)['id']
        self.draft = self.store.save_draft(self.pid, '讨论稿')
        server = Server(('127.0.0.1', 0), self.store)
        self.origin = f'http://127.0.0.1:{server.server_port}'
        self.port = server.server_port
        thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def dialog(self, script=None):
        p = self.store.get(self.pid)
        return dict(script_id=script or self.draft, version=p['version'], automation_enabled=p['automation_enabled'])

    def post(self, data, origin=True):
        headers = {'Content-Type':'application/json'}
        if origin:
            headers['Origin'] = self.origin if origin is True else origin
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', f'/api/projects/{self.pid}/adopt-script', json.dumps(data), headers)
            response = conn.getresponse()
            return response.status, json.load(response)
        finally:
            conn.close()

    def test_one_handoff_for_concurrent_clicks_even_when_paused(self):
        runtime_settings.set_enabled(self.store, True)
        self.store.set_paused(self.pid, True)
        payload = self.dialog()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(self.post, [payload, payload])
        self.assertEqual(first, second)
        self.assertEqual(first[0], 200)
        event, = self.store.events(self.pid,'script_confirmed')
        self.assertEqual((event['id'],event['state']), (first[1]['id'],'pending'))
        self.assertEqual(json.loads(event['payload'])['dispatch'], 'local')
        p = self.store.get(self.pid)
        self.assertTrue(p['paused'] and p['automation_enabled'])
        self.assertEqual((p['state'],p['script_id'],p['jobs']), ('剧本确定',self.draft,[]))

    def test_reject_stale_dialog_and_noncurrent_draft(self):
        old = self.dialog()
        new = self.store.save_draft(self.pid, '第二版')
        for data in (old, self.dialog(), dict(old, script_id=new)):
            self.assertEqual(self.post(data)[0], 409)
        payload = self.dialog(new)
        runtime_settings.set_enabled(self.store, True)
        self.assertEqual(self.post(payload)[0], 409)
        current = self.dialog(new)
        self.store.set_paused(self.pid, True)
        self.assertEqual(self.post(current)[0], 409)
        self.assertFalse(self.store.events(self.pid, 'script_confirmed'))
        # CLI confirmation can still deliberately select an older draft.
        self.store.confirm_script(self.pid, self.draft, 'cli')
        self.assertEqual(self.post(self.dialog(new))[0], 409)

    def test_revision_retains_former_version_and_requires_impact_analysis(self):
        original = self.dialog()
        self.assertEqual(self.post(original)[0], 200)
        self.store.add_segment(self.pid, dict(position=1,title='开场',start=0,end=10))
        new = self.store.save_draft(self.pid, '新稿', base_script=self.draft)
        conflict = self.store.save_draft(self.pid, '冲突稿', base_script=None)
        self.assertEqual(self.post(original)[0], 409)
        self.assertEqual(self.post(self.dialog(conflict))[0], 409)
        self.assertEqual(self.post(self.dialog(new))[0], 200)
        p = self.store.get(self.pid)
        self.assertFalse(p['automation_enabled'])
        self.assertFalse(p['jobs'])
        self.assertEqual(p['script_id'], new)
        self.assertEqual(p['segments'][0]['script_id'], self.draft)
        self.assertEqual([s['state'] for s in p['scripts']], ['historical','confirmed','conflict'])
        for kind in ('script_confirmed','script_impact_pending','script_sync_pending'):
            event, = self.store.events(self.pid, kind, 'pending')
            self.assertEqual(json.loads(event['payload'])['script_id'], new)

    def test_origin_input_types_and_project_scope(self):
        payload = self.dialog()
        for origin in (False, f'http://localhost:{self.port}', 'https://example.test'):
            self.assertEqual(self.post(payload, origin)[0], 403)
        for bad in (dict(version=True),dict(automation_enabled=0),dict(script_id='')):
            self.assertEqual(self.post({**payload,**bad})[0], 400)
        single_run.configure(self.store,self.pid,1)
        self.assertEqual(self.post(self.dialog())[0], 409)
        self.assertFalse(self.store.events(self.pid, 'script_confirmed'))
