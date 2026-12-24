"""Transactional decisions after a production worker exits. No process or network I/O."""
import hashlib
import json
import time

from . import run_control
from .single_run import policy


PREVIEW_REASONS = {'waiting_preview':'视频等待期间制作预览', 'blocked_preview':'阻断期间制作预览',
                   'assembly_preview':'按镜头顺序剪辑已下载原片'}
DISCONNECT_DELAYS = (15, 60)


def preview_action(payload):
    """Legacy continuations only carried display text. New ones use action."""
    if payload.get('action'):
        return payload['action'] if payload['action'] in PREVIEW_REASONS else None
    return next((key for key, reason in PREVIEW_REASONS.items() if payload.get('reason') == reason), None)


def _origin(db, job):
    key = job['request_key'] or ''
    if not key.startswith('local:'):
        return {}
    event_id = key[6:].split(':retry:',1)[0]
    row = db.execute("SELECT kind,payload FROM events WHERE id=? AND kind IN ('local_continuation','preview_failed','video_result')",(event_id,)).fetchone()
    if not row:return {}
    if row['kind']=='video_result':
        return {'action':'video_result','video_job_id':json.loads(row['payload']).get('job_id')}
    return {'action':'preview_failed'} if row['kind']=='preview_failed' else json.loads(row['payload'])


def require_submission_scope(store, project_id):
    """A worker following up a consumed callback is a local reviewer only."""
    with store.connect(store.path_for(project_id)) as db:
        for job in db.execute("""SELECT request_key FROM jobs WHERE kind='codex'
                              AND state IN ('queued','running','unknown')"""):
            if (job['request_key'] or '').startswith('local:parallel-'):
                raise PermissionError('分段任务不能单独付费或提交视频')
            origin = _origin(db,job)
            if origin.get('action')=='parallel_merge':
                raise PermissionError('跨段汇总审查期间不能提交视频')
            if origin.get('reuse_only') or origin.get('action')=='finish_frame_reviews':
                raise PermissionError('原图复审期间禁止新建或重发视频')
            if origin.get('action') in ('frame_cut_repair','frame_patch'):
                raise PermissionError('首帧衔接修复期间禁止新建或重发视频')
            if origin.get('action') in ('review_download','preview_failed','review_edit') or preview_action(origin):
                raise PermissionError('复核已下载视频期间只允许本地审片和剪辑，禁止新建或重发视频')


def _action_links(store, db):
    """Defer only unmade followers. The submission check still verifies the actual media."""
    from pathlib import Path
    from .action_match import dependencies
    from .engine import project_engine_dir
    project=dict(db.execute('SELECT id,engine_dir FROM project').fetchone())
    try:
        path=Path(db.execute('PRAGMA database_list').fetchone()['file']).parent
        links=dependencies(project_engine_dir(dict(project,path=path)))
    except (ValueError,OSError,TypeError,KeyError,AttributeError,RuntimeError):
        # Leave malformed plans visible for diagnosis, never authorize a shoot here.
        return set(), {}
    waiting, followers=set(), {}
    if not links:return waiting, followers
    shots=db.execute("""SELECT h.id,h.engine_id,h.segment_id,s.stage,s.status,s.paused,
        EXISTS(SELECT 1 FROM jobs j WHERE j.shot_id=h.id AND j.kind IN ('video','video_retake')
            AND j.state IN ('queued','submitting','submitted','running','unknown')) AS active,
        EXISTS(SELECT 1 FROM jobs j WHERE j.shot_id=h.id AND j.kind IN ('video','video_retake')
            AND j.script_id=s.script_id AND j.segment_version=s.version AND j.state IN ('completed','failed')
            UNION ALL SELECT 1 FROM assets a WHERE a.shot_id=h.id AND a.kind='video'
            AND a.state IN ('candidate','selected') AND a.script_id=s.script_id
            AND coalesce(a.effective_version,a.segment_version)=s.version) AS settled
        FROM shots h JOIN segments s ON s.id=h.segment_id ORDER BY s.position,h.position,h.id""").fetchall()
    for before,after in zip(shots,shots[1:]):
        edge=links.get(after['engine_id'])
        if (not edge or after['paused'] or not before['engine_id'] or edge.get('from')!=before['engine_id']
                or after['stage']!='视频' or after['active'] or after['settled'] or after['status']=='blocked'):
            continue
        # A paused or blocked source still owns the action. Its absence must
        # never be interpreted as an independent start for the receiver.
        if before['active'] or (not before['settled'] and before['stage'] not in ('剪辑','完成')):
            waiting.add(after['id'])
        else:
            followers[before['id']]=after['segment_id']
    return waiting, followers


