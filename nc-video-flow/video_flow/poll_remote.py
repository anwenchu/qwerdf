"""Query a submitted engine task without holding the shared project lock."""
import copy
import json
import sys
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path

from .engine import ENGINE, engine_lock

sys.path.insert(0, str(ENGINE / 'skills/nc-drama/scripts'))
from common import read, save
from video import field, request, urlcheck


@contextmanager
def _lock(root):
    deadline=time.monotonic()+3
    while True:
        lock=engine_lock(root)
        try:
            lock.__enter__()
            break
        except ValueError as exc:
            if '正在执行操作' not in str(exc) or time.monotonic()>=deadline:raise
            time.sleep(.05)
    try:yield
    finally:lock.__exit__(None,None,None)


def _check_expected(takes, take, expected):
    if expected is None:
        return
    from .payment import digest
    if (digest(take) != expected or sum(t.get('id') == take['id'] for t in takes) != 1
            or sum(t.get('remote_id') == take.get('remote_id') for t in takes) != 1
            or (take.get('managed_job_id') and sum(t.get('managed_job_id') == take['managed_job_id'] for t in takes) != 1)):
        raise ValueError('已核对的候选回执已变化或重复')


def poll(root, shot_id, take_id, expected=None):
    root=Path(root).resolve();path=root/'tasks.json'
    with _lock(root):
        tasks=read(path)
        matches=[t for t in tasks['takes'] if t.get('id')==take_id and t.get('shot_id')==shot_id]
        if len(matches)!=1 or matches[0].get('status') not in ('submitted','running'):
            raise ValueError('任务已变化或不在可查询状态')
        _check_expected(tasks['takes'],matches[0],expected)
        original=copy.deepcopy(matches[0]);config=original['provider'];remote=original['remote_id']
    if original.get('managed_job_id') or (root/'.video-flow.sqlite3').exists() or (
            root.name == 'production' and (root.parent/'.video-flow.sqlite3').exists()):
        from .payment import require_target
        require_target(config)
    url=config['poll_url'].replace('{task_id}',urllib.parse.quote(remote,safe=''))
    response=request(url,config)
    if config.get('kind')=='seedance' and 'id' in response and response['id']!=remote:
        raise ValueError('方舟返回的任务编号与原任务不符')
    status=field(response,config['status_path'])
    if status in config['success_values']:
        if config.get('kind')=='grok' and response.get('video',{}).get('respect_moderation') is False:
            update={'status':'failed'}
        else:update={'status':'remote_succeeded','url':urlcheck(field(response,config['video_url_path']))}
    elif status in config['failure_values']:update={'status':'failed'}
    else:update={'status':'running'}
    with _lock(root):
        tasks=read(path)
        matches=[t for t in tasks['takes'] if t.get('id')==take_id and t.get('shot_id')==shot_id]
        if len(matches)!=1 or matches[0]!=original:
            raise ValueError('查询期间任务已变化，未覆盖新状态')
        _check_expected(tasks['takes'],matches[0],expected)
        matches[0].update(update)
        save(path,tasks)


if __name__=='__main__':
    try:poll(*sys.argv[1:])
    except Exception as exc:
        # Remote bodies and signed URLs may contain credentials; never print them.
        raise SystemExit('视频查询未完成（'+type(exc).__name__+'）；保留原任务')
