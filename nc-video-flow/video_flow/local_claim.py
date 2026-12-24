"""Validate and claim at most one durable continuation in the caller's transaction."""
import hashlib
import json
import time

from . import run_control, scheduler
from .store import LOCAL_PENDING_WHERE, LOCAL_READY_WHERE, Conflict, asset_file_present, now, uid


# Leave rollbacks and provider results first. A failed observation is diagnostic
# work, not a prerequisite for reviewing other already available images.
LOCAL_READY_ORDER = """CASE WHEN kind!='local_continuation' THEN 0
    WHEN CASE WHEN json_valid(payload) THEN json_extract(payload,'$.action') END='parallel_merge' THEN 0
    WHEN CASE WHEN json_valid(payload) THEN json_extract(payload,'$.from_parallel_merge') END IS NOT NULL THEN 0
    WHEN CASE WHEN json_valid(payload) THEN json_extract(payload,'$.reason') END='图片观察失败' THEN 2
    ELSE 1 END,rowid"""


def _paused(db):
    return {r[0] for r in db.execute('SELECT id FROM segments WHERE paused=1')}


def _split(db, payload, held):
    """Separate mixed batches by their durable targets, keeping evidence with its segment."""
    active, deferred = dict(payload), dict(payload)
    moved = remaining = False
    for field in ('segment_ids','observation_ids','asset_ids','job_ids'):
        ids = payload.get(field)
        if not isinstance(ids, list) or not ids:
            continue
        if field == 'segment_ids':
            paused_ids = held
        else:
            source = {'asset_ids':'assets', 'job_ids':'jobs'}.get(field, 'events')
            owner = "CASE WHEN json_valid(payload) THEN json_extract(payload,'$.segment_id') END" if source == 'events' else 'segment_id'
            rows = db.execute(f"SELECT id,{owner} FROM {source} WHERE id IN (SELECT value FROM json_each(?))",
                              (json.dumps(ids),))
            paused_ids = {row[0] for row in rows if row[1] in held}
        active[field] = [key for key in ids if key not in paused_ids]
        deferred[field] = [key for key in ids if key in paused_ids]
        moved |= bool(deferred[field])
        remaining |= bool(active[field])
    if not moved:
        return payload, None
    if not remaining:
        return None, payload
    if 'segment_versions' in payload:
        for part in (active, deferred):
            part['segment_versions'] = {sid:v for sid,v in payload['segment_versions'].items()
                                        if sid in part.get('segment_ids',[])}
    return active, deferred


def _parts(db, event, held):
    if event['kind'] == 'preview_failed':
        return None, None
    try:
        data = json.loads(event['payload'])
        reason = data.get('reason') or ''
        if (data.get('segment_id') in held or (data.get('candidate') or {}).get('segment_id') in held
                or data.get('preview_asset_id') or reason.startswith('预览') or reason == '旧视频可替换预览占位'
                or data.get('action') == 'review_edit' or scheduler.preview_action(data)):
            return None, None
        return _split(db, data, held)
    except (ValueError, TypeError, AttributeError):
        return {}, None  # Keep the normal corrupt-event diagnostic path.


def next_event(db, *, ready=True, continuations_only=False):
    """Do not consume paused callbacks or let them starve a later eligible event."""
    where = LOCAL_READY_WHERE if ready else LOCAL_PENDING_WHERE
    if continuations_only:
        where += " AND kind='local_continuation'"
    held = _paused(db)
    if held and not db.execute("SELECT 1 FROM segments WHERE paused=0 AND stage NOT IN ('剪辑','完成') LIMIT 1").fetchone():
        return None
    rows = db.execute(f"SELECT * FROM events WHERE {where} ORDER BY {LOCAL_READY_ORDER}", (time.time(),) if ready else ())
    eligible = (row for row in rows if not held or _parts(db,row,held)[0] is not None)
    event = next(eligible,None)
    if ready and event and event['kind']=='local_continuation':
        try:
            data = json.loads(event['payload'])
        except ValueError:
            return event  # The claim path records the damaged continuation.
        if isinstance(data,dict) and data.get('action')=='parallel_merge' and data.get('stage')=='首帧':
            # A frame may be waiting for a visual observation. Review the actual
            # callbacks before the coordinator checks the final selected frames.
            ids = set(data['segment_ids']) - held
            for row in eligible:
                if row['kind']!='local_continuation':continue
                try: callback = json.loads(row['payload'])
                except ValueError:continue
                if (isinstance(callback,dict) and callback.get('reason')=='首帧观察已完成'
                        and ids.intersection(callback.get('segment_ids',()))):
                    return row
            for row in db.execute("SELECT payload FROM events WHERE kind='visual_request' AND state='running'"):
                if json.loads(row['payload']).get('request',{}).get('segment_id') in ids:
                    return None
    return event


