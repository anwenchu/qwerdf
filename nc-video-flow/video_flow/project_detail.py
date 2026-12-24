"""Detailed board reads. Database projections share the transaction opened by Store."""
import hashlib
import json
import os
from . import board_read


def load(store, db, path, include_progress):
    from .store import Conflict
    p = dict(db.execute('SELECT * FROM project').fetchone())
    from .settings import apply_next_video
    p.pop('budget', None)
    apply_next_video(db, p)
    p['path'] = str(path)
    from .parallel import status
    p['parallel'] = status(db,path,p)
    p['automation_enabled'] = os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION') == '1'
    from .service_identity import single_run_status
    p['single_run'] = single_run_status(db)
    p['allowed_actions'] = board_read.allowed_actions(db, p)
    p['snapshot_warning'] = store._snapshot_errors.get(str(path), '')
    p['scripts'] = [dict(x) for x in db.execute('SELECT * FROM scripts ORDER BY created, rowid')]
    from .chapters import outlines
    current = next((s for s in p['scripts'] if s['id']==p['script_id']),None)
    if current and current['state']=='confirmed':
        p['chapters'] = outlines(current['content'])
    p['segments'] = [dict(x) for x in db.execute('SELECT * FROM segments ORDER BY position, id')]
    paper_cut = board_read.paper_cut_summary(db, p, p['segments'], include_shots=True)
    if paper_cut:
        p['paper_cut'] = paper_cut
    p['segment_scripts']=store.current_segment_scripts(db,p['segments'],with_chapters=True)
    from .production_script import selected_starts
    p['production_script_starts']=selected_starts(db,p['script_id'])
    p['shots'] = [dict(x) for x in db.execute('SELECT shots.* FROM shots JOIN segments ON shots.segment_id=segments.id ORDER BY segments.position, shots.position, shots.id')]
    if p.get('duration_mode') == 'dynamic':
        from .duration_plan import summary
        p['duration_plan'] = summary(db, p, p['segments'])
    if p.get('paper_cut') and not p['shots']:
        from .paper_cut import creative_ready
        from .engine import project_engine_dir
        p['creative_ready'] = creative_ready(db, project_engine_dir(p), p['script_id'])
    # The engine storyboard can also change outside the service.  Its
    # digest lets an already-open detail page warn before showing stale
    # shot text, without claiming that the new content was reviewed.
    from .engine import project_engine_dir
    try:
        board=project_engine_dir(p)/'shots.json'
        if board.is_symlink():raise ValueError('分镜文件不能是软链接')
        p['storyboard_content_signature']=hashlib.sha256(board.read_bytes()).hexdigest()
    except FileNotFoundError:
        p['storyboard_content_signature']='missing'
    except (OSError,ValueError):
        p['storyboard_content_signature']='unavailable'
    add_impact(store,db,path,p)
    p['jobs'] = [dict(x) for x in db.execute('SELECT * FROM jobs ORDER BY rowid DESC')]
    submission_times={}
    for row in db.execute("SELECT payload,created FROM events WHERE kind='video_submitting' AND state!='superseded' ORDER BY rowid DESC"):
        payload=json.loads(row['payload']);job_id=payload.get('job_id')
        if job_id and job_id not in submission_times:submission_times[job_id]=row['created']
    for job in p['jobs']:
        job.pop('cost', None)
        if job['kind'] in ('video','video_retake'):
            job['submission_started_at']=submission_times.get(job['id'])
    p['assets'] = [dict(x) for x in db.execute('SELECT * FROM assets ORDER BY rowid DESC')]
    from .delivery import attach_bindings
    attach_bindings(db, p['assets'])
    observed = board_read.annotate_media(db, path, p, p['segments'], p['assets'], p['shots'])
    from .segment_cut import annotate
    annotate(db, p)
    p['av_review'] = board_read.current_review(db, path, p, p['assets'])
    p['release_review'] = board_read.release_review(db,p,p['assets'],p['av_review'])
    if include_progress:
        p['progress'] = board_read.progress(db, path, p, p['snapshot_warning'],observed=observed)
    from .frame_candidates import list_candidates
    p['frame_candidates'],p['frame_candidate_signature']=list_candidates(db,p)
    board_read.mark_bound_candidates(p['assets'], p['frame_candidates'])
    p['reference_candidates'],p['reference_candidate_signature']=list_candidates(db,p,'reference')
    _reviews(db, p)
    store.annotate_storyboard_reviews(db,path,p,p['segments'],p['reviews'])
    store.annotate_stale_video_confirmation(p['segments'],p['jobs'])
    store.annotate_frame_readiness(db,path,p,p['segments'])
    # Keep the recent activity window, but never bury an outstanding
    # blocker or handoff behind a busy project's newer activity.
    p['events'] = [dict(x) for x in db.execute("""SELECT * FROM events WHERE
        rowid IN (SELECT rowid FROM events WHERE kind NOT IN ('preview_launch','preview_manifest') ORDER BY rowid DESC LIMIT 40)
        OR (kind IN ('script_confirmed','script_impact_pending','script_sync_pending',
                     'video_settings_sync_pending','video_settings_next','timeline_sync_pending',
                     'rollback_requested','video_result','preview_failed','local_continuation',
                     'preview_ready','coordination_required')
            AND state IN ('pending','sending','accepted','queued_local','delivery_unknown','delivery_rejected'))
        OR (state='failed' AND launch_attempts>0)
        OR (kind='local_continuation' AND state='claimed' AND EXISTS
            (SELECT 1 FROM jobs j WHERE j.kind='codex' AND j.state IN ('queued','running','unknown')
             AND (j.request_key='local:'||events.id OR j.request_key LIKE 'local:'||events.id||':retry:%')))
        OR (kind IN ('storyboard_write','creative_write','art_bind','art_reference','art_ref_select','art_frame_select','art_import','asset_file_restored') AND state IN ('pending','conflict'))
        OR (kind IN ('production_plan','engine_review') AND state IN ('pending','conflict','not_started'))
        OR (kind='video_dispatch' AND state IN ('pending','claimed','failed','unknown') AND EXISTS
            (SELECT 1 FROM jobs j WHERE events.id='video-dispatch-'||j.id AND j.state IN ('queued','submitting','submitted','running','unknown')))
        OR (kind='video_dispatch' AND state='conflict')
        OR (kind IN ('rollback_requested','video_result','preview_failed','local_continuation') AND state='conflict')
        OR (kind='visual_request' AND state IN ('running','unknown'))
        ORDER BY rowid DESC""")]
    _redact(p)
    return p, source_history(db,p)


