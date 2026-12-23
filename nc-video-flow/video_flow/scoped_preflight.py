"""Validate one segment against its declared share of the whole film."""
import copy
import json
import math

from .production_script import beat_ids
from .store import Conflict


def check_segment(selected, scope, *, native=True):
    """Check actual refs, split-beat indices and edited duration against the plan."""
    if not scope or not selected:
        raise Conflict('缺少已登记的全片分段清单或本段镜头')
    if scope.get('review_reason'):raise Conflict(scope['review_reason'])
    groups = []
    elapsed = scope['start']
    for shot in selected:
        refs = shot.get('beat_refs')
        if (not isinstance(refs, list) or not refs or any(not isinstance(x, str) or not x for x in refs)
                or len(set(refs)) != len(refs)):
            raise Conflict('本段镜头节拍引用无效')
        if groups and groups[-1][0] == refs:
            groups[-1][1].append(shot)
        else:
            groups.append((refs, [shot]))
        edit = shot.get('edit', {})
        if not isinstance(edit, dict):
            raise Conflict('镜头剪辑窗口无效')
        start, end, seconds = edit.get('in', 0), edit.get('out'), shot.get('seconds')
        if (any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x)
                for x in (start, seconds) + (() if end is None else (end,)))
                or start < 0 or seconds <= 0 or (end is not None and (end <= start or end > start + seconds + .02))):
            raise Conflict('镜头时长或剪辑窗口无效')
        stop = round(elapsed + (seconds if end is None else end-start), 9)
        # A cut must preserve the complete native line.
        lines=shot.get('dialogue')
        for line in (lines if native and isinstance(lines,list) else []):
            if not isinstance(line,dict):continue
            a,b=line.get('at'),line.get('until')
            if (all(type(v) in (float,int) and math.isfinite(v) for v in (a,b))
                    and 0<=a<b and (b<=start or a>=(end if end is not None else start+seconds))):
                raise Conflict(str(shot.get('id',''))+' 的计划对白完全位于剪辑窗口外，请先核对入出点')
            if (all(type(v) in (float,int) for v in (a,b)) and 0 <= a < b
                    and (a < start - 1e-6 or b > (end if end is not None else start+seconds) + 1e-6)):
                raise Conflict(str(shot.get('id',''))+' 的剪辑窗口截断了原声对白，请调整入出点')
        if 'timeline' in shot and shot['timeline'] != {'start':elapsed, 'end':stop}:
            raise Conflict('镜头 timeline 与已登记的全片时间窗不一致')
        elapsed = stop
    actual=[beat for refs, _ in groups for beat in refs]
    if actual != scope['required_beats']:
        # Accept only a complete ordered old set or a complete ordered modern
        # set. Never salvage mixed IDs one shot at a time, or rewrite reviews.
        aliases=scope.get('beat_aliases',{})
        original={new:old for old,new in aliases.items()}
        if not aliases or actual!=[original.get(b,b) for b in scope['required_beats']]:
            raise Conflict('本段节拍与全片清单不一致，存在漏拍、重复或乱序')
        selected=copy.deepcopy(selected)
        for shot in selected:
            shot['beat_refs']=[aliases.get(b,b) for b in shot['beat_refs']]
        groups=[([aliases.get(b,b) for b in refs],parts) for refs,parts in groups]
    shared = scope.get('shared_parts', {})
    for refs, parts in groups:
        cross = any(beat in shared for beat in refs)
        if cross and (len(refs) != 1 or len(parts) != 1):
            raise Conflict('跨段拆拍须在每个参与段使用独立的一镜')
        if not cross and len(parts) == 1 and 'beat_part' not in parts[0]:
            continue
        for index, shot in enumerate(parts, 1):
            expected = shared[refs[0]] if cross else {'index':index, 'count':len(parts)}
            part = shot.get('beat_part')
            if (len(refs) != 1 or part != expected or
                    any(type(part[k]) is not int for k in ('index','count'))):
                raise Conflict('节拍拆镜 beat_part 序号或总数与全片清单不一致')
    if abs(elapsed - scope['end']) > .02:
        raise Conflict('实际剪辑时长与本段时间窗不符，请核对镜长、入出点或段落时间')
    return selected


