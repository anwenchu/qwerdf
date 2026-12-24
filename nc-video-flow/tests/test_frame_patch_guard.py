"""Offline authorization checks using real continuation records and a mocked process launch."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from video_flow import frame_patch, ipc, worker
from video_flow.parallel_guard import guard_worker, isolated_worker
from video_flow.server import Handler
from video_flow.store import Store
from video_flow.task_context import Task


FIRST = 'j' + 'a' * 32
FOLLOWUP = 'j' + 'b' * 32
INSTANCE = '1' * 32


class FramePatchGuardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Store(temp.name)
        self.project = self.store.create('定向首帧', 20, '9:16', 0)
        self.pid = self.project['id']
        self.root = Path(self.project['path'])
        self.engine = self.root / 'production'
        self.engine.mkdir()
        self.shots = [dict(id='S1', art_refs=['old']), dict(id='S2', art_refs=['other'])]
        self.library = [dict(id='old', kind='frame'), dict(id='other', kind='frame')]
        (self.engine / 'shots.json').write_text(json.dumps(dict(shots=self.shots)))
        (self.engine / 'assets.json').write_text(json.dumps(dict(items=self.library)))
        self.target = dict(id='patch-test', project_id=self.pid, segment_id='s1', version=4,
                           shot_id='h1', engine_asset_id='old', segment_script_id='v1',
                           script_id='v2', engine_shot='S1')
        with self.store.connect(self.root, True) as db:
            db.execute("UPDATE project SET state='制作中',script_id='v2'")
            db.execute("""INSERT INTO segments(id,position,title,start,end,stage,status,version,script_id)
                        VALUES('s1',1,'当前段',0,20,'视频','blocked',4,'v1')""")
            for index in (1, 2):
                db.execute("""INSERT INTO shots(id,segment_id,position,title,engine_id)
                            VALUES(?,'s1',?,'镜头',?)""", (f'h{index}', index, f'S{index}'))
            self.store.event(db, 'frame_patch', self.target, 'pending', self.target['id'])
        self.base = dict(version=4, script_id='v1', shot_id='h1')
        self.frame = dict(self.base, engine_asset_id='old', request_key='one')
        self.claim(FIRST)

    def claim(self, job_id, observation=None, *, queued=False):
        event_id = self.target['id'] + '-' + (observation or 'start')
        with self.store.connect(self.root, True) as db:
            db.execute("UPDATE jobs SET state='completed' WHERE kind='codex'")
            frame_patch.enqueue(self.store, db, self.target, observation=observation)
            db.execute("UPDATE events SET state='claimed' WHERE id=?", (event_id,))
            key = 'local:' + event_id + (':retry:1' if observation else '')
            db.execute("""INSERT INTO jobs(id,kind,state,script_id,created,updated,request_key)
                       VALUES(?,'codex','queued','v2','t','t',?)""", (job_id, key))
        if not queued:
            self.store.begin_codex_launch(self.pid, job_id, contract=dict(job_id=job_id, script_id='v2', run_id='v2'))

    def check(self, route, data, job_id=FIRST):
        body = dict(data)
        guard_worker(self.store, self.pid, route.split('/'), body, job_id)
        return body

    def test_frame_operations_use_target_owned_frame_and_private_staging_only(self):
        for action in ('art-plan', 'art-select', 'art-bind'):
            route = 'segments/s1/' + action
            self.assertEqual(self.check(route, self.frame), self.check(route, self.frame))
            for bad in (dict(shot_id='h2'), dict(engine_asset_id='other'), dict(script_id='v2'),
                        dict(version=3), dict(version=True), dict(segment_id='s2')):
                with self.subTest(route=route, bad=bad), self.assertRaises(PermissionError):
                    self.check(route, dict(self.frame, **bad))
        prefix = 'drafts/work-' + FIRST
        (self.root / prefix).mkdir()
        candidate = dict(self.frame, scope='frame', segment_id='s1', source_path=prefix + '/out.png')
        self.check('art-import', candidate)
        for bad in (dict(scope='reference'), dict(shot_id='h2'), dict(engine_asset_id='other'),
                    dict(source_path=prefix + '/../out.png'), dict(source_path='drafts/work-' + FOLLOWUP + '/out.png')):
            with self.subTest(bad=bad), self.assertRaises(PermissionError):
                self.check('art-import', dict(candidate, **bad))
        route = 'segments/s1/visual-observation'
        self.check(route, self.base)
        self.check(route, dict(self.base, candidate=dict(engine_asset_id='old')))
        with self.assertRaises(PermissionError):
            self.check(route, dict(self.base, candidate=dict(engine_asset_id='other')))
        self.shots[1]['art_refs'].append('old')
        (self.engine / 'shots.json').write_text(json.dumps(dict(shots=self.shots)))
        with self.assertRaises(PermissionError):
            self.check('segments/s1/art-bind', self.frame)

    def test_callback_uses_its_own_launch_and_observation(self):
        route = 'segments/s1/review'
        body = dict(self.base, stage='首帧', visual_job_id=FIRST, job_id=FIRST, visual_observation_id='obs')
        with self.assertRaises(PermissionError):
            self.check(route, body)
        self.claim(FOLLOWUP, 'obs')
        body.update(job_id=FOLLOWUP, visual_job_id=FOLLOWUP)
        self.check(route, body, FOLLOWUP)
        self.check(route, dict(self.base, stage='首帧', shot_id=None, job_id=FOLLOWUP), FOLLOWUP)
        with self.assertRaises(PermissionError):
            self.check('segments/s1/art-plan', self.frame, FIRST)
        for bad in (dict(visual_job_id=FIRST), dict(job_id=FIRST), dict(job_id=None), dict(stage='视频'),
                    dict(shot_id='h2'), dict(visual_observation_id='unrelated'), dict(video_sample_job_id=FIRST)):
            with self.subTest(bad=bad), self.assertRaises(PermissionError):
                self.check(route, dict(body, **bad), FOLLOWUP)
        engine = dict(script_id='v2', stage='art', version=4, segment_id='s1', segment_script_id='v1')
        self.check('engine-review', engine, FOLLOWUP)
        for bad in (dict(script_id='v1'), dict(stage='preflight'), dict(segment_id='s2'), dict(segment_script_id='v2')):
            with self.subTest(bad=bad), self.assertRaises(PermissionError):
                self.check('engine-review', dict(engine, **bad), FOLLOWUP)

    def test_no_broader_production_writes_or_user_operations(self):
        self.check('production-script', dict(script_id='v2'))
        self.check('segments/s1/storyboard-snapshot', self.base)
        for route in ('art-definitions', 'creative-settings', 'production-plan', 'art-ref-select',
                      'boundary-review', 'segments/s1/repair-stage', 'segments/s1/advance',
                      'segments/s1/storyboard', 'segments/s2/art-plan', 'assets', 'jobs/j1/submit',
                      'jobs/j1/retry', 'segment-concurrency', 'production-script'):
            with self.subTest(route=route), self.assertRaises(PermissionError):
                self.check(route, dict(self.frame, starts=[0]))
        for jid in (None, FOLLOWUP):
            with self.assertRaises(PermissionError):
                self.check('segments/s1/art-plan', self.frame, jid)
        self.store.set_paused(self.pid, True)
        with self.assertRaises(PermissionError):
            self.check('segments/s1/art-plan', self.frame)
        with self.store.connect(self.root, True) as db:
            db.execute('UPDATE project SET paused=0')
            db.execute("UPDATE events SET state='completed' WHERE kind='frame_patch'")
        with self.assertRaises(PermissionError):
            self.check('segments/s1/art-plan', self.frame)

    def test_progress_is_owned_by_one_worker(self):
        body = dict(kind='art', segment_version=4, script_id='v1', segment_id='s1', shot_id='h1', request_key='work')
        self.check('jobs', dict(body, kind='review', shot_id=None))
        for bad in (dict(kind='video'), dict(kind='video_retake'), dict(kind='codex'), dict(kind='edit'),
                    dict(kind='director'), dict(shot_id='h2'), dict(segment_id='s2'), dict(cut_decisions=[]),
                    dict(request_key='progress:' + FOLLOWUP + ':work')):
            with self.subTest(bad=bad), self.assertRaises(PermissionError):
                self.check('jobs', dict(body, **bad))
        task = self.check('jobs', body)
        self.assertTrue(task['request_key'].startswith('progress:' + FIRST + ':'))
        child = self.store.start_job(self.pid, task, require_version=True)
        for state in ('running', 'completed', 'failed', 'unknown'):
            self.check('jobs/' + child, dict(state=state))
        self.claim(FOLLOWUP, 'obs')
        with self.assertRaises(PermissionError):
            self.check('jobs/' + child, dict(state='completed'), FOLLOWUP)

    @patch.dict(os.environ, VIDEO_FLOW_ENABLE_AUTOMATION='1')
    def test_launch_uses_job_inbox_and_keeps_visual_inputs(self):
        self.claim(FOLLOWUP, 'obs', queued=True)
        with self.store.connect(self.root) as db:
            job = dict(db.execute('SELECT * FROM jobs WHERE id=?', (FOLLOWUP,)).fetchone())
        self.assertTrue(isolated_worker(self.store, self.pid, job))
        self.assertFalse(isolated_worker(self.store, self.pid, dict(request_key='local:ordinary')))
        image = str(self.root / 'assets' / 'original.png')
        task = Task(images=[image], prompt='复审')
        with patch.object(worker.subprocess, 'Popen', return_value=SimpleNamespace(pid=12345)) as launch, \
                patch.object(worker.threading, 'Thread'):
            worker._launch(self.store, self.project, job, self.engine, 'codex-fixture',
                           {'VIDEO_FLOW_INSTANCE': INSTANCE}, task)
        self.assertEqual(launch.call_args.kwargs['env']['VIDEO_FLOW_JOB_ID'], FOLLOWUP)
        spec = json.loads((self.root / 'drafts' / f'codex-{FOLLOWUP}.spec.json').read_text())
        command = spec['command']
        self.assertIn(image, command)
        permissions = next(arg for arg in command if arg.startswith('permissions.video-flow.filesystem='))
        for folder, mode in [(ipc.job_queue(self.root, FOLLOWUP), 'write'), (self.root / '.video-flow-ipc', 'deny'),
                             (self.root / '.video-flow-user-ipc', 'deny'), (image, 'read')]:
            self.assertIn(json.dumps(str(folder), ensure_ascii=False) + '="' + mode + '"', permissions)
        self.assertIn('generated_images', permissions)

    def test_conflicting_identity_headers_are_refused_before_dispatch(self):
        self.store.service_identity = dict(instance_id=INSTANCE)
        for extra in ({}, {'X-Video-Flow-Instance': INSTANCE, 'X-Video-Flow-User-Ipc': '1'}):
            handler = Handler.__new__(Handler)
            handler.server = SimpleNamespace(store=self.store)
            handler.command = 'POST'
            handler.path = '/api/projects/' + self.pid + '/jobs'
            handler.headers = {'Host':'127.0.0.1', 'X-Video-Flow-Job':FIRST, **extra}
            handler.dispatch = lambda: self.fail('invalid identity reached dispatch')
            with patch.object(handler, 'reply') as reply:
                handler._handle_request()
            self.assertEqual(reply.call_args.args[0], 403)