def source_history(db,p):
    migration=db.execute("SELECT payload FROM events WHERE kind='legacy_migrated' ORDER BY rowid DESC LIMIT 1").fetchone() if p.get('engine_dir')=='.' and not p['legacy'] else None
    release=db.execute("SELECT payload FROM events WHERE kind='hold_release_reconciled' ORDER BY rowid DESC LIMIT 1").fetchone() if migration else None
    hold_baseline=db.execute("SELECT payload FROM events WHERE kind='hold_baseline' ORDER BY rowid DESC LIMIT 1").fetchone() if migration else None
    return migration, release, hold_baseline


def add_impact(store,db,path,p):
    from .store import Conflict
    pending=db.execute("""SELECT id,payload FROM events WHERE kind='script_impact_pending'
                          AND state='pending' ORDER BY rowid DESC LIMIT 1""").fetchone()
    p['script_impact_pending']=bool(pending)
    p['script_impact']=None
    if pending:
        data=json.loads(pending['payload'])
        p['script_impact']=dict(id=pending['id'],base_script=data.get('base_script'),script_id=data.get('script_id'))
        try:p['impact_fingerprint']=store.impact_fingerprint(db,path,p)
        except (Conflict,ValueError,OSError):p['impact_fingerprint']=None


def _reviews(db, p):
    p['reviews'] = [dict(x) for x in db.execute('SELECT * FROM reviews ORDER BY rowid DESC')]
    by_id = {row['id']:row for row in p['reviews']}
    links={}
    for row in db.execute("SELECT payload FROM events WHERE kind='review_visual_evidence' AND state='recorded' ORDER BY rowid DESC"):
        try:
            data=json.loads(row['payload']);rid=data['review_id']
            if isinstance(rid,str) and isinstance(data.get('observation_id'),str) and isinstance(data.get('job_id'),str):
                link={'job_id':data['job_id'],'observation_id':data['observation_id'],
                      'image_sha256':data.get('image_sha256')}
                if 'visual_resolutions' in data:link['visual_resolutions']=data['visual_resolutions']
                links.setdefault(rid,link)
        except (ValueError,TypeError,KeyError):continue
    for review in p['reviews']:
        if review['id'] in links:review['visual_evidence']=links[review['id']]
    for row in db.execute("SELECT payload FROM events WHERE kind='review_video_samples' AND state='recorded' ORDER BY rowid DESC"):
        try:
            data=json.loads(row['payload'])
            review=by_id.get(data['review_id'])
            if review and 'video_sample_evidence' not in review:
                review['video_sample_evidence']={'job_id':data['job_id'],'video_job_id':data['video_job_id'],
                                                 'video_sha256':data['video_sha256']}
        except (ValueError,TypeError,KeyError):continue
    # Preserve observations for every candidate and version even when
    # the recent activity window has moved on; none is an approval.
    p['visual_observations']=[]
    for row in db.execute("SELECT id,payload,created FROM events WHERE kind='visual_observation' AND state='completed' ORDER BY rowid DESC"):
        try:
            payload=json.loads(row['payload']);payload['shot_id']
            if not isinstance(payload.get('observations'),list) or not isinstance(payload.get('uncertainties'),list):continue
            p['visual_observations'].append({**payload,'id':row['id'],'created':row['created']})
        except (ValueError,TypeError,KeyError):continue
    p['visual_requests']=[];request_scopes=set()
    for row in db.execute("SELECT id,state,payload,error,updated FROM events WHERE kind='visual_request' ORDER BY rowid DESC"):
        try:
            payload=json.loads(row['payload']);request=payload['request']
            scope=(request['shot_id'],request.get('version'),request.get('script_id'),
                   json.dumps(request.get('candidate'),ensure_ascii=False,sort_keys=True))
            if scope in request_scopes:continue
            request_scopes.add(scope)
            p['visual_requests'].append({'id':row['id'],'state':row['state'],'request':request,'error':row['error'],'updated':row['updated']})
        except (ValueError,TypeError,KeyError):continue


