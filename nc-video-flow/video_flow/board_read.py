"""Read-only projections shared by the local board, CLI and status document."""
import hashlib
import json
import os
import re
from functools import lru_cache

from . import run_control


def allowed_actions(db, project):
    """Called under the caller's read snapshot or transaction, including rollback."""
    reason = ''
    if run_control.terminal(db):
        reason = '单次执行已结束，无法回退。当前预览和素材已保留。'
    elif project['legacy']:
        reason = '旧项目尚未完成接入核对，暂不能回退制作'
    return {'rollback': not reason, 'rollback_reason': reason}


def upgrade_media(db):
    """Only infer old normal transitions with the exact expected stage distance.

    Earlier releases marked all invalidations needs_review and late arrivals
    historical. Never re-activate those rows, or infer from an older ID alone.
    """
    db.execute("""UPDATE assets AS a SET effective_version=(
                  SELECT version FROM segments s WHERE s.id=a.segment_id)
                WHERE a.state IN ('candidate','selected') AND a.segment_version>0 AND EXISTS (
                   SELECT 1 FROM segments s WHERE s.id=a.segment_id AND s.script_id=a.script_id
                   AND s.version-a.segment_version=CASE
                     WHEN a.kind='image' AND s.stage='视频' THEN 1
                     WHEN a.kind='image' AND s.stage='剪辑' THEN 2
                     WHEN a.kind='image' AND s.stage='完成' THEN 3
                     WHEN a.kind='video' AND s.stage='剪辑' THEN 1
                     WHEN a.kind='video' AND s.stage='完成' THEN 2 END)""")


def carry_media(db, segment):
    """Only normal stage progression may carry a valid source to the next revision."""
    db.execute("""UPDATE assets SET effective_version=? WHERE segment_id=? AND script_id=?
                AND COALESCE(effective_version,segment_version)=? AND state IN ('candidate','selected')
                AND kind IN ('image','video')""",
               (segment['version'] + 1, segment['id'], segment['script_id'], segment['version']))


def media_rows(db):
    # Keep the same file set and order as project_detail.load, including
    # imported fragments. Otherwise every poll sees a different revision.
    return [dict(row) for row in db.execute("""SELECT id,segment_id,shot_id,kind,path,script_id,
                segment_version,effective_version,state,created FROM assets ORDER BY rowid DESC""")]


