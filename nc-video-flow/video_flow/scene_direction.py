"""Bind the director's decisions at authoring time, never at billing or dispatch."""
import json
import re
import subprocess

from .engine import ENGINE, environment, python_binary


def _source_times(items, offset):
    """Only copied speech and movement use the source clock. Music stays on the cut."""
    if not offset:
        return items
    return [{k: round(v + offset, 6) if k in ('at', 'until') else v
             for k, v in item.items()} for item in items]


def _inherit(fields, paper):
    """Carry the staging into a new, matching take. Local choices take precedence."""
    for key in ('visual', 'camera', 'action', 'setup', 'performance'):
        if key in paper:
            fields.setdefault(key, paper[key])
    for key in ('cinema', 'sound'):
        if key in paper:
            fields[key] = {**paper[key], **fields.get(key, {})}
    if isinstance(fields.get('cinema'), dict):
        fields['cinema'] = {'cut_motivation':paper['cut'], **fields['cinema']}
    offset = (fields.get('edit') or {}).get('in', 0)
    if 'dialogue' in paper and 'dialogue' not in fields:
        fields['dialogue'] = _source_times(paper['dialogue'], offset)
    if 'execution' in paper:
        execution = dict(paper['execution'])
        if 'cues' in execution and 'cues' not in fields.get('execution', {}):
            execution['cues'] = _source_times(execution['cues'], offset)
        fields['execution'] = {**execution, **fields.get('execution', {})}


def apply_direction(root, shots, changes, inherited):
    """Compile one batch. Explicit authored prompts always take precedence."""
    path = root/'project.json'
    if not path.is_file():
        return changes
    cfg = json.loads(path.read_bytes())
    if cfg.get('scene_direction') != 1 or cfg.get('audio_mode', 'native') != 'native':
        return changes
    result = dict(changes)
    batch = []
    for shot in shots:
        sid = shot['id']
        if sid not in changes:
            continue
        fields = dict(changes[sid])
        if sid in inherited:
            _inherit(fields, inherited[sid])
        result[sid] = fields
        if 'prompt' in fields:
            if not shot.get('directed'):
                continue
            if fields['prompt'] != shot.get('prompt'):
                fields['directed'] = False
                continue
        if shot.get('prompt') and not shot.get('directed'):
            continue
        draft = dict(shot, **fields)
        if cfg.get('studio_direction') and 'setup' in draft:
            setup_fields(draft['setup'])
            if 'characters' not in fields and 'cast' in draft['setup'] and 'setup' in fields:
                fields['characters'] = draft['characters'] = list(draft['setup']['cast'])
        if (draft.get('visual') and draft.get('camera') and isinstance(draft.get('execution'), dict)
                and fields.keys() & {'execution','camera','visual','performance','cinema','dialogue','sound','action','setup','characters','sfx'}):
            batch.append(draft)
    if batch:
        runner = ENGINE/'skills/nc-drama/scripts/scene_direction.py'
        packet = dict(project={k:cfg.get(k) for k in ('characters','studio_direction')}, shots=batch)
        process = subprocess.run([python_binary(), '-I', '-B', str(runner)], cwd=root,
            input=json.dumps(packet), text=True, capture_output=True, timeout=15, env=environment(provider=False))
        if process.returncode:
            raise ValueError('分镜无法展开，请核对表演角色、动作和对白的起止时刻')
        for sid, body in json.loads(process.stdout).items():
            result[sid].update(body)
    return result


def frame_text(shot):
    """The starting composition is shared. Future motion and dialogue never reach art."""
    return shot.get('frame_prompt') or shot['visual'].strip()


def resolve_frames(root, items):
    if not any(i['kind']=='frame' and i['prompt']=='@director' for i in items):
        return items
    board = json.loads((root/'shots.json').read_bytes())['shots']
    frames = {'F_'+s['id']:s for s in board if s.get('directed') and s.get('visual')}
    library = json.loads((root/'assets.json').read_bytes())['items'] if any(s.get('setup') for s in frames.values()) else []
    resolved = []
    for item in items:
        if item['kind']=='frame' and item['prompt']=='@director':
            if item['id'] not in frames:
                raise ValueError('请给出本镜已登记的起幅，或对导演分镜使用 F_ 加镜号')
            shot = frames[item['id']]
            item = dict(item, prompt=frame_text(shot),
                        references=frame_references(shot, item.get('references', []), library))
        resolved.append(item)
    return resolved