def claim_allowed(db, job, contract=None):
    """Recheck under the launch lock, including changes during prompt/attachment preparation."""
    held = _paused(db)
    if contract and 'paused_segments' in contract and set(contract['paused_segments']) != held:
        return False
    if held and (job['segment_id'] in held or not db.execute('SELECT 1 FROM segments WHERE paused=0 LIMIT 1').fetchone()):
        return False
    key = job['request_key'] or ''
    if not key.startswith('local:'):
        return True
    event = db.execute('SELECT kind,payload FROM events WHERE id=?',(key[6:].split(':retry:',1)[0],)).fetchone()
    if not event:
        return not held
    if event['kind']=='local_continuation':
        try:origin=json.loads(event['payload'])
        except (TypeError,ValueError):return False
        if not isinstance(origin,dict):return False
        if origin.get('action')=='frame_patch':
            from .frame_patch import active as active_patch
            patch=active_patch(db,origin.get('segment_id'))
            if not patch or patch['id']!=origin.get('frame_patch_id'):return False
    if not held:
        return True
    active, deferred = _parts(db, event, held)
    return active is not None and deferred is None


def claim(store, db, path, project_id):
    p = db.execute('SELECT * FROM project').fetchone()
    if p['paused'] or p['legacy'] or p['state'] == '讨论' or not p['script_id'] or run_control.terminal(db):
        return None
    if store.pending_storyboard_write(db):return None
    if db.execute("SELECT 1 FROM events WHERE kind='script_impact_pending' AND state='pending'").fetchone():
        return None
    if db.execute("SELECT 1 FROM events WHERE kind='script_sync_pending' AND state='pending'").fetchone():
        return None
    from . import parallel
    claimed = parallel.claim_pending(store,db,path,p)
    if claimed is not False:
        return claimed
    outdated=db.execute("""UPDATE events SET state='superseded',updated=? WHERE kind='video_result' AND state='pending'
        AND EXISTS (SELECT 1 FROM jobs old JOIN jobs newer ON newer.rowid>old.rowid AND newer.shot_id=old.shot_id
            AND newer.segment_version=old.segment_version AND newer.script_id=old.script_id
            AND newer.kind IN ('video','video_retake') AND newer.state!='cancelled'
            WHERE old.id=CASE WHEN json_valid(events.payload) THEN json_extract(events.payload,'$.job_id') ELSE NULL END
            AND NOT EXISTS (SELECT 1 FROM segments WHERE id=old.segment_id AND paused=1))""",(now(),)).rowcount
    if outdated:store.touch(db)
    parallel.adoption_handoff(store,db,path,p)
    event = next_event(db)
    if not event:
        return None
    try:
        payload=json.loads(event['payload'])
        if not isinstance(payload,dict):raise ValueError('invalid event')
        if event['kind'] in ('rollback_requested','video_result') and (not isinstance(payload.get('segment_id'),str) or type(payload.get('version')) is not int):raise ValueError('invalid event')
        if event['kind'] in ('preview_failed','local_continuation') and not isinstance(payload.get('script_id'),str):raise ValueError('invalid event')
    except (ValueError,TypeError):
        db.execute("UPDATE events SET state='conflict',error='本地续作记录损坏，保留原记录待核对',updated=? WHERE id=?",(now(),event['id']))
        diagnostic='local-event-check-'+hashlib.sha256(event['id'].encode()).hexdigest()
        if not db.execute('SELECT 1 FROM events WHERE id=?',(diagnostic,)).fetchone():
            store.event(db,'local_continuation',{'project_id':project_id,'script_id':p['script_id'],
                'reason':'续作事件数据损坏','corrupt_event_id':event['id']},'pending',diagnostic)
        store.touch(db)
        return None
    segment = None
    if event['kind'] in ('preview_failed','local_continuation'):
        if payload.get('script_id')!=p['script_id']:
            return _supersede(store,db,event)
        if event['kind']=='local_continuation':
            held = _paused(db)
            if held:
                active, deferred = _parts(db, event, held)
                if active is None:
                    return None
                if deferred:
                    store.event(db,'local_continuation',deferred,'pending')
                    payload = active
                    db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',
                               (json.dumps(payload,ensure_ascii=False),now(),event['id']))
                    store.touch(db)
            if payload.get('action')=='frame_patch':
                from . import frame_patch
                try:
                    frame_patch.validate_scope(db,path,payload)
                except (OSError,ValueError,TypeError,KeyError,RuntimeError) as exc:
                    patch=frame_patch.active(db,payload.get('segment_id'))
                    if patch and patch['id']==payload.get('frame_patch_id'):
                        frame_patch.failure(store,db,patch,str(exc))
                    return _supersede(store,db,event)
            for check in (_media, _storyboard, _segments, _dispatch, _visual, _preview):
                if not check(store,db,path,p,event,payload):
                    return None
            claimed = parallel.try_split(store,db,path,p,event,payload)
            if claimed is not False:
                return claimed
            action=scheduler.preview_action(payload)
            if action:
                return _claim_preview(store,db,p,event,action)
        detail = '等待排查预览失败' if event['kind']=='preview_failed' else '等待本地继续制作'
    else:
        segment = db.execute('SELECT * FROM segments WHERE id=?',(payload['segment_id'],)).fetchone()
        if (not segment or segment['version']!=payload['version']
                or (payload.get('script_id') and payload['script_id']!=segment['script_id'])):
            return _supersede(store,db,event)
        detail = '等待处理段落任务结果'
    jid,ts = uid('j'),now()
    request_key = store.codex_request_key(db,'local:',event['id'])
    db.execute("""INSERT INTO jobs(id,segment_id,kind,state,script_id,segment_version,cost,created,updated,detail,request_key)
        VALUES(?,?,'codex','queued',?,?,'0',?,?,?,?)""",
        (jid,segment['id'] if segment else None,p['script_id'],segment['version'] if segment else None,ts,ts,detail,request_key))
    db.execute("UPDATE events SET state='claimed',updated=? WHERE id=?",(ts,event['id']))
    store.touch(db)
    return {'job_id':jid,'event_id':event['id']}


