"""Reconcile new output, bindings and attested reviews from this job."""
import json
import re


ASSET_STAGE = {'image':'首帧', 'reference':'首帧', 'video':'视频', 'preview':'剪辑',
               'audio':'剪辑', 'subtitle':'剪辑'}
EVENT_STAGE = {'creative_write':'剧本', 'storyboard_write':'分镜', 'production_plan':'分镜',
               'art_import':'首帧','art_bind':'首帧'}
ENGINE_STAGE = {'script':'剧本', 'director':'分镜', 'art':'首帧', 'preflight':'视频'}
ALIASES = {'美术':'首帧', '参考图':'首帧', '预览':'剪辑', '导演':'分镜'}
TABLES = ('assets','reviews','events')


def baseline(db):
    """Use transaction-local high water marks; timestamps have only second precision."""
    return {name: db.execute('SELECT coalesce(max(rowid),0) FROM '+name).fetchone()[0] for name in TABLES}


def _new(row, table, spec):
    # Old, already launched supervisors have no marks. Keep their original
    # receipt protocol; a service restart must not launch another supervisor.
    marks = spec.get('evidence_start')
    return marks is None or row['evidence_row'] > marks[table]


def active_owner(db, project, requested=None, segment_id=None):
    """Bind legacy calls only when there is exactly one live, versioned launch."""
    from .store import Conflict
    from .run_control import run_id
    rows = db.execute("""SELECT j.id,j.request_key,j.segment_id,e.payload FROM jobs j JOIN events e ON e.id='launch-'||j.id
        WHERE j.kind='codex' AND j.state='running' AND j.script_id=?
        AND e.kind='codex_launch' AND e.state='recorded'""",(project['script_id'],)).fetchall()
    if requested is not None:
        rows = [r for r in rows if r['id']==requested]
    if len(rows)==1:
        row=rows[0]
        if (row['request_key'] or '').startswith('local:parallel-'):
            if requested is None or row['segment_id'] != segment_id:
                raise Conflict('并行任务必须显式指定本段和本次任务')
        launch=json.loads(row['payload'])
        if (requested is None or requested==row['id']) and (
                launch.get('job_id'),launch.get('script_id'),launch.get('run_id'))==(
                row['id'],project['script_id'],run_id(db,project['script_id'])):
            return row['id']
    if requested is not None:
        raise Conflict('审查或推进的 Codex 任务不在当前运行范围内')
    return None


def record_advance(store,db,project,segment,stage,owner,review,shots):
    """Only the service commits this receipt, after every advance gate succeeded."""
    version=segment['version']+1
    data=dict(id=f"advance-{segment['id']}-v{version}",job_id=owner,
              script_id=project['script_id'],segment_script_id=segment['script_id'],
              segment_id=segment['id'],from_stage=segment['stage'],from_version=segment['version'],
              stage=stage,version=version,review_ids=([review['id']] if review else [])+
              [item['id'] for item in shots.values()])
    if segment['stage']=='首帧' and stage=='视频' and not review and shots:
        data['frame_scope']='shots'
    store.event(db,'stage_advanced',data,'completed',data['id'])
    return data


def _advance(db,spec,project,receipt,stage):
    """An exact, one-step bridge. Never treat an arbitrary v-1 row as current."""
    from .store import STAGES
    sid,version=receipt['segment_id'],receipt['segment_version']
    if not sid or not version or version<2 or not spec.get('evidence_start'):
        return None
    row=db.execute("""SELECT e.rowid AS evidence_row,e.payload,s.stage,s.script_id
        FROM events e JOIN segments s ON s.id=? AND s.version=?
        WHERE e.id=? AND e.kind='stage_advanced' AND e.state='completed'""",
        (sid,version,f'advance-{sid}-v{version}')).fetchone()
    if not row or not _new(row,'events',spec):
        return None
    data=json.loads(row['payload'])
    if ((data['job_id'],data['script_id'],data['segment_id'],data['segment_script_id'],
         data['from_stage'],data['from_version'],data['stage'],data['version'])==
        (spec['job_id'],project['script_id'],sid,row['script_id'],stage,version-1,row['stage'],version)
        and stage in STAGES and STAGES.index(stage)+1==STAGES.index(row['stage'])):
        return data
    return None


def art_definition(row):
    return row['kind']=='creative_write' and json.loads(row['payload']).get('target')=='assets.json'


def event_current(db, row, stage, segment_id, project):
    info = json.loads(row['payload'])
    info = info.get('request',info)
    expected = ENGINE_STAGE.get(info.get('stage')) if row['kind']=='engine_review' else EVENT_STAGE.get(row['kind'])
    if art_definition(row):
        expected='首帧'
    if not expected or stage != expected:
        return False
    sid = info.get('segment_id')
    if segment_id and segment_id != sid:
        return False
    if not sid:
        return info.get('script_id') == project['script_id']
    segment = db.execute('SELECT version,script_id FROM segments WHERE id=?',(sid,)).fetchone()
    if not segment:
        return False
    origin = info.get('segment_script_id') or info.get('script_id')
    if info.get('segment_script_id') and info.get('script_id') != project['script_id']:
        return False
    return (info.get('version'),origin) == (segment['version'],segment['script_id'])


