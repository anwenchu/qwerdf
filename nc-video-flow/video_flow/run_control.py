"""Small transactional decisions shared by the normal and scoped schedulers."""
import json


HANDOFF_OPEN = "('pending','sending','accepted','queued_local','delivery_unknown','delivery_rejected')"
TERMINAL_EVENT = 'single-run-terminal'


def retire_handoffs(db):
    from .store import now
    db.execute(f"""UPDATE events SET state='superseded',updated=?
                 WHERE kind='script_confirmed' AND state IN {HANDOFF_OPEN}""", (now(),))


def current_handoff(db):
    return db.execute(f"""SELECT 1 FROM events e JOIN project p
        WHERE e.kind='script_confirmed' AND e.state IN {HANDOFF_OPEN}
        AND CASE WHEN json_valid(e.payload) THEN json_extract(e.payload,'$.script_id') END=p.script_id
        LIMIT 1""").fetchone()


def terminal(db):
    return db.execute("SELECT 1 FROM events WHERE id=? AND kind='run_outcome'",(TERMINAL_EVENT,)).fetchone()


def finish_single(store, db, state, reason, job_id=None):
    """Stop once. No lease, launch or reservation may be reopened by a service restart."""
    from .single_run import policy
    from .store import now
    config=policy(db)
    if not config:
        return False
    if terminal(db):
        return True
    from .worker import redact, redaction_environment
    payload={'run_id':config['run_id'],'job_id':job_id,'outcome':state,
             'reason':redact(reason,redaction_environment())[:500]}
    store.event(db,'run_outcome',payload,state,TERMINAL_EVENT)
    db.execute("""UPDATE events SET state='superseded',updated=? WHERE state='pending'
                  AND kind IN ('local_continuation','rollback_requested','video_result','preview_failed')""",(now(),))
    if db.execute('UPDATE project SET paused=1 WHERE paused=0').rowcount:
        store.event(db,'paused',payload)
    store.touch(db)
    return True


def run_id(db, script_id):
    from .single_run import policy
    config=policy(db)
    return config['run_id'] if config else script_id


def settle_preview(store, db, job_id, decision, project, config):
    """The worker's 'done' only attests its own exit. Settle against the actual cut."""
    from .delivery import single_issue
    if terminal(db):
        return
    if db.execute("""SELECT 1 FROM jobs WHERE kind IN ('video','video_retake')
                      AND state IN ('queued','submitting','submitted','running','unknown')""").fetchone():
        return  # The existing provider monitor owns the next transition.
    previews = db.execute("""SELECT * FROM assets WHERE kind='preview' AND script_id=?
                             AND state IN ('candidate','selected')""", (project['script_id'],)).fetchall()
    if len(previews) != 1 or previews[0]['id'] not in decision['evidence_ids']:
        issue = '无法唯一匹配本次预览'
    else:
        issue = single_issue(store, db, project, previews[0], config)
    if issue:
        finish_single(store, db, 'blocked', issue + '。保留预览，不会重发视频请求', job_id)
    else:
        finish_single(store, db, 'completed', '本轮视频已剪入，预览已交付，完整视听质量待核', job_id)


def _dependency_problem(store, db, project, job, segment, ids):
    """A local wait is evidence about unmade receiving shots, never a waiver of a blocker."""
    from . import scheduler
    from .single_run import policy
    sid = segment['id']
    if (project['legacy'] or project['paused'] or policy(db) or segment['paused']
            or segment['stage'] != '视频' or segment['status'] == 'blocked'):
        return '只有普通项目中开放且未阻断的视频段落可以等待接动作'
    owner = db.execute("SELECT * FROM jobs WHERE id=? AND kind='codex' AND script_id=?",
                       (job['id'], project['script_id'])).fetchone()
    if (not owner or owner['segment_id'] not in (None, sid)
            or owner['segment_version'] not in (None, segment['version'])):
        return '等待接动作的任务与当前段落版本不符'
    origin = scheduler._origin(db, owner)
    if (origin.get('action') not in (None, 'continue_ready') or origin.get('reuse_only')
            or origin.get('review_stop') or scheduler.preview_action(origin)
            or origin.get('segment_id') not in (None, sid)
            or (origin.get('segment_versions') or {}).get(sid, segment['version']) != segment['version']
            or (origin.get('segment_ids') and sid not in origin['segment_ids'])):
        return '等待接动作的段落超出本次制作范围'
    if db.execute("""SELECT 1 FROM jobs WHERE kind IN ('video','video_retake')
                     AND state IN ('queued','submitting','submitted','running','unknown') LIMIT 1""").fetchone():
        return '已有视频任务未结清，已请求提交的前镜应按任务编号交接 waiting_provider'
    if db.execute("""SELECT 1 FROM events WHERE
              ((kind='video_result' AND state='pending') OR (kind='visual_request' AND state IN ('running','unknown')))
              AND COALESCE(json_extract(payload,'$.request.segment_id'),json_extract(payload,'$.segment_id'))=?
              AND COALESCE(json_extract(payload,'$.request.version'),json_extract(payload,'$.version'))=?
              LIMIT 1""", (sid, segment['version'])).fetchone():
        return '本段还有待核对的回片或附图观察'
    waiting, _ = scheduler._action_links(store, db)
    local = {r[0] for r in db.execute('SELECT id FROM shots WHERE segment_id=?', (sid,))}
    if not set(ids) <= (local & waiting):
        return '回执必须引用本段尚待前镜原片的后镜看板编号'
    if sid in scheduler.ready_segments(store, db, waiting=waiting):
        return '本段仍有可独立制作的镜头，请先继续制作'