def _redact(p):
    from .engine import project_engine_dir
    from .worker import redact,redaction_environment
    from .art_import import _isolatable
    secrets=redaction_environment()
    for job in p['jobs']:
        job['detail']=redact(job['detail'] or '',secrets)
    for event in p['events']:
        if event['kind']=='art_import' and event['state']=='conflict':
            info=None
            try:
                info=json.loads(event['payload'])
                if info.get('isolation_safe') is True and not _isolatable(project_engine_dir(p),info,require_before=False):
                    info['isolation_safe']=False
                    event['payload']=json.dumps(info,ensure_ascii=False)
            except (OSError,ValueError,TypeError,AttributeError):
                if isinstance(info,dict):
                    info['isolation_safe']=False
                    event['payload']=json.dumps(info,ensure_ascii=False)
        event['payload']=redact(event['payload'] or '',secrets)
        event['error']=redact(event['error'] or '',secrets)
    for request in p['visual_requests']:
        request['error']=redact(request['error'] or '',secrets)
    for observation in p['visual_observations']:
        for key in ('observations','uncertainties'):
            observation[key]=[redact(x,secrets) for x in observation[key] if isinstance(x,str)]
        if isinstance(observation.get('shot_context'),str):
            observation['shot_context']=redact(observation['shot_context'],secrets)


def _observations(p):
    if p['visual_observations']:
        from .engine import project_engine_dir
        try:
            root=project_engine_dir(p)
            paths={'board_sha256':root/'shots.json','library_sha256':root/'assets.json',
                   'project_sha256':root/'project.json','script_sha256':root/'script.md'}
            actual={}
            for key,file in paths.items():
                try:actual[key]=hashlib.sha256(file.read_bytes()).hexdigest()
                except (OSError,ValueError):actual[key]=None
            try:library=json.loads(paths['library_sha256'].read_text(encoding='utf-8'))
            except (OSError,ValueError,TypeError):library=None
            try:board=json.loads(paths['board_sha256'].read_text(encoding='utf-8'))
            except (OSError,ValueError,TypeError):board=None
            try:project=json.loads(paths['project_sha256'].read_text(encoding='utf-8'))
            except (OSError,ValueError,TypeError):project=None
            for observation in p['visual_observations']:
                keys=[] if 'project_scope_sha256' in observation else ['project_sha256']
                if observation.get('scope')=='reference':keys.append('script_sha256')
                elif not (observation.get('board_scope_sha256') and observation.get('board_scope_ids')):keys.append('board_sha256')
                if any(not observation.get(key) or not actual[key] for key in keys):state='unknown'
                elif any(observation[key]!=actual[key] for key in keys):state='changed'
                else:state='matched'
                if state=='matched' and 'project_scope_sha256' in observation:
                    from .visual_observation import _project_scope_digest
                    try:
                        current=_project_scope_digest(project,observation['project_scope_ids'],observation['project_scope_version'])
                        if current!=observation['project_scope_sha256']:state='changed'
                    except (ValueError,TypeError,KeyError):state='unknown'
                if state=='matched' and observation.get('board_scope_sha256') and observation.get('scope')!='reference':
                    try:
                        from .visual_observation import _board_scope_digest
                        version=observation.get('board_scope_version',1)
                        if version not in (1,2):raise ValueError('unsupported board scope')
                        frames=[x['id'] for x in library['items'] if isinstance(x,dict) and x.get('kind')=='frame' and isinstance(x.get('id'),str)] if version>=2 else []
                        if _board_scope_digest(board,observation.get('board_scope_ids'),version,frames)!=observation['board_scope_sha256']:state='changed'
                    except (ValueError,TypeError,KeyError,IndexError):state='unknown'
                if state=='matched':
                    candidate=observation.get('candidate') or observation.get('library_scope_candidate')
                    if observation.get('library_scope_sha256') and candidate:
                        try:
                            from .visual_observation import _library_scope_digest
                            version=observation.get('library_scope_version',1)
                            if version not in (1,2):raise ValueError('unsupported library scope')
                            scope=_library_scope_digest(library,candidate,version)
                            if scope!=observation['library_scope_sha256']:state='changed'
                        except (ValueError,TypeError,KeyError,RecursionError):state='unknown'
                    elif not observation.get('library_sha256') or not actual['library_sha256']:state='unknown'
                    elif observation['library_sha256']!=actual['library_sha256']:state='changed'
                observation['context_state']=state
        except (OSError,ValueError,TypeError,KeyError):
            for observation in p['visual_observations']:observation['context_state']='unknown'