def ready_segments(store, db, exclude=(), *, waiting=None):
    """Pick work unaffected by a local wait. Leave completed takes to result review."""
    busy = set(exclude)
    for row in db.execute("""SELECT payload FROM events WHERE
                (kind='visual_request' AND state IN ('running','unknown'))
                OR (kind='video_result' AND state='pending')"""):
        data = json.loads(row['payload'])
        request = data.get('request',data)
        if request.get('segment_id'):
            busy.add((request['segment_id'],request.get('version')))
    ready = []
    for seg in db.execute("SELECT * FROM segments WHERE paused=0 AND stage IN ('剧本','分镜','首帧','视频') ORDER BY position,id"):
        sid = seg['id']
        if sid in busy or (sid,seg['version']) in busy or not store.can_continue_segment(db,seg):
            continue
        if seg['stage']=='视频':
            if waiting is None:
                waiting,_=_action_links(store,db)
            unmade=db.execute("""SELECT s.id FROM shots s WHERE s.segment_id=?
            AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.shot_id=s.id AND j.kind IN ('video','video_retake')
            AND (j.state IN ('queued','submitting','submitted','running','unknown')
                 OR (j.segment_version=? AND j.script_id=? AND j.state IN ('completed','failed'))))
            AND NOT EXISTS (SELECT 1 FROM assets a WHERE a.shot_id=s.id AND a.kind='video'
                AND a.state IN ('selected','candidate') AND a.script_id=? AND coalesce(a.effective_version,a.segment_version)=?)""",
                (sid,seg['version'],seg['script_id'],seg['script_id'],seg['version']))
            if not any(shot[0] not in waiting for shot in unmade):
                continue
        ready.append(dict(seg))
    from .chapters import annotate, interleave
    annotate(db,ready)
    return [s['id'] for s in interleave(ready)]


def _queue_ready(store, db, p, job, decision, previous, *, after_video=None):
    excluded = {decision.get('segment_id')}
    if decision['outcome']=='waiting_provider':
        # ready_segments already filters individual in-flight shots and
        # their followers. A sibling may still be ready in the same segment.
        excluded.clear()
    if decision['outcome']=='waiting_visual_review':
        for eid in decision['evidence_ids']:
            row = db.execute('SELECT payload FROM events WHERE id=?',(eid,)).fetchone()
            if row:
                data = json.loads(row['payload'])
                excluded.add(data.get('request',data).get('segment_id'))
    if after_video:
        # A result worker may already have advanced its own segment to editing.
        # Target the next shot explicitly instead of reopening that earlier stage.
        waiting,followers=_action_links(store,db)
        row=db.execute("""SELECT shot_id FROM jobs WHERE id=? AND kind IN ('video','video_retake')
                          AND state IN ('completed','failed')""",(after_video,)).fetchone()
        sid=followers.get(row[0]) if row else None
        if not sid or sid not in ready_segments(store,db,waiting=waiting):return False
        ids=[sid]
    else:
        ids = ready_segments(store, db, excluded if decision['outcome']!='done' else ())
    return _enqueue_targets(store,db,p,job['id'],ids,previous)


def _enqueue_targets(store, db, p, job_id, ids, previous):
    """Only a live claim for a current target can stand in for the next handoff."""
    from .store import LOCAL_PENDING_WHERE
    if not ids:return False
    targets = {r['id']:r['version'] for r in db.execute('SELECT id,version FROM segments') if r['id'] in ids}
    for row in db.execute(f"""SELECT payload FROM events WHERE {LOCAL_PENDING_WHERE}
            AND kind='local_continuation' AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.action') END='continue_ready'"""):
        pending=json.loads(row[0])
        versions = pending.get('segment_versions') or {}
        if pending.get('script_id') == p['script_id']:
            for sid in pending.get('segment_ids') or ():
                if sid in targets and versions.get(sid) == targets[sid]:
                    del targets[sid]
    ids = [sid for sid in ids if sid in targets]
    if not ids:return True
    fingerprint = store.production_fingerprint(db)
    if (previous.get('action')=='continue_ready' and previous.get('fingerprint')==fingerprint
            and previous.get('segment_ids')==ids):
        return True
    store.event(db,'local_continuation',dict(project_id=p['id'],script_id=p['script_id'],job_id=job_id,
                attempt=1,fingerprint=fingerprint,reason='仅继续未阻断段落',segment_ids=ids,
                segment_versions=targets,action='continue_ready'),'pending')
    return True