def setup_fields(setup):
    """The optional paper setup is a single camera position, including visible roles only."""
    if (not isinstance(setup, dict) or set(setup) - {'framing','location','cast','space','portraits'}
            or not isinstance(setup.get('cast', {}), dict)
            or not isinstance(setup.get('portraits', {}), dict)
            or any(not isinstance(v,str) for v in setup.get('portraits', {}).values())
            or any(view not in ('face','profile','body') for view in setup.get('cast', {}).values())
            or any(not isinstance(setup.get(k, ''), str) for k in ('framing','space'))):
        raise ValueError('setup 使用 framing、location、space、cast 与可选 portraits，入画角色标 body、face 或 profile')
    ids = list(setup.get('cast', {}))
    if 'location' in setup:
        ids.append(setup['location'])
    if any(not isinstance(k, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', k) for k in ids):
        raise ValueError('setup 的角色和场景请用资产编号')


def score_cues(shots):
    """One start per dramatic entrance. No inference of rights, file or music from prose."""
    return [dict(cue, shot=s['id']) for s in shots
            for cue in [(s.get('sound') or {}).get('music_cue')] if isinstance(cue, dict)]


def reference_plan(segments, settings, library):
    """Deduplicate by actor and playing angle across the film, without scheduling any images."""
    people = {c['id']: c for c in settings.get('characters', [])}
    existing = {a['id'] for a in library}
    roles, locations, spaces, portraits = {}, {}, {}, {}
    for group in segments:
        for shot in group['shots']:
            setup = shot.get('setup') or {}
            if setup.get('location'):
                aid = setup['location']
                locations.setdefault(aid, []).append(setup.get('framing', ''))
                if setup.get('space'):
                    spaces.setdefault(aid, setup['space'])
            for cid, view in setup.get('cast', {}).items():
                roles.setdefault(cid, set()).add(view)
                note = setup.get('portraits', {}).get(cid, '').strip()
                if note:
                    portraits.setdefault((cid,view), note)
    definitions = []
    for cid, views in roles.items():
        description = people.get(cid, {}).get('description')
        if cid not in existing and description:
            definitions.append(dict(id=cid, kind='character', prompt=description, references=[]))
        for view, direction in [('face','近正面，双眼和嘴角都看清'), ('profile','侧面，鼻尖、下颌线和耳前碎发分明')]:
            aid = cid + '_' + view.upper()
            if view in views and aid not in existing and (cid in existing or description):
                definitions.append(dict(id=aid, kind='portrait', references=[cid],
                                        prompt=portraits.get((cid,view),direction)))
    definitions.extend(dict(id=aid, kind='location', references=[], prompt=space)
                       for aid,space in spaces.items() if aid not in existing)
    return dict(views={k:sorted(v) for k,v in roles.items()}, locations=locations, definitions=definitions)


def frame_references(shot, requested, library):
    """Pick one appearance per visible actor. Manual frames never enter this path."""
    setup = shot.get('setup') or {}
    if not setup:
        return requested
    shared = {i['id']: i for i in library}
    refs = []
    loc = setup.get('location')
    if loc and shared.get(loc, {}).get('kind') == 'location':
        refs.append(loc)
    for cid in shot.get('characters', []):
        view = setup.get('cast', {}).get(cid, 'body')
        aid = cid + '_' + view.upper()
        ref = shared.get(aid, {})
        # A historical close portrait may have been filed as a prop.
        if (view != 'body' and ref.get('kind') in ('portrait', 'prop') and ref.get('references') == [cid]
                and ref.get('selected') and any(c.get('id') == ref['selected'] and c.get('status') == 'approved'
                        for c in ref.get('candidates', []))):
            refs.append(aid)
        elif shared.get(cid, {}).get('kind') == 'character':
            refs.append(cid)
    for aid in requested:
        item = shared.get(aid, {})
        if item.get('kind') == 'location' and loc:
            continue
        if item.get('kind') in ('character','portrait') or (item.get('kind') == 'prop' and
                any(aid == owner + suffix for owner in item.get('references', []) for suffix in ('_FACE','_PROFILE'))):
            continue
        refs.append(aid)
    return list(dict.fromkeys(refs))
