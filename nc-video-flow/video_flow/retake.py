"""A user confirmation covers one specific retry or one selected, verifiable existing asset."""
import hashlib
import json
import re
import subprocess
from functools import lru_cache
from pathlib import Path

from .store import Conflict, amount

DENIED='视频重做需用户对具体镜头和报价明确确认，请在段落详情选择原片或失败任务'
CHANGED='重试规格或报价已变化，请刷新后重新确认'
BINDING='原片来源无法核实，请先补齐该镜头可读取的 MP4 素材绑定'


def _stamp(file):
    info=file.stat()
    return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)


def _hash(file):
    sha=hashlib.sha256()
    with file.open('rb') as source:
        for chunk in iter(lambda:source.read(512*1024),b''):
            sha.update(chunk)
    return sha.hexdigest()


@lru_cache(maxsize=64)
def _cached_hash(file, stamp):
    # Only for planning and queue management. Both payment boundaries read fresh bytes.
    return _hash(file)


@lru_cache(maxsize=64)
def _ensure_decoded(file, stamp, digest):
    from .payment import _decodable
    if not _decodable(file):
        raise Conflict(BINDING)  # Exceptions are never cached.


def asset(db, root, asset_id, shot_id, *, decode=False, fresh=False):
    """Bind the selected older take by bytes and its original attribution, not just its filename."""
    row=db.execute("""SELECT a.* FROM assets a JOIN shots s ON s.id=a.shot_id AND s.segment_id=a.segment_id
                  JOIN scripts v ON v.id=a.script_id WHERE a.id=? AND a.kind='video' AND a.shot_id=?""",
                   (asset_id,shot_id)).fetchone()
    if not row or not row['segment_version']:
        raise Conflict(BINDING)
    path=Path(root).resolve()
    relative=Path(row['path'])
    file=path/relative
    try:
        if (relative.is_absolute() or '..' in relative.parts or file.suffix.lower()!='.mp4'
                or file.resolve()!=file or not file.is_file()):
            raise Conflict(BINDING)
        stamp=_stamp(file)
        if not stamp[2]:
            raise Conflict(BINDING)
        digest=_hash(file) if fresh else _cached_hash(file,stamp)
        if decode:
            _ensure_decoded(file,stamp,digest)
        if file.resolve()!=file or stamp!=_stamp(file):
            raise Conflict(CHANGED)
    except (OSError,subprocess.TimeoutExpired) as exc:
        raise Conflict(BINDING) from exc
    return {**{k:row[k] for k in ('id','shot_id','segment_id','script_id','segment_version')},
            'sha256':digest}


def check_wait(db, shot, version, script):
    pending=db.execute("""SELECT 1 FROM events WHERE kind='budget_waiting'
          AND state IN ('pending','retry_ready','reconfirm') AND json_valid(payload)
          AND json_extract(payload,'$.request.retry_of') IS NOT NULL
          AND json_extract(payload,'$.shot_id')=? AND json_extract(payload,'$.segment_version')=?
          AND json_extract(payload,'$.segment_script_id')=? LIMIT 1""",(shot,version,script)).fetchone()
    if pending:
        raise Conflict('该镜头已有用户重试待恢复或重新确认，不能换请求编号或问题名称重做')


def previous_job(db, shot_id, exclude=None):
    # Even cancelling an unclaimed retry consumes its UI confirmation. A new one
    # must be quoted again, while the original request key remains idempotent.
    row=db.execute("""SELECT id FROM jobs WHERE shot_id=? AND id IS NOT ?
                   AND kind IN ('video','video_retake') ORDER BY rowid DESC LIMIT 1""",
                   (shot_id,exclude)).fetchone()
    return row[0] if row else None


def target(db, original):
    """Resolve the immutable origin separately from the current, version-fenced destination."""
    from .video_policy import issue_for, needs_retake
    selected=original.startswith('asset:')
    if selected:
        origin=db.execute("""SELECT a.segment_id,a.shot_id,j.issue_key FROM assets a
            LEFT JOIN events e ON e.kind='video_download_verified' AND e.state='recorded'
                AND json_valid(e.payload) AND json_extract(e.payload,'$.asset_id')=a.id
            LEFT JOIN jobs j ON e.id='video-download-'||j.id AND j.shot_id=a.shot_id
            WHERE a.id=? AND a.kind='video'""",(original[6:],)).fetchone()
        if not origin or not origin['shot_id']:
            raise Conflict('请先在视频阶段选择已绑定到具体镜头的原片')
        kind='video_retake'
    else:
        origin=db.execute("""SELECT rowid,* FROM jobs WHERE id=? AND state='failed'
            AND kind IN ('video','video_retake')""",(original,)).fetchone()
        if not origin:
            raise Conflict('只有已确认失败的视频任务可以重试')
        if db.execute("""SELECT 1 FROM jobs WHERE shot_id=? AND rowid>? AND state='completed'
                AND kind IN ('video','video_retake') AND segment_version=? AND script_id=? LIMIT 1""",
                (origin['shot_id'],origin['rowid'],origin['segment_version'],origin['script_id'])).fetchone():
            raise Conflict('该镜头已有更新的视频结果，旧失败任务不能直接重试')
        if origin['acceptance']=='unknown':
            raise Conflict('无法确认原请求是否受理，不能重试')
        kind='video_retake' if origin['kind']=='video_retake' or needs_retake(db,origin['shot_id']) else 'video'
    shot=db.execute('SELECT * FROM shots WHERE id=? AND segment_id=?',
                    (origin['shot_id'],origin['segment_id'])).fetchone()
    segment=db.execute('SELECT * FROM segments WHERE id=?',(origin['segment_id'],)).fetchone()
    if (not shot or not shot['engine_id'] or not segment or segment['stage']!='视频' or
            (not selected and (segment['version'],segment['script_id'])!=(origin['segment_version'],origin['script_id']))):
        raise Conflict('镜头或剧本版本已改变，请先核对视频阶段')
    if db.execute("""SELECT 1 FROM jobs WHERE shot_id=? AND kind IN ('video','video_retake')
            AND state IN ('queued','submitting','submitted','running','unknown') LIMIT 1""",(shot['id'],)).fetchone():
        raise Conflict('该镜头已有未完成或状态未知的视频任务')
    issue=issue_for(shot['id'],origin['issue_key']) if kind=='video_retake' else None
    intent=dict(kind=kind,shot_id=shot['id'],segment_id=segment['id'],script_id=segment['script_id'],
                segment_version=segment['version'],issue_key=issue)
    return intent, shot, segment


