"""Test-only transport. The real engine still sees the production endpoint contract.

Only dummy credentials may enter this process. Map provider requests to the ephemeral
loopback server before urllib constructs a network connection.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from unittest.mock import patch
import urllib.request


@contextmanager
def owned_service(store, only_project=None):
    from video_flow.service_identity import own_root, DEFAULT_PORT
    with own_root(store.root, DEFAULT_PORT, only_project) as identity, \
            patch.object(store, 'service_identity', identity, create=True):
        yield identity


def offline_engine(port, base_env):
    original = subprocess.run
    def fake_transport(command, *args, **kwargs):
        if isinstance(command, (list, tuple)) and len(command) >= 3 and (
                (str(command[1]).endswith('/video.py') and command[2] in ('submit', 'plan'))
                or command[2] in ('video_flow.poll_remote', 'video_flow.download_remote')):
            env = dict(kwargs['env'])
            if any(env.get(k) not in (None, 'offline-only') for k in ('XAI_API_KEY','ARK_API_KEY')):
                raise AssertionError('unexpected credential before offline launch')
            kwargs['env'] = env
            env['FLOW_TEST_PORT'] = str(port)
            command = [command[0], '-B', str(Path(__file__).resolve()), *command[1:]]
        result = original(command, *args, **kwargs)
        if len(command) > 4 and command[2] == str(Path(__file__).resolve()) and command[3] == '-m' and result.returncode:
            raise AssertionError(result.stderr)
        return result

    def environment(provider=True):
        env = {k: v for k, v in base_env.items() if not any(
            word in k.upper() for word in ('SECRET', 'TOKEN', 'KEY', 'WEBHOOK', 'PROXY'))}
        from video_flow.engine import ENGINE
        for name in ('ffmpeg', 'ffprobe'):
            env[name.upper() + '_BIN'] = str(ENGINE / '.venv/bin' / name)
        from video_flow.settings import TARGETS
        for kind,target in TARGETS.items():
            if provider is True or provider == kind:
                env[target['api_key_env']] = 'offline-only'
        return env
    from contextlib import ExitStack
    stack = ExitStack()
    stack.enter_context(patch('video_flow.executor.environment', side_effect=environment))
    stack.enter_context(patch('video_flow.executor.subprocess.run', side_effect=fake_transport))
    return stack


def fake_plan(model, resolution):
    from video_flow.payment import TARGET, request_evidence
    body = {'model': model, 'duration': 2, 'resolution': resolution}
    body['_managed_request'] = request_evidence(TARGET, body, 'a'*64)
    return json.dumps(body)


@contextmanager
def isolated_authorization(store):
    """Enable paid checks only for synthetic scenes without full creative sidecars."""
    from contextlib import ExitStack
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, VIDEO_FLOW_ENABLE_AUTOMATION='1', VIDEO_FLOW_SIMULATION='0'))
        for name in ('completed_frame_review_problem', 'require_automatic_storyboard_inputs',
                     'require_downstream_shot_reviews', 'require_engine_direction'):
            stack.enter_context(patch.object(store,name,return_value=''))
        yield


def confirmed_reservations(target):
    """Supply a confirmed spec for low-level queue and submission tests.

    These tests do not have a source movie or a planner. The full no-mock
    confirmation path is exercised in test_payment_intent and test_paid_boundaries.
    """
    from video_flow import executor, retake
    from video_flow.store import Store
    original=Store.start_job
    confirm=retake.confirmation

    def reserve(self,project_id,data,*args,**kwargs):
        if data.get('kind')=='video_retake' and not data.get('retry_of'):
            data=dict(data,automatic=False)
        return original(self,project_id,data,*args,**kwargs)

    def prepare(db,path,data,segment):
        if data.get('kind')=='video_retake' and not data.get('retry_of'):
            project=dict(db.execute('SELECT * FROM project').fetchone())
            body={k:data[k] for k in ('model','resolution','duration')}
            spec=dict(body,image_count=data.get('image_count',0))
            if spec['image_count']:body['image']={'url':'redacted'}
            previous=retake.previous_job(db,data['shot_id'])
            request=dict(data,script_id=segment['script_id'],segment_version=segment['version'],
                         retry_of='fixture',confirmation_source='user_cli',spec=spec,previous_job=previous)
            request['plan_id']=executor._retry_id(project,'fixture',request,'video_retake',body,spec,previous_job=previous)
            return confirm(db,path,request,segment)
        return confirm(db,path,data,segment)
    return patch.object(Store,'start_job',reserve)(patch.object(retake,'confirmation',prepare)(target))


def current_permit_file(root):
    import re
    from video_flow.submission_permit import DIRECTORY
    paths=[p for p in (root/DIRECTORY).glob('*.json') if re.fullmatch(r'[0-9a-f]{64}\.json',p.name)]
    if len(paths)!=1:
        raise AssertionError(f'expected one active fixture permit, found {len(paths)}')
    return paths[0]


def current_permit(root):
    return json.loads(current_permit_file(root).read_text())


def fake_receipt(root):
    from video_flow.payment import TARGET, digest
    permit = current_permit(root)
    return {'managed_job_id': permit['job_id'], 'request_sha256': digest(permit['authorization']),
            'provider': TARGET, 'fingerprint': 'a'*64}


def _run():
    if any(os.environ.get(k) not in (None, 'offline-only') for k in ('XAI_API_KEY','ARK_API_KEY')):
        raise AssertionError('unexpected live credentials')
    base = 'http://127.0.0.1:' + str(int(os.environ['FLOW_TEST_PORT']))
    from video_flow.settings import TARGETS
    original = urllib.request.OpenerDirector.open

    def offline(self, req, *args, **kwargs):
        url = req if isinstance(req, str) else req.full_url
        if url == base + '/media.mp4':
            return original(self, req, *args, **kwargs)
        for kind,target in TARGETS.items():
            if url == target['submit_url']:
                dest = base + '/generate'
                break
            if url.startswith(target['poll_url'].split('{task_id}')[0]):
                dest = base + '/status/' + url.rsplit('/', 1)[-1]
                break
        else:
            raise AssertionError('non-fixture network request')
        if isinstance(req, str) or req.get_header('Authorization') != 'Bearer offline-only':
            raise AssertionError('only the synthetic credential may be used')
        req = urllib.request.Request(dest, data=req.data, headers={
            'Content-Type': 'application/json', 'X-Test-Provider': kind})
        return original(self, req, *args, **kwargs)

    urllib.request.OpenerDirector.open = offline
    sys.argv.pop(0)
    if sys.argv[0] == '-m':
        sys.argv.pop(0)
        runpy.run_module(sys.argv[0], run_name='__main__')
    else:
        sys.path.insert(0, str(Path(sys.argv[0]).parent))
        if os.environ.get('FLOW_TEST_LEGACY_SCENE')=='1' and sys.argv[1]=='submit':
            from common import preflight
            def fixture_review(root,project,data,job_id,shot):
                preflight(root,project,data,shot_ids=[shot],allow_generation_exception=True)
            with patch('video_flow.managed_preflight.validate',side_effect=fixture_review):
                runpy.run_path(sys.argv[0], run_name='__main__')
        else:
            runpy.run_path(sys.argv[0], run_name='__main__')


if __name__ == '__main__':
    _run()