def validate_result(store, db, job, receipt):
    """Reconcile the worker's claim with service-owned evidence, under the write lock."""
    launch=db.execute("SELECT payload FROM events WHERE id=? AND kind='codex_launch'",
                      ('launch-'+job['id'],)).fetchone()
    if not launch:
        return None  # Pre-upgrade supervisors have no result contract.
    spec=json.loads(launch['payload'])
    def unknown(reason):
        return {'outcome':'unknown','reason':reason,'run_id':spec['run_id'],'job_id':job['id']}
    p=db.execute('SELECT * FROM project').fetchone()
    if p['script_id']!=job['script_id'] or p['state']=='讨论':
        return {**unknown('剧本已变更，旧回执仅留档'),'outcome':'superseded'}
    from .codex_runtime import valid_result
    if not valid_result(receipt):
        return unknown('未收到有效的结构化制作结果，请先核对产物')
    if (receipt['run_id'],receipt['job_id'],receipt['script_id'])!=(spec['run_id'],job['id'],job['script_id']):
        return unknown('制作回执与本次运行或剧本不符')
    segment_id=receipt['segment_id']
    from .parallel import scope
    owner = scope(db, job['id'])
    if owner and owner != segment_id:
        return unknown('并行回执必须仅引用本次负责的段落')
    if segment_id:
        segment=db.execute('SELECT * FROM segments WHERE id=?',(segment_id,)).fetchone()
        if segment and segment['version']>receipt['segment_version']:
            return {**unknown('段落已更新，旧回执仅留档'),'outcome':'superseded'}
        if not segment or segment['version']!=receipt['segment_version']:
            return unknown('无法匹配制作回执中的段落及版本')
    outcome=receipt['outcome']
    if outcome in ('failed','blocked','unknown'):
        return receipt
    ids=receipt['evidence_ids']
    if not ids:
        return unknown('回执缺少可核验的产物编号')
    def current(row, *, asset=False):
        if segment_id and row['segment_id']!=segment_id:
            # A preview is project-wide even when the entire run has one segment.
            # That segment's ID and version were independently checked above.
            if not (asset and row['kind']=='preview' and row['segment_id'] is None
                    and db.execute('SELECT count(*) FROM segments').fetchone()[0]==1):
                return False
        if not row['segment_id']:
            return row['script_id']==p['script_id']
        s=db.execute('SELECT version,script_id FROM segments WHERE id=?',(row['segment_id'],)).fetchone()
        version = row['effective_version'] if asset and row['effective_version'] is not None else row['segment_version']
        return s and (s['version'],s['script_id'])==(version,row['script_id'])
    def visual(eid):
        row=db.execute("""SELECT kind,state,payload FROM events WHERE id=?
                           AND kind IN ('visual_observation','visual_request')""",(eid,)).fetchone()
        if not row or row['state'] not in ('running','completed'):return False
        data=json.loads(row['payload'])
        info=data['request'] if row['kind']=='visual_request' else data
        if info.get('scope')=='reference':
            if owner:return False
            if info.get('script_id')!=p['script_id']:return False
        else:
            s=db.execute('SELECT version,script_id FROM segments WHERE id=?',(info.get('segment_id'),)).fetchone()
            if (not s or (segment_id and info.get('segment_id')!=segment_id)
                    or (s['version'],s['script_id'])!=(info.get('version'),info.get('script_id'))):return False
        if row['state']=='running':return row['kind']=='visual_request'
        observation=data.get('observation_id',eid)
        return any(observation in json.loads(item['payload']).get('observation_ids',[])
                   for item in db.execute("SELECT payload FROM events WHERE kind='local_continuation' AND state='pending'"))
    if outcome=='waiting_dependency':
        if owner:
            return unknown('并行分镜或首帧任务不能代替视频任务交接动作依赖')
        problem = _dependency_problem(store, db, p, job, segment, ids)
        if problem:
            return unknown(problem)
    elif outcome=='waiting_visual_review':
        if not all(visual(eid) for eid in ids):
            return unknown('未找到本轮待交接的附图观察')
    elif outcome=='waiting_provider':
        for eid in ids:
            row=db.execute("SELECT * FROM jobs WHERE id=? AND kind IN ('video','video_retake')",(eid,)).fetchone()
            if not row or not current(row) or row['state'] not in ('queued','submitting','submitted','running','completed'):
                return unknown('未找到当前版本的在途视频任务')
            if row['state']=='queued' and not db.execute("""SELECT 1 FROM events WHERE id=?
                    AND kind='video_dispatch' AND state IN ('pending','claimed')""",('video-dispatch-'+eid,)).fetchone():
                return unknown('视频只建了任务，尚未请求提交')
            if row['state']=='completed' and not db.execute("""SELECT 1 FROM events WHERE kind='video_result'
                    AND state='pending' AND json_valid(payload) AND json_extract(payload,'$.job_id')=?
                    AND json_extract(payload,'$.segment_id')=? AND json_extract(payload,'$.version')=?
                    AND json_extract(payload,'$.script_id')=? AND json_extract(payload,'$.result')='completed'""",
                    (eid,row['segment_id'],row['segment_version'],row['script_id'])).fetchone():
                return dict(unknown('视频结果已经领取，不能重复等待。请核对下载结果并继续本地审片'),
                            recovery='review_download',video_job_id=eid,segment_id=row['segment_id'])
    else:
        from .result_evidence import validate_done
        annotations={}
        problem = validate_done(store,db,spec,p,receipt,current,annotations)
        if problem:
            return unknown(problem)
        if annotations.get('reference_observations'):
            return {**receipt,**annotations,'reason':'共享参考图复核通过，沿用原图。'+receipt['reason']}
        if annotations:
            return {**receipt,**annotations,'reason':'美术定义已保存，继续首帧制作。'+receipt['reason']}
    return receipt