def _supersede(store,db,event):
    db.execute("UPDATE events SET state='superseded',updated=? WHERE id=?",(now(),event['id']))
    store.touch(db)
    return None


def _claim_preview(store,db,p,event,action):
    """Claim and prepare the edit atomically. No synthetic Codex job or receipt."""
    if event['id'].startswith('wait-cut-') and event['id']!=scheduler.preview_key(store,db,p):
        return _supersede(store,db,event)
    if not scheduler.preview_needed(store,db,p,action):
        return _supersede(store,db,event)
    if db.execute("SELECT 1 FROM jobs WHERE kind='edit' AND state IN ('queued','running','unknown')").fetchone():
        return None
    jid,ts=uid('j'),now()
    db.execute("""INSERT INTO jobs(id,kind,state,script_id,cost,created,updated,request_key)
                  VALUES(?,'edit','queued',?,'0',?,?,?)""",(jid,p['script_id'],ts,ts,'provisional:'+jid))
    db.execute("UPDATE events SET state='claimed',updated=? WHERE id=?",(ts,event['id']))
    job=db.execute('SELECT * FROM jobs WHERE id=?',(jid,)).fetchone()
    edit=store.activate_local_job(db,job,managed_preview=True)
    return dict(job_id=jid,event_id=event['id'],edit=edit)