def video_outstanding(db):
    return bool(db.execute("""SELECT 1 FROM jobs j WHERE kind IN ('video','video_retake') AND
        (state IN ('submitting','submitted','running','unknown') OR (state='queued' AND EXISTS (
         SELECT 1 FROM events WHERE id='video-dispatch-'||j.id AND kind='video_dispatch'
         AND state IN ('claimed','pending')))) LIMIT 1""").fetchone())


def preview_key(store,db,p):
    return 'wait-cut-'+hashlib.sha256((p['script_id']+store.timeline_snapshot(db)).encode()).hexdigest()


def preview_needed(store,db,p,action):
    from .segment_control import any_paused
    if policy(db) or any_paused(db):return False
    if action=='assembly_preview':
        # Older result events may still be waiting for their version check.
        # Only the current timeline can invalidate this local edit.
        return (not p['paused'] and not p['legacy'] and p['state']!='讨论'
            and not run_control.terminal(db) and not run_control.current_handoff(db)
            and not db.execute("""SELECT 1 FROM segments WHERE stage NOT IN ('剪辑','完成')
                UNION ALL SELECT 1 FROM jobs WHERE kind IN ('video','video_retake')
                  AND state IN ('queued','submitting','submitted','running','unknown')
                UNION ALL SELECT 1 FROM events e JOIN segments s
                  ON s.id=json_extract(e.payload,'$.segment_id') AND s.version=json_extract(e.payload,'$.version')
                  WHERE e.kind='video_result' AND e.state='pending' AND json_valid(e.payload)
                UNION ALL SELECT 1 FROM shots sh JOIN segments s ON s.id=sh.segment_id
                  WHERE NOT EXISTS (SELECT 1 FROM assets a WHERE a.kind='video' AND a.shot_id=sh.id
                     AND a.segment_id=s.id AND a.script_id=s.script_id AND a.state IN ('candidate','selected')
                     AND coalesce(a.effective_version,a.segment_version)=s.version)
                LIMIT 1""").fetchone()
            and store.needs_waiting_video_preview(db,p['script_id']))
    if db.execute("SELECT 1 FROM events WHERE kind='video_result' AND state='pending'").fetchone():
        return False
    if action=='blocked_preview':
        return store.needs_blocked_preview(db,p['script_id']) and bool(db.execute(
            """SELECT 1 FROM segments WHERE stage IN ('剪辑','完成')
               UNION ALL SELECT 1 FROM assets WHERE kind='video' LIMIT 1""").fetchone())
    if not video_outstanding(db):
        return False
    # A multi-chapter placeholder render would hold the shared engine during submission.
    if db.execute("""SELECT 1 FROM jobs WHERE kind IN ('video','video_retake')
            AND state IN ('queued','submitting','submitted','running') LIMIT 1""").fetchone():
        from .chapters import outlines
        source = db.execute('SELECT content FROM scripts WHERE id=?',(p['script_id'],)).fetchone()
        if source and outlines(source[0]):
            return False
    return store.needs_waiting_video_preview(db,p['script_id'])


def _waiting_preview(store,db,p,job,*,blocked=False):
    """One local edit per provisional timeline. A provider result takes precedence."""
    action='blocked_preview' if blocked else 'waiting_preview'
    if not preview_needed(store,db,p,action) or db.execute(
            "SELECT 1 FROM events WHERE kind='local_continuation' AND state='pending'").fetchone():
        return
    key=preview_key(store,db,p)
    if not db.execute('SELECT 1 FROM events WHERE id=?',(key,)).fetchone():
        store.event(db,'local_continuation',dict(project_id=p['id'],script_id=p['script_id'],
                    job_id=job['id'],action=action,reason=PREVIEW_REASONS[action]),'pending',key)