def annotate_media(db, path, project, segments, assets, shots):
    """Keep source versions immutable. Usability is not a quality verdict."""
    from .store import asset_file_present
    by_id = {s['id']: s for s in segments}
    groups = {sid: {key:set() for key in ('image','video','registered','reviewed','passed')} for sid in by_id}
    for segment in segments:
        segment['media'] = dict(shots=0, images=0, videos=0, missing=0, unknown=0, latest=None)
    shot_segments = {row['id']: row['segment_id'] for row in shots}
    for sid in shot_segments.values():
        if sid in by_id:
            by_id[sid]['media']['shots'] += 1
    observed = {}
    root = path.resolve()
    # A replacement binding may have the same source version as the old one.
    # The latest completed binding is authoritative for that shot and source.
    bindings, receipts = {}, {}
    sources = {}
    for row in db.execute("""SELECT a.id,a.shot_id,a.script_id,a.segment_version,sh.engine_id,
                  json_extract(e.payload,'$.engine_asset_id') AS engine_asset_id,
                  json_extract(e.payload,'$.asset_sha256') AS asset_sha256,
                  json_extract(e.payload,'$.plan_id') AS plan_id,
                  json_extract(e.payload,'$.candidate_id') AS candidate_id
                FROM events e JOIN assets a ON a.id=CASE WHEN json_valid(e.payload)
                  THEN json_extract(e.payload,'$.asset_record_id') END
                JOIN shots sh ON sh.id=a.shot_id
                WHERE e.kind='art_bind' AND e.state='completed' AND a.kind='image'
                ORDER BY e.rowid DESC"""):
        bindings.setdefault((row['shot_id'], row['script_id'], row['segment_version']), row['id'])
        receipts.setdefault(row['id'],row)
        if isinstance(row['plan_id'], str) and isinstance(row['candidate_id'], str):
            sources[row['id']] = (row['plan_id'], row['candidate_id'])
    reviews = {}
    if receipts:
        for row in db.execute("""SELECT r.shot_id,r.script_id,r.segment_version,r.verdict,
                        CASE WHEN json_valid(e.payload) THEN json_extract(e.payload,'$.image_sha256') END AS image_sha256
                    FROM reviews r LEFT JOIN events e ON e.kind='review_visual_evidence' AND e.state='recorded'
                        AND CASE WHEN json_valid(e.payload) THEN json_extract(e.payload,'$.review_id') END=r.id
                    WHERE r.stage='首帧' AND r.shot_id IS NOT NULL ORDER BY r.rowid DESC,e.rowid DESC"""):
            reviews.setdefault((row['shot_id'],row['script_id'],row['segment_version']),row)
    frames = _bound_paths(path,project) if any(r['engine_asset_id'] for r in receipts.values()) else {}
    for asset in assets:
        relative = asset['path']
        if relative not in observed:
            asset_file_present(root,relative,observed=observed)
        available = asset['file_present'] = observed[relative][0]
        sid, kind = asset['segment_id'], asset['kind']
        if kind == 'preview' and available:
            movie = path / relative
            sidecar = str(movie.with_suffix('.json').relative_to(path))
            asset_file_present(root,sidecar,observed=observed)
            pair = observed[relative][1], observed[sidecar][1]
            asset['file_revision'] = hashlib.sha256(repr(pair).encode()).hexdigest()[:16]
        segment = by_id.get(sid)
        if not segment or kind not in ('image', 'video'):
            continue
        source = asset['segment_version']
        effective = asset.get('effective_version')
        shot = asset['shot_id']
        reason = ''
        if not project['legacy']:
            if asset['state'] not in ('candidate', 'selected'):
                reason = '素材待重新核对' if asset['state'] == 'needs_review' else '历史素材'
            elif asset['script_id'] != segment['script_id']:
                reason = '所属段落的剧本已变化'
            elif (effective if effective is not None else source) != segment['version']:
                reason = '段落内容已变化'
            elif kind == 'image' and bindings.get((shot, asset['script_id'], source), asset['id']) != asset['id']:
                reason = '已改用其他首帧'
        current = asset['current'] = not reason
        if kind == 'image':
            receipt=receipts.get(asset['id'])
            # A read-only legacy import records the engine's historical
            # association directly. Migration moves these to needs_review.
            bound=bool(receipt or (project['legacy'] and asset['state']=='原有绑定'))
            if receipt and receipt['engine_asset_id']:
                bound=(receipt['engine_id'],receipt['engine_asset_id'],relative) in frames
            asset['bound']=current and bound
            if current and not bound:
                reason='已登记，首帧绑定待核对' if receipt else '仅已登记，尚未绑定首帧'
        asset['usable'] = current and available is True and asset.get('bound',True)
        asset['current_reason'] = reason or ('文件缺失' if available is False else
                                             '文件状态待核实' if available is None else
                                             '沿用上一阶段素材' if source != segment['version'] else '当前素材')
        if not current:
            continue
        if asset['id'] in sources:
            asset['plan_id'], asset['candidate_id'] = sources[asset['id']]
        media = segment['media']
        if available is not True:
            media['missing' if available is False else 'unknown'] += 1
            continue
        if kind=='image' and shot_segments.get(shot)==sid:
            groups[sid]['registered'].add(shot)
            if not asset['bound']:continue
            review=reviews.get((shot,asset['script_id'],source))
            if (review and review['verdict'] in ('pass','fail') and receipt and receipt['asset_sha256']
                    and review['image_sha256']==receipt['asset_sha256']):
                groups[sid]['reviewed'].add(shot)
                if review['verdict']=='pass':groups[sid]['passed'].add(shot)
        if not asset['usable']:continue
        if media['latest'] is None:
            media['latest'] = {key: asset[key] for key in ('id','kind','shot_id','segment_version','created')}
        if shot_segments.get(shot) == sid:
            groups[sid][kind].add(shot)
    for sid, kinds in groups.items():
        media=by_id[sid]['media']
        media.update(images=len(kinds['image']), videos=len(kinds['video']),
                     registered_images=len(kinds['registered']),reviewed_images=len(kinds['reviewed']),
                     passed_images=len(kinds['passed']))
        # Projection only. Never infer paid readiness from a count or hash
        # every image on the polling path. Dispatch owns the exact gates.
        media['generation_check']=('旧项目只读，历史绑定待核对' if project['legacy'] else
            '尚无镜头' if not media['shots'] else
            '生成前需绑定首帧' if media['images']<media['shots'] else
            '生成前需复核首帧' if media['passed_images']<media['shots'] else
            '首帧有通过记录，提交前仍需核验')

    return observed


