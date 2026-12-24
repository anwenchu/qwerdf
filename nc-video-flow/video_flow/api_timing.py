"""Keep source request lengths separate from editorial time."""
import math

MAX_SECONDS = 15


def _finite(value):
    return type(value) in (int, float) and abs(value) < 1e12 and math.isfinite(value)


def validate_segments(seconds, segments):
    """An arbitrary number of planned cuts may belong to one dramatic segment."""
    if type(seconds) is not int or not 1 <= seconds <= MAX_SECONDS:
        raise ValueError('单次 API 视频时长须为 1 至 15 的整数秒')
    total = 0
    for index, segment in enumerate(segments, 1):
        start, end = segment['start'], segment['end']
        if (segment['position'] != index or not _finite(start) or not _finite(end)
                or start < 0 or end <= start or abs(start - total) > 1e-6):
            raise ValueError(f'第 {index} 段预剪时间应从 {total:g} 秒开始，段落必须连续且时长为正')
        total = end
    return total


def kept_frames(shot, fps):
    frames = math.floor(kept_seconds(shot) * fps + .001)
    if frames < 1:
        raise ValueError(f"{shot.get('id','')} 剪入时长不足一帧")
    return frames


def kept_seconds(shot):
    name = shot.get('id', '')
    edit = shot.get('edit', {})
    if not isinstance(edit, dict):
        raise ValueError(f'{name} 剪辑窗口无效')
    seconds = shot.get('seconds')
    start, end = edit.get('in', 0), edit.get('out')
    if end is None and start == 0:
        end = seconds
    if not all(_finite(n) for n in (seconds, start, end)) or not 0 <= start < end <= seconds:
        raise ValueError(f'{name} 剪辑窗口必须在原片内，非零入点必须明确出点')
    return end - start


def dynamic(project):
    return 'duration_mode' in project.keys() and project['duration_mode'] == 'dynamic'


def native_audio(root):
    from .av_media import read_json
    return read_json(root/'project.json').get('audio_mode', 'native') == 'native'


def recommend_seconds(shot, *, native=True):
    """Work on source time. A lead-in is already included in edit.out."""
    name = shot.get('id', '')
    edit = shot.get('edit')
    if not isinstance(edit, dict) or not _finite(edit.get('out')) or not _finite(edit.get('in')):
        raise ValueError(f'{name} 动态原片须明确 edit.in 和 edit.out')
    end = edit['out']
    if not 0 <= edit['in'] < end:
        raise ValueError(f'{name} 动态原片剪辑窗口无效')
    execution = shot.get('execution') or {}
    cues = execution.get('cues') if isinstance(execution, dict) else None
    tail = .5
    for spans, offset in ((shot.get('dialogue'), 0 if native else edit['in']), (cues, 0)):
        for span in spans if isinstance(spans, list) else ():
            if isinstance(span, dict) and _finite(span.get('until')) and span['until'] + offset >= end - .25:
                tail = .75
    # Preserve the cut and allow room for reactions and matching the next shot.
    needed = max(3, math.ceil(end + tail - 1e-9))
    if needed > MAX_SECONDS:
        raise ValueError(f'{name} 含剪辑余量需 {needed} 秒，超过 15 秒，请按动作或对白重新分镜，不能截断')
    return needed


def validate_shot(seconds, shot, *, dynamic=False, native=True):
    if dynamic:
        required = recommend_seconds(shot, native=native)
        if (seconds != MAX_SECONDS or type(shot.get('seconds')) is not int
                or not required <= shot['seconds'] <= seconds):
            raise ValueError(f"{shot.get('id','')} 原片须为 {required} 至 {MAX_SECONDS} 的整数秒，保留剪辑余量")
        return kept_seconds(shot)
    if type(shot.get('seconds')) not in (int, float) or shot['seconds'] != seconds:
        raise ValueError(f"{shot.get('id','')} 原片须为 {seconds} 秒，剪入范围用 edit.in 和 edit.out 指定")
    return kept_seconds(shot)


def validate_group(seconds, segment, shots, *, dynamic=False, native=True):
    retained = math.fsum(validate_shot(seconds, shot, dynamic=dynamic, native=native) for shot in shots)
    expected = segment['end'] - segment['start']
    if not shots or abs(retained - expected) > 1e-6:
        name = shots[0].get('id', '') if shots else ''
        raise ValueError(f'{name} 所在段剪入时长合计 {retained:g} 秒，与段落预剪 {expected:g} 秒不符')


def validate_config(project, config):
    if (not isinstance(config, dict) or type(config.get('api_seconds')) is not int
            or config.get('duration_mode', 'fixed') != (project['duration_mode'] if 'duration_mode' in project.keys() else 'fixed')
            or (dynamic(project) and (type(config.get('max_shot_seconds')) is not int
                or config['max_shot_seconds'] != MAX_SECONDS or project['api_seconds'] != MAX_SECONDS))
            or config['api_seconds'] != project['api_seconds'] or not _finite(config.get('target_seconds'))
            or abs(config['target_seconds'] - project['duration']) > 1e-6):
        raise ValueError('引擎单条秒数或全片时长与看板不一致，请重新同步制作配置')


def validate_board(db, project, config, scopes, board, *, deferred=()):
    """Verify source IDs, segment boundaries, and retained time in one pass."""
    validate_config(project, config)
    segments = db.execute('SELECT id,position,start,end FROM segments ORDER BY position').fetchall()
    total = validate_segments(project['api_seconds'], segments)
    if (not segments or abs(project['duration'] - total) > 1e-6
            or (scopes is not None and [r['id'] for r in segments] != [s['id'] for s in scopes])):
        raise ValueError('预剪段落与看板顺序或总时长不一致')
    rows = db.execute("""SELECT s.id, sh.id AS shot_id, sh.engine_id FROM segments s
                         LEFT JOIN shots sh ON sh.segment_id=s.id
                         ORDER BY s.position,sh.position,sh.id""").fetchall()
    if deferred:
        # This exception is used only for a registered, partial production plan.
        # Never hide a partially bound segment or a shot absent from the engine.
        if not scopes or [r['id'] for r in rows if r['shot_id'] is None] != list(deferred):
            raise ValueError('暂缓段落与未登记镜头的整段范围不符')
        rows = [r for r in rows if r['shot_id'] is not None]
    shots = board.get('shots') if isinstance(board, dict) else None
    if not isinstance(shots, list) or not shots or len(shots) != len(rows):
        raise ValueError('分镜须覆盖每个剧情段的全部镜头')
    groups = {s['id']: [] for s in segments}
    for row, shot in zip(rows, shots):
        if not row['engine_id'] or not isinstance(shot, dict) or row['engine_id'] != shot.get('id'):
            raise ValueError('各段镜号、顺序与引擎分镜不一致')
        groups[row['id']].append(shot)
    for i, segment in enumerate(segments):
        if segment['id'] in deferred:
            continue
        validate_group(project['api_seconds'], segment, groups[segment['id']], dynamic=dynamic(project),
                       native=config.get('audio_mode', 'native') == 'native')
        if deferred:
            from .scoped_preflight import check_segment
            check_segment(groups[segment['id']], scopes[i], native=config.get('audio_mode', 'native') == 'native')