def _media(store,db,path,p,event,payload):
    project_id = p['id']
    if payload.get('action')=='review_edit':
        from . import edit_review
        try:
            manifest=edit_review.publication(db,p,payload)
            if payload.get('film_review')==1:
                stale=db.execute("SELECT 1 FROM events WHERE id=? AND kind='film_review' AND json_valid(payload) AND json_extract(payload,'$.stale_media')=1",('film-review-'+manifest['asset_id'],)).fetchone()
                if stale:raise ValueError
        except (ValueError,KeyError,TypeError,AttributeError):
            db.execute("UPDATE events SET error=? WHERE id=?",('审剪来源或清单已变化，停止领取旧任务',event['id']))
            return _supersede(store,db,event)
    if payload.get('reason')=='预览文件不可用':
        asset=db.execute("SELECT path,state,script_id FROM assets WHERE id=? AND kind='preview'",(payload.get('preview_asset_id'),)).fetchone()
        present=asset_file_present(path,asset['path']) if asset else False
        if not asset or asset['state'] not in ('candidate','selected') or asset['script_id']!=p['script_id'] or present is True:
            if present is True:store.note_preview_present(db,payload.get('preview_asset_id'))
            return _supersede(store,db,event)
    if payload.get('reason')=='图片导入冲突需核对':
        current=db.execute("SELECT 1 FROM events WHERE id=? AND kind='art_import' AND state='conflict' AND json_valid(payload) AND json_extract(payload,'$.isolation_safe')=1",(payload.get('import_event_id'),)).fetchone()
        if not current:
            return _supersede(store,db,event)
    if payload.get('reason')=='续作事件数据损坏':
        if not db.execute("SELECT 1 FROM events WHERE id=? AND state='conflict'",(payload.get('corrupt_event_id'),)).fetchone():
            return _supersede(store,db,event)
    if payload.get('reason')=='首帧准备待核对':
        actionable=[]
        for sid in payload.get('segment_ids',[]):
            segment=db.execute("SELECT * FROM segments WHERE id=? AND stage='首帧'",(sid,)).fetchone()
            if not segment:continue
            if db.execute("SELECT 1 FROM jobs WHERE segment_id=? AND kind IN ('video','video_retake') AND state IN ('submitting','submitted','running','unknown')",(sid,)).fetchone():continue
            try:
                store.require_automatic_storyboard_inputs(db,path,p,segment)
                store.require_downstream_shot_reviews(db,path,p,segment)
            except (Conflict,ValueError,OSError):actionable.append(sid)
        if not actionable:
            return _supersede(store,db,event)
        payload['segment_ids']=actionable
        db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),now(),event['id']))
    if payload.get('reason')=='素材文件需核对':
        state=store.get(project_id)
        if state.get('source_conflict') or state.get('engine_hold'):return None
        actionable=[]
        for asset_id in payload.get('asset_ids',[]):
            asset=db.execute("SELECT path FROM assets WHERE id=? AND kind IN ('image','video') AND state IN ('candidate','selected')",(asset_id,)).fetchone()
            if asset and asset_file_present(path,asset['path']) is not True:actionable.append(asset_id)
        if not actionable:
            return _supersede(store,db,event)
        payload['asset_ids']=actionable
        db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),now(),event['id']))
    if payload.get('reason')=='素材恢复冲突':
        state=store.get(project_id)
        if state.get('source_conflict') or state.get('engine_hold'):return None
        conflict=db.execute("SELECT 1 FROM events WHERE id=? AND kind='asset_file_restored' AND state='conflict'",(payload.get('restore_id'),)).fetchone()
        if not conflict:
            return _supersede(store,db,event)
    if payload.get('reason')=='首帧候选无法观察':
        state=store.get(project_id)
        if state.get('source_conflict') or state.get('engine_hold'):return None
        candidate=payload.get('candidate') or {};segment=db.execute('SELECT stage,version,script_id FROM segments WHERE id=?',(candidate.get('segment_id'),)).fetchone()
        if not segment or (segment['stage'],segment['version'],segment['script_id'])!=('首帧',candidate.get('version'),candidate.get('script_id')):
            return _supersede(store,db,event)
    if payload.get('reason') in ('预览时间轴需核对','视频审查需复核','预览对白需核对','预览实片需审剪'):
        preview=db.execute("SELECT state,script_id FROM assets WHERE id=? AND kind='preview'",(payload.get('preview_asset_id'),)).fetchone()
        if not preview or preview['state']=='historical' or preview['script_id']!=p['script_id']:
            return _supersede(store,db,event)
    return True


def _storyboard(store,db,path,p,event,payload):
    project_id = p['id']
    if payload.get('action')=='frame_cut_repair':
        from .stage_repair import current_cut_repair
        if not current_cut_repair(db,path,payload):
            return _supersede(store,db,event)
        state=store.get(project_id)
        if state.get('source_conflict') or state.get('engine_hold'):return None
    stale_event=payload.get('reason')=='分镜需复审'
    if stale_event:
        state=store.get(project_id)
        if state.get('source_conflict') or state.get('engine_hold'):return None
        from .engine import project_engine_dir
        workflow=project_engine_dir({**dict(p),'path':str(path)})/'workflow.json'
        if workflow.is_file():
            try:
                if json.loads(workflow.read_text(encoding='utf-8')).get('hold'):return None
            except (OSError,ValueError,TypeError,AttributeError):return None
        ids=set(payload.get('segment_ids') or [])
        actionable=bool(store.actionable_stale_storyboards(db,path,p,ids))
        if not actionable:
            return _supersede(store,db,event)
    return True