def confirmation(db,path,data,segment):
    """Called only after the service has rebuilt the user's displayed plan."""
    if data['kind']!='video_retake' and not data.get('retry_of'):
        return None
    if (data.get('automatic') is not False or not data.get('retry_of')
            or data.get('confirmation_source') not in ('board','user_cli')
            or not re.fullmatch('[0-9a-f]{64}',str(data.get('plan_id','')))):
        check_wait(db,data['shot_id'],segment['version'],segment['script_id'])
        raise Conflict(DENIED)
    if (data['retry_of'].startswith('asset:') and
            (not isinstance(data.get('asset'),dict) or data['asset'].get('id')!=data['retry_of'][6:])):
        raise Conflict(BINDING)
    if 'previous_job' not in data or data['previous_job']!=previous_job(db,data['shot_id']):
        raise Conflict(CHANGED)
    from .api_timing import dynamic
    project = db.execute('SELECT * FROM project').fetchone()
    if dynamic(project):
        from .payment import check_shot_quote, quoted_spec
        shot = db.execute('SELECT engine_id FROM shots WHERE id=?', (data['shot_id'],)).fetchone()
        if not shot or quoted_spec(data['pricing']) != quoted_spec(data):
            raise Conflict(CHANGED)
        check_shot_quote(project, path, shot['engine_id'], data['pricing'])
    record={'previous_job':data['previous_job'],'source':data['confirmation_source'],'retry_of':data['retry_of'],'plan_id':data['plan_id'],
            'shot_id':data['shot_id'],'segment_version':segment['version'],'script_id':segment['script_id'],
            'amount':str(amount(data['pricing']['amount'])),'issue_key':data.get('issue_key') or None}
    if data.get('asset'):
        basis=asset(db,path,data['asset']['id'],data['shot_id'])
        if basis!=data['asset'] or data['kind']!='video_retake':
            raise Conflict(CHANGED)
        record['asset']=basis
    return record


def verify(db,job,*,fresh=True):
    """Check persisted user intent at dequeue, authorization and the engine's last read."""
    check_wait(db,job['shot_id'],job['segment_version'],job['script_id'])
    try:
        detail=json.loads(job['detail'])
        confirmation=detail.get('retry_confirmation') if isinstance(detail,dict) else None
    except (ValueError,TypeError):
        confirmation=None
    if not confirmation and job['kind']!='video_retake' and job['automatic']:
        return None
    if (not isinstance(confirmation,dict) or job['automatic']
            or confirmation.get('source') not in ('board','user_cli')
            or not re.fullmatch('[0-9a-f]{64}',str(confirmation.get('plan_id','')))
            or any(confirmation.get(k)!=job[k] for k in ('shot_id','segment_version','script_id'))
            or confirmation.get('issue_key')!=(job['issue_key'] or None)):
        raise Conflict(DENIED)
    if ('previous_job' not in confirmation or
            confirmation['previous_job']!=previous_job(db,job['shot_id'],job['id'])):
        raise Conflict(CHANGED)
    if job['kind']=='video_retake' and amount(confirmation['amount'])!=amount(job['cost']):
        raise Conflict(CHANGED)
    if confirmation.get('asset'):
        root=Path(db.execute('PRAGMA database_list').fetchone()['file']).parent
        if asset(db,root,confirmation['asset']['id'],job['shot_id'],fresh=fresh)!=confirmation['asset']:
            raise Conflict(CHANGED)
    return confirmation


def source(db,path,production,shot,original):
    """Use the selected asset, or prove the original attempt already exists on the engine."""
    from .payment import _records
    try:
        prior=_records(production,'tasks.json','takes')
    except (OSError,ValueError,KeyError,TypeError) as exc:
        raise Conflict(BINDING) from exc
    matching=[t for t in prior if t.get('shot_id')==shot['engine_id'] and t.get('status')!='submission_rejected']
    if any(t.get('status') not in ('failed','downloaded','approved') for t in matching):
        raise Conflict('原视频结果仍待核实，不能重做')
    if original.startswith('asset:'):
        return asset(db,path,original[6:],shot['id'],decode=True)
    if matching:
        return None
    rows=db.execute("SELECT id FROM assets WHERE shot_id=? AND kind='video' ORDER BY rowid DESC LIMIT 2",
                    (shot['id'],)).fetchall()
    if len(rows)!=1:
        raise Conflict(BINDING)
    return asset(db,path,rows[0]['id'],shot['id'],decode=True)
