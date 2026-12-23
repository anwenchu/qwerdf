"""Schedule the next stage from an exact durable transition. Never submit a take."""
import json

from . import run_control
from .single_run import policy


def _transition(db,project,job,segment_id,source,target):
    segment=db.execute("SELECT * FROM segments WHERE id=? AND stage=?",(segment_id,target)).fetchone()
    if (not segment or segment['paused'] or project['paused'] or project['legacy'] or project['state']=='讨论'
            or not project['script_id'] or job['script_id']!=project['script_id']
            or policy(db) or run_control.terminal(db) or run_control.current_handoff(db)):
        return None
    version=segment['version']
    receipt_id=f'advance-{segment_id}-v{version}'
    row=db.execute("""SELECT payload FROM events WHERE id=? AND kind='stage_advanced'
                      AND state='completed' AND json_valid(payload)""",(receipt_id,)).fetchone()
    if not row:return None
    receipt=json.loads(row[0])
    expected=dict(id=receipt_id,job_id=job['id'],script_id=project['script_id'],
                  segment_id=segment_id,segment_script_id=segment['script_id'],
                  from_stage=source,from_version=version-1,stage=target,version=version)
    if not isinstance(receipt,dict) or any(receipt.get(k)!=v for k,v in expected.items()):return None
    return receipt


def queue_video_stage(store, db, project, job, segment_id):
    """Idempotently transfer just this version to the ordinary production queue."""
    from .scheduler import ready_segments
    receipt=_transition(db,project,job,segment_id,'首帧','视频')
    if not receipt:return False
    version,receipt_id=receipt['version'],receipt['id']
    event_id='produce-'+receipt_id
    if db.execute('SELECT 1 FROM events WHERE id=?',(event_id,)).fetchone():return True
    if segment_id not in ready_segments(store,db):return False
    # An existing local owner, dispatched take, or uncertain result must never be replayed.
    if db.execute("""SELECT 1 FROM jobs WHERE (kind IN ('video','video_retake') AND segment_id=?
          AND state IN ('queued','submitting','submitted','running','unknown'))
          OR (kind='codex' AND id!=? AND state IN ('queued','running','unknown'))""",
          (segment_id,job['id'])).fetchone():return False
    for entry in db.execute("""SELECT payload FROM events WHERE kind='local_continuation'
                             AND state='pending' AND json_valid(payload)"""):
        data=json.loads(entry[0])
        if (isinstance(data,dict) and data.get('action')=='continue_ready'
                and data.get('script_id')==project['script_id'] and segment_id in data.get('segment_ids',[])
                and data.get('segment_versions',{}).get(segment_id,version)==version):return True
    store.event(db,'local_continuation',dict(project_id=project['id'],script_id=project['script_id'],
                job_id=job['id'],advance_id=receipt_id,segment_ids=[segment_id],
                segment_versions={segment_id:version},action='continue_ready',reason='仅继续未阻断段落',
                attempt=1,fingerprint=store.production_fingerprint(db)),'pending',event_id)
    return True


def queue_edit_stage(store,db,p,job):
    """Do not let an obsolete placeholder review consume the last real cut."""
    from .scheduler import PREVIEW_REASONS, preview_key, preview_needed
    if not preview_needed(store,db,p,'assembly_preview'):return False
    for segment in db.execute("SELECT id FROM segments WHERE stage='剪辑'"):
        receipt=_transition(db,p,job,segment['id'],'视频','剪辑')
        if not receipt:continue
        key=preview_key(store,db,p)
        if not db.execute("SELECT 1 FROM events WHERE id=?",(key,)).fetchone():
            store.event(db,'local_continuation',dict(project_id=p['id'],script_id=p['script_id'],
                job_id=job['id'],advance_id=receipt['id'],action='assembly_preview',
                reason=PREVIEW_REASONS['assembly_preview']),'pending',key)
        return True
    return False


def handoff_advanced(store,db,path,p,job,previous,decision,*,disconnected=False):
    """A read-only reviewer may finish a stage. Only a different worker may submit."""
    if previous.get('review_stop') or policy(db):return False
    if not disconnected and (not decision or decision.get('outcome')!='done'):return False
    if (disconnected or decision.get('stage')=='视频') and queue_edit_stage(store,db,p,job):return True
    if previous.get('reason')!='首帧观察已完成' and previous.get('action')!='finish_frame_reviews':
        return False
    ids=previous.get('segment_ids') or [previous.get('segment_id')]
    if not isinstance(ids,list):return False
    handled=False
    for sid in ids:
        if isinstance(sid,str) and queue_video_stage(store,db,p,job,sid):handled=True
    return handled
