"""First-shot and retake checks shared by planning, queueing and final authorization."""
import json
import re
from pathlib import Path

from .engine import project_engine_dir
from .store import Conflict


def issue_for(shot_id, key):
    """Keep named problems distinct. Earlier UI keys used a stage version or failed job ID."""
    default = 'user-'+shot_id
    if (not key or re.fullmatch(re.escape(default)+r'-v\d+|manual-j[0-9a-f]{32}',key)):
        return default
    return key


def needs_retake(db, shot_id, current_job=None):
    return bool(db.execute("SELECT 1 FROM assets WHERE shot_id=? AND kind='video' LIMIT 1",
                           (shot_id,)).fetchone() or db.execute("""
        SELECT 1 FROM jobs WHERE shot_id=? AND id IS NOT ? AND kind IN ('video','video_retake')
        AND state!='cancelled' AND acceptance!='not_accepted' LIMIT 1""", (shot_id,current_job)).fetchone())


def _engine_attempts(db, shot_id, issue_key):
    """Imports can retain auto_issue only in the engine, without a matching retake row."""
    project=dict(db.execute('SELECT * FROM project').fetchone())
    project['path']=Path(db.execute('PRAGMA database_list').fetchone()['file']).parent
    root=project_engine_dir(project)
    engine_id=db.execute('SELECT engine_id FROM shots WHERE id=?',(shot_id,)).fetchone()
    if not engine_id or not engine_id[0]:
        return set()
    source=root/'tasks.json'
    if source.is_symlink():
        raise Conflict('引擎重做记录路径异常，不能核对次数')
    if not source.exists():
        return set()
    try:
        takes=json.loads(source.read_text(encoding='utf-8'))['takes']
        return {take['id'] for take in takes if take['shot_id']==engine_id[0]
                and take.get('auto_issue') and issue_for(shot_id,take['auto_issue'])==issue_key
                and take.get('status')!='submission_rejected'}
    except (OSError, TypeError, KeyError, ValueError, AttributeError) as exc:
        raise Conflict('引擎重做记录不完整，不能核对次数') from exc


def check_kind(db, shot_id, kind, issue_key=None, current_job=None):
    if kind=='video' and needs_retake(db,shot_id,current_job):
        raise Conflict('该镜头已有视频任务或素材；重新生成必须按重做处理')
    if kind!='video_retake':
        return
    # The engine counts both manual and automatic takes against the same issue.
    issue_key=issue_for(shot_id,issue_key)
    attempts=_engine_attempts(db,shot_id,issue_key)
    rows=db.execute("""SELECT id,engine_take,issue_key FROM jobs WHERE shot_id=? AND id IS NOT ?
        AND kind='video_retake' AND state!='cancelled' AND acceptance!='not_accepted'""",
        (shot_id,current_job))
    attempts.update(row['engine_take'] or ('job',row['id']) for row in rows
                    if issue_for(shot_id,row['issue_key'])==issue_key)
    if len(attempts)>=2:
        raise Conflict('该镜头的同一问题已达到两次重做上限，手动和自动共用次数，请复用已有结果')
