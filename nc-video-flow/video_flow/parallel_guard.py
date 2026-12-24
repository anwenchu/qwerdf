"""Bind sandboxed production writes to the worker that owns the inbox."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import weakref
from pathlib import Path

from .ipc import job_queue


_locks = weakref.WeakValueDictionary()
_guard = threading.Lock()
_PROGRESS = ('director', 'art', 'review')
_ACTIONS = {
    '分镜': ('shots', 'shots-batch', 'storyboard-snapshot', 'storyboard', 'review'),
    '首帧': ('art-plan', 'art-bind', 'art-select', 'visual-observation', 'review', 'advance', 'repair-stage'),
}


def serialize(project_id):
    """Hold through validation and the local commit only, never through a worker run."""
    with _guard:
        return _locks.setdefault(project_id, threading.Lock())


def _patch_payload(origin):
    if not isinstance(origin, dict):
        raise ValueError('本轮任务来源无效')
    if origin.get('action') == 'frame_patch' or 'frame_patch_id' in origin:
        return origin


def _patch_origin(db, job):
    from .scheduler import _origin
    return _patch_payload(_origin(db, job))


def isolated_worker(store, project_id, job):
    """The service's durable claim, never a prompt or CLI argument, selects the inbox."""
    key = job.get('request_key') or ''
    if key.startswith('local:parallel-'):
        return True
    if not key.startswith('local:'):
        return False
    event = store.event_by_id(project_id, key[6:].split(':retry:', 1)[0])
    return bool(event and event['kind'] == 'local_continuation'
                and _patch_payload(json.loads(event['payload'])))


def isolate(project, job, paths, child_env):
    """Called by the supervisor before launching the process, never by the worker."""
    root = Path(project['path']).resolve()
    job_id = job['id']
    queue = job_queue(root, job_id)
    if queue.is_symlink() or queue.resolve() != queue:
        raise ValueError('段落交接目录必须在项目内且不能是软链接')
    queue.mkdir(mode=0o700, exist_ok=True)
    # Root is read only. Explicitly revoke the normal shared inbox and mask
    # peer inboxes/staging folders, including peers that haven't launched yet.
    paths[root/'.video-flow-ipc'] = 'deny'
    paths[root/'.video-flow-user-ipc'] = 'deny'
    for inbox in root.glob('.video-flow-ipc-j*'):
        if inbox != queue and not inbox.is_symlink() and inbox.is_dir():
            paths[inbox] = 'deny'
    for peer in project.get('jobs', ()):
        if peer['id'] != job_id and peer['kind'] == 'codex' and peer['state'] in ('queued','running'):
            paths[job_queue(root, peer['id'])] = 'deny'
            paths[root/'drafts'/('work-'+peer['id'])] = 'deny'
    paths[queue] = 'write'
    child_env['VIDEO_FLOW_JOB_ID'] = job_id


def _require(condition, message='并行制作仅允许当前段落的分镜和首帧操作'):
    if not condition:
        raise PermissionError(message)


def _new_shots(db, project, segment_id, rows):
    """Do not reserve another segment's intended IDs before it has registered them."""
    from .duration_plan import saved
    segments = db.execute('SELECT * FROM segments ORDER BY position').fetchall()
    position = next(seg['position'] for seg in segments if seg['id'] == segment_id)
    allocation = saved(db, project, segments)
    reserved = {clip['id'] for group in (allocation or {}).get('segments', ()) if group['id'] != segment_id
                for clip in group['clips']}
    _require(isinstance(rows, list) and rows, '请指定本段的新镜头')
    for row in rows:
        _require(isinstance(row, dict) and isinstance(row.get('engine_id'), str)
                 and re.fullmatch(r'[A-Za-z0-9_-]{1,64}',row['engine_id']),
                 '并行制作需要唯一引擎镜号')
        eid = row['engine_id']
        numbered = re.fullmatch(r'P(\d{3,})S\d{3,}', eid)
        _require(eid not in reserved and (not numbered or int(numbered[1]) == position),
                 '不能提前占用其他段落的引擎镜号')