def _bound_paths(path,project):
    from .engine import project_engine_dir
    try:
        root=project_engine_dir({**dict(project),'path':str(path)})
        board=root/'shots.json'
        return _frame_paths(board,root.relative_to(path.resolve()),_stamp(board))
    except (OSError,ValueError,RuntimeError):
        return set()


@lru_cache(maxsize=16)
def _frame_paths(board,prefix,stamp):
    if not isinstance(stamp,tuple):return set()
    try:
        shots=json.loads(board.read_text(encoding='utf-8'))['shots']
        return {(s['id'],ref,str(prefix/s['first_frame'])) for s in shots if s.get('first_frame')
                and isinstance(s.get('art_refs'),list) for ref in s['art_refs']}
    except (OSError,ValueError,TypeError,AttributeError,KeyError,RecursionError):
        return set()


def mark_bound_candidates(assets, candidates):
    # An unbound candidate remains tied to the plan version. Only the actual
    # selected asset carries its matching candidate into a downstream stage.
    bound = {(a['shot_id'],a['plan_id'],a['candidate_id']) for a in assets
             if a.get('bound') and a.get('plan_id') and a.get('candidate_id')}
    for candidate in candidates:
        candidate['current_binding'] = (candidate['shot_id'],candidate['plan_id'],candidate['candidate_id']) in bound


def _stamp(file):
    try:
        if file.is_symlink():
            return 'link'
        st = file.stat()
        return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    except FileNotFoundError:
        return 'missing'
    except (OSError, ValueError):
        return 'unavailable'


@lru_cache(maxsize=16)
def _candidate_paths(library, stamp):
    """An unbound candidate can disappear without any change to the library."""
    if not isinstance(stamp, tuple):
        return ()
    try:
        data = json.loads(library.read_bytes())
        return tuple(dict.fromkeys(c['file'] for item in data['items'] if isinstance(item, dict)
                                    and isinstance(item.get('candidates'), list) for c in item['candidates']
                                    if isinstance(c, dict) and c.get('flow_plan_id')
                                    and isinstance(c.get('file'), str) and c['file']))
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return ()


def _file_state(path, project, observed):
    """Only the current response shares paths. External replacements are observed on the next poll."""
    from .engine import project_engine_dir
    from .store import asset_file_present
    stamps = {}
    try:
        root = project_engine_dir({**project, 'path': str(path)})
        for name in ('project.json','shots.json','script.md','assets.json','creative.json',
                     'reviews.json','tasks.json','workflow.json','provider.json','history.json'):
            stamps[root/name] = _stamp(root/name)
        for name in _candidate_paths(root/'assets.json', stamps[root/'assets.json']):
            relative = str(root.relative_to(path)/name)
            asset_file_present(path,relative,observed=observed)
        workflow = root/'workflow.json'
        if stamps[workflow] == 'missing':
            held = False
        elif isinstance(stamps[workflow], tuple):
            held = bool(json.loads(workflow.read_bytes()).get('hold'))
        else:
            held = True
    except (OSError, ValueError, RuntimeError, AttributeError, RecursionError):
        held = True
    return held, hashlib.sha256(repr((observed,stamps)).encode()).hexdigest()


