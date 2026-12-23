"""Accept only outputs produced or explicitly re-bound during this job's lifetime."""
import json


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


def active_owner(db, project, requested=None):
    """Bind legacy calls only when there is exactly one live, versioned launch."""
    from .store import Conflict
    from .run_control import run_id
    rows = db.execute("""SELECT j.id,e.payload FROM jobs j JOIN events e ON e.id='launch-'||j.id
        WHERE j.kind='codex' AND j.state='running' AND j.script_id=?
        AND e.kind='codex_launch' AND e.state='recorded'""",(project['script_id'],)).fetchall()
    if len(rows)==1:
        row=rows[0]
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


def validate_done(store, db, spec, project, receipt, current, annotations=None):
    from .store import asset_file_present
    stage = ALIASES.get(receipt['stage'], receipt['stage'])
    path = store.path_for(project['id'])
    advance = _advance(db,spec,project,receipt,stage)
    for eid in receipt['evidence_ids']:
        if advance and eid==advance['id']:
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
