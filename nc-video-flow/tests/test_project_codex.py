"""Exercise model selection across project turns without launching a model."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_art_bind
import test_chapter_direction
import test_film_review
import test_screening
import test_visual_observation
from video_flow import codex_models, codex_runtime, discussion, discussion_writer
from video_flow import film_review, screening, supervisor, visual_observation, worker
from video_flow.store import Store
from video_flow.task_context import Task


def requested(command):
    return command[command.index('--model') + 1]


class ProjectCodexTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        env = patch.dict(os.environ, VIDEO_FLOW_CODEX_MODEL='gpt-default', VIDEO_FLOW_CODEX_EFFORT='ultra',
                         VIDEO_FLOW_CODEX_VISION_EFFORT='high', VIDEO_FLOW_ENABLE_AUTOMATION='0',
                         VIDEO_FLOW_SIMULATION='0', CODEX_HOME=folder.name)
        env.start()
        self.addCleanup(env.stop)

    def test_only_visible_ids_are_suggested_and_missing_cache_does_not_block_edits(self):
        cache = self.root/'models_cache.json'
        self.assertEqual(codex_models.options()['codex_models'], ['gpt-default'])
        cache.write_text(json.dumps({'models':[
            dict(visibility='list',slug='gpt-default'),
            dict(visibility='hide',slug='gpt-hidden'),
            dict(visibility='list',slug='--invalid'),
            dict(visibility='list',slug='gpt-small',instructions='not public',
                 supported_reasoning_levels=[{'effort':'medium'},{'effort':'high'}])]}))
        self.assertEqual(codex_models.options(), dict(default_codex_model='gpt-default',
                         codex_models=['gpt-default','gpt-small']))
        self.assertEqual(codex_runtime.settings(model='gpt-small')['requested_effort'], 'high')
        cache.write_text('invalid JSON')
        self.assertEqual(codex_models.options()['codex_models'], ['gpt-default'])
        self.assertEqual(codex_runtime.settings(model='gpt-custom')['requested_model'], 'gpt-custom')

    def test_validate_and_cap_without_raising_vision_effort(self):
        for invalid in (None, '', 1, [], 'a' * 81, '--flag', 'a b', 'a/b', 'a\n'):
            with self.assertRaises(ValueError):
                codex_runtime.validate_model(invalid)
        with patch('video_flow.codex_models.supported_efforts', return_value=('high', 'max')):
            self.assertEqual(codex_runtime.settings(model='gpt-custom.2'),
                             dict(requested_model='gpt-custom.2', requested_effort='max'))
            self.assertEqual(codex_runtime.settings(True, 'gpt-custom.2')['requested_effort'], 'high')
        self.assertEqual(codex_runtime.settings(model=''), codex_runtime.settings())
        self.assertEqual(codex_runtime.settings(model='uncached-model')['requested_effort'], 'ultra')

    def test_effort_and_speed_follow_each_project_and_each_new_call(self):
        (self.root/'models_cache.json').write_text(json.dumps({'models':[
            dict(slug='gpt-one',visibility='list',supported_reasoning_levels=[{'effort':'medium'},{'effort':'high'}],
                 service_tiers=[{'id':'priority'}]),
            dict(slug='gpt-two',visibility='list',supported_reasoning_levels=[{'effort':'ultra'}],
                 additional_speed_tiers=['fast','ultrafast'])]}))
        store=Store(self.root)
        p=store.create('甲',5,'9:16',0,codex_model='gpt-one',codex_effort='medium',codex_speed='fast')
        pid,path=p['id'],Path(p['path'])
        other=store.create('乙',5,'9:16',0)
        self.assertEqual(other['codex_speed'],'standard')
        for observer in (False,True):
            runtime=codex_runtime.settings(observer,**codex_runtime.project_options(store,path))
            self.assertEqual(runtime['requested_effort'],'medium')
            args=codex_runtime.flags(runtime,{})
            self.assertEqual(args[args.index('--service-tier')+1],'priority')
        for bad in (dict(codex_speed='ultrafast'),dict(codex_effort='ultra'),dict(codex_speed='--flag'),
                    dict(codex_speed=None),dict(codex_effort=[])):
            with self.assertRaises(ValueError):
                store.set_model_settings(pid,bad)
        self.assertEqual(store.get(pid)['version'],p['version'])
        store.set_model_settings(pid,dict(codex_model='gpt-two',codex_effort='ultra',codex_speed='ultrafast'))
        next_turn=supervisor._chapter_runtime(path,pid)
        self.assertEqual(next_turn,dict(requested_model='gpt-two',requested_effort='ultra',requested_speed='ultrafast'))
        self.assertEqual(codex_runtime.model_flags(next_turn)[-2:],['--service-tier','ultrafast'])
        from video_flow.store import Conflict
        with self.assertRaises(Conflict):
            store.set_model_settings(pid,dict(codex_speed='standard',expected=dict(codex_effort='medium')))
        store.set_model_settings(pid,dict(codex_model='',codex_effort='',codex_speed='standard'))
        self.assertNotIn('--service-tier',codex_runtime.model_flags(supervisor._chapter_runtime(path,pid)))
        self.assertEqual(codex_runtime.settings(True,**codex_runtime.project_options(store,path))['requested_effort'],'high')

    def test_discussion_picks_up_next_turn_without_leaking_into_prompt(self):
        store = Store(self.root)
        pid = store.create('讨论', 5, '9:16', 0)['id']
        room = discussion.Discussion()
        last = None
        for i, model in enumerate(('gpt-project', 'gpt-changed', None)):
            store.set_model_settings(pid, dict(codex_model=model))
            answer = test_screening.reply(dict(reply='试试。', draft=''))
            with patch.object(discussion_writer, '_transport', return_value=answer) as transport:
                result = room.start(store, pid, dict(request_id=f'discussion_{i}', message='继续',
                                                      source_id=None, base_script=None, last_id=last))
                last = result['id']
                deadline = time.monotonic() + 3
                while room.read(store, pid)['running'] and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(room.read(store, pid)['turns'][-1]['reply'], '试试。')
                self.assertEqual(requested(transport.call_args.args[0]), model or 'gpt-default')
                self.assertNotIn('gpt-', transport.call_args.kwargs['input'])

    @patch.dict(os.environ, VIDEO_FLOW_ENABLE_AUTOMATION='1')
    def test_queued_job_chapter_waves_and_final_writer_each_read_current_model(self):
        store = Store(self.root)
        p = store.create('分镜', 5, '9:16', 0)
        pid, path = p['id'], Path(p['path'])
        script = store.save_draft(pid, '第一章\n故事')
        store.confirm_script(pid, script, 'confirm')
        jid = store.claim_event(pid, 'confirm')['job_id']
        stale = store.get(pid)
        job = next(j for j in stale['jobs'] if j['id'] == jid)
        store.set_model_settings(pid, dict(codex_model='gpt-next'))
        task = Task(chapters=test_chapter_direction.chapters(4))
        with patch.object(worker.subprocess, 'Popen', return_value=SimpleNamespace(pid=12345)) as launch, \
                patch.object(worker.threading, 'Thread'):
            worker._launch(store, stale, job, self.root, 'codex-fixture', {'VIDEO_FLOW_PROJECT_ID': pid}, task)
        supervisor_env = launch.call_args.kwargs['env']
        for key in ('VIDEO_FLOW_CODEX_MODEL', 'VIDEO_FLOW_CODEX_EFFORT', 'VIDEO_FLOW_CODEX_VISION_EFFORT'):
            self.assertEqual(supervisor_env[key], os.environ[key])
        spec_path = path/'drafts'/f'codex-{jid}.spec.json'
        spec = json.loads(spec_path.read_text())
        self.assertEqual(requested(spec['command']), 'gpt-next')
        self.assertEqual(spec['contract']['requested_model'], 'gpt-next')
        first_wave = threading.Barrier(3, timeout=5,
            action=lambda: store.set_model_settings(pid, dict(codex_model='gpt-later')))
        models = []

        def fake(command, **_):
            models.append(requested(command))
            if len(models) <= 3:
                first_wave.wait()
            else:
                store.set_model_settings(pid, dict(codex_model='gpt-main'))
            return test_chapter_direction.reply(1)

        with patch.object(sys, 'argv', ['supervisor', jid, str(spec_path)]), \
                patch.dict(os.environ, supervisor_env), \
                patch.object(supervisor.subprocess, 'run', side_effect=fake), \
                patch.object(supervisor.subprocess, 'Popen', side_effect=OSError('offline')) as writer:
            supervisor.main()
        self.assertEqual(models, ['gpt-next'] * 3 + ['gpt-later'])
        self.assertEqual(requested(writer.call_args.args[0]), 'gpt-main')
        self.assertFalse(any(k.startswith('VIDEO_FLOW_CODEX_') for k in writer.call_args.kwargs['env']))
        receipt = json.loads((path/'drafts'/f'codex-{jid}.result.json').read_text())
        self.assertEqual([r['requested_model'] for r in receipt['requested_turns']], models + ['gpt-main'])

    def test_pre_upgrade_supervisor_does_not_open_unmigrated_project(self):
        contract = dict(requested_model='gpt-existing', requested_effort='high')
        spec = dict(job_id='old', prompt='旧任务', cwd=str(self.root), chapters=test_chapter_direction.chapters(2),
                    command=['fixture', 'exec', *codex_runtime.model_flags(contract)], contract=contract)
        path = self.root/'codex-old.spec.json'
        path.write_text(json.dumps(spec))
        with patch.object(sys, 'argv', ['supervisor', 'old', str(path)]), \
                patch.dict(os.environ, VIDEO_FLOW_PROJECT_ID='old-project'), \
                patch.object(supervisor, '_chapter_runtime') as refresh, \
                patch.object(supervisor.subprocess, 'run', return_value=test_chapter_direction.reply(1)) as readers, \
                patch.object(supervisor.subprocess, 'Popen', side_effect=OSError('offline')) as writer:
            supervisor.main()
        refresh.assert_not_called()
        self.assertEqual([requested(call.args[0]) for call in readers.call_args_list], ['gpt-existing'] * 2)
        self.assertEqual(writer.call_args.args[0], spec['command'])

    def test_frame_observation_keeps_original_runtime_when_changed_during_call(self):
        f = test_art_bind.ArtBindTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        self.addCleanup(f.doCleanups)
        with patch('video_flow.art_bind._approved', return_value=f.candidate):
            f.bind()
        f.store.set_model_settings(f.pid, dict(codex_model='gpt-frame'))

        def fake(command, **_):
            self.assertEqual(requested(command), 'gpt-frame')
            f.store.set_model_settings(f.pid, dict(codex_model='gpt-changed'))
            return SimpleNamespace(returncode=0, stdout=test_visual_observation.completed())

        def observe(*args, **kwargs):
            return visual_observation.observe(*args, run=fake, **kwargs)

        record = visual_observation.observe_bound_frame(f.store, f.pid, f.seg, f.shot, 2, f.script,
                                                        observer=observe)
        self.assertEqual(record['runtime'], dict(requested_model='gpt-frame', requested_effort='high'))

    def test_screening_uses_current_model_after_preview_preparation(self):
        f = test_film_review.FilmReviewTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        stale = f.store.get(f.pid)
        source = self.root/'frame.png'
        source.write_bytes(b'\x89PNG\r\n\x1a\nfixture')
        f.task.images = [str(source)]
        f.task.manifest = [dict(sha256=hashlib.sha256(source.read_bytes()).hexdigest())]
        f.store.set_model_settings(f.pid, dict(codex_model='gpt-observer'))
        with patch.object(screening.subprocess, 'run', return_value=test_screening.reply()) as fake:
            film_review.prepare(f.store, stale, f.job, f.details, f.task, f.sample)
        cmd = fake.call_args.args[0]
        self.assertEqual(requested(cmd), 'gpt-observer')
        self.assertIn('model_reasoning_effort="high"', cmd)