def _frame_ownership(db, path, project, segment_id, shot_id, items):
    """A new frame name follows its engine shot. Preserve existing local frame IDs."""
    from .av_media import read_json
    from .engine import project_engine_dir

    root = project_engine_dir(dict(project, path=path))
    library = read_json(root/'assets.json')['items']
    kinds = {entry['id']: entry['kind'] for entry in library}
    linked = {ref for entry in library for ref in entry.get('references', ())}
    shots = {row['engine_id']: row['id'] for row in db.execute(
        'SELECT id,engine_id FROM shots WHERE segment_id=? AND engine_id IS NOT NULL', (segment_id,))}
    own = {eid for eid, sid in shots.items() if not shot_id or sid == shot_id}
    allowed = {'F_' + eid for eid in own}
    for entry in read_json(root/'shots.json')['shots']:
        (allowed if entry['id'] in own else linked).update(entry.get('art_refs', ()))
        linked.update(entry.get('characters', ()))
    for row in db.execute("SELECT payload FROM events WHERE kind='art_plan'"):
        plan = json.loads(row[0])
        local = plan['segment_id'] == segment_id and plan['shot_id'] in shots.values()
        (allowed if local and (not shot_id or shot_id == plan['shot_id']) else linked).add(plan['engine_asset_id'])
    _require(isinstance(items, list) and items, '需要当前镜头的首帧定义')
    for item in items:
        _require(isinstance(item, dict) and item.get('kind') == 'frame', '共享资产须在并行制作前统一定稿')
        aid = item.get('id')
        _require(aid in allowed and aid not in linked and kinds.get(aid, 'frame') == 'frame',
                 '只能操作本段镜头独占的首帧，新建编号使用 F_ 加引擎镜号')
        _require(all(kinds.get(ref) in ('character','portrait','location','prop') for ref in item.get('references', ())),
                 '首帧只能引用已统一的角色、场景和道具')


def _import_source(path, job_id, data):
    _require(isinstance(data.get('source_path'), str), '请提供本轮工作目录中的图片路径')
    source = path / data['source_path']
    _require(source.is_relative_to(path/'drafts'/('work-'+job_id)) and source.resolve() == source,
             '只能从本次任务工作目录导入首帧')