def group_advances(db, spec, project, receipt, stage):
    """Only a coordinator can report several individually verified advances together."""
    from .scheduler import _origin
    ids = [eid for eid in receipt['evidence_ids'] if eid.startswith('advance-')]
    if len(set(ids)) < 2:
        return set()
    job = db.execute("SELECT * FROM jobs WHERE id=? AND kind='codex'", (spec['job_id'],)).fetchone()
    if not job or job['segment_id'] or (job['request_key'] or '').startswith('local:parallel-'):
        return set()
    origin = _origin(db,job)
    if (origin.get('action') not in ('continue_ready','parallel_merge') or origin.get('review_stop')
            or origin.get('reuse_only') or origin.get('script_id')!=project['script_id']):
        return set()
    versions = origin.get('segment_versions') or {}
    matched = {}
    for eid in ids:
        row = db.execute("""SELECT payload FROM events WHERE id=? AND kind='stage_advanced'
                           AND state='completed' AND json_valid(payload)""",(eid,)).fetchone()
        if not row:return set()
        data=json.loads(row[0])
        sid=data['segment_id']
        if (sid in matched or sid not in origin.get('segment_ids',())
                or versions.get(sid,data['from_version'])!=data['from_version']):
            return set()
        item = dict(segment_id=sid,segment_version=data['version'])
        if _advance(db,spec,project,item,stage)!=data:
            return set()
        matched[sid] = data['version']
    sid = receipt['segment_id']
    if sid and matched.get(sid)!=receipt['segment_version']:
        return set()
    return set(ids)


def _art_review_ids(db, spec, ids):
    # An art job can cover several images. Only match exact IDs in its evidence,
    # never infer a verdict from free text or from completed progress alone.
    evidence = []
    for jid in ids:
        row = db.execute("""SELECT j.detail FROM jobs j JOIN events e
            ON e.kind='job_created' AND e.rowid>? AND json_extract(e.payload,'$.job_id')=j.id
            WHERE j.id=? AND j.kind='art' AND j.state='completed' AND j.script_id=?
            AND j.segment_id IS NULL AND j.shot_id IS NULL AND j.request_key GLOB ?""",
            (spec['evidence_start']['events'],jid,spec['script_id'],'progress:'+spec['job_id']+':*')).fetchone()
        if not row:
            raise ValueError('未匹配本轮已完成的项目级美术记录')
        evidence.append(set(re.findall(r'[A-Za-z0-9_-]+',row[0])))
    return evidence


def _reviewed_references(db, path, project, spec, ids):
    """A done receipt attests reuse of this attached batch, never a frame approval."""
    from .engine import project_engine_dir
    from .local_claim import observation_state
    from .parallel_context import _references
    from .visual_attachments import launched_manifest, matches_observation
    from .visual_observation import valid_checks

    owner, script = spec['job_id'], project['script_id']
    claim = db.execute("""SELECT e.payload FROM jobs j JOIN events e
          ON (j.request_key='local:'||e.id OR j.request_key GLOB 'local:'||e.id||':retry:*')
          WHERE j.id=? AND j.kind='codex' AND j.segment_id IS NULL AND j.script_id=?
          AND e.kind='local_continuation' AND e.state='claimed'""", (owner,script)).fetchone()
    origin = json.loads(claim[0]) if claim else {}
    observations = origin.get('observation_ids')
    if (origin.get('reason')!='参考图观察已完成' or origin.get('script_id')!=script
            or not observations or origin.get('segment_ids') or origin.get('reuse_only')
            or len(set(ids))!=len(ids)):
        raise ValueError('未匹配本轮项目级参考图复核任务')
    evidence = _art_review_ids(db,spec,ids)
    manifest,_ = launched_manifest(path,owner)
    root = project_engine_dir(dict(project,path=path))
    images = []
    pairs = []
    for oid in observations:
        row = db.execute("""SELECT payload FROM events WHERE id=? AND kind='visual_observation'
                          AND state='completed'""",(oid,)).fetchone()
        record = json.loads(row[0]) if row else {}
        if (record.get('scope')!='reference' or record.get('script_id')!=script
                or record.get('segment_id') or record.get('result')!='observation_only'
                or observation_state(db,path,root,oid,record)!='current'
                or not matches_observation(manifest,oid,record)):
            raise ValueError('参考图附图缺失或复核输入已变化')
        checks = record.get('checks',[])
        if not valid_checks(checks) or any(c['status']!='ok' and c.get('critical') is not False for c in checks):
            raise ValueError('参考图仍有关键问题待核对')
        candidate = record['candidate']
        pairs.append({oid,candidate['candidate_id']})
        images.append(dict(record,asset_id=candidate['engine_asset_id'],candidate_id=candidate['candidate_id']))
        images.extend(record['references'])
    if (not all(any(pair <= tokens for tokens in evidence) for pair in pairs)
            or not all(any(pair <= tokens for pair in pairs) for tokens in evidence)):
        raise ValueError('美术记录未逐图对应本批候选和观察编号')
    approved = _references(db,path,root,script,[],only={i['asset_id'] for i in images})
    for image in images:
        item = approved.get(image['asset_id'])
        if (not item or (item['selected'],item['sha256'])!=(image['candidate_id'],image['sha256'])
                or root/item['file'] != path/image['image_path']):
            raise ValueError('复核图片与当前已接纳的参考图不一致')
    # An unchanged production fingerprint is expected here. Each observation
    # may close a review once, even across retries of the same continuation.
    if db.execute("""SELECT 1 FROM events e, json_each(e.payload,'$.reference_observations') o
                     WHERE e.kind='codex_result' AND e.state='done'
                     AND o.value IN (SELECT value FROM json_each(?)) LIMIT 1""",
                  (json.dumps(observations),)).fetchone():
        raise ValueError('本批参考图已复核，不能重复交接')
    return observations