def _waiting(db, project, active, held, single):
    if single and single['terminal']:
        return single['terminal']['reason'] or '单次执行已结束'
    if project['legacy']:
        return '旧项目待核对'
    if project['state'] == '讨论':
        return '等待剧本定稿'
    if project['paused']:
        return '项目已暂停'
    if held:
        return '引擎停止标记生效或待核实'
    if any(j['state']=='unknown' for j in active):
        return '有任务结果待核实'
    visual=db.execute("""SELECT e.id,e.state,s.position FROM events e
        LEFT JOIN segments s ON s.id=json_extract(e.payload,'$.request.segment_id')
        WHERE e.kind='visual_request' AND e.state IN ('unknown','running') AND json_valid(e.payload)
        AND ((json_extract(e.payload,'$.request.scope')='reference' AND json_extract(e.payload,'$.request.script_id')=?)
         OR (s.version=json_extract(e.payload,'$.request.version') AND s.script_id=json_extract(e.payload,'$.request.script_id')))
        ORDER BY e.state='unknown' DESC,e.rowid DESC LIMIT 1""",(project['script_id'],)).fetchone()
    if visual:
        where='第 '+str(visual['position'])+' 段' if visual['position'] else '参考图'
        return where+' · 图片观察'+('结果待核实' if visual['state']=='unknown' else '进行中')+' · '+visual['id'][-8:]
    from .segment_control import all_paused, any_paused
    if all_paused(db):
        return '所有段落已暂停，已提交的任务仍会收回'
    if active:
        return ''
    if any_paused(db) and not db.execute("SELECT 1 FROM segments WHERE paused=0 AND stage NOT IN ('剪辑','完成')").fetchone():
        return '已选段落制作结束，可勾选剪片。继续其余段落后再合剪全片'
    event = db.execute("""SELECT kind,state,CASE WHEN json_valid(payload) THEN json_extract(payload,'$.dispatch') END AS dispatch FROM events WHERE kind IN
        ('script_confirmed','local_continuation','script_impact_pending','script_sync_pending',
         'rollback_requested','video_result','preview_failed')
        AND state IN ('pending','sending','accepted','queued_local','delivery_unknown','delivery_rejected','conflict')
        ORDER BY rowid DESC LIMIT 1""").fetchone()
    if project['state']=='预览完成' and not event:
        return '预览已生成，质量待核对'
    if not event and db.execute("SELECT 1 FROM segments WHERE status='blocked' AND paused=0").fetchone():
        return '有段落受阻，请查看卡片中的原因'
    if not project['automation_enabled']:
        return '自动制作未开启'
    if not event:
        return ''
    if event['state'] in ('delivery_unknown','delivery_rejected','conflict'):
        return '交接或续作记录待核对'
    if event['kind'] == 'script_confirmed':
        return '等待本机领取剧本' if single or event['dispatch']=='local' or event['state']=='queued_local' else '等待 Bot 交接'
    return {'script_impact_pending':'等待新版剧本影响分析','script_sync_pending':'等待剧本同步',
            'rollback_requested':'等待处理回退意见',
            'video_result':'等待复核视频结果','preview_failed':'等待排查预览失败'}.get(event['kind'],'等待 Codex 续作')


def current_review(db, path, project, assets):
    """Only attach a matching, already saved report to the visible current preview."""
    preview = next((a for a in assets if a['kind']=='preview' and a['state'] in ('candidate','selected')
                    and a['script_id']==project['script_id']), None)
    if not preview or preview['file_present'] is not True:
        return None
    from . import av_review
    from .engine import project_engine_dir
    try:
        root = project_engine_dir({**project,'path':str(path)})
        movie = path / preview['path']
        if movie.is_symlink() or not movie.resolve().is_relative_to(path):
            return None
        row = db.execute("SELECT payload FROM events WHERE id=? AND kind='preview_manifest'",
                         ('manifest-' + preview['id'],)).fetchone()
        expected = manifest = None
        if row:
            record = json.loads(row['payload'])
            expected, manifest = record['output_sha256'], record['manifest_sha256']
            if not all(isinstance(s, str) and re.fullmatch('[0-9a-f]{64}',s) for s in (expected, manifest)):
                return None
        summary = av_review.saved_summary(root, movie, expected_sha256=expected, expected_manifest=manifest)
        if summary and (not expected or summary.get('video_sha256') == expected):
            return {**summary, 'asset_id': preview['id']}
    except (OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError):
        # Missing, obsolete or unreadable evidence must never block a status read.
        return None
    return None


