"""Transactional segment leases. Only independent, versioned local work fans out."""
import json
import time

from . import parallel_context, scheduler
from .single_run import policy
from .store import Conflict, now, uid

PREFIX = 'local:parallel-'
LIVE = "kind='codex' AND state IN ('queued','running','unknown')"


def validate_limit(value):
    if type(value) is not int or not 1 <= value <= 6:
        raise ValueError('并发段落数必须为 1 到 6 的整数')


def scope(db, job_id):
    row = db.execute("""SELECT segment_id FROM jobs WHERE id=? AND kind='codex'
                        AND request_key GLOB 'local:parallel-*'""", (job_id,)).fetchone()
    return row[0] if row else None


def enabled(db):
    """A smaller limit cannot waive the reviews of a previously split script."""
    return bool(db.execute("""SELECT 1 FROM events,project WHERE events.kind IN ('parallel_batch','parallel_adopted')
        AND json_valid(events.payload) AND json_extract(events.payload,'$.script_id')=project.script_id
        LIMIT 1""").fetchone())


def require_current(db, path, project, job):
    """Recheck the lease on launch and on each mutation. Only our own advance can change version."""
    sid = job['segment_id']
    seg = db.execute('SELECT * FROM segments WHERE id=?', (sid,)).fetchone()
    data = scheduler._origin(db, job)
    if (job['state'] not in ('queued','running') or project['paused'] or project['legacy']
            or project['script_id'] != job['script_id'] or not seg or seg['paused']
            or data.get('segment_id') != sid or data.get('script_id') != project['script_id']
            or data.get('segment_versions', {}).get(sid) != job['segment_version']
            or data.get('segment_script_id') != seg['script_id']):
        raise Conflict('并行任务已结束、已暂停或制作范围已变化')
    if job['segment_version'] == seg['version'] and data.get('stage') != seg['stage']:
        raise Conflict('并行任务阶段已变化')
    if job['segment_version'] != seg['version']:
        if seg['version'] != job['segment_version'] + 1 or not db.execute("""
            SELECT 1 FROM events WHERE id=? AND kind='stage_advanced' AND state='completed'
                AND json_extract(payload,'$.job_id')=?""",
                (f"advance-{sid}-v{seg['version']}",job['id'])).fetchone():
            raise Conflict('并行任务段落版本已变化')
    if data.get('basis') != parallel_context.basis(db, path, project):
        raise Conflict('全片剧本、预剪或共享设定已变化，须重新统一后领取')


def adopt(store, project_id):
    """Enable review of an existing confirmed timeline without restarting any segment."""
    path = store.path_for(project_id)
    with store.connect(path, True) as db:
        p = db.execute('SELECT * FROM project').fetchone()
        if p['legacy'] or policy(db) or p['state']=='讨论':
            raise Conflict('只能切换已确认剧本的普通制作项目')
        if enabled(db):
            return
        basis = parallel_context.basis(db,path,p)
        versions = {r['id']:r['version'] for r in db.execute('SELECT id,version FROM segments ORDER BY position')}
        store.event(db,'parallel_adopted',dict(script_id=p['script_id'],basis=basis,
                    segment_versions=versions,segment_concurrency=p['segment_concurrency']))
        store.touch(db)


def _waiting(db):
    return db.execute("""SELECT e.*,s.id AS sid,s.version,s.script_id AS source,s.stage,s.status
        FROM events e LEFT JOIN segments s ON s.id=CASE WHEN json_valid(e.payload)
            THEN json_extract(e.payload,'$.segment_id') END
        WHERE e.id GLOB 'parallel-*' AND e.kind='local_continuation' AND e.state='pending'
        AND coalesce(s.paused,0)=0 ORDER BY e.rowid""").fetchall()


def claim_pending(store, db, path, p):
    """Return False only when an exclusive coordinator may take the lock."""
    live = db.execute('SELECT * FROM jobs WHERE '+LIVE).fetchall()
    if any(j['state']=='unknown' or not (j['request_key'] or '').startswith(PREFIX) for j in live):
        return None
    waiting = _waiting(db)
    if not waiting:
        return None if live else False
    if len(live) >= p['segment_concurrency'] or db.execute(
            "SELECT 1 FROM jobs WHERE state='submitting' AND kind IN ('video','video_retake')").fetchone():
        return None
    busy = {j['segment_id'] for j in live}
    ready = set(scheduler.ready_segments(store, db))
    for event in waiting:
        sid = event['sid']
        if sid in busy or event['next_attempt'] > time.time():
            continue
        data = json.loads(event['payload'])
        if (sid not in ready or data.get('script_id') != p['script_id']
                or event['source'] != data.get('segment_script_id') or event['stage'] != data.get('stage')
                or data.get('segment_versions', {}).get(sid) != event['version']
                or not _matches(db, path, p, data)):
            db.execute("UPDATE events SET state='superseded',updated=? WHERE id=?", (now(),event['id']))
            store.touch(db)
            continue
        jid, stamp = uid('j'), now()
        db.execute("""INSERT INTO jobs(id,segment_id,kind,state,script_id,segment_version,cost,created,
            updated,detail,request_key) VALUES(?,?,'codex','queued',?,?,'0',?,?,?,?)""",
            (jid,sid,p['script_id'],event['version'],stamp,stamp,'并行准备本段'+event['stage'],
             store.codex_request_key(db,'local:',event['id'])))
        db.execute("UPDATE events SET state='claimed',updated=? WHERE id=?",(stamp,event['id']))
        store.touch(db)
        return dict(job_id=jid,event_id=event['id'])
    return None if live or _waiting(db) else False