def _patch_route(db, path, project, job, origin, route, data):
    """A frame patch never grants the normal video-stage or segment-wide write permissions."""
    from .frame_patch import active
    from .result_evidence import active_owner

    jid, sid = job['id'], origin.get('segment_id')
    _require(origin.get('action') == 'frame_patch' and isinstance(sid, str) and sid,
             '首帧修复任务缺少段落范围')
    event_id = job['request_key'][6:].split(':retry:', 1)[0]
    _require(db.execute("SELECT 1 FROM events WHERE id=? AND kind='local_continuation' AND state='claimed'",
                        (event_id,)).fetchone(), '本次修复交接已失效')
    patch = active(db, sid)
    segment = db.execute('SELECT * FROM segments WHERE id=?', (sid,)).fetchone()
    _require(patch and patch['id'] == origin.get('frame_patch_id') and patch['segment_id'] == sid
             and project['script_id'] == patch['script_id'] == origin.get('script_id') == job['script_id']
             and not project['legacy'] and project['state'] != '讨论'
             and segment and not segment['paused'] and segment['stage'] == '视频'
             and segment['version'] == patch['version'] and segment['script_id'] == patch['segment_script_id']
             and job['segment_id'] in (None, sid) and job['segment_version'] in (None, patch['version']),
             '首帧修复已结束、已暂停或版本已变化')
    shot, aid = patch['shot_id'], patch['engine_asset_id']
    _require(origin.get('shot_id') == shot and origin.get('version') == segment['version']
             and origin.get('segment_script_id') == segment['script_id']
             and db.execute('SELECT 1 FROM shots WHERE segment_id=? AND id=? AND engine_id=?',
                            (sid, shot, patch['engine_shot'])).fetchone(), '修复镜头已变化')
    active_owner(db, project, requested=jid, segment_id=sid)
    _require(data.get('segment_id') in (None, sid) and data.get('shot_id') in (None, shot)
             and data.get('job_id') in (None, jid) and data.get('visual_job_id') in (None, jid),
             '仅可操作本轮修复镜头')
    if route == ['production-script'] and data.get('starts') is None:
        return  # Read-only description.
    if len(route) == 2 and route[0] == 'jobs':
        child = db.execute('SELECT * FROM jobs WHERE id=?', (route[1],)).fetchone()
        _require(child and child['kind'] in ('art', 'review') and child['segment_id'] == sid
                 and child['shot_id'] in (None, shot) and child['segment_version'] == segment['version']
                 and child['script_id'] == segment['script_id']
                 and (child['request_key'] or '').startswith('progress:'+jid+':')
                 and data.get('state') in ('running','completed','failed','unknown') and not data.get('remote_id'),
                 '只能更新本轮的首帧美术或审查进度')
        return
    version = data.get('segment_version' if route == ['jobs'] else 'version')
    _require(type(version) is int and version == segment['version'], '修复段落版本不符')
    if route == ['engine-review']:
        _require(data.get('stage') == 'art' and data.get('segment_id') == sid and data.get('report') is None
                 and data.get('script_id') == project['script_id']
                 and data.get('segment_script_id') == segment['script_id'], '只允许本段美术引擎审查')
        return
    _require(data.get('script_id') == segment['script_id'], '修复段落剧本版本不符')
    if route == ['jobs']:
        _require(data.get('kind') in ('art','review') and data.get('segment_id') == sid
                 and data.get('request_key') and not data.get('match_note')
                 and not any(k in data for k in ('cut_decisions','retry_of','plan_id','confirmation_source','retry_wait_id')),
                 '修复任务只能登记本段的美术或审查进度')
        return
    if route == ['segments', sid, 'storyboard-snapshot']:
        return
    if route == ['segments', sid, 'review']:
        _require(data.get('stage') == '首帧' and data.get('job_id') == jid and not data.get('video_sample_job_id'),
                 '只允许本轮登记目标镜头和本段首帧审查')
        if data.get('visual_observation_id'):
            _require(data.get('shot_id') == shot and data.get('visual_job_id') == jid
                     and data['visual_observation_id'] in (origin.get('observation_ids') or []),
                     '只能使用本轮回调交接的目标首帧观察记录')
        return
    _require(data.get('shot_id') == shot, '首帧修复只能写入目标镜头')
    if route == ['art-import']:
        _require(data.get('scope') == 'frame' and data.get('segment_id') == sid)
        _import_source(path, jid, data)
    else:
        _require(len(route) == 3 and route[:2] == ['segments', sid]
                 and route[2] in ('art-plan','art-select','art-bind','visual-observation'),
                 '本轮只允许修复和复审目标首帧')
    record = data.get('candidate') if route[-1] == 'visual-observation' else data
    if record is not None:
        _require(isinstance(record, dict) and record.get('engine_asset_id') == aid, '只能使用本镜指定的首帧资产')
    _frame_ownership(db, path, project, sid, shot, [{'id': aid, 'kind': 'frame'}])