def paper_cut_summary(db, project, segments, *, include_shots=False):
    """Only describe a timed paper edit while it still matches the board."""
    if not project.get('api_seconds') or not project.get('script_id') or not segments:
        return None
    from .paper_cut import current, matches
    plan = current(db, project['script_id'])
    if not matches(plan, project, segments):
        return None
    groups = plan['segments']
    if include_shots:
        for segment, group in zip(segments, groups):
            segment['paper_shots'] = group['shots']
            if group.get('direction'):
                segment['direction'] = group['direction']
    return dict(script_id=project['script_id'], shot_count=sum(len(s['shots']) for s in groups))


def _frame_repairs(db, project, segments, active):
    """Show work on a failed frame without changing any verdict or scheduling state."""
    if project['paused'] or project['legacy'] or project['state']=='讨论':
        return
    for s in segments:
        if s['paused'] or s['stage'] != '首帧' or s['status'] != 'blocked':
            continue
        key = s['id'], s['script_id'], s['version']
        reviews = db.execute("""SELECT shot_id,verdict,created FROM reviews WHERE rowid IN
            (SELECT MAX(rowid) FROM reviews WHERE segment_id=? AND script_id=? AND segment_version=?
             AND stage='首帧' GROUP BY shot_id) ORDER BY rowid DESC""", key).fetchall()
        failed = [r for r in reviews if r['verdict'] != 'pass']
        if not failed:
            continue
        ids = [r[0] for r in db.execute('SELECT id FROM shots WHERE segment_id=?', (s['id'],))]
        shot = failed[0]['shot_id'] or (ids[0] if len(ids)==1 else None)
        if (not shot or shot not in ids or any(r['shot_id'] not in (None,shot) for r in failed)
                or (len(ids)>1 and any(r['shot_id'] is None for r in failed))):
            continue
        work = [j for j in active if (j['segment_id'],j['script_id'],j['segment_version']) == key
                and (j['shot_id']==shot or (not j['shot_id'] and len(ids)==1))]
        if any(j['state']=='unknown' for j in work):
            continue
        kinds = {j['kind'] for j in work if j['state']=='running'}
        # A project-wide Codex job counts only if its actual handoff includes a
        # matching observation. A different shot or a retry of an old script cannot clear a warning.
        events = db.execute("""SELECT id,kind,state FROM (
            SELECT id,kind,state,rowid,CASE WHEN kind IN ('visual_request','art_import')
                THEN json_extract(payload,'$.request') ELSE payload END AS item
            FROM events WHERE kind IN ('visual_request','visual_observation','art_bind','art_import')
                AND json_valid(payload) AND julianday(created)>=julianday(?))
            WHERE json_valid(item) AND json_extract(item,'$.segment_id')=?
                AND json_extract(item,'$.script_id')=? AND json_extract(item,'$.version')=?
                AND json_extract(item,'$.shot_id')=? ORDER BY rowid DESC""",
            (failed[0]['created'], *key, shot)).fetchall()
        request = next((r for r in events if r['kind']=='visual_request'), None)
        if request and request['state']=='unknown':
            continue
        new_frame = any(r['kind'] in ('art_import','art_bind') and r['state']=='completed' for r in events)
        observation = next((r['id'] for r in events if r['kind']=='visual_observation'
                            and r['state']=='completed'), None)
        handoff = None
        if observation:
            handoff = db.execute("""SELECT e.state FROM events e WHERE e.kind='local_continuation'
                AND json_valid(e.payload) AND e.state IN ('pending','claimed','claimed_local')
                AND EXISTS (SELECT 1 FROM json_each(e.payload,'$.observation_ids') WHERE value=?)
                AND (e.state='pending' OR EXISTS (SELECT 1 FROM jobs j WHERE j.kind='codex'
                    AND j.state='running' AND (j.request_key='local:'||e.id
                    OR j.request_key LIKE 'local:'||e.id||':retry:%')))
                ORDER BY e.rowid DESC LIMIT 1""", (observation,)).fetchone()
        if ('review' in kinds or (request and request['state']=='running')
                or (handoff and handoff[0]!='pending')):
            label = '新候选图复审中' if new_frame else '正在复审'
        elif 'art' in kinds:
            label = '阻断问题修复中'
        elif handoff and new_frame and project['automation_enabled']:
            label = '等待新图复审'
        else:
            continue
        s.update(repair_status=label, repair_shot_id=shot)