def _matches(db, path, p, data):
    try:
        return data.get('basis') == parallel_context.basis(db, path, p)
    except Conflict:
        return False


def try_split(store, db, path, p, event, data):
    """Fan out one ordinary continuation, never an approval, retry, rollback or media callback."""
    if (p['segment_concurrency'] == 1 or policy(db) or data.get('reuse_only') or data.get('review_stop')
            or data.get('action') not in (None,'continue_ready') or data.get('segment_id')
            or data.get('reason') not in (None,'','仅继续未阻断段落','用户恢复项目','段落制作范围变更')
            or any(data.get(k) for k in ('failed_job_id','observation_ids','disconnect_attempt','job_ids','asset_ids'))
            or db.execute("SELECT 1 FROM jobs WHERE state='submitting' AND kind IN ('video','video_retake')").fetchone()):
        return False
    targets = {s['id']:s for s in db.execute("""SELECT * FROM segments
        WHERE paused=0 AND stage IN ('分镜','首帧') AND status!='blocked'""")}
    if len(targets) < 2:
        return False
    ids = data.get('segment_ids', list(targets))
    versions = data.get('segment_versions') or {}
    ready = [sid for sid in scheduler.ready_segments(store,db) if sid in targets and sid in ids
             and versions.get(sid,targets[sid]['version'])==targets[sid]['version']]
    # Finish direction across the cut before working on the frames on either side.
    direction = [sid for sid in ready if targets[sid]['stage']=='分镜']
    if direction:
        ready = direction
    if len(ready) < 2:
        return False
    try:
        basis = parallel_context.basis(db,path,p)
    except Conflict:
        return False
    if not direction:
        # Detailed shots and the shared production plan must be approved by the
        # coordinator before frame workers can base their choices on the cuts.
        from .parallel_review import summary
        if (not db.execute("""SELECT 1 FROM events WHERE kind='production_plan' AND state='completed'
                AND json_extract(payload,'$.script_id')=?""", (p['script_id'],)).fetchone()
                or not summary(db,path,p)['ready']):
            return False
    selected = {sid:targets[sid]['version'] for sid in ready}
    prior = db.execute("""SELECT payload FROM events WHERE kind='parallel_batch'
        ORDER BY rowid DESC LIMIT 1""").fetchone()
    if prior:
        previous = json.loads(prior[0])
        if previous.get('basis') == basis and previous.get('segment_versions') == selected:
            return False  # The coordinator must resolve a stall, never replay a whole batch.
    common = dict(project_id=p['id'],script_id=p['script_id'],basis=basis,source_event_id=event['id'])
    batch = store.event(db,'parallel_batch',dict(common,segment_ids=ready,segment_versions=selected))
    for sid in ready:
        child = dict(common,batch=batch,action='continue_ready',reason='仅继续未阻断段落',
                     stage=targets[sid]['stage'],segment_id=sid,segment_ids=[sid],
                     segment_script_id=targets[sid]['script_id'],segment_versions={sid:selected[sid]})
        store.event(db,'local_continuation',child,'pending',uid('parallel-'))
    store.event(db,'local_continuation',dict(common,batch=batch,action='parallel_merge',
                stage=targets[ready[0]]['stage'],reason='汇总分段成果并跨段审查',segment_ids=ready),'pending')
    residual = [sid for sid in data.get('segment_ids',[]) if sid not in selected]
    if residual:
        store.event(db,'local_continuation',dict(data,segment_ids=residual,
                    segment_versions={sid:versions[sid] for sid in residual if sid in versions}),'pending')
    db.execute("UPDATE events SET state='completed',updated=? WHERE id=?", (now(),event['id']))
    store.touch(db)
    return claim_pending(store,db,path,p) or None


def on_exit(store, db, p, job, decision, state, detail):
    # A durable merge is already queued. A child must never create an unrestricted successor.
    if decision and decision['outcome']=='blocked':
        db.execute("""UPDATE segments SET status='blocked',issue=? WHERE id=? AND version=?
                   AND paused=0 AND status!='blocked'""",
                   (decision['reason'][:500],job['segment_id'],decision['segment_version']))
    if state=='failed' or not decision or decision['outcome'] in ('failed','blocked','unknown'):
        store.event(db,'coordination_required',dict(project_id=p['id'],script_id=p['script_id'],
                    job_id=job['id'],segment_id=job['segment_id'],
                    reason=((decision or {}).get('reason') or detail or '并行段落结果待核对')[:500]),'pending')


