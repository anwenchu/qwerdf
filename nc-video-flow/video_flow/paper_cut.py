"""Bind a reviewed paper edit to the shooting script before allocating source clips."""
import json
import math

from . import production_script as scripts, single_run
from .engine import project_engine_dir
from .store import Conflict, uid


def current(db, script_id):
    row = db.execute("""SELECT payload FROM events WHERE kind='paper_cut' AND state='recorded'
                        AND json_extract(payload,'$.script_id')=? ORDER BY rowid DESC LIMIT 1""",
                     (script_id,)).fetchone()
    return json.loads(row[0]) if row else None


def matches(plan, project, segments):
    """A later edit may have moved a cut or replaced the script."""
    if not plan or not segments or project['duration'] != segments[-1]['end']:
        return False
    groups = plan['segments']
    return (len(groups) == len(segments)
            and all(s['script_id'] == project['script_id'] and all(s[k] == group[k] for k in ('id','start','end'))
                    for s, group in zip(segments, groups)))


def bound(db, project, segments, marker):
    """Only the current paper edit can supply a partial production timeline."""
    plan = current(db, project['script_id'])
    if matches(plan, project, segments) and plan.get('script_sha256') == marker['sha256']:
        return plan


def creative_ready(db, root, script_id):
    """Only a completed handoff for this script may seed the first batch of sources."""
    from .creative_write import digest
    row = db.execute("""SELECT json_extract(payload,'$.after_sha256') FROM events
                        WHERE kind='creative_write' AND state='completed' AND json_valid(payload)
                        AND COALESCE(json_extract(payload,'$.target'),'creative.json')='creative.json'
                        AND json_extract(payload,'$.script_id')=? ORDER BY rowid DESC LIMIT 1""",
                     (script_id,)).fetchone()
    file = root / 'creative.json'
    try:
        return bool(row and not file.is_symlink() and digest(file.read_bytes()) == row[0])
    except OSError:
        return False


def needs_plan(db, project):
    return (project['api_seconds'] and not single_run.policy(db)
            and not db.execute('SELECT 1 FROM shots LIMIT 1').fetchone())


def _fields(obj, keys, text=(), optional=()):
    extra = tuple(k for k in optional if isinstance(obj, dict) and k in obj)
    keys, text = keys + extra, text + extra
    if not isinstance(obj, dict) or set(obj) != set(keys):
        raise ValueError('预剪需要以下字段 ' + '、'.join(keys))
    for key in text:
        if not isinstance(obj[key], str) or not obj[key].strip():
            raise ValueError(f'预剪 {key} 不可为空')


def _segments(plan, marker):
    _fields(plan, ('script_sha256', 'review', 'segments'))
    if plan['script_sha256'] != marker['sha256']:
        raise Conflict('预剪与当前制作稿不一致，请重新读取 production-script')
    _fields(plan['review'], ('performance', 'pace'), ('performance', 'pace'))
    if not isinstance(plan['segments'], list) or not plan['segments']:
        raise ValueError('请先完成全片纸面分镜')
    beats = marker['beats']
    indexes = {b['id']: i for i, b in enumerate(beats)}
    cursor, elapsed = 0, 0
    result = []
    for segment in plan['segments']:
        _fields(segment, ('title', 'first', 'last', 'shots'), ('title', 'first', 'last'), ('direction',))
        last = indexes.get(segment['last'], -1)
        if indexes.get(segment['first']) != cursor or last < cursor:
            raise ValueError('预剪需按原稿顺序连续覆盖节拍，不可遗漏、重复或倒序')
        if not isinstance(segment['shots'], list) or not segment['shots']:
            raise ValueError('每段都需要纸面分镜')
        for shot in segment['shots']:
            keys = ('action', 'cut', 'seconds')
            if isinstance(shot, dict):
                for key, kind in (('setup',dict), ('cinema',dict), ('sound',dict), ('execution',dict),
                                  ('performance',list), ('dialogue',list)):
                    if key in shot:
                        if not isinstance(shot[key], kind):
                            raise ValueError(f'预剪 {key} 请沿用分镜的字段格式')
                        keys += (key,)
            _fields(shot, keys, ('action', 'cut'), ('visual', 'camera'))
            if 'setup' in shot:
                from .scene_direction import setup_fields
                setup_fields(shot['setup'])
            sec = shot['seconds']
            if type(sec) not in (float, int) or not 0 < sec < 1e12:
                raise ValueError('纸面镜头的剪入时长必须为有限正数')
        end = round(elapsed + math.fsum(s['seconds'] for s in segment['shots']), 9)
        result.append({**segment, 'start': elapsed, 'end': end})
        cursor, elapsed = last + 1, end
    if cursor != len(beats):
        raise ValueError('预剪未完整覆盖制作稿')
    return result