def _segments(store,db,path,p,event,payload):
    project_id = p['id']
    if payload.get('action')=='finish_frame_reviews':
        segment=db.execute("""SELECT * FROM segments WHERE id=? AND version=? AND script_id=?
                           AND stage='首帧'""",(payload.get('segment_id'),payload.get('version'),
                                              payload.get('segment_script_id'))).fetchone()
        if not segment or payload.get('segment_ids')!=[segment['id']]:return _supersede(store,db,event)
        problem=store.frame_visual_evidence_problem(db,path,p,segment)
        if problem:
            store.event(db,'coordination_required',dict(project_id=project_id,script_id=p['script_id'],
                        segment_id=segment['id'],reason='断线后首帧凭据已变化，不能直接复核整段。'+problem),'pending')
            return _supersede(store,db,event)
    if payload.get('reason')=='阶段审查未通过':
        actionable=[]
        for segment_id in payload.get('segment_ids',[]):
            seg=db.execute('SELECT * FROM segments WHERE id=?',(segment_id,)).fetchone()
            if not seg or seg['stage'] in ('视频','剪辑','完成'):continue
            latest={}
            for review in db.execute('SELECT shot_id,verdict FROM reviews WHERE segment_id=? AND stage=? AND segment_version=? AND script_id=? ORDER BY rowid',
                                     (segment_id,seg['stage'],seg['version'],seg['script_id'])):
                latest[review['shot_id']]=review['verdict']
            if 'fail' in latest.values():actionable.append(segment_id)
        if not actionable:
            return _supersede(store,db,event)
        if actionable!=payload.get('segment_ids'):
            payload['segment_ids']=actionable
            db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),now(),event['id']))
    if payload.get('action')=='review_download':
        if not db.execute("""SELECT 1 FROM jobs j JOIN segments s ON s.id=j.segment_id
            WHERE j.id=? AND j.state='completed' AND j.segment_id=? AND s.version=j.segment_version
            AND s.script_id=j.script_id""",(payload.get('video_job_id'),payload.get('segment_id'))).fetchone():
            db.execute("UPDATE events SET state='superseded',updated=? WHERE id=?",(now(),event['id']))
            store.touch(db)
            return None
    if payload.get('reason')=='仅继续未阻断段落':
        ids = payload.get('segment_ids',[])
        ready = []
        if payload.get('action')=='continue_ready':
            ready = scheduler.ready_segments(store,db)
            allowed = set(ready)
            versions=payload.get('segment_versions') or {}
            current={r[0]:r[1] for r in db.execute('SELECT id,version FROM segments')}
            actionable = [sid for sid in ids if sid in allowed and versions.get(sid,current[sid])==current[sid]]
        else:
            actionable = []
            for sid in ids:
                seg=db.execute('SELECT * FROM segments WHERE id=?',(sid,)).fetchone()
                if store.can_continue_segment(db,seg):
                    actionable.append(sid)
        if not actionable:
            db.execute("UPDATE events SET state='superseded',updated=? WHERE id=?",(now(),event['id']))
            if db.execute("SELECT 1 FROM segments WHERE paused=0 AND status='blocked' LIMIT 1").fetchone():
                store.event(db,'coordination_required',{'project_id':project_id,'script_id':p['script_id'],
                    'reason':'待继续的段落已变化，仍有阻断问题需核对','source_event_id':event['id']},'pending')
            # A scope change can leave only an obsolete wake-up. Never transfer
            # its authority to a newer version of the same segment.
            if ready and _paused(db) and not payload.get('reuse_only') and not next_event(db, ready=False):
                scheduler._enqueue_targets(store,db,p,payload.get('job_id'),[s for s in ready if s not in ids],{})
            store.touch(db);return None
        if actionable!=payload.get('segment_ids'):
            payload['segment_ids']=actionable
            db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),now(),event['id']))
    return True


