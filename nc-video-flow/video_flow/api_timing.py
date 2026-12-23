"""Keep source request lengths separate from editorial time."""
import math


def _finite(value):
    return type(value) in (int, float) and abs(value) < 1e12 and math.isfinite(value)


def validate_segments(seconds, segments):
    """An arbitrary number of planned cuts may belong to one dramatic segment."""
    if type(seconds) is not int or not 1 <= seconds <= 15:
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


def validate_shot(seconds, shot):
    if type(shot.get('seconds')) not in (int, float) or shot['seconds'] != seconds:
        raise ValueError(f"{shot.get('id','')} 原片须为 {seconds} 秒，剪入范围用 edit.in 和 edit.out 指定")
    return kept_seconds(shot)


def validate_group(seconds, segment, shots):
    retained = math.fsum(validate_shot(seconds, shot) for shot in shots)
    expected = segment['end'] - segment['start']
    if not shots or abs(retained - expected) > 1e-6:
        name = shots[0].get('id', '') if shots else ''
        raise ValueError(f'{name} 所在段剪入时长合计 {retained:g} 秒，与段落预剪 {expected:g} 秒不符')


def validate_config(project, config):
    if (not isinstance(config, dict) or type(config.get('api_seconds')) is not int
            or config['api_seconds'] != project['api_seconds'] or not _finite(config.get('target_seconds'))
            or abs(config['target_seconds'] - project['duration']) > 1e-6):
        raise ValueError('引擎单条秒数或全片时长与看板不一致，请重新同步制作配置')


def validate_board(db, project, config, scopes, board):
    """Verify source IDs, segment boundaries, and retained time in one pass."""
    validate_config(project, config)
    segments = db.execute('SELECT id,position,start,end FROM segments ORDER BY position').fetchall()
    total = validate_segments(project['api_seconds'], segments)
    if (not segments or abs(project['duration'] - total) > 1e-6
            or (scopes is not None and [r['id'] for r in segments] != [s['id'] for s in scopes])):
        raise ValueError('预剪段落与看板顺序或总时长不一致')
    rows = db.execute("""SELECT s.id, sh.engine_id FROM segments s
                         LEFT JOIN shots sh ON sh.segment_id=s.id
                         ORDER BY s.position,sh.position,sh.id""").fetchall()
    shots = board.get('shots') if isinstance(board, dict) else None
    if not isinstance(shots, list) or len(shots) != len(rows):
        raise ValueError('分镜须覆盖每个剧情段的全部镜头')
    groups = {s['id']: [] for s in segments}
    for row, shot in zip(rows, shots):
        if not row['engine_id'] or not isinstance(shot, dict) or row['engine_id'] != shot.get('id'):
            raise ValueError('各段镜号、顺序与引擎分镜不一致')
        groups[row['id']].append(shot)
    for segment in segments:
        validate_group(project['api_seconds'], segment, groups[segment['id']])