def _check_replace(db, project, previous, version):
    if not previous:
        if version is not None:
            raise Conflict('首次预剪无需替换版本')
        return
    if type(version) is not int or version != project['version']:
        raise Conflict('已存在段落，先核对最新 project_version 再用 --replace-version 重排')
    if (any(s['stage'] != '分镜' or s['status'] != 'pending' or s['video_issue'] for s in previous)
            or db.execute("""SELECT 1 FROM assets UNION ALL SELECT 1 FROM reviews
                             UNION ALL SELECT 1 FROM jobs WHERE segment_id IS NOT NULL OR kind!='codex'
                             LIMIT 1""").fetchone()):
        raise Conflict('已有制作记录，不能整表重排，请按受影响段落调整')


def apply(store, project_id, script_id, plan, replace_version=None):
    path = store.path_for(project_id)
    status = store.get(project_id)
    if status.get('source_conflict') or status.get('engine_hold'):
        raise Conflict('项目来源或停止状态需先核对')
    with store._timeline_write(path) as db:
        project = dict(db.execute('SELECT * FROM project').fetchone(), path=path)
        if (project['paused'] or project['legacy'] or project['state'] == '讨论'
                or not script_id or script_id != project['script_id']):
            raise Conflict('项目暂停、未接入或正式剧本版本已变化')
        if not project['api_seconds'] or single_run.policy(db):
            raise Conflict('仅按单条秒数制作的常规项目可登记预剪')
        if store.pending_storyboard_write(db) or db.execute("""SELECT 1 FROM events WHERE state='pending'
                AND kind IN ('script_sync_pending','script_impact_pending')""").fetchone():
            raise Conflict('已有写入或剧本同步待核对')
        root = project_engine_dir(project)
        source = db.execute('SELECT content FROM scripts WHERE id=?', (script_id,)).fetchone()[0]
        if root.exists():
            _, marker = scripts.verify(db, root, script_id)
        else:
            _, marker = scripts.compile_script(source, script_id, scripts.selected_starts(db, script_id))
        segments = _segments(plan, marker)
        fingerprint = scripts.digest(json.dumps(plan, sort_keys=True, ensure_ascii=False))
        previous = [dict(s) for s in db.execute('SELECT * FROM segments ORDER BY position')]
        prior = current(db, script_id)
        if prior and prior['fingerprint'] == fingerprint:
            if matches(prior, project, previous):
                return prior
            raise Conflict('原预剪的段落已变化，请重新复核')
        if db.execute('SELECT 1 FROM shots LIMIT 1').fetchone():
            raise Conflict('已有镜头，不能整表重排，请按受影响段落调整')
        for filename, field in (('shots.json','shots'), ('tasks.json','takes')):
            file = root / filename
            items = json.loads(file.read_text(encoding='utf-8')) if file.exists() and not file.is_symlink() else {}
            if file.is_symlink() or (file.exists() and (not isinstance(items, dict) or items.get(field) != [])):
                raise Conflict('引擎已有分镜或原片记录，不能整表重排')
        _check_replace(db, project, previous, replace_version)
        if any(s['paused'] for s in previous):
            raise Conflict('有单独暂停的段落，不能整表替换预剪')
        if previous:
            store.event(db, 'paper_cut_replaced', {'script_id':script_id, 'segments':previous})
            db.execute('DELETE FROM segments')
        beats = {b['id']: b for b in marker['beats']}
        for position, seg in enumerate(segments, 1):
            sid = seg['id'] = uid('s')
            db.execute("""INSERT INTO segments(id,position,title,start,end,stage,status,script_id)
                          VALUES(?,?,?,?,?,'分镜','pending',?)""",
                       (sid, position, seg['title'], seg['start'], seg['end'], script_id))
            a, b = beats[seg['first']]['start'], beats[seg['last']]['end']
            excerpt = source[a:b].strip()
            start = source.index(excerpt, a, b)
            store.event(db, 'segment_script', {'script_id':script_id, 'segment_id':sid, 'excerpt':excerpt,
                                               'start':start, 'end':start+len(excerpt), 'shared_beat':None})
        project['duration'] = segments[-1]['end']
        scripts.manifest(db, project, marker)
        db.execute("UPDATE project SET state='制作中',duration=?", (project['duration'],))
        result = {**plan, 'segments':segments, 'script_id':script_id, 'fingerprint':fingerprint,
                  'duration':project['duration']}
        store.event(db, 'paper_cut', result)
        store.invalidate_previews(db)
        store.touch(db)
        return result