def validate_done(store, db, spec, project, receipt, current, annotations=None):
    from .store import asset_file_present
    stage = ALIASES.get(receipt['stage'], receipt['stage'])
    path = store.path_for(project['id'])
    ids = receipt['evidence_ids']
    if stage=='首帧' and not receipt['segment_id'] and ids and all(re.fullmatch(r'j[0-9a-f]{32}',e) for e in ids):
        try:
            reviewed = _reviewed_references(db,path,project,spec,ids)
        except ValueError as exc:
            return str(exc) or '无法核实本轮参考图复核'
        except (OSError,KeyError,TypeError,RuntimeError):
            return '参考图复核凭据缺失或不完整'
        if annotations is not None:
            annotations['reference_observations'] = reviewed
        return ''
    advance = _advance(db,spec,project,receipt,stage)
    group = group_advances(db,spec,project,receipt,stage)
    for eid in receipt['evidence_ids']:
        if eid in group or (advance and eid==advance['id']):
            continue
        asset = db.execute("""SELECT rowid AS evidence_row,* FROM assets WHERE id=?
                              AND state IN ('selected','candidate')""",(eid,)).fetchone()
        if asset and current(asset, asset=True) and _new(asset,'assets',spec):
            if stage != ASSET_STAGE.get(asset['kind']) or not asset_file_present(path,asset['path']):
                return '回执阶段与本轮素材不符或文件不可用'
            if asset['kind']=='preview' and not db.execute("""SELECT 1 FROM events WHERE kind='preview_ready'
                  AND state!='superseded' AND json_valid(payload) AND json_extract(payload,'$.asset_id')=?
                  AND json_extract(payload,'$.script_id')=?""",(eid,project['script_id'])).fetchone():
                return '请核对当前预览的素材编号和导出记录'
            continue
        review = db.execute('SELECT rowid AS evidence_row,* FROM reviews WHERE id=?',(eid,)).fetchone()
        if review and stage==review['stage'] and _new(review,'reviews',spec):
            if current(review):
                continue
            if (advance and eid in advance['review_ids'] and
                    (review['segment_id'],review['script_id'],review['segment_version'])==
                    (advance['segment_id'],advance['segment_script_id'],advance['from_version'])):
                continue
        if stage=='分镜' and (not receipt['segment_id'] or advance or group):
            boundary = db.execute("""SELECT rowid AS evidence_row FROM events WHERE id=?
                AND state='recorded' AND kind='boundary_review'""", (eid,)).fetchone()
            if boundary and _new(boundary,'events',spec):
                from .parallel_review import summary
                from .scheduler import _origin
                owner = db.execute("SELECT * FROM jobs WHERE id=? AND segment_id IS NULL AND kind='codex'",
                                   (spec['job_id'],)).fetchone()
                if not owner: return '并行段落任务不能代替总控提交跨段审查'
                origin = _origin(db,owner)
                # A merge can advance one expired segment and verify both cuts
                # in the same receipt. This never grants a child a sibling's work.
                if receipt['segment_id'] and origin.get('action')!='parallel_merge':
                    return '只有总控合并任务可以一并核实段落推进和跨段审查'
                ids = set(origin.get('segment_ids') or ())
                if any(edge.get('event_id')==eid and (not ids or ids.intersection((edge['left'],edge['right'])))
                       for edge in summary(db,path,project)['edges']):
                    continue
        event = db.execute("""SELECT rowid AS evidence_row,kind,payload FROM events WHERE id=? AND state='completed'
                    AND kind IN ('creative_write','storyboard_write','production_plan','art_import','art_bind','engine_review')""",
                           (eid,)).fetchone()
        if event and _new(event,'events',spec) and event_current(db,event,stage,receipt['segment_id'],project):
            if annotations is not None and art_definition(event):
                annotations['intermediate']='art_definitions'
            continue
        return '回执没有引用本轮对应阶段、范围及版本的新产物或复用记录'
    if spec['fingerprint']==store.production_fingerprint(db):
        return '本次未发现新的制作成果，停止重复启动'
    return ''
