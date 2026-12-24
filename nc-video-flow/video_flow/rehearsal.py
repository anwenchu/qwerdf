"""Read the current segment as a timed scene, without assuming the actors performed it."""
from .api_timing import dynamic, kept_frames, validate_group
from .av_media import read_json
from .engine import project_engine_dir
from .source_edit import frame_rate


def _brief(value):
    return ' '.join(value.split())[:60] if isinstance(value, str) else ''


def _seconds(value):
    if type(value) not in (int, float) or not 0 <= value <= 86400:
        raise ValueError('缺有效时码')
    return value


def _shot(shot, fps, fixed=False, native=True):
    edit = shot.get('edit') or {}
    seconds = _seconds(shot['seconds'])
    start = _seconds(edit.get('in', 0))
    end = seconds if edit.get('out') is None and start == 0 else _seconds(edit.get('out', seconds))
    if not start < end <= seconds:
        raise ValueError('剪入区间超出原片')
    frames = kept_frames(shot, fps) if fixed else round((end-start)*fps)
    if fixed:
        end = start + frames / fps
    row = dict(shot=shot['id'], keep=[start, end],
               handles=[round(start * fps), round((seconds-end) * fps)],
               focus=_brief((shot.get('cinema') or {}).get('focus')))
    staging = _brief((shot.get('cinema') or {}).get('staging'))
    if staging:
        row['staging'] = staging
    sound = shot.get('sound') or {}
    if shot.get('directed'):
        from .scene_direction import frame_text
        cinema = shot.get('cinema') or {}
        row['frame'] = dict(id='F_'+shot['id'], prompt=frame_text(shot))
        if shot.get('setup'):
            row['frame']['setup'] = shot['setup']
        row['cut'] = dict(on=cinema.get('cut_motivation'), reaction=cinema.get('reaction_time'),
                          silence=sound.get('silence'), bridge=sound.get('bridge'), music=sound.get('music'))
    if sound.get('clean') is True or sound.get('foreground'):
        row['sound'] = dict(clean=sound.get('clean') is True,
                            foreground=_brief(sound.get('foreground')),
                            silence=_brief(sound.get('silence')),
                            sfx_at=[x.get('at') for x in shot.get('sfx', []) if isinstance(x,dict)])
    picture = {key:_seconds(edit[key]) for key in ('freeze_at','black_at') if key in edit}
    if picture:
        row['picture_source_seconds'] = picture
    beats, warnings = [], []
    for key, items in [('cue', (shot.get('execution') or {}).get('cues')), ('text', shot.get('dialogue'))]:
        for item in items or []:
            a, b = _seconds(item['at']), _seconds(item['until'])
            if fixed and key == 'text' and not native:
                a, b = start + a, start + b
            if b <= a or b > seconds:
                raise ValueError('动作或台词时窗无效')
            if a < start or b > end + 1e-7:
                warnings.append('剪点切入动作或台词')
            if key == 'text':
                visible = f"{_brief(item.get('speaker'))}「{_brief(item.get(key))}」"
                if item.get('delivery') == 'offscreen_in_scene':
                    visible = '画外 ' + visible
                delivery = _brief(item.get('delivery_notes'))
                if delivery:
                    visible += '（' + delivery + '）'
                response = _brief(item.get('listener_reaction'))
                if response:
                    visible += ' → ' + response
            else:
                visible = _brief(item.get(key))
                if item.get('land') is True:
                    row.setdefault('landings', []).append(dict(result=visible, by=b,
                        seconds_before_cut=round(end-b,4)))
            beats.append((a, b, visible))
    beats.sort()
    if beats:
        until = max(b for _, b, _ in beats)
        row['tail_frames'] = round((end-until)*fps)
        if row['tail_frames'] <= 0:
            warnings.append('最后一拍已到切点，核对反应是否已在画内完成或由邻镜承接')
        if any(sum(a <= t < b for a, b, _ in beats) > 1 for t, _, _ in beats):
            warnings.append('动作或台词重叠，核对视觉焦点和谁在听')
    row['beats'] = beats[:10]
    if len(beats) > 10:
        warnings.append('仅列前十拍，须读完整分镜')
    if warnings:
        row['check'] = list(dict.fromkeys(warnings))
    return row, round(seconds*fps), frames


def segment(project, target):
    """Report nominal source headroom, distinct from time inside the planned cut."""
    try:
        root = project_engine_dir(project)
        config = read_json(root/'project.json')
        fps = frame_rate(config['fps'])
        board = read_json(root/'shots.json')['shots']
        ids = [s['engine_id'] for s in project['shots'] if s['segment_id'] == target['id']]
        if not ids:
            return None
        chosen = [s for s in board if s['id'] in ids]
        if [s['id'] for s in chosen] != ids or len(set(ids)) != len(ids):
            raise ValueError('分镜与看板未对齐')
        fixed = project.get('api_seconds')
        native = config.get('audio_mode', 'native') == 'native'
        if fixed:
            validate_group(fixed, target, chosen, dynamic=dynamic(project), native=native)
        rows, total, kept = zip(*(_shot(s, fps, fixed, native) for s in chosen))
        # The renderer floors each raw window independently, including in the middle of a scene.
        needed = sum(kept) if fixed else round(_seconds(target['end'])*fps) - round(_seconds(target['start'])*fps)
        result = dict(fps=fps, target_frames=needed, planned_frames=sum(kept),
                      source_spare_frames=sum(total)-needed, shots=rows)
        result['score_configured'] = bool((config.get('bgm') or {}).get('file'))
        if config.get('studio_direction') == 1:
            from .scene_direction import score_cues
            result['score_cues'] = score_cues(board)
        if min(needed, *kept) <= 0:
            raise ValueError('段落或镜头时长无效')
        if sum(kept) != needed:
            result['check'] = '原速剪入与目标不符，先核对时码和原定时长'
        elif sum(total) == needed:
            result['check'] = '无额外原片帧，在镜内给反应留时间，不能指望后剪补拍'
        return result
    except (KeyError, ValueError, TypeError, AttributeError, OSError, OverflowError):
        return {'check': '排演时码或分镜未齐，请读回原文核对，勿据此确认余量'}