def require_payment(db, path, p, sid, shot_id=None):
    from .frame_patch import require_clear
    require_clear(db,sid)
    if enabled(db):
        if db.execute("SELECT 1 FROM jobs WHERE "+LIVE+" AND request_key GLOB 'local:parallel-*'").fetchone() or _waiting(db):
            raise Conflict('并行制作进行中，请先汇总全片并完成跨段审查')
        from .parallel_review import require
        require(db,path,p,sid,shot_id)


def status(db, path, p):
    jobs = db.execute('SELECT segment_id,request_key FROM jobs WHERE '+LIVE).fetchall()
    live = [j['segment_id'] for j in jobs if (j['request_key'] or '').startswith(PREFIX)]
    waiting = [e['sid'] for e in _waiting(db) if e['sid']]
    report = dict(limit=p['segment_concurrency'],active=live,waiting=waiting,edges=[],video_shots=[])
    if p['legacy'] or policy(db) or p['paused']:
        return dict(report,phase='disabled',reason='项目已暂停或不支持并行')
    if p['segment_concurrency']==1 and not live and not waiting and not enabled(db):
        return dict(report,phase='disabled',reason='按顺序制作')
    if db.execute('SELECT count(*) FROM segments').fetchone()[0] < 2:
        return dict(report,phase='idle',reason='等待多个可制作段落')
    ok, reason = parallel_context.readiness(db,path,p)
    if not ok:
        return dict(report,phase='preparing',reason=reason)
    if enabled(db):
        from .parallel_review import summary
        from .shot_schedule import video_shots
        review = summary(db,path,p)
        report['edges'] = [{k:e.get(k) for k in ('left','right','left_position','right_position','state','reason','action_match')}
                           for e in review['edges']]
        report['video_shots'] = video_shots(db,review)
    if live or waiting:
        return dict(report,phase='parallel',reason='已核对全片设定，按段独立制作')
    if jobs:
        return dict(report,phase='exclusive',reason='总控正在统一处理，完成后按最新并发数调度')
    if any(s['state']=='inflight' for s in report['video_shots']):
        return dict(report,phase='idle',reason='视频已排队或在途，独立镜可并行，接动作镜按回片逐镜核验')
    return dict(report,phase='idle',reason='全片设定已就绪，等待可独立制作的段落')


def adoption_handoff(store, db, path, p):
    """After a legacy writer drains, reconcile its actual output before any new ordinary work.

    An adoption alone never starts production, wakes a paused project, or
    replaces a rollback, a provider result, or a restricted review.
    """
    row = db.execute("""SELECT id,payload FROM events WHERE kind='parallel_adopted'
        AND json_extract(payload,'$.script_id')=? ORDER BY rowid DESC LIMIT 1""", (p['script_id'],)).fetchone()
    if not row:
        return
    eid = 'merge-' + row['id']
    if db.execute('SELECT 1 FROM events WHERE id=?',(eid,)).fetchone():
        return
    from .local_claim import next_event
    event = next_event(db)
    if not event or event['kind']!='local_continuation':
        return
    try:
        origin = json.loads(event['payload'])
    except ValueError:
        return
    if (not isinstance(origin,dict) or origin.get('script_id')!=p['script_id']
            or origin.get('action')!='continue_ready' or origin.get('reuse_only') or origin.get('review_stop')):
        return
    from .parallel_review import summary
    current = summary(db,path,p)
    active = {sid for edge in current['edges'] if edge['state']=='pending'
              for sid in (edge['left'],edge['right'])}
    if not active:
        return
    ids = [r[0] for r in db.execute('SELECT id FROM segments ORDER BY position') if r[0] in active]
    store.event(db,'local_continuation',dict(project_id=p['id'],script_id=p['script_id'],
                basis=current['basis'],action='parallel_merge',batch=row['id'],segment_ids=ids,
                reason='核对迁移时已有分镜与首帧的跨段接点'),'pending',eid)
    store.touch(db)


def after_merge(store, db, p, job, previous):
    """Keep a ready group of frames from being stranded behind a single old video wake-up."""
    if previous.get('stage')=='首帧':
        return False
    ids = set(previous.get('segment_ids',()))
    frames = {s[0] for s in db.execute("SELECT id FROM segments WHERE stage='首帧' AND paused=0")}
    ready = [sid for sid in scheduler.ready_segments(store,db) if sid in ids and sid in frames]
    if len(ready) < 2:
        return False
    versions = {s[0]:s[1] for s in db.execute('SELECT id,version FROM segments') if s[0] in ready}
    for row in db.execute("""SELECT payload FROM events WHERE state='pending'
            AND kind='local_continuation' AND json_valid(payload)
            AND json_extract(payload,'$.action')='continue_ready'"""):
        pending = json.loads(row[0])
        if pending.get('script_id') == p['script_id']:
            for sid, version in (pending.get('segment_versions') or {}).items():
                if versions.get(sid)==version:
                    versions.pop(sid,None)
    if versions:
        store.event(db,'local_continuation',dict(project_id=p['id'],script_id=p['script_id'],
                    job_id=job['id'],action='continue_ready',from_parallel_merge=previous['batch'],
                    reason='仅继续未阻断段落',segment_ids=[sid for sid in ready if sid in versions],
                    segment_versions=versions,fingerprint=store.production_fingerprint(db)),'pending')
    return True
