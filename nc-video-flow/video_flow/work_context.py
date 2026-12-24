"""Read the worker's next segment without materializing the board or draft history."""
import json
import os

from . import board_read, project_detail
from .service_identity import single_run_status


def _observed_frame_id(db, obs, advance_row):
    """Resolve pre-binding observations only through the exact completed art binding."""
    if 'asset_id' in obs:
        return obs['asset_id'] if isinstance(obs['asset_id'],str) else None
    candidate = obs.get('candidate')
    if not isinstance(candidate,dict):
        return None
    expected = {k: candidate.get(k) for k in ('engine_asset_id','candidate_id','plan_id')}
    if not all(isinstance(x,str) and x for x in expected.values()):
        return None
    expected.update({k:obs.get(k) for k in ('segment_id','shot_id','script_id','version')})
    if obs.get('frame_patch_id'):
        expected['frame_patch_id']=obs['frame_patch_id']
    expected.update(asset_sha256=obs.get('sha256'),asset_path=obs.get('image_path'))
    bindings = db.execute("""SELECT payload FROM events WHERE kind='art_bind' AND state='completed'
        AND rowid<? AND json_valid(payload) AND json_extract(payload,'$.shot_id')=?
        AND json_extract(payload,'$.version')=? AND json_extract(payload,'$.script_id')=?
        AND json_extract(payload,'$.segment_id')=? ORDER BY rowid DESC LIMIT 2""",
        (advance_row, obs['shot_id'], obs['version'], obs['script_id'], obs['segment_id'])).fetchall()
    if len(bindings)!=1:
        return None
    binding = json.loads(bindings[0][0])
    if all(binding.get(k)==v for k,v in expected.items()) and isinstance(binding.get('asset_record_id'),str):
        return binding['asset_record_id']