def _queue_cut_repair(store,db,path,p,job,decision,previous):
    """One diagnostic per segment and script, even if repair increments the version."""
    if (decision.get('stage')!='首帧' or previous.get('reuse_only')
            or previous.get('action')=='frame_cut_repair'):return False
    from .stage_repair import cut_inputs
    sid=decision['segment_id']
    key=f"frame-cut-repair-{sid}-{p['script_id']}"
    if db.execute('SELECT 1 FROM events WHERE id=?',(key,)).fetchone():return False
    current=cut_inputs(db,path,sid,decision['segment_version'])
    if not current or current['source_job_id']!=job['id']:return False
    store.event(db,'local_continuation',dict(**current,reason='首帧衔接需修复',action='frame_cut_repair',
                attempt=1,fingerprint=store.production_fingerprint(db)),'pending',key)
    return True


def _block_segment(store,db,path,p,job,decision,previous):
    sid = decision['segment_id']
    reason = decision['reason'][:500]
    # Preserve earlier, more specific findings, including review evidence.
    db.execute("""UPDATE segments SET status='blocked',issue=?
                  WHERE id=? AND version=? AND status!='blocked' AND stage!='完成'""",
               (reason,sid,decision['segment_version']))
    ready=_queue_ready(store,db,p,job,decision,previous)
    if _queue_cut_repair(store,db,path,p,job,decision,previous) or ready:
        return
    _waiting_preview(store,db,p,job,blocked=True)
    if db.execute("""SELECT 1 FROM events WHERE kind='coordination_required'
            AND state='pending' AND json_valid(payload) AND json_extract(payload,'$.script_id')=?
            AND json_extract(payload,'$.action')='blocked_segments'""",(p['script_id'],)).fetchone():
        return
    ids=[r[0] for r in db.execute("SELECT id FROM segments WHERE paused=0 AND status='blocked' ORDER BY position")]
    store.event(db,'coordination_required',dict(project_id=p['id'],script_id=p['script_id'],
                job_id=job['id'],action='blocked_segments',segment_ids=ids,reason=reason),'pending')


def interrupted_visual(store, db, request_id, payload):
    """Settle a lost observation without restarting it or dispatching a stale request."""
    request=payload.get('request',{})
    p=db.execute('SELECT * FROM project').fetchone()
    sid=request.get('segment_id')
    if request.get('scope')=='reference':
        if request.get('script_id')!=p['script_id']:return
    elif not db.execute('SELECT 1 FROM segments WHERE id=? AND version=? AND script_id=?',
                        (sid,request.get('version'),request.get('script_id'))).fetchone():
        return
    reason='图片观察结果待核实，保留原记录，不重复启动'
    if run_control.finish_single(store,db,'unknown',reason,request_id):
        return
    if p['legacy'] or p['state']=='讨论' or not p['script_id']:
        return
    notice='observation-check-'+request_id
    if not db.execute('SELECT 1 FROM events WHERE id=?',(notice,)).fetchone():
        store.event(db,'coordination_required',dict(project_id=p['id'],script_id=p['script_id'],
                    visual_request_id=request_id,segment_id=sid,reason=reason),'pending',notice)
    if sid and payload.get('auto_followup') and not p['paused']:
        _queue_ready(store,db,p,{'id':request_id},dict(outcome='waiting_visual_review',
                     segment_id=sid,evidence_ids=[request_id]),{})



def _queue_download_review(store, db, p, job, decision):
    video = decision['video_job_id']
    key = 'review-download-'+video
    if db.execute('SELECT 1 FROM events WHERE id=?',(key,)).fetchone():
        return False
    store.event(db,'local_continuation',dict(project_id=p['id'],script_id=p['script_id'],job_id=job['id'],
                segment_id=decision['segment_id'],video_job_id=video,reason='复核已下载视频',
                action='review_download',attempt=1,fingerprint=store.production_fingerprint(db)),'pending',key)
    return True