def review_refs(db, root, *, shot_ids=None):
    """Project only complete, proven old segments. Keep persisted shot hashes intact."""
    from .production_script import manifest, segment_records, verify
    config = json.loads((root/'project.json').read_text(encoding='utf-8'))
    if config.get('film_review') != 1:
        return {}
    project = db.execute('SELECT * FROM project').fetchone()
    segments = db.execute('SELECT id,script_id FROM segments').fetchall()
    records = segment_records(db, segments)
    if not any((record or {}).get('beat_script_id', (record or {}).get('script_id')) not in
               (project['script_id'], None) for record in records.values()):
        return {}
    _, marker = verify(db, root, project['script_id'])
    if marker['preserve']:
        return {}
    scopes = manifest(db, project, marker)
    if not any(s.get('beat_aliases') for s in scopes):
        return {}
    owners = {}
    for row in db.execute('SELECT segment_id,engine_id FROM shots ORDER BY position,id'):
        owners.setdefault(row['segment_id'], []).append(row['engine_id'])
    if shot_ids is not None:
        required = set(shot_ids)
        own = [s for s in scopes if required.intersection(owners.get(s['id'], ()))]
        shared = {ref for s in own for ref in s['shared_parts']}
        scopes = [s for s in scopes if s in own or shared.intersection(s['shared_parts'])]
    shots = json.loads((root/'shots.json').read_text(encoding='utf-8'))['shots']
    result = {}
    for scope in scopes:
        if not scope.get('beat_aliases'):
            continue
        ids = owners.get(scope['id'], [])
        selected = [s for s in shots if s['id'] in ids]
        if not selected and shot_ids is not None and not required.intersection(ids):
            continue  # A sibling segment of a split beat is still being written.
        if not selected or [s['id'] for s in selected] != ids or len(set(ids)) != len(ids):
            raise Conflict('旧节拍映射缺少完整有序的段落镜头')
        projected = check_segment(selected, scope, native=config.get('audio_mode','native')=='native')
        for old, new in zip(selected, projected):
            if old['beat_refs'] != new['beat_refs']:
                result[old['id']] = [old['beat_refs'], new['beat_refs']]
    return result


def validate(root, project, data, shot_ids, scope=None):
    """The real engine checks the creative fields; the plan supplies the expected scope."""
    from check import validate as engine_validate
    if not isinstance(shot_ids,list) or not shot_ids or any(not isinstance(x,str) or not x for x in shot_ids):
        raise ValueError('缺少当前段的镜头范围')
    shots=data.get('shots')
    if not isinstance(shots,list) or any(not isinstance(s,dict) for s in shots):raise ValueError('分镜格式无效')
    ids=[s.get('id') for s in shots]
    if any(not isinstance(sid,str) or not sid for sid in ids):raise ValueError('镜头编号无效')
    if len(set(ids))!=len(ids) or len(set(shot_ids))!=len(shot_ids):raise ValueError('镜头编号重复')
    target=project.get('target_seconds')
    if isinstance(target,bool) or not isinstance(target,(int,float)) or not math.isfinite(target) or target<=0:
        raise ValueError('项目目标时长无效')
    try:indexes=[ids.index(sid) for sid in shot_ids]
    except ValueError:raise ValueError('当前段镜头不存在') from None
    if indexes!=list(range(indexes[0],indexes[0]+len(indexes))):raise ValueError('当前段镜头顺序不连续')
    script_beats=beat_ids((root/'script.md').read_text(encoding='utf-8'))
    if not script_beats or data.get('required_beats')!=script_beats:raise ValueError('全片节拍与正式剧本不一致')
    if scope is None:
        if ids!=shot_ids:raise Conflict('局部预检必须提供来自全片清单的段落范围')
        scope={'required_beats':script_beats,'start':0,'end':target}
    selected=copy.deepcopy([shots[i] for i in indexes])
    if project.get('api_seconds'):
        from .api_timing import dynamic, validate_group
        if scope['end'] > target + 1e-6:
            raise ValueError('段落超出全片预剪时间')
        validate_group(project['api_seconds'], scope, selected, dynamic=dynamic(project),
                       native=project.get('audio_mode', 'native') == 'native')
    selected=check_segment(selected,scope,native=project.get('audio_mode','native')=='native')
    required=scope['required_beats']
    if not required or [x for x in script_beats if x in required]!=required:
        raise Conflict('分段清单引用了正式剧本以外的节拍或顺序错误')
    for item in selected:
        # Local engine checks start at t=0. Global timing and cross-segment
        # parts were checked above against the immutable declared windows.
        item.pop('timeline',None)
        if item['beat_refs'][0] in scope.get('shared_parts',{}):
            item.pop('beat_part',None)
    scoped={**data,'shots':selected,'required_beats':required}
    p=copy.copy(project)
    p['target_seconds']=scope['end']-scope['start']
    errors=engine_validate(root,p,scoped)
    if required!=script_beats:
        errors=[e for e in errors if e!='required_beats 与剧本实际节拍编号不一致']
    if errors:raise ValueError('; '.join(errors))