def progress(db, path, project, snapshot_warning='', *, observed=None):
    """One snapshot, no script bodies, prompts, logs, request payloads or private paths."""
    from .service_identity import single_run_status
    project = dict(project)
    project['automation_enabled'] = os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION') == '1'
    segments = project.get('segments')
    assets = project.get('assets')
    if segments is None or assets is None or observed is None:
        segments = [dict(r) for r in db.execute("""SELECT id,position,stage,status,version,script_id,paused
                                               FROM segments ORDER BY position,id""")]
        assets = media_rows(db)
        observed = annotate_media(db, path, project, segments, assets, db.execute('SELECT id,segment_id FROM shots'))
    single = project['single_run'] if 'single_run' in project else single_run_status(db)
    info = {k: project[k] for k in ('id','version','script_id','state','paused','automation_enabled')}
    if project.get('api_seconds'):
        info.update(api_seconds=project['api_seconds'], duration=project['duration'], duration_mode=project.get('duration_mode','fixed'))
    info['single_run'] = single
    info['allowed_actions'] = allowed_actions(db, project)
    from .parallel import status as parallel_status
    info['segment_concurrency'] = project['segment_concurrency']
    info['parallel'] = project.get('parallel') or parallel_status(db,path,project)
    info['event_seq'] = db.execute('SELECT COALESCE(MAX(rowid),0) FROM events').fetchone()[0]
    active = [dict(j) for j in db.execute("""SELECT id,kind,state,segment_id,segment_version,script_id,shot_id,updated
               FROM jobs WHERE state IN ('queued','submitting','submitted','running','unknown')
               ORDER BY rowid DESC""")]
    held, files = _file_state(path, project, observed)
    if not held and not (single and single.get('terminal')):
        _frame_repairs(db, project, segments, active)
    info['waiting'] = _waiting(db, project, active, held, single)
    info['jobs'] = active
    info['segments'] = [{k: s[k] for k in ('id','position','stage','status','version','script_id','media','paused',
                                            'repair_status','repair_shot_id') if k in s} for s in segments]
    info['latest'] = next(({k:a[k] for k in ('id','kind','segment_id','shot_id','created','segment_version')}
                           for a in assets if a.get('usable') or
                           (a['kind']=='preview' and a['state'] in ('candidate','selected')
                            and a['script_id']==project['script_id'] and a['file_present'] is True)), None)
    review = project['av_review'] if 'av_review' in project else current_review(db, path, project, assets)
    info['av_review'] = ({k: review.get(k) for k in ('asset_id','issues','failed','unverified')} if review else None)
    if review:
        info['av_review']['revision'] = hashlib.sha256(json.dumps(review, sort_keys=True).encode()).hexdigest()
    release = project['release_review'] if 'release_review' in project else release_review(db,project,assets,review)
    info['release_review'] = release
    if release and info['waiting']=='预览已生成，质量待核对':
        info['waiting'] = release['cut_label']+' · '+release['label']
    info['revision'] = hashlib.sha256(json.dumps([info, files, snapshot_warning],
                                                 sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return info


def catalog_release(db, path, project):
    """Catalog and status Markdown need only the current preview, not all media."""
    from .store import asset_file_present
    row = db.execute("""SELECT * FROM assets WHERE kind='preview' AND state IN ('candidate','selected')
                        AND script_id=? ORDER BY rowid DESC LIMIT 1""",(project['script_id'],)).fetchone()
    if not row:
        return None
    preview = dict(row, file_present=asset_file_present(path, row['path']))
    return release_review(db, project, [preview], current_review(db,path,project,[preview]))


def _record(payload):
    try:
        value = json.loads(payload)
        return value if isinstance(value,dict) else {}
    except (TypeError,ValueError,RecursionError):
        return {}


def _source_reviews(db, clips):
    """Use captured digests and download receipts. Never rehash films while polling."""
    shots = {r['engine_id']:r for r in db.execute("""SELECT h.engine_id,h.id,s.id AS sid,s.position,
            s.script_id,s.version FROM shots h JOIN segments s ON s.id=h.segment_id
            ORDER BY s.position,h.position,h.id""")}
    active = {r['id']:r for r in db.execute("""SELECT * FROM assets WHERE kind='video'
              AND state IN ('candidate','selected') ORDER BY id""")}
    downloads, links = {}, {}
    for row in db.execute("""SELECT kind,payload FROM events WHERE state='recorded'
             AND kind IN ('review_video_samples','video_download_verified') ORDER BY rowid DESC"""):
        rec = _record(row['payload'])
        key = rec.get('review_id' if row['kind']=='review_video_samples' else 'asset_id')
        if isinstance(key,str):
            (links if row['kind']=='review_video_samples' else downloads).setdefault(key,rec)
    takes, groups = {}, {}
    for aid,a in active.items():
        r = downloads.get(aid,{})
        group = groups.setdefault((a['shot_id'],a['script_id'],a['segment_version']),[])
        group.append((aid,a['path'],None))
        if (r.get('shot_key'),r.get('segment_id'),r.get('segment_version'),r.get('script_id'),r.get('path')) != (
                a['shot_id'],a['segment_id'],a['segment_version'],a['script_id'],a['path']):
            continue
        if not isinstance(r.get('engine_take'),str) or not re.fullmatch('[a-f0-9]{64}',str(r.get('sha256',''))):
            continue
        group[-1] = (aid,a['path'],r['sha256'])
        takes[(a['shot_id'],r['engine_take'],r['sha256'])] = a
    latest = {}
    for row in db.execute("""SELECT id,segment_id,shot_id,script_id,segment_version,verdict,engine_hash
                              FROM reviews WHERE stage='视频' ORDER BY rowid DESC"""):
        latest.setdefault((row['segment_id'],row['script_id'],row['segment_version'],row['shot_id']),row)
    failed, pending, segments = [], [], {}
    order = [c.get('shot') for c in clips]
    if list(shots) != order:
        pending.append('镜头顺序或范围')
    for clip in clips:
        name = clip.get('shot')
        shot = shots.get(name)
        if not shot:
            pending.append('镜号')
            continue
        if clip.get('placeholder') or clip.get('placeholder_kind') or clip.get('padding'):
            failed.append(name+' 含占位或补帧')
            continue
        if clip.get('risks') or clip.get('issues'):
            pending.append(name+' 剪辑风险')
        take, digest = clip.get('take'),clip.get('source_sha256')
        a = takes.get((shot['id'],take,digest))
        if (not a or a['script_id']!=shot['script_id'] or a['segment_id']!=shot['sid']
                or (a['effective_version'] or a['segment_version'])!=shot['version']):
            pending.append(name+' 原片版本')
            continue
        scope = (shot['sid'],shot['script_id'],a['segment_version'])
        segments[scope] = shot['position']
        review = latest.get((*scope,shot['id']))
        link = links.get(review['id']) if review else None
        entries = groups[(shot['id'],scope[1],scope[2])]
        if link and (link.get('video_take_id'),link.get('video_sha256'))!=(take,digest):
            pending.append(name+' 审片版本')
        elif not link and len(entries)>1 and review and review['verdict']=='fail':
            pending.append(name+' 未指明失败的候选')
        elif not review or review['verdict']!='pass':
            (failed if review and review['verdict']=='fail' else pending).append(name)
        else:
            # A shot pass binds the entire set of current candidates, not just the last one.
            expected = 'video-v1:'+hashlib.sha256(json.dumps(entries,ensure_ascii=False).encode()).hexdigest()
            if not all(x[2] for x in entries) or expected!=review['engine_hash']:
                pending.append(name+' 审片依据')
    for scope,position in segments.items():
        row = latest.get((*scope,None))
        if not row or row['verdict']!='pass':
            (failed if row and row['verdict']=='fail' else pending).append(f'第 {position} 段整段')
    return failed,pending


def release_review(db,project,assets,av):
    """A rendering milestone or even complete evidence is never release approval."""
    preview = next((a for a in assets if a['kind']=='preview' and a['state'] in ('candidate','selected')
                    and a['script_id']==project['script_id']),None)
    if not preview:
        return None
    aid = preview['id']
    row = db.execute("""SELECT payload FROM events WHERE id=? AND kind='preview_manifest'
                        AND state='recorded'""",('manifest-'+aid,)).fetchone()
    manifest = _record(row[0]) if row else {}
    clips = manifest.get('clips')
    bound = (manifest.get('verified') is True and manifest.get('asset_id')==aid
             and manifest.get('path')==preview['path'] and manifest.get('script_id')==project['script_id']
             and all(re.fullmatch('[0-9a-f]{64}',str(manifest.get(k,''))) for k in ('manifest_sha256','output_sha256'))
             and isinstance(clips,list) and bool(clips) and all(isinstance(c,dict) for c in clips))
    mode = 'source_decisions' if bound and manifest.get('cut_mode')=='source_decisions' else 'rough'
    failed,pending = [],[]
    if bound:
        try:
            failed,pending = _source_reviews(db,clips)
        except (ValueError,TypeError,KeyError,AttributeError):
            pending.append('原片版本与审查记录')
    else:
        pending.append('当前剪辑清单')
    if preview.get('file_present') is not True:
        pending.append('预览文件')
    if (not av or av.get('asset_id')!=aid or not av.get('video_sha256')
            or av['video_sha256']!=manifest.get('output_sha256')):
        pending.append('完整画面、对白与声音')
    else:
        if av.get('failed') or any(f.get('level')=='blocker' for f in av.get('findings',[])):
            failed.append('视听审查')
        if (not bound or av.get('shots')!=len(clips) or av.get('cuts')!=len(clips)-1
                or av.get('unverified')!=0 or av.get('failed') is None):
            pending.append('视听检查范围')
    questions={}
    if bound:
        for rev in db.execute("""SELECT r.id,r.verdict,s.position FROM events e JOIN reviews r
             ON e.id='cut-finding-'||r.id JOIN segments s ON s.id=r.segment_id
             WHERE e.kind='cut_finding' AND r.stage='剪辑' AND r.segment_version=s.version
             AND r.script_id=s.script_id AND json_valid(e.payload)
             AND json_extract(e.payload,'$.preview_asset_id')=? AND json_extract(e.payload,'$.output_sha256')=?
             ORDER BY e.rowid""",
             (aid,manifest['output_sha256'])):
            label=f"第 {rev['position']} 段剪辑"
            if rev['verdict']=='uninspected':
                questions['cut:'+rev['id']]=dict(label=label,at=None,evidence='')
            elif label not in failed:
                failed.append(label)
    viewer=None
    if bound and manifest.get('film_review')==1 and preview.get('file_present') is True:
        from .film_review import read
        viewer=read(db,manifest)
        if viewer['state']!='observed':
            pending.append('独立试看')
        else:
            from .screening import DIMENSIONS
            for item in viewer['dimensions']:
                item['label']=DIMENSIONS[item['key']]
                if item['blocker']:
                    # Silent samples can require a closer look, never decide the cut.
                    questions['screening:'+item['key']]=dict(label='首看疑点待复核 · '+item['label'],
                                                            at=item['at'],evidence='')
    if mode=='rough':
        questions['rough']=dict(label='按原片复核剪点',at=None,evidence='')
    check=None
    if bound and not failed and preview.get('file_present') is True and (
            manifest.get('film_review')!=1 or viewer and viewer['state']=='observed'):
        from .cut_recheck import current
        check=current(db,manifest,av,questions,viewer)
    retained=check and check['retained']
    if not retained:
        for q in questions.values():
            if q['label'] not in failed and q['label'] not in pending:
                pending.append(q['label'])
    state = 'failed' if failed else 'unverified' if pending else 'awaiting_acceptance'
    label = {'failed':'审查未通过','unverified':'待视听核验','awaiting_acceptance':'待成片验收'}[state]
    duration = manifest.get('timeline_duration')
    timed = (project.get('api_seconds') and bound and preview.get('file_present') is True
             and type(duration) in (int, float) and 0 < duration < float('inf'))
    return dict(asset_id=aid,state=state,label=label,cut_mode=mode,
                cut_label='实片复核 · 保留原剪' if retained else '按原片剪辑' if mode=='source_decisions' else '粗剪预览',
                **({'timeline_duration':duration} if timed else {}),
                **({'cut_check':check} if check else {}),
                failed=failed,pending=pending,**({'screening':viewer} if viewer else {}))