def interrupted_review_recorded(db, job_id, observation_id, review_id):
    """The CLI failed after a committed verdict. Never treat a failed process as a pass."""
    job=db.execute("SELECT * FROM jobs WHERE id=? AND state='failed' AND kind='codex'",(job_id,)).fetchone()
    if not job or observation_id not in _origin(db,job).get('observation_ids',[]):return False
    return bool(db.execute("""SELECT 1 FROM events start
        JOIN events link ON link.rowid>start.rowid AND link.kind='review_visual_evidence' AND link.state='recorded'
        JOIN events done ON done.rowid>link.rowid AND done.kind='codex_exit' AND done.state='recorded'
        JOIN events lost ON lost.rowid>done.rowid AND lost.kind='codex_disconnect' AND lost.state='recorded'
        WHERE start.kind='codex_launch' AND start.state='recorded' AND start.id=? AND done.id=? AND lost.id=?
          AND json_extract(done.payload,'$.exit_code')>0 AND json_extract(link.payload,'$.job_id')=?
          AND json_extract(link.payload,'$.observation_id')=? AND json_extract(link.payload,'$.review_id')=?""",
        ('launch-'+job_id,'exit-'+job_id,'disconnect-'+job_id,job_id,observation_id,review_id)).fetchone())


def _recover_disconnect(store,db,path,p,job,previous):
    """Requeue only the interrupted scope. Never restart the subprocess or a provider call."""
    from . import local_claim
    from .store import now
    jid=job['id']
    def stop(reason):
        store.event(db,'coordination_required',dict(project_id=p['id'],script_id=p['script_id'],job_id=jid,
                    reason=reason),'pending','disconnect-check-'+jid)
        db.execute('UPDATE jobs SET detail=? WHERE id=?',(reason,jid))
    # Keep the original event type: a rollback or a video result has stricter
    # version checks than an ordinary continuation, and its own retry counter.
    kind='local_continuation'
    key=job['request_key'] or ''
    if key.startswith('local:'):
        event=db.execute("SELECT kind,payload FROM events WHERE id=? AND state='claimed'",
                         (key[6:].split(':retry:',1)[0],)).fetchone()
        if not event:return stop('Codex 连接中断，原任务范围无法核对。')
        kind=event['kind']
        previous=json.loads(event['payload'])
    if previous.get('review_stop') and previous.get('reuse_only') and db.execute("""
            SELECT 1 FROM events e JOIN segments s ON e.id='advance-'||s.id||'-v'||s.version
            WHERE e.kind='stage_advanced' AND e.state='completed' AND s.stage='视频'
              AND json_extract(e.payload,'$.from_stage')='首帧' AND json_extract(e.payload,'$.job_id')=?
              AND s.id IN (SELECT value FROM json_each(?))""",
            (jid,json.dumps(previous.get('segment_ids',[])))).fetchone():
        return  # The review-only job already committed its last allowed transition.
    attempt=previous.get('disconnect_attempt',0)
    if type(attempt) is not int or not 0<=attempt<len(DISCONNECT_DELAYS):
        return stop('Codex 断线后已恢复两次，仍未完成。已保留原有成果，需检查网络。')
    if previous.get('action')=='frame_cut_repair':
        return stop('首帧衔接修复时连接中断，需核对已写入的分镜和绑定，不重复回退。')
    if db.execute("""SELECT 1 FROM jobs WHERE kind IN ('video','video_retake','edit','art')
                  AND state='unknown' UNION ALL SELECT 1 FROM events
                  WHERE kind IN ('visual_request','video_dispatch') AND state='unknown'""").fetchone():
        return stop('Codex 连接中断，另有素材任务结果不明。请核对原任务，未重新提交。')
    data=previous.copy()
    if previous.get('observation_ids'):
        ids=[oid for oid in dict.fromkeys(previous['observation_ids']) if not local_claim.review_recorded(db,oid)]
        # Review progress is only a local indicator. A terminal disconnect proves
        # that this process can no longer write it. Leave media jobs untouched.
        db.execute("""UPDATE jobs SET state='failed',detail='Codex 断线，已登记的审查结果保留',updated=?
                      WHERE kind='review' AND state='unknown' AND request_key LIKE ?
                      AND detail LIKE '所属 Codex 已结束，%'""",(now(),'progress:'+jid+':%'))
        if ids:
            data['observation_ids']=ids
        else:
            unresolved=[]
            for sid in previous.get('segment_ids',[]):
                segment=db.execute("SELECT * FROM segments WHERE id=? AND stage='首帧'",(sid,)).fetchone()
                if not segment:continue
                problem=store.frame_visual_evidence_problem(db,path,p,segment)
                if problem:
                    if not db.execute("""SELECT 1 FROM events WHERE json_valid(payload) AND (
                            (kind='local_continuation' AND state='pending'
                             AND ? IN (SELECT value FROM json_each(payload,'$.segment_ids')))
                            OR (kind='visual_request' AND state='running' AND json_extract(payload,'$.request.segment_id')=?))""",
                            (sid,sid)).fetchone():
                        unresolved.append(problem)
                    continue
                finish=dict(data,action='finish_frame_reviews',reason='逐镜已审，断线后仅复核整段',
                            segment_id=sid,segment_ids=[sid],version=segment['version'],
                            segment_script_id=segment['script_id'])
                finish.pop('observation_ids')
                _defer_disconnect(store,db,p,jid,finish,attempt,kind,'-'+sid)
            if unresolved:stop('Codex 连接中断，已保留逐镜判定。整段尚未通过，'+unresolved[0][:300])
            return
    elif previous.get('action')!='finish_frame_reviews':
        if video_outstanding(db) or db.execute("""SELECT 1 FROM events WHERE kind='visual_request'
                AND state='running'""").fetchone():
            return  # The durable provider or visual callback owns the next step.
        if not data:
            data=dict(reason='Codex 断线后继续',failed_job_id=jid)
        if kind=='local_continuation':
            data.setdefault('failed_job_id',jid)
    _defer_disconnect(store,db,p,jid,data,attempt,kind)


