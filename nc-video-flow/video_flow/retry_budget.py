"""Resume only a persisted user confirmation, never a worker-supplied retry plan."""
import json
import re

from .store import Conflict, amount, now
from .video_policy import issue_for


REFRESH = '重试规格或报价已变化，或原确认凭据不完整，请刷新后重新确认'


def _request(payload):
    request = payload.get('request') or {}
    if (request.get('kind') != 'video_retake' or request.get('automatic') is not False
            or request.get('confirmation_source') not in ('board', 'user_cli')
            or not re.fullmatch('[0-9a-f]{64}', str(request.get('plan_id','')))
            or not all(isinstance(request.get(k),str) and request[k] and '[已隐藏]' not in request[k]
                       for k in ('retry_of','request_key','amount','issue_key','model','resolution'))
            or not {'duration','image_count'} <= request.keys()):
        raise Conflict(REFRESH)
    return request


def check(db, data, *, consume=False):
    """A saved confirmation also fences a later direct CLI request with the same key."""
    saved = db.execute("""SELECT * FROM events WHERE kind='budget_waiting'
        AND json_extract(payload,'$.request.request_key')=?
        AND json_extract(payload,'$.request.retry_of') IS NOT NULL ORDER BY rowid DESC LIMIT 1""",
        (data['request_key'],)).fetchone()
    if not saved:
        if data.get('retry_wait_id'):
            raise Conflict(REFRESH)
        return
    payload = json.loads(saved['payload'])
    request = _request(payload)
    if (saved['state'] not in ('pending','retry_ready')
            or data.get('retry_wait_id',saved['id']) != saved['id']
            or (data.get('retry_wait_id') and saved['state'] != 'retry_ready')
            or payload['script_id'] != db.execute('SELECT script_id FROM project').fetchone()[0]
            or (payload['segment_id'],payload['shot_id'],payload['segment_version'],payload['segment_script_id'])
            != (data.get('segment_id'),data.get('shot_id'),data.get('segment_version'),data.get('script_id'))
            or issue_for(payload['shot_id'],request['issue_key']) != issue_for(payload['shot_id'],data.get('issue_key'))
            or any(request[k] != data.get(k) for k in ('retry_of','kind','plan_id','model',
                                                         'resolution','duration','image_count','automatic'))
            or amount(request['amount']) != amount(data['pricing']['amount'])):
        raise Conflict(REFRESH)
    if consume:
        db.execute("UPDATE events SET state='completed',updated=? WHERE id=?", (now(),saved['id']))


def resume(store, project_id, event_id):
    from .executor import retry
    row = store.event_by_id(project_id,event_id)
    if not row or row['kind']!='budget_waiting' or row['state'] not in ('retry_ready','completed'):
        raise Conflict('该等待记录尚不可恢复或已失效，请核对原任务')
    payload = json.loads(row['payload'])
    request = _request(payload)
    if payload.get('project_id') != project_id:
        raise Conflict(REFRESH)
    try:
        return retry(store,project_id,request['retry_of'],request['request_key'],
                     expected_plan=request['plan_id'],wait_id=event_id,source=request['confirmation_source'])
    except Conflict as exc:
        if '刷新后重新确认' in str(exc):
            with store.connect(store.path_for(project_id),True) as db:
                changed=db.execute("""UPDATE events SET state='reconfirm',error=?,updated=?
                    WHERE id=? AND state='retry_ready'""", (REFRESH,now(),event_id)).rowcount
                if changed:
                    db.execute("""UPDATE segments SET issue=? WHERE id=? AND version=? AND script_id=?
                        AND issue IN ('','视频重做预算不足，其他工作可继续')""",
                        (REFRESH,payload['segment_id'],payload['segment_version'],payload['segment_script_id']))
                    store.touch(db)
        raise
