"""Exercise the HTTP request parser, routing and SQLite settings without starting a worker."""
import io
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from video_flow.server import Handler
from video_flow.single_run import configure
from video_flow.store import Store


class ParallelHttpTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.body = dict(name='并行测试', api_seconds=10, aspect='9:16')

    def request(self, path, data=None, *, status=200, headers=None):
        """Feed a complete HTTP message into the same handler used by the local service."""
        body = b'' if data is None else json.dumps(data).encode()
        method = 'GET' if data is None else 'POST'
        fields = {'Host': '127.0.0.1', 'Content-Type': 'application/json',
                  'Content-Length': len(body), **(headers or {})}
        lines = [f'{method} {path} HTTP/1.1', *(f'{k}: {v}' for k, v in fields.items()), '', '']
        handler = Handler.__new__(Handler)
        handler.server = SimpleNamespace(store=self.store, server_port=8765)
        handler.rfile = io.BytesIO('\r\n'.join(lines).encode() + body)
        handler.wfile = io.BytesIO()
        handler.handle_one_request()
        head, content = handler.wfile.getvalue().split(b'\r\n\r\n', 1)
        code = int(head.split()[1])
        result = json.loads(content)
        if status is None:
            return code, result
        self.assertEqual(code, status, result)
        return result

    def create(self, **overrides):
        return self.request('/api/projects', {**self.body, **overrides}, status=201)

    def test_config_defaults_custom_creation_and_project_isolation(self):
        with patch('video_flow.compatibility.status', return_value={'compatible': False}):
            config = self.request('/api/config')
        self.assertEqual(config['default_segment_concurrency'], 3)
        self.assertEqual(config['max_segment_concurrency'], 6)
        first = self.create()
        self.assertEqual(first['segment_concurrency'], 3)
        other = self.create(segment_concurrency=6, duration_mode='dynamic', api_seconds=15)
        url = '/api/projects/' + other['id']
        detail = self.request(url)
        self.assertEqual(detail['segment_concurrency'], 6)
        self.assertEqual(detail['parallel']['limit'], 6)
        for key in ('active', 'waiting', 'edges'):
            self.assertEqual(detail['parallel'][key], [])
        self.assertTrue(detail['parallel']['reason'])
        self.assertEqual(self.request(url + '/segment-concurrency',
                                      dict(segment_concurrency=1, expected=6)), {'ok': True})
        saved = self.request(url)
        self.assertEqual(saved['parallel']['limit'], 1)
        self.assertEqual(saved['segment_concurrency'], 1)
        self.assertEqual((saved['duration_mode'], saved['api_seconds']), ('dynamic', 15))
        self.assertEqual(Store(self.store.root).get(other['id'])['segment_concurrency'], 1)
        self.assertEqual(self.request('/api/projects/' + first['id'])['segment_concurrency'], 3)

    def test_bad_values_stale_edits_and_noop_do_not_change_project(self):
        project = self.create()
        url = '/api/projects/' + project['id']
        endpoint = url + '/segment-concurrency'
        before = self.request(url)
        for value in [None, 0, -1, 7, True, False, 2.5, 3.0, '3', [], {}]:
            with self.subTest(value=value):
                self.request('/api/projects', dict(self.body, segment_concurrency=value), status=400)
                self.request(endpoint, dict(segment_concurrency=value, expected=3), status=400)
                if value is not None:
                    self.request(endpoint, dict(segment_concurrency=2, expected=value), status=400)
        self.request(endpoint, {}, status=400)
        self.request(endpoint, dict(segment_concurrency=4, expected=2), status=409)
        self.request(endpoint, dict(segment_concurrency=3, expected=3))
        after = self.request(url)
        for key in ('version', 'segment_concurrency', 'events'):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(len(self.request('/api/projects')['projects']), 1)

    def test_concurrent_edits_only_commit_once(self):
        project = self.create()
        url = '/api/projects/' + project['id']
        barrier = threading.Barrier(2)

        def change(limit):
            barrier.wait(timeout=5)
            return self.request(url + '/segment-concurrency',
                                dict(segment_concurrency=limit, expected=3), status=None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(change, (2, 5)))
        self.assertCountEqual([code for code, _ in responses], [200, 409])
        winner = 2 if responses[0][0] == 200 else 5
        self.assertEqual(self.request(url)['segment_concurrency'], winner)
        events = self.store.events(project['id'], 'segment_concurrency_changed')
        self.assertEqual(len(events), 1)
        self.assertEqual(json.loads(events[0]['payload']), dict(previous=3, segment_concurrency=winner))

    def test_decreasing_then_raising_limit_preserves_work_in_flight(self):
        project = self.create()
        pid = project['id']
        url = '/api/projects/' + pid
        script = self.store.save_draft(pid, '敲门。\n\n开门。\n\n转身。\n\n离开。')
        self.store.confirm_script(pid, script, 'confirm')
        # A snapshot of two running jobs, one queued segment and one paused segment.
        root = self.store.path_for(pid)
        asset = root / 'assets' / 'frame.png'
        asset.write_bytes(b'existing candidate')
        with self.store.connect(root, True) as db:
            db.execute("UPDATE project SET state='制作中'")
            self.store.event(db, 'parallel_batch', dict(script_id=script, segment_ids=['s1', 's2', 's3']))
            for n in range(1, 5):
                sid = f's{n}'
                db.execute("""INSERT INTO segments(id,position,title,start,end,stage,status,script_id,paused)
                           VALUES(?,?,?,?,?,'分镜','pending',?,?)""",
                           (sid, n, sid, 10 * (n - 1), 10 * n, script, n == 4))
                db.execute("""INSERT INTO shots(id,segment_id,position,title,engine_id)
                           VALUES(?,?,1,'分镜',?)""", (f'h{n}', sid, f'S{n}'))
                self.store.event(db, 'local_continuation', dict(segment_id=sid, script_id=script),
                                 'claimed' if n < 3 else 'pending', 'parallel-' + sid)
                if n < 3:
                    db.execute("""INSERT INTO jobs(id,segment_id,kind,state,script_id,segment_version,
                               created,updated,request_key) VALUES(?,?,'codex','running',?,1,'t','t',?)""",
                               (f'j{n}', sid, script, 'local:parallel-' + sid))
            db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,created)
                       VALUES('a4','s4','h4','image','assets/frame.png',?,1,'candidate','t')""", (script,))
            db.execute("""INSERT INTO reviews(id,segment_id,shot_id,stage,verdict,evidence,script_id,segment_version,created)
                       VALUES('r4','s4','h4','首帧','uninspected','待核对',?,1,'t')""", (script,))
        before = self.request(url)
        self.assertCountEqual(before['parallel']['active'], ['s1', 's2'])
        self.assertEqual(before['parallel']['waiting'], ['s3'])
        active_events = self.store.events(pid, 'local_continuation')
        for previous, target in [(3, 1), (1, 6)]:
            self.request(url + '/segment-concurrency', dict(segment_concurrency=target, expected=previous))
            after = self.request(url)
            self.assertEqual(after['parallel']['limit'], target)
            for key in ('active', 'waiting'):
                self.assertEqual(after['parallel'][key], before['parallel'][key])
            for key in ('jobs', 'segments', 'shots', 'assets', 'reviews', 'scripts', 'script_id', 'api_seconds',
                        'state', 'paused', 'video_model', 'video_resolution', 'codex_model'):
                self.assertEqual(after[key], before[key], key)
            self.assertNotEqual(after['progress']['revision'], before['progress']['revision'])
            self.assertEqual(self.store.events(pid, 'local_continuation'), active_events)
            self.assertEqual(asset.read_bytes(), b'existing candidate')
            before = after

    def test_paused_project_stays_paused_and_restricted_edits_are_denied(self):
        pid = self.create()['id']
        url = '/api/projects/' + pid
        self.store.set_paused(pid, True)
        endpoint = url + '/segment-concurrency'
        self.request(endpoint, dict(segment_concurrency=2, expected=3))
        detail = self.request(url)
        self.assertTrue(detail['paused'])
        self.assertEqual(detail['parallel']['phase'], 'disabled')
        self.assertEqual(detail['parallel']['limit'], 2)
        self.store.service_identity = {'instance_id': 'test-instance'}
        self.request(endpoint, dict(segment_concurrency=4, expected=2), status=403,
                     headers={'X-Video-Flow-Instance': 'test-instance'})
        configure(self.store, pid, 1)
        self.request(endpoint, dict(segment_concurrency=4, expected=2), status=409)
        self.assertEqual(self.request(url)['segment_concurrency'], 2)

    def test_legacy_project_is_read_only(self):
        pid = self.create()['id']
        with self.store.connect(self.store.path_for(pid), True) as db:
            db.execute('UPDATE project SET legacy=1, paused=1')
        url = '/api/projects/' + pid
        self.request(url + '/segment-concurrency', dict(segment_concurrency=4, expected=3), status=409)
        self.assertEqual(self.request(url)['segment_concurrency'], 3)
        self.assertFalse(self.store.events(pid, 'segment_concurrency_changed'))