def complete(p, path, history):
    """Read external state only after releasing the database snapshot."""
    migration, release, hold_baseline = history
    _observations(p)
    from .settings import effective
    from .codex_models import default_model
    p['codex_model_override'] = p.get('codex_model')
    p['codex_model'] = p['codex_model_override'] or default_model()
    p['video_model'],p['video_resolution'] = effective(p,path)
    try:
        from .engine import project_engine_dir
        engine_dir=project_engine_dir(p)
        workflow = engine_dir / 'workflow.json'
        hold = json.loads(workflow.read_text(encoding='utf-8')).get('hold') if workflow.is_file() else None
        p['engine_hold'] = {'reason':str(hold.get('reason') or '项目已停止') if isinstance(hold,dict) else '项目已停止'} if hold else None
    except (OSError, ValueError, TypeError, AttributeError):
        p['engine_hold'] = {'reason':'无法读取引擎暂停状态，需核对'}
    p['source_conflict']=''
    try:
        migration_info=json.loads(migration['payload']) if migration else {}
        if not isinstance(migration_info,dict):raise ValueError('迁移记录格式无效')
    except (ValueError,TypeError):migration_info={};p['source_conflict']='无法读取迁移基线，原项目状态需核对'
    try:
        baseline_data=json.loads(hold_baseline['payload']) if hold_baseline else {}
        baseline_ready=all(key in baseline_data for key in ('hold_hash','files','workflow_hash','history_hash'))
    except (ValueError,TypeError):baseline_ready=False
    p['hold_reconcile']=None
    if migration and migration_info.get('hold_preserved') and not p['engine_hold']:
        from .hold_reconcile import matches
        try:verified=bool(release and (not p['paused'] or matches(path,json.loads(release['payload']))))
        except (ValueError,TypeError):verified=False
        if not verified:p['source_conflict']='迁移时保留的引擎停止标记已被外部移除，原项目状态需核对'
        p['hold_reconcile']={'baseline_recorded':baseline_ready,'release_verified':verified}
    elif migration and p['engine_hold']:
        try:
            from .legacy_sync import held_source_conflict
            baseline=migration_info['source_fingerprint']
            p['source_conflict']=held_source_conflict(path,baseline)
        except (ValueError,KeyError,TypeError):
            p['source_conflict']='无法读取迁移基线，原项目状态需核对'
        if migration_info.get('hold_preserved'):p['hold_reconcile']={'baseline_recorded':baseline_ready,'release_verified':False}
    p['source_review']={}
    if p.get('engine_dir')=='.':
        try:
            reviews=json.loads((project_engine_dir(p)/'reviews.json').read_text(encoding='utf-8'))
            stages=reviews.get('stages',{})
            for stage in ('script','director','art','preflight'):
                item=stages.get(stage,{})
                status=item.get('status') if isinstance(item,dict) else None
                if status in ('pass','fail','uninspected'):p['source_review'][stage]=status
        except (OSError,ValueError,TypeError,AttributeError):
            p['source_review']={'error':'原项目审查记录无法读取'}
    return p