def _defer_disconnect(store,db,p,jid,data,attempt,kind,suffix=''):
    delay=DISCONNECT_DELAYS[attempt]
    data.update(project_id=p['id'],disconnect_attempt=attempt+1,disconnected_job_id=jid)
    data.setdefault('script_id',p['script_id'])
    key=store.event(db,kind,data,'pending','resume-disconnect-'+jid+suffix)
    db.execute("UPDATE events SET next_attempt=? WHERE id=?",(time.time()+delay,key))
    db.execute("UPDATE jobs SET detail=? WHERE id=?",
               (f'Codex 网络连接中断，已安排 {delay} 秒后恢复未完成部分（{attempt+1}/{len(DISCONNECT_DELAYS)}）',jid))
    wake_open_work(store,db,p,data)


def wake_open_work(store, db, p, previous):
    """A returned or deferred claim may now belong entirely to a held segment."""
    from .segment_control import any_paused, resume_if_needed
    if (not p['paused'] and any_paused(db) and not previous.get('review_stop')
            and previous.get('action') not in ('frame_cut_repair','review_edit')):
        resume_if_needed(store,db,p,'段落制作范围变更')


def on_exit(store, db, path, job, state, decision, progress, stop, recoverable_exit, detail):
    if stop:
        return
    p = db.execute('SELECT * FROM project').fetchone()
    single = policy(db)
    if single and progress:
        run_control.finish_single(store,db,'unknown','仍有未关闭的制作进度，结果待核实',job['id'])
        return
    if single and not decision and state=='completed':
        return  # Never repeat a pre-upgrade run on the strength of its exit code.
    disconnected=not single and state=='failed' and not decision and recoverable_exit=='stream_disconnected'
    if disconnected:
        store.event(db,'codex_disconnect',dict(job_id=job['id'],script_id=job['script_id']),
                    'recorded','disconnect-'+job['id'])
    if p['legacy'] or p['paused'] or job['script_id']!=p['script_id']:
        return
    from .segment_control import all_paused, any_paused, paused
    if all_paused(db) and not disconnected:
        return
    previous = _origin(db,job)
    from . import frame_patch
    if frame_patch.on_exit(store,db,path,p,job,previous,decision,state,detail):
        return
    if (job['request_key'] or '').startswith('local:parallel-'):
        from . import parallel
        parallel.on_exit(store, db, p, job, decision, state, detail)
        return
    if previous.get('action')=='parallel_merge' and decision and decision['outcome']=='done':
        from . import parallel
        if parallel.after_merge(store,db,p,job,previous):
            return
    if decision and decision.get('segment_id') and paused(db, decision['segment_id']):
        # The worker's receipt is retained. A pause is not evidence of a broken shot.
        if not previous.get('review_stop') and previous.get('action') not in ('frame_cut_repair','review_edit'):
            _queue_ready(store,db,p,job,dict(outcome='done'),previous)
        return
    if not single:
        from .stage_handoff import handoff_advanced
        if handoff_advanced(store,db,path,p,job,previous,decision,disconnected=disconnected):return
        if disconnected:
            return _recover_disconnect(store,db,path,p,job,previous)
    if (not single and previous.get('action')=='review_edit' and decision
            and decision['outcome'] in ('done','blocked')):
        # Inspecting an existing preview changes no stage. A replacement cut
        # has its own durable event, so never start an unrestricted worker.
        return
    review_stop=not single and previous.get('review_stop') is True and previous.get('reuse_only') is True
    cut_repair=not single and previous.get('action')=='frame_cut_repair'
    if review_stop or cut_repair:
        # Explicit review-only batches finish at their supplied evidence. Further
        # batches are already durable, so never append an unrestricted continuation.
        if decision and (decision['outcome']=='waiting_visual_review' or
                         (review_stop and decision['outcome']=='done')):return
        if not decision or decision['outcome']!='blocked' or not decision.get('segment_id'):
            reason='首帧衔接修复未交接复审，需核对' if cut_repair else '原图复审结果待核对'
            store.event(db,'coordination_required',dict(project_id=p['id'],script_id=p['script_id'],
                        job_id=job['id'],reason=str(detail or reason)[:500]),'pending')
            return
    if decision:
        waiting = decision['outcome'] in ('waiting_visual_review','waiting_provider','waiting_dependency')
        preview = decision['outcome']=='done' and p['state']=='预览完成' and db.execute(
            """SELECT 1 FROM assets WHERE kind='preview' AND script_id=? AND state IN ('candidate','selected')
            AND id IN (SELECT value FROM json_each(?))""",(p['script_id'],json.dumps(decision['evidence_ids']))).fetchone()
        if preview or waiting:
            if single:
                if preview:
                    run_control.settle_preview(store,db,job['id'],decision,p,single)
            else:
                more = _queue_ready(store,db,p,job,decision,previous)
                if not more and decision['outcome']=='waiting_provider':
                    _waiting_preview(store,db,p,job)
            return
        if decision['outcome']=='blocked' and decision.get('segment_id') and not single:
            _block_segment(store,db,path,p,job,decision,previous)
            return
        if decision.get('recovery')=='review_download' and not single:
            if _queue_download_review(store,db,p,job,decision):
                return
        if (not single and decision['outcome'] in ('done','superseded')
                and previous.get('action') in ('video_result','review_download') and previous.get('video_job_id')
                and _queue_ready(store,db,p,job,decision,previous,after_video=previous['video_job_id'])):
            return
        if (not single and decision['outcome']=='done' and decision.get('segment_id') and any_paused(db)
                and db.execute("SELECT 1 FROM segments WHERE id=? AND stage IN ('剪辑','完成')",
                               (decision['segment_id'],)).fetchone()):
            # The previous continue_ready scope has finished. Use the current
            # production range, leaving any held neighbours at the paper cut.
            _queue_ready(store,db,p,job,decision,previous)
            return
    if decision and decision.get('reference_observations'):
        # A newly verified batch is progress even when the asset bytes stay identical.
        previous = dict(previous, attempt=0)
    _general(store,db,job,p,path,previous,state,recoverable_exit,detail)