def _check_route(db, path, project, job, route, data):
    segment_id, job_id = job['segment_id'], job['id']
    segment = db.execute('SELECT stage,version FROM segments WHERE id=?', (segment_id,)).fetchone()
    _require(segment is not None)
    stage = segment['stage']
    shot_id = data.get('shot_id')
    _require(data.get('segment_id') in (None, segment_id))
    _require(data.get('job_id') in (None, job_id) and data.get('visual_job_id') in (None, job_id),
             '不能代替其他任务登记制作结果')
    if shot_id:
        _require(isinstance(shot_id, str))
        _require(db.execute('SELECT 1 FROM shots WHERE segment_id=? AND id=?', (segment_id,shot_id)).fetchone(),
                 '镜头不属于本次段落')
    progressed = segment['version'] != job['segment_version']
    if len(route) == 2 and route[0] == 'jobs':
        child = db.execute('SELECT * FROM jobs WHERE id=?', (route[1],)).fetchone()
        _require(child and child['segment_id'] == segment_id and child['kind'] in _PROGRESS
                 and (child['request_key'] or '').startswith('progress:'+job_id+':'),
                 '只能更新本次任务创建的进度')
        _require(data.get('state') in ('completed','failed') or (not progressed and data.get('state') == 'running'),
                 '进度只支持开始和结束，阶段推进后只能结束本次任务的进度记录')
        return
    _require(not progressed and stage in _ACTIONS, '段落已推进，本次任务只能结束进度记录')
    if route == ['production-script'] and data.get('starts') is None:
        return  # Read-only description exposed via POST.
    if route == ['art-definitions']:
        _require(stage == '首帧')
        _frame_ownership(db, path, project, segment_id, None, data.get('items'))
        return
    if route == ['art-import']:
        _require(stage == '首帧' and data.get('scope') == 'frame' and data.get('segment_id') == segment_id and shot_id)
        _import_source(path, job_id, data)
        action = 'art-import'
    elif route == ['jobs']:
        _require(data.get('segment_id') == segment_id and data.get('kind') in _PROGRESS,
                 '并行任务只能登记本段分镜、美术和审查进度')
        return
    else:
        _require(len(route) == 3 and route[:2] == ['segments',segment_id] and route[2] in _ACTIONS[stage])
        action = route[2]
    if action in ('shots','shots-batch'):
        _new_shots(db, project, segment_id, [data] if action == 'shots' else data.get('shots'))
    if action == 'storyboard':
        _require(data.get('metadata') is None, '全片分镜元数据须统一处理')
        ids = {r[0] for r in db.execute('SELECT engine_id FROM shots WHERE segment_id=?', (segment_id,))}
        _require(set(data['changes']) <= ids, '分镜包含未登记或其他段落的镜头')
        if any(fields.get('characters') for fields in data['changes'].values()):
            from .engine import project_engine_dir
            from .av_media import read_json
            from .parallel_context import require_cast
            root = project_engine_dir(dict(project,path=path))
            items = [dict(id=key,characters=fields.get('characters',[])) for key,fields in data['changes'].items()]
            require_cast(db,dict(shots=items),read_json(root/'project.json').get('characters',[]))
    if action in ('review','advance','repair-stage'):
        _require(data.get('stage') == {'advance':'视频','repair-stage':'分镜','review':stage}[action])
        _require(not data.get('video_sample_job_id'))
        data['job_id'] = job_id
    if action in ('art-plan','art-select','art-bind','art-import') or (
            action == 'visual-observation' and data.get('candidate')):
        _require(shot_id)
        record = data['candidate'] if action == 'visual-observation' else data
        _frame_ownership(db, path, project, segment_id, shot_id,
                         [{'id': record['engine_asset_id'], 'kind': 'frame'}])


def _scope_key(job_id, route, data):
    key = data.get('request_key')
    if key is None:
        return
    _require(isinstance(key, str) and key.strip() and len(key) <= 200, '请求编号无效')
    digest = hashlib.sha256(key.encode()).hexdigest()
    if route == ['jobs']:
        prefix = 'progress:'+job_id+':'
        if key.startswith('progress:'):
            _require(key.startswith(prefix) and key[len(prefix):].strip(), '不能登记其他任务的进度')
            return
        data['request_key'] = prefix+digest
    else:
        data['request_key'] = 'parallel:'+job_id+':'+digest


def guard_worker(store, project_id, route, data, job_id):
    """Only the supervisor's IPC forwarding header supplies the job identity."""
    path = store.path_for(project_id)
    with store.connect(path) as db:
        db.execute('BEGIN')
        if not job_id:
            live = db.execute("""SELECT request_key FROM jobs WHERE kind='codex'
                AND state IN ('queued','running','unknown') AND request_key GLOB 'local:*'""")
            _require(not any(row['request_key'].startswith('local:parallel-') or _patch_origin(db, row)
                             for row in live), '分段制作或首帧修复进行中，必须使用本次任务的交接目录')
            return
        from . import parallel
        project = db.execute('SELECT * FROM project WHERE id=?', (project_id,)).fetchone()
        job = db.execute("SELECT * FROM jobs WHERE id=? AND kind='codex' AND state='running'", (job_id,)).fetchone()
        _require(project and not project['paused'] and job, '任务未运行、已暂停或已失效')
        origin = _patch_origin(db, job)
        if origin:
            _patch_route(db, path, project, job, origin, route, data)
            _scope_key(job_id, route, data)
            return
        _require(job['segment_id']
                 and parallel.scope(db,job_id) == job['segment_id'], '段落任务未运行、已暂停或已失效')
        _check_route(db, path, project, job, route, data)
        parallel.require_current(db, path, project, job)
        _scope_key(job_id, route, data)
