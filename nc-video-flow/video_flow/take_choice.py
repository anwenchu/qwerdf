"""One editable choice per shot. A choice is never a review or a generation."""


def prefer_matching(pairs, project, *, selected_id=None, engine_take=None):
    """Explicit selections win. Only break a tie across different shooting specs."""
    if selected_id:
        # A missing pin cannot silently switch to another take.
        return [(a,t) for a,t in pairs if a['state']=='selected' and a['id']==selected_id]
    selected = [(a, t) for a, t in pairs if a['state'] == 'selected']
    if selected:
        return selected
    if engine_take:
        return [(a,t) for a,t in pairs if t['id']==engine_take]
    if len(pairs) <= 1:
        return pairs
    approved = [(a, t) for a, t in pairs if t.get('status') == 'approved']
    if approved:
        return approved
    target = project.get('video_model'), project.get('video_resolution')
    if not all(target):
        return pairs
    def spec(take):
        provider = take.get('provider')
        if isinstance(provider, dict):
            return provider.get('model'), provider.get('resolution')
        return None, None
    if any(not all(spec(t)) for _, t in pairs):
        return pairs
    exact = [(a, t) for a, t in pairs if spec(t) == target]
    return exact if len(exact) == 1 else pairs


def choose(store, pid, shot_id, data):
    """Re-read the current receipts inside the write transaction, including on paused boards."""
    from . import engine, segment_cut
    from .store import Conflict
    from .av_media import sha
    if (set(data) != {'asset_id','previous','version'} or type(data['version']) is not int or
            any(value is not None and (not isinstance(value,str) or not value)
                for value in (data['asset_id'],data['previous']))):
        raise ValueError('请指定当前镜头、版本和原片，恢复自动时传空值')
    aid = data['asset_id']
    path = store.path_for(pid)
    with store.connect(path,True) as db:
        ref = db.execute('SELECT segment_id FROM shots WHERE id=?',(shot_id,)).fetchone()
        if not ref:
            raise Conflict('镜头已变化，请刷新')
        project = segment_cut._board(db,path,[ref[0]])
        if project['legacy'] or project['single_run']:
            raise Conflict('旧项目和单次执行不支持切换原片')
        segment = project['segments'][0]
        if segment['version'] != data['version']:
            raise Conflict('镜头版本已变化，请刷新后选片')
        assets = [a for a in project['assets'] if a['shot_id']==shot_id and a['kind']=='video' and a['current']]
        pins = [a['id'] for a in assets if a['state']=='selected']
        if pins != ([data['previous']] if data['previous'] else []):
            raise Conflict('该镜头的选片已变化，请刷新后再选')
        if aid==data['previous']:
            return {'ok':True,'changed':False}
        if aid:
            root = engine.project_engine_dir(project)
            try:
                board, sources = segment_cut._sources(db,project,root)
                name = next(s['engine_id'] for s in project['shots'] if s['id']==shot_id)
                [(asset,take)] = [(a,t) for a,t in sources.get(shot_id,())
                                  if a['id']==aid and t['shot_id']==name and name in board]
                if sha(path/asset['path']) != take['sha256']:
                    raise ValueError()
            except (ValueError,TypeError,KeyError,AttributeError,StopIteration,OSError,RuntimeError) as exc:
                raise Conflict('原片缺失、已变化或不属于当前镜头，保留原选择') from exc
        if pins:
            db.execute("UPDATE assets SET state='candidate' WHERE id=?", (pins[0],))
        if aid:
            db.execute("UPDATE assets SET state='selected' WHERE id=?", (aid,))
        store.event(db,'take_choice',dict(data,shot_id=shot_id,segment_id=ref[0],
                    engine_take=take['id'] if aid else None),'completed')
        store.invalidate_previews(db)
        store.touch(db)
    return {'ok':True,'changed':True}


def preview_picks(project, clips=None):
    """Pin rough previews, including partial episodes. Keep explicit edit timings intact."""
    from .store import Conflict
    if project.get('legacy') or project.get('single_run'):
        return {}
    picks = {}
    planned = {c.get('shot'):c.get('take') for c in clips or []}
    names = {s['id']:s['engine_id'] for s in project['shots']}
    for asset in project['assets']:
        if asset['kind']!='video' or not asset.get('current'):
            continue
        manual = asset['state']=='selected'
        info = asset.get('take_info')
        if manual and (not info or not info['preferred']):
            raise Conflict('已选原片不可用，请重新选片或恢复自动')
        if not info or not info['preferred'] or not (manual or info['multiple']):
            continue
        name = names[asset['shot_id']]
        if clips is not None:
            if manual and planned.get(name)!=info['id']:
                raise Conflict(name+' 选剪清单与手动选片不一致，请先更新清单')
            continue
        picks[name] = info['id']
    return picks