def _frame_handoff(db, project, segment):
    """Index the exact frame reviews carried by advance, never authorize submission.

    Video uses the next segment version. Keep the current review list separate.
    Only the normal submission gate reopens images and verifies live inputs.
    """
    sid, script, version = segment['id'], segment['script_id'], segment['version']
    if segment['stage'] != '视频' or version < 2:
        return None
    key = f'advance-{sid}-v{version}'
    row = db.execute("""SELECT rowid,payload FROM events WHERE id=? AND kind='stage_advanced'
                        AND state='completed' AND json_valid(payload)""", (key,)).fetchone()
    if not row:
        return None
    advance = json.loads(row['payload'])
    expected = dict(id=key, segment_id=sid, script_id=project['script_id'], segment_script_id=script,
                    from_stage='首帧', from_version=version-1, stage='视频', version=version)
    if not isinstance(advance, dict) or any(advance.get(k) != v for k,v in expected.items()):
        return None
    shots = [s for s in project['shots'] if s['segment_id'] == sid]
    reviews = db.execute("""SELECT rowid,id,shot_id,verdict FROM reviews WHERE rowid IN (
        SELECT MAX(rowid) FROM reviews WHERE segment_id=? AND script_id=? AND segment_version=?
        AND stage='首帧' GROUP BY shot_id) ORDER BY rowid""", (sid, script, version-1)).fetchall()
    ids = advance.get('review_ids')
    shot_only = advance.get('frame_scope') == 'shots'
    if (not shots or len(reviews) != len(shots)+int(not shot_only)
            or not shot_only and reviews[-1]['shot_id'] is not None
            or any(r['verdict'] != 'pass' for r in reviews)
            or not isinstance(ids,list) or len(ids) != len(reviews) or not shot_only and ids[0] != reviews[-1]['id']
            or not all(isinstance(i,str) for i in ids) or set(ids) != {r['id'] for r in reviews}):
        return None
    if shot_only:
        if {r['shot_id'] for r in reviews} != {s['id'] for s in shots}:
            return None
        ids = [None, *ids]
    # The original advance remains immutable. A completed repair replaces the
    # targeted entries and the segment review, never the other shots.
    from .frame_patch import active, review_versions
    repaired = review_versions(db,segment)
    limits = {}
    if repaired:
        if active(db,sid) or not repaired <= {s['id'] for s in shots}:
            return None
        patches = {}
        for patch in db.execute("""SELECT rowid,id,json_extract(payload,'$.shot_id') AS shot_id
                FROM events WHERE kind='frame_patch' AND state='completed' AND rowid>?
                AND json_extract(payload,'$.segment_id')=? AND json_extract(payload,'$.version')=?
                AND json_extract(payload,'$.segment_script_id')=? AND json_extract(payload,'$.script_id')=?
                ORDER BY rowid""", (row['rowid'],sid,version,script,project['script_id'])):
            patches[patch['shot_id']] = patches[None] = patch
        changes = db.execute("""SELECT rowid,id,shot_id,verdict FROM reviews WHERE rowid IN (
            SELECT MAX(rowid) FROM reviews WHERE segment_id=? AND script_id=? AND segment_version=?
            AND stage='首帧' GROUP BY shot_id) ORDER BY rowid""", (sid,script,version)).fetchall()
        if (set(patches) != repaired | {None} or {r['shot_id'] for r in changes} != set(patches)
                or changes[-1]['shot_id'] is not None or changes[-1]['rowid'] <= reviews[-1]['rowid']):
            return None
        for change in changes:
            patch = patches[change['shot_id']]
            proof = db.execute("""SELECT rowid FROM events WHERE kind='frame_patch_review' AND state='recorded'
                AND rowid>? AND json_extract(payload,'$.patch_id')=? AND json_extract(payload,'$.review_id')=?
                AND json_extract(payload,'$.shot_id') IS ?""",
                (patch['rowid'],patch['id'],change['id'],change['shot_id'])).fetchone()
            if not proof or change['verdict']!='pass':
                return None
            limits[change['id']] = (patch['rowid'],proof['rowid'])
        reviews = [r for r in reviews if r['shot_id'] is not None and r['shot_id'] not in repaired] + changes
        ids = [reviews[-1]['id']] + [r['id'] for r in reviews[:-1]]
    # Preserve each observation's original time window and binding.
    evidence = db.execute("""SELECT e.rowid AS seq,o.rowid AS observed,e.payload AS link,o.id AS oid,o.payload AS observation,j.state AS job_state
        FROM events e JOIN events o ON o.id=json_extract(e.payload,'$.observation_id')
        JOIN jobs j ON j.id=json_extract(e.payload,'$.job_id')
        WHERE e.kind='review_visual_evidence' AND e.state='recorded' AND json_valid(e.payload)
        AND o.rowid<e.rowid AND o.kind='visual_observation' AND o.state='completed'
        AND json_valid(o.payload) AND j.kind='codex' AND j.state IN ('running','completed','failed')
        AND json_extract(e.payload,'$.review_id') IN (SELECT value FROM json_each(?))""",
        (json.dumps(ids[1:]),))
    by_review = {}
    for entry in evidence:
        link, obs = json.loads(entry['link']), json.loads(entry['observation'])
        rid = link['review_id']
        start, stop = limits.get(rid, (0,row['rowid']))
        if entry['observed'] <= start or entry['seq'] >= stop:
            return None
        if entry['job_state']=='failed':
            from .scheduler import interrupted_review_recorded
            if not interrupted_review_recorded(db,link['job_id'],entry['oid'],rid):return None
        if (rid in by_review or not isinstance(obs,dict) or not link.get('manifest_sha256')
                or not link.get('image_sha256') or link['image_sha256'] != obs.get('sha256')):
            return None
        by_review[rid] = (entry['oid'], obs)
    review_for = {r['shot_id']:r['id'] for r in reviews}
    images = {a['id']:a for a in project['assets'] if a['kind']=='image'}
    items = []
    for shot in shots:
        rid = review_for.get(shot['id'])
        if rid not in by_review:
            return None
        oid, obs = by_review[rid]
        frame_version = version if shot['id'] in repaired else version-1
        if (obs.get('segment_id')!=sid or obs.get('shot_id')!=shot['id'] or obs.get('script_id')!=script
                or obs.get('version')!=frame_version or obs.get('engine_shot')!=shot['engine_id']):
            return None
        if shot['id'] in repaired and obs.get('frame_patch_id',patches[shot['id']]['id'])!=patches[shot['id']]['id']:
            return None
        asset = images.get(_observed_frame_id(db,obs,limits[rid][1] if rid in limits else row['rowid']))
        if (not asset or asset['shot_id'] != shot['id'] or asset['path'] != obs.get('image_path')
                or obs.get('result') != 'observation_only'):
            return None
        items.append(dict(shot_id=shot['id'], engine_id=shot['engine_id'], review_id=rid,
                          observation_id=oid, asset_id=asset['id']))
        if repaired:
            items[-1]['version'] = frame_version
    if repaired:
        return dict(version=version, script_id=script, advance_id=key, patch_id=patches[None]['id'],
                    segment_review_id=ids[0], shots=items)
    return dict(version=version-1, script_id=script, advance_id=key, segment_review_id=ids[0], shots=items)