def _dispatch(store,db,path,p,event,payload):
    if payload.get('reason')=='视频提交前检查未通过':
        job_id=payload.get('failed_job_id')
        task=db.execute('SELECT state FROM jobs WHERE id=?',(job_id,)).fetchone()
        dispatch=db.execute("SELECT state FROM events WHERE id=? AND kind='video_dispatch'",('video-dispatch-'+str(job_id),)).fetchone()
        if not task or task['state']!='queued' or not dispatch or dispatch['state']!='failed':
            return _supersede(store,db,event)
    if payload.get('reason')=='视频提交启动待核实':
        job_id=payload.get('failed_job_id')
        task=db.execute('SELECT state FROM jobs WHERE id=?',(job_id,)).fetchone()
        dispatch=db.execute("SELECT state FROM events WHERE id=? AND kind='video_dispatch'",('video-dispatch-'+str(job_id),)).fetchone()
        if not task or task['state'] not in ('queued','submitting','unknown') or not dispatch or dispatch['state']!='unknown':
            return _supersede(store,db,event)
    if payload.get('reason')=='视频提交队列损坏':
        dispatch=db.execute("SELECT state FROM events WHERE id=? AND kind='video_dispatch'",(payload.get('dispatch_event_id'),)).fetchone()
        if not dispatch or dispatch['state']!='conflict':
            return _supersede(store,db,event)
    return True


def _replaced(db, event_id, info):
    """Only retire an older candidate after an explicit, newer bind/accept.

    A different existing binding alone is not enough: a newly imported image
    can legitimately need review while an earlier frame is still bound.
    """
    if info.get('scope')=='reference':
        asset=(info.get('candidate') or {}).get('engine_asset_id')
        if not asset:return False
        row=db.execute("""SELECT rowid,payload FROM events WHERE kind='art_reference' AND state='completed'
            AND rowid>(SELECT rowid FROM events WHERE id=?) AND json_valid(payload)
            AND json_extract(payload,'$.script_id')=? AND json_extract(payload,'$.engine_asset_id')=?
            ORDER BY rowid DESC LIMIT 1""",(event_id,info['script_id'],asset)).fetchone()
    else:
        row=db.execute("""SELECT rowid,payload FROM events WHERE kind='art_bind' AND state='completed'
            AND rowid>(SELECT rowid FROM events WHERE id=?) AND json_valid(payload)
            AND json_extract(payload,'$.segment_id')=? AND json_extract(payload,'$.shot_id')=?
            AND json_extract(payload,'$.version')=? AND json_extract(payload,'$.script_id')=?
            ORDER BY rowid DESC LIMIT 1""",(event_id,info.get('segment_id'),info.get('shot_id'),
                                            info.get('version'),info.get('script_id'))).fetchone()
    if not row:return False
    binding=json.loads(row['payload'])
    candidate=(info.get('candidate') or {}).get('candidate_id')
    if candidate and binding.get('candidate_id'):
        if binding['candidate_id']==candidate:return False
        # A deliberate reselection made after that binding restores eligibility.
        # Never require a new candidate to be bound before it can be reviewed.
        ref=info.get('scope')=='reference'
        selected=db.execute("""SELECT json_extract(payload,'$.candidate_id') FROM events
            WHERE rowid>? AND kind=? AND state='completed' AND json_valid(payload)
            AND json_extract(payload,'$.script_id')=? AND json_extract(payload,'$.shot_id') IS ?
            AND coalesce(json_extract(payload,'$.engine_asset_id'),json_extract(payload,'$.asset_id'))=?
            ORDER BY rowid DESC LIMIT 1""",(row['rowid'],'art_ref_select' if ref else 'art_frame_select',
            info['script_id'],None if ref else info.get('shot_id'),info['candidate'].get('engine_asset_id'))).fetchone()
        return not selected or selected[0]!=candidate
    return bool(info.get('sha256') and binding.get('asset_sha256') and binding['asset_sha256']!=info['sha256'])


def observation_state(db, path, root, observation_id, info):
    """Recheck both queue eligibility and immutable inputs, including at launch."""
    from .visual_observation import observation_inputs_current
    from .frame_patch import observation_allowed
    if info.get('scope')=='reference':
        if not db.execute('SELECT 1 FROM project WHERE script_id=?',(info.get('script_id'),)).fetchone():
            return 'superseded'
    elif not db.execute("""SELECT 1 FROM segments WHERE id=? AND version=? AND script_id=? AND stage='首帧'""",
                        (info.get('segment_id'),info.get('version'),info.get('script_id'))).fetchone() and not observation_allowed(db,info):
        return 'superseded'
    if _replaced(db,info.get('request_id') or observation_id,info):
        return 'superseded'
    return 'current' if observation_inputs_current(path,root,info) else 'stale'