def _general(store,db,job,p,path,previous,state,recoverable_exit,detail):
    from .local_claim import next_event
    from .segment_control import any_paused
    from .store import now
    project_id,job_id=p['id'],job['id']
    stale_ids=previous.get('segment_ids') if previous.get('reason')=='分镜需复审' else None
    stale_work=bool(stale_ids and store.actionable_stale_storyboards(db,path,p,set(stale_ids)))
    partial = any_paused(db)
    if partial and not stale_work and not store.has_segment_work(db):
        return  # Never start a new worker just to export an incomplete timeline.
    if state == 'failed' and not recoverable_exit:
        store.event(db, 'coordination_required', {'project_id':project_id,'script_id':job['script_id'],'job_id':job_id,
            'reason':str(detail or 'Codex 任务失败，需核对')[:500]}, 'pending')
    elif recoverable_exit or p['state'] != '预览完成' or store.has_segment_work(db) or stale_work:
        unknown=db.execute("SELECT 1 FROM jobs WHERE kind IN ('video','video_retake') AND state='unknown' LIMIT 1").fetchone()
        waiting=db.execute("SELECT 1 FROM jobs WHERE kind IN ('video','video_retake') AND state IN ('submitting','submitted','running') LIMIT 1").fetchone()
        other_work=store.has_segment_work(db) or stale_work
        blocked_preview=store.needs_blocked_preview(db,p['script_id'])
        preview_work=not partial and bool(((waiting or unknown) and store.needs_waiting_video_preview(db,p['script_id'])) or blocked_preview)
        if unknown:
            alert_id='video-unknown-'+str(job['script_id'])
            if not db.execute('SELECT 1 FROM events WHERE id=?',(alert_id,)).fetchone():
                store.event(db,'coordination_required',{'project_id':project_id,'script_id':job['script_id'],'job_id':job_id,'reason':'视频任务状态不明，需核对'},'pending',alert_id)
        if preview_work and not (recoverable_exit or stale_work or policy(db)):
            if not _queue_ready(store,db,p,job,{'outcome':'done'},previous):
                _waiting_preview(store,db,p,job,blocked=blocked_preview)
            return
        if ((waiting or unknown) and other_work and not (recoverable_exit or stale_work or policy(db))
                and _action_links(store,db)[0]):
            # A provisional preview may have already consumed the edit turn.
            # Never wake a generic worker solely to wait for the same take.
            _queue_ready(store,db,p,job,{'outcome':'done'},previous)
            return
        if recoverable_exit or other_work or (not waiting and not unknown):
            fingerprint=store.production_fingerprint(db)
            attempt=previous.get('attempt',0)+1 if previous.get('fingerprint')==fingerprint else 1
            if attempt<=2:
                pending=next_event(db, ready=False, continuations_only=True)
                if pending and recoverable_exit:
                    payload=json.loads(pending['payload'])
                    payload['failed_job_id']=job_id
                    db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),now(),pending['id']))
                elif not pending:
                    payload={'project_id':project_id,'script_id':job['script_id'],'job_id':job_id,'fingerprint':fingerprint,'attempt':attempt}
                    if recoverable_exit:payload.update(reason='Codex 异常退出',failed_job_id=job_id)
                    if stale_work:payload.update(reason='分镜需复审',segment_ids=stale_ids)
                    if previous.get('reason')=='仅继续未阻断段落':
                        payload.update(reason='仅继续未阻断段落',segment_ids=previous.get('segment_ids',[]))
                    store.event(db,'local_continuation',payload,'pending')
            elif recoverable_exit or other_work or preview_work or (not waiting and not unknown):
                # A repeatedly blocked segment must not strand
                # unrelated work. Give currently unblocked early
                # segments one separate bounded continuation;
                # never recursively create another such batch.
                deferred=False
                blocked=db.execute("SELECT 1 FROM segments WHERE paused=0 AND status='blocked' LIMIT 1").fetchone()
                if blocked and previous.get('reason')!='仅继续未阻断段落':
                    eligible=[r['id'] for r in db.execute('SELECT * FROM segments ORDER BY position,id').fetchall()
                              if store.can_continue_segment(db,r)]
                    existing=next_event(db, ready=False, continuations_only=True)
                    if eligible and not existing:
                        store.event(db,'local_continuation',{'project_id':project_id,'script_id':job['script_id'],
                            'fingerprint':fingerprint,'attempt':1,'reason':'仅继续未阻断段落','segment_ids':eligible},'pending')
                        store.event(db,'work_deferred',{'project_id':project_id,'script_id':job['script_id'],'job_id':job_id,
                            'reason':'部分段落连续续跑没有进展，先继续未阻断段落','segment_ids':eligible})
                        deferred=True
                if not deferred:
                    store.event(db,'coordination_required',{'project_id':project_id,'script_id':job['script_id'],'job_id':job_id,'reason':'Codex 连续续跑没有可核实的制作进展，需核对'},'pending')