def _visual_index(db, project, target):
    """Compact pointers only. Never imply that an observation is a current approval."""
    params=(target['id'],target['script_id'],target['version'])
    refs=set()
    for row in db.execute("""SELECT json_extract(payload,'$.plan.references') FROM events
            WHERE kind='art_plan' AND state='recorded' AND json_valid(payload)
              AND json_extract(payload,'$.segment_id')=? AND json_extract(payload,'$.script_id')=?
              AND json_extract(payload,'$.version')=?""",params):
        try:
            refs.update(r['asset_id'] for r in json.loads(row[0]) if isinstance(r,dict) and isinstance(r.get('asset_id'),str))
        except (ValueError,TypeError):continue
    if db.execute("""SELECT 1 FROM events WHERE kind IN ('visual_observation','visual_request')
                  AND json_valid(payload) AND COALESCE(json_extract(payload,'$.scope'),
                  json_extract(payload,'$.request.scope'))='reference' LIMIT 1""").fetchone():
        from .engine import project_engine_dir
        # References can be observed before the first frame plan exists.
        try:
            board=project_engine_dir(project)/'shots.json'
            if not board.is_symlink():
                ids={s['engine_id'] for s in project['shots'] if s['segment_id']==target['id']}
                for shot in json.loads(board.read_text())['shots']:
                    if shot['id'] in ids:refs.update(r for r in shot.get('art_refs',[]) if isinstance(r,str))
        except (OSError,ValueError,TypeError,KeyError,AttributeError):pass
    rows=db.execute("""WITH records AS (
        SELECT rowid,id,kind,state,CASE WHEN kind='visual_request' THEN json_extract(payload,'$.request')
           ELSE payload END AS r FROM events WHERE json_valid(payload) AND
           ((kind='visual_observation' AND state='completed') OR
            (kind='visual_request' AND state IN ('running','unknown','failed'))))
        SELECT id,kind,state,json_extract(r,'$.shot_id') AS shot_id,
            json_extract(r,'$.candidate.candidate_id') AS candidate_id,
            json_extract(r,'$.candidate.plan_id') AS plan_id
        FROM records WHERE json_valid(r) AND
          ((json_extract(r,'$.segment_id')=? AND json_extract(r,'$.script_id')=? AND json_extract(r,'$.version')=?)
           OR (json_extract(r,'$.scope')='reference' AND json_extract(r,'$.script_id')=?
               AND json_extract(r,'$.candidate.engine_asset_id') IN (SELECT value FROM json_each(?))))
        ORDER BY rowid DESC""",(*params,project['script_id'],json.dumps(sorted(refs))))
    result=[dict(row) for row in rows]
    if target['stage']=='视频':
        from .frame_patch import active
        patch=active(db,target['id'])
        if patch:
            # Keep failed observations available by ID for feedback, but never
            # offer the prior candidate as the new round's work item.
            prior={item['plan_id'] for item in patch.get('feedback',[])}
            result=[item for item in result if item['plan_id'] not in prior]
    return result


def _production_scope(db, p, segments, focus):
    from .engine import project_engine_dir
    from . import paper_cut, production_script
    from .store import Conflict
    active = [s['position'] for s in segments if not s['paused']]
    paused = [s['position'] for s in segments if s['paused']]
    root = project_engine_dir(p)
    plan = None
    if p['api_seconds'] and segments and not p['script_impact_pending'] and not p['legacy']:
        try:
            _, marker = production_script.verify(db, root, p['script_id'])
            plan = paper_cut.bound(db, p, segments, marker)
        except (Conflict, OSError, ValueError):
            # Keep context available to diagnose a script / sync conflict.
            pass
    if plan and focus:
        from .av_media import read_json
        from .duration_plan import saved, take_list
        window = {s['id'] for s in focus}
        p['paper_cut'] = [s for s in plan['segments'] if s['id'] in window]
        settings = read_json(root/'project.json', optional=True)
        p['scene_direction'] = settings.get('scene_direction')
        if settings.get('studio_direction') == 1:
            from .scene_direction import reference_plan
            p['studio_direction'] = 1
            library = read_json(root/'assets.json', optional=True).get('items', [])
            p['reference_plan'] = reference_plan(plan['segments'], settings, library)
        p['scene_order'] = [dict(title=s['title'], direction=s['direction'])
                            for s in plan['segments'] if s.get('direction')]
        allocation = saved(db, p, segments, plan)
        if allocation:
            p['duration_plan'] = [s for s in allocation['segments'] if s['id'] in window]
        else:
            if settings.get('continuous_takes') == 1:
                existing = {r[0] for r in db.execute('SELECT DISTINCT segment_id FROM shots')}
                p['take_list'] = {s['id']: take_list(p, s) for s in p['paper_cut'] if s['id'] not in existing}
    incremental = plan and paused and not p['single_run']
    return dict(mode='incremental' if incremental else 'full', active_positions=active,
                paused_positions=paused, target=p['target'],
                neighbors=[s['id'] for s in focus if s['id'] != p['target']],
                paper_ready=bool(plan), creative_ready=paper_cut.creative_ready(db, root, p['script_id']),
                plan_registered=bool(db.execute("""SELECT 1 FROM events WHERE kind='production_plan'
                    AND state='completed' AND json_extract(payload,'$.script_id')=? LIMIT 1""",
                    (p['script_id'],)).fetchone()))