def _equivalent_observation(db, path, root, info):
    """Candidate and bound observations use different request shapes for identical bytes."""
    if not info.get('sha256') or not info.get('image_path'):return False
    for row in db.execute("""SELECT id,payload FROM events WHERE kind='visual_observation' AND state='completed'
            AND json_valid(payload) AND json_extract(payload,'$.shot_id')=?
            AND json_extract(payload,'$.segment_id') IS ? AND json_extract(payload,'$.script_id')=?
            AND json_extract(payload,'$.version')=? AND json_extract(payload,'$.sha256')=?
            AND json_extract(payload,'$.image_path')=? ORDER BY rowid DESC""",
            (info.get('shot_id'),info.get('segment_id'),info.get('script_id'),info.get('version'),
             info['sha256'],info['image_path'])):
        other=json.loads(row['payload'])
        if other.get('result')!='observation_only' or other.get('scope')!=info.get('scope'):continue
        if info.get('candidate') and other.get('candidate') and info['candidate']!=other['candidate']:continue
        if observation_state(db,path,root,row['id'],other)=='current':return True
    return False


def _failure_current(db, path, root, request_id):
    failed=db.execute("SELECT payload FROM events WHERE id=? AND kind='visual_request' AND state='failed'",(request_id,)).fetchone()
    if not failed:return False
    data=json.loads(failed['payload'])
    request=data.get('request',{})
    if request.get('scope')=='reference':
        if not db.execute('SELECT 1 FROM project WHERE script_id=?',(request.get('script_id'),)).fetchone():return False
    elif not db.execute("""SELECT 1 FROM segments WHERE id=? AND version=? AND script_id=? AND stage='首帧'""",
                        (request.get('segment_id'),request.get('version'),request.get('script_id'))).fetchone():
        return False
    for row in db.execute("""SELECT payload FROM events WHERE kind='visual_request' AND json_valid(payload)
            AND rowid>(SELECT rowid FROM events WHERE id=?)""",(request_id,)):
        if json.loads(row['payload']).get('request')==request:return False
    info={**(data.get('input') or {}),**request}
    return not _replaced(db,request_id,info) and not _equivalent_observation(db,path,root,info)


def review_recorded(db,oid):
    """Keep already handled images out of a disconnected batch, including during backoff."""
    row=db.execute("""SELECT payload FROM events WHERE id=? AND kind='visual_observation'
                    AND state='completed' AND json_valid(payload)""",(oid,)).fetchone()
    if not row:return False
    info=json.loads(row['payload'])
    if info.get('scope')=='reference':
        candidate=info.get('candidate') or {}
        return bool(db.execute("""SELECT 1 FROM events WHERE kind='art_reference' AND state='completed'
                AND json_valid(payload) AND json_extract(payload,'$.candidate_id')=?
                AND json_extract(payload,'$.engine_asset_id')=? AND json_extract(payload,'$.script_id')=?""",
                (candidate.get('candidate_id'),candidate.get('engine_asset_id'),info.get('script_id'))).fetchone())
    return bool(db.execute("""SELECT 1 FROM events e JOIN reviews r ON json_extract(e.payload,'$.review_id')=r.id
            WHERE e.kind='review_visual_evidence' AND e.state='recorded' AND json_valid(e.payload)
            AND json_extract(e.payload,'$.observation_id')=? AND r.stage='首帧'
            AND r.segment_id=? AND r.shot_id=? AND r.segment_version=? AND r.script_id=?""",
            (oid,info.get('segment_id'),info.get('shot_id'),info.get('version'),info.get('script_id'))).fetchone())