def read(store, project_id, segment_id=None):
    path = store.path_for(project_id)
    with store.connect(path) as db:
        db.execute('BEGIN')
        p = dict(db.execute('SELECT * FROM project').fetchone())
        from .settings import apply_next_video
        apply_next_video(db,p)
        p.pop('budget',None)
        p.update(path=str(path), automation_enabled=os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1',
                 single_run=single_run_status(db), allowed_actions=board_read.allowed_actions(db,p))
        from .parallel import status
        p['parallel'] = status(db,path,p)
        history = project_detail.source_history(db,p)
        project_detail.add_impact(store,db,path,p)
        segments = [dict(s) for s in db.execute('SELECT * FROM segments ORDER BY position,id')]
        if not segment_id:
            from .segment_control import default_target
            target = default_target(segments)
            segment_id = target['id'] if target else next((s['id'] for s in segments if not s['paused']), None)
        index = next((i for i,s in enumerate(segments) if s['id']==segment_id),None)
        if segment_id and index is None:
            raise FileNotFoundError('当前项目未找到该段落')
        focus = segments[max(index-1,0):index+2] if index is not None else []
        p.update(target=segment_id, segments=focus, scripts={}, segment_scripts=store.current_segment_scripts(db,focus,with_chapters=True),
                 shots=[], jobs=[], assets=[], reviews=[], events=[], visual_requests=[],visual_observations=[])
        if p['script_impact_pending'] or not focus:
            p['segment_versions']={s['id']:s['version'] for s in segments}
            base=(p['script_impact'] or {}).get('base_script')
            p['scripts']=dict(db.execute('SELECT id,content FROM scripts WHERE id IN (?,?)',(base,p['script_id'])))
        p['production_scope'] = _production_scope(db, p, segments, focus)
        for segment in focus:
            sid=segment['id']
            p['shots'].extend(dict(s) for s in db.execute(
                'SELECT * FROM shots WHERE segment_id=? ORDER BY position,id',(sid,)))
        if segment_id:
            target=segments[index]
            if p['parallel']['phase']=='parallel' or p['parallel']['edges']:
                from .parallel_context import context
                try:
                    p['shared_context'] = context(db,path,p,segment_id)
                except (ValueError,OSError) as exc:
                    p['parallel']['reason'] = str(exc)
            p['visual_index']=_visual_index(db,p,target)
            if target['stage'] in ('分镜','首帧','视频','剪辑'):
                from .rehearsal import segment as rehearse
                p['rehearsal']=rehearse(p,target)
            params=(segment_id,target['script_id'],target['version'])
            p['reviews']=[dict(r) for r in db.execute("""SELECT id,shot_id,stage,verdict,evidence,engine_hash
                FROM reviews WHERE rowid IN (SELECT MAX(rowid) FROM reviews
                WHERE segment_id=? AND script_id=? AND segment_version=? GROUP BY shot_id,stage)
                ORDER BY rowid""",params)]
            for review in p['reviews']:
                binding = review.pop('engine_hash')
                if review['stage'] == '分镜' and review['verdict'] == 'pass':
                    try:
                        current = store.storyboard_hash(db, path, p, segment_id, review['shot_id'], required=True)
                        review['binding_current'] = bool(binding and binding == current)
                    except (ValueError, OSError):
                        review['binding_current'] = False
            p['assets']=[dict(a) for a in db.execute("""SELECT id,kind,shot_id,state,path,review
                FROM assets WHERE rowid IN (SELECT MAX(rowid) FROM assets WHERE segment_id=?
                AND script_id=? AND COALESCE(effective_version,segment_version)=?
                AND state IN ('candidate','selected') GROUP BY kind,shot_id,state) ORDER BY rowid""",params)]
            if target['stage']=='视频':
                p['frame_handoff']=_frame_handoff(db,p,target)
            p['jobs']=[dict(j) for j in db.execute("""SELECT id,kind,shot_id,state,acceptance,segment_version
                FROM jobs WHERE segment_id=? AND kind IN ('video','video_retake') AND
                (state IN ('queued','submitting','submitted','running','unknown') OR rowid IN
                (SELECT MAX(rowid) FROM jobs WHERE segment_id=? AND kind IN ('video','video_retake')
                GROUP BY shot_id)) ORDER BY rowid DESC""",(segment_id,segment_id))]
        p['preview']=next((dict(r) for r in db.execute("""SELECT id,issues,review FROM assets
            WHERE kind='preview' AND script_id=? AND state IN ('candidate','selected')
            ORDER BY rowid DESC LIMIT 1""",(p['script_id'],))),None)
    project_detail.complete(p,path,history)
    for name in ('path','visual_requests','visual_observations','events'):
        p.pop(name,None)
    return p