def _visual(store,db,path,p,event,payload):
    reason=payload.get('reason')
    if reason not in ('首帧观察已完成','参考图观察已完成','图片观察失败'):return True
    from .engine import project_engine_dir
    root=project_engine_dir({**dict(p),'path':str(path)})
    if reason=='图片观察失败':
        return _failure_current(db,path,root,payload.get('failed_visual_request_id')) or _supersede(store,db,event)

    # Drain obsolete diagnostics without spending additional Codex turns on
    # them. The failed request and its evidence remain unchanged for audit.
    for failure in db.execute("""SELECT id,payload FROM events WHERE kind='local_continuation' AND state='pending'
            AND json_valid(payload) AND json_extract(payload,'$.reason')='图片观察失败'""").fetchall():
        if not _failure_current(db,path,root,json.loads(failure['payload']).get('failed_visual_request_id')):
            _supersede(store,db,failure)

    current={}
    for oid in payload.get('observation_ids',[]):
        if payload.get('disconnect_attempt') and review_recorded(db,oid):continue
        row=db.execute("""SELECT payload FROM events WHERE id=? AND kind='visual_observation'
                          AND state='completed' AND json_valid(payload)""",(oid,)).fetchone()
        if not row:continue
        info=json.loads(row['payload'])
        if (info.get('scope')=='reference')!=(reason=='参考图观察已完成'):continue
        if info.get('frame_patch_id') and info['frame_patch_id']!=payload.get('frame_patch_id'):continue
        if payload.get('action')=='frame_patch' and (
                info.get('segment_id')!=payload.get('segment_id') or info.get('shot_id')!=payload.get('shot_id')):
            continue
        state=observation_state(db,path,root,oid,info)
        if state=='current':
            current[oid]=info
        elif state=='stale' and not _equivalent_observation(db,path,root,info):
            # Do not launch a reviewer on changed bytes. Keep the discrepancy
            # visible, and leave the original findings for a later real review.
            notice='visual-stale-'+oid
            if not db.execute('SELECT 1 FROM events WHERE id=?',(notice,)).fetchone():
                store.event(db,'coordination_required',dict(project_id=p['id'],script_id=p['script_id'],
                    segment_id=info.get('segment_id'),shot_id=info.get('shot_id'),observation_id=oid,
                    reason='图片或参考输入已变化，原观察仅保留为历史，须核对当前素材后再附图复审'),'pending',notice)
    if not current:return _supersede(store,db,event)

    # Count only images that can actually be attached. Do not allow a stale
    # observation to consume a whole turn, or move the live images behind it.
    valid=list(current)
    used=cut=0
    for oid in valid:
        cost=1+len(current[oid].get('references') or [])
        if used+cost>8:break
        used+=cost
        cut+=1
    if not cut:return _supersede(store,db,event)
    def batch(ids):
        segments=list(dict.fromkeys(current[x]['segment_id'] for x in ids if current[x].get('segment_id')))
        return {**payload,'observation_ids':ids,'segment_ids':segments,'stale_observation_ids':[]}
    if cut<len(valid):
        rest=valid[cut:]
        batch_id='visual-batch-'+hashlib.sha256(json.dumps([event['id'],rest],ensure_ascii=False).encode()).hexdigest()
        if not db.execute('SELECT 1 FROM events WHERE id=?',(batch_id,)).fetchone():
            store.event(db,'local_continuation',batch(rest),'pending',batch_id)
    selected=batch(valid[:cut])
    if selected!=payload:
        payload.update(selected)
        db.execute('UPDATE events SET payload=?,updated=? WHERE id=?',(json.dumps(payload,ensure_ascii=False),now(),event['id']))
    return True


def _preview(store,db,path,p,event,payload):
    if payload.get('reason')=='旧视频可替换预览占位':
        old=db.execute("SELECT * FROM jobs WHERE id=? AND kind IN ('video','video_retake') AND state='completed'",(payload.get('job_id'),)).fetchone()
        if not old or not store.old_video_can_improve_preview(db,path,p,old):
            return _supersede(store,db,event)
    independent = (payload.get('action')=='frame_patch' or payload.get('failed_job_id')
                   or payload.get('reason') in (
                       '首帧观察已完成','参考图观察已完成','图片观察失败','分镜需复审','首帧衔接需修复',
                       '复核已下载视频','Codex 异常退出','预览文件不可用','预览时间轴需核对','视频审查需复核',
                       '预览对白需核对','预览实片需审剪','素材文件需核对','素材恢复冲突','首帧候选无法观察','参考图候选无法观察',
                       '图片导入冲突需核对','续作事件数据损坏','旧视频可替换预览占位'))
    if not independent and p['state']=='预览完成' and not store.has_segment_work(db):
        return _supersede(store,db,event)
    return True
