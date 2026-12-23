"""Bounded, version-fenced still samples for a completed video continuation.

Samples are evidence of selected instants only, never an audiovisual review.
"""
import json
import math
import shutil
import subprocess
import tempfile
from bisect import bisect_left
from itertools import zip_longest
from pathlib import Path

from .av_media import sha as _sha
from .engine import ENGINE


def _binary(name):
    local = ENGINE / '.venv/bin' / name
    return str(local) if local.is_file() else name


def frame_times(source, start_time=None):
    """Source seconds by decoded frame index, including variable-rate footage."""
    entries = 'frame=best_effort_timestamp_time:frame_side_data='
    if start_time is None:
        entries += ':format=start_time'
    command = [_binary('ffprobe'), '-v', 'error', '-protocol_whitelist', 'file,pipe', '-of', 'json',
               '-select_streams', 'v:0', '-read_intervals', '%+#65536', '-show_entries',
               entries, str(source)]
    frames = subprocess.run(command, capture_output=True, text=True, timeout=40, check=True)
    try:
        data = json.loads(frames.stdout)
        origin = float(data['format'].get('start_time', 0) if start_time is None else start_time)
        times = [round(float(row['best_effort_timestamp_time']) - origin, 6) for row in data['frames']]
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise ValueError('无法读取视频帧时标') from None
    if not times or len(times) >= 65536 or not all(math.isfinite(t) for t in times) or times != sorted(times):
        raise ValueError('无法核对视频帧时标')
    return times


def source_bounds(shot, duration):
    """The planned half-open interval in source seconds, bounded by the actual take."""
    shot = shot if isinstance(shot, dict) else {}
    edit = shot['edit'] if isinstance(shot.get('edit'), dict) else {}
    start = edit.get('in', 0)
    length = shot.get('seconds')
    default = min(length, duration) if type(length) in (int, float) and 0 < length < math.inf else duration
    end = edit.get('out', default)
    if not (type(start) in (int, float) and type(end) in (int, float)
            and 0 <= start < end < math.inf and start < duration):
        return 0.0, float(default)
    return float(start), float(min(end, duration))


def sample_targets(shot, duration):
    """Planned lookup times in *source* seconds. The final out point is exclusive."""
    from .film_timeline import reveal_windows
    shot = shot if isinstance(shot, dict) else {}
    start, end = source_bounds(shot, duration)
    key = {span for _, _, span in reveal_windows({}, shot, duration) if span}

    def spans(items):
        if not isinstance(items, list):
            return []
        result = []
        for item in items:
            if not isinstance(item, dict):
                continue
            a, b = item.get('at'), item.get('until')
            if type(a) in (int, float) and type(b) in (int, float) and start <= a < b <= end:
                result.append((a, b))
        return sorted(result, key=lambda span: (span not in key, -span[1]))

    execution = shot.get('execution')
    actions = spans(execution.get('cues') if isinstance(execution, dict) else None)
    lines = spans(shot.get('dialogue'))
    if not actions and not lines:
        return [start + (end - start) * i / 5 for i in range(5)] + [end]
    points = {start, end}
    # A reaction target is a place to look, not a claim about the performance.
    for action, line in zip_longest(actions, lines):
        targets = [action[1], action[1] + .2] if action else []
        if line:
            targets.extend((sum(line) / 2, line[1] + .2))
        if action:
            targets.append(max(action[0], action[1] - .2))
        for t in targets:
            points.add(min(t, end))
            if len(points) == 6:
                return sorted(points)
    return sorted(points)


def _frame_indices(times, targets):
    """Keep true presentation times, even with variable frame rate or very few frames."""
    left, right = bisect_left(times, targets[0]), bisect_left(times, targets[-1]) - 1
    if right < left:
        left, right = 0, len(times) - 1
    chosen = {left, right}
    for target in targets[1:-1]:
        index = bisect_left(times, target, left, right + 1)
        chosen.add(min((i for i in (index - 1, index) if left <= i <= right),
                       key=lambda i: abs(times[i] - target)))
    while len(chosen) < min(6, right - left + 1):
        indices = sorted(chosen)
        a, b = max(zip(indices, indices[1:]), key=lambda pair: pair[1] - pair[0])
        chosen.add((a + b) // 2)
    return sorted(chosen)


def review_attachment(db, path, project, segment, shot_id, codex_job_id):
    """Verify launch attestation and the same current video at review time."""
    from .engine import project_engine_dir
    from .executor import read_takes
    from .visual_attachments import launched_manifest
    job=db.execute("SELECT state,request_key FROM jobs WHERE id=? AND kind='codex'",(codex_job_id,)).fetchone()
    if not job or job['state'] not in ('running','completed'):raise ValueError('Codex 任务不可核实')
    request=job['request_key'] or ''
    event_id=request[6:].split(':retry:',1)[0] if request.startswith('local:') else ''
    event=db.execute("SELECT payload FROM events WHERE id=? AND kind='video_result'",(event_id,)).fetchone()
    if not event:raise ValueError('缺少视频结果接续')
    payload=json.loads(event['payload'])
    if (payload.get('segment_id'),payload.get('version'),payload.get('script_id'),payload.get('result'))!=(segment['id'],segment['version'],segment['script_id'],'completed'):
        raise ValueError('视频事件与当前版本不符')
    video=db.execute("SELECT * FROM jobs WHERE id=? AND kind IN ('video','video_retake')",(payload.get('job_id'),)).fetchone()
    if not video or (video['state'],video['segment_id'],video['shot_id'],video['segment_version'],video['script_id'])!=(
            'completed',segment['id'],shot_id,segment['version'],segment['script_id']):raise ValueError('视频任务与镜头不符')
    manifest,digest=launched_manifest(path,codex_job_id)
    matches=[item for item in manifest if item.get('video_job_id')==video['id'] and item.get('video_take_id')==video['engine_take']]
    if len(matches)!=1:raise ValueError('附图没有唯一对应视频')
    entry=matches[0];root=project_engine_dir({**dict(project),'path':str(path)}).resolve()
    if not root.is_relative_to(path.resolve()):raise ValueError('引擎目录不属于项目')
    shot=db.execute('SELECT engine_id FROM shots WHERE id=? AND segment_id=?',(shot_id,segment['id'])).fetchone()
    takes=[t for t in read_takes(root) if t.get('id')==video['engine_take']]
    if not shot or len(takes)!=1 or takes[0].get('shot_id')!=shot['engine_id'] or takes[0].get('status') not in ('downloaded','approved'):
        raise ValueError('引擎视频不匹配')
    take=takes[0];ref=take.get('file')
    if not isinstance(ref,str) or Path(ref).is_absolute():raise ValueError('视频文件路径无效')
    file=(root/ref).resolve()
    if not file.is_relative_to(root) or not file.is_file() or file.stat().st_size>200*1024*1024:raise ValueError('视频文件不可用')
    sha=entry.get('video_sha256')
    if not isinstance(sha,str) or take.get('sha256')!=sha or _sha(file)!=sha:raise ValueError('视频文件已变化')
    rel=str(file.relative_to(path.resolve()))
    if not db.execute("""SELECT 1 FROM assets WHERE kind='video' AND path=? AND shot_id=? AND segment_id=?
                         AND segment_version=? AND script_id=? AND state IN ('candidate','selected')""",
                      (rel,shot_id,segment['id'],segment['version'],segment['script_id'])).fetchone():
        raise ValueError('当前版本视频素材未登记')
    return {'job_id':codex_job_id,'video_job_id':video['id'],'video_take_id':video['engine_take'],
            'video_sha256':sha,'manifest_sha256':digest,'sample_sha256':entry['sha256'],
            'sample_times':entry.get('sample_times')}


def snapshot(project, production, job_id):
    """Return a temporary contact sheet and its source identifiers, or raise.

    Caller must clean the returned directory using visual_attachments.cleanup.
    """
    from .executor import read_takes
    root=Path(project['path']).resolve();production=Path(production).resolve()
    if not production.is_relative_to(root):raise ValueError('视频引擎目录不属于项目')
    job=next((j for j in project['jobs'] if j['id']==job_id and j['kind'] in ('video','video_retake')),None)
    if not job or job['state']!='completed' or not job.get('engine_take'):raise ValueError('视频任务尚未明确完成')
    segment=next((s for s in project['segments'] if s['id']==job['segment_id']),None)
    shot=next((s for s in project['shots'] if s['id']==job['shot_id'] and s['segment_id']==job['segment_id']),None)
    if not segment or not shot or (segment['version'],segment['script_id'])!=(job['segment_version'],job['script_id']):
        raise ValueError('视频所属段落版本已变化')
    takes=[t for t in read_takes(production) if t.get('id')==job['engine_take']]
    if len(takes)!=1 or takes[0].get('status') not in ('downloaded','approved') or takes[0].get('shot_id')!=shot['engine_id']:
        raise ValueError('视频引擎结果不匹配')
    take=takes[0];ref=take.get('file')
    if not isinstance(ref,str) or Path(ref).is_absolute():raise ValueError('视频文件路径无效')
    source=(production/ref).resolve()
    if not source.is_relative_to(production) or not source.is_file() or source.stat().st_size>200*1024*1024:
        raise ValueError('视频文件缺失或过大')
    expected=take.get('sha256')
    if not isinstance(expected,str) or len(expected)!=64 or _sha(source)!=expected:raise ValueError('视频文件摘要不匹配')
    relative=str(source.relative_to(root))
    if not any(a['kind']=='video' and a['path']==relative and a['shot_id']==shot['id'] and
               a['segment_id']==segment['id'] and a['segment_version']==segment['version'] and
               a['script_id']==segment['script_id'] and a['state'] in ('candidate','selected') for a in project['assets']):
        raise ValueError('视频未登记为当前版本素材')
    probe=subprocess.run([_binary('ffprobe'),'-v','error','-protocol_whitelist','file,pipe','-show_entries',
                          'format=duration,start_time:stream=codec_type','-of','json',str(source)],capture_output=True,text=True,timeout=20)
    try:
        metadata=json.loads(probe.stdout);duration=float(metadata['format']['duration'])
    except (ValueError,TypeError,KeyError):raise ValueError('无法读取视频时长') from None
    if probe.returncode or not math.isfinite(duration) or not 0.1<=duration<=120:raise ValueError('视频时长无效')
    streams=metadata.get('streams')
    audio_track=(any(s.get('codec_type')=='audio' for s in streams)
                 if isinstance(streams,list) and all(isinstance(s,dict) and isinstance(s.get('codec_type'),str) for s in streams)
                 and any(s.get('codec_type')=='video' for s in streams) else None)
    plan = {}
    if take.get('fingerprint'):
        from .edit_review import _current_shots
        clip = {'shot': shot['engine_id'], 'input_fingerprint': take['fingerprint']}
        plan = _current_shots(project, [clip]).get(shot['engine_id'], {})
    times = frame_times(source, metadata['format'].get('start_time'))
    indices = _frame_indices(times, sample_targets(plan, duration))
    directory=Path(tempfile.mkdtemp(prefix='flow-attached-observation-'))
    try:
        output=directory/'video-samples.png'
        select = '+'.join(f'eq(n,{n})' for n in indices)
        filters=f"select='{select}',scale=360:640:force_original_aspect_ratio=decrease,pad=360:640:(ow-iw)/2:(oh-ih)/2,tile=3x2:margin=6:padding=6:color=black"
        result=subprocess.run([_binary('ffmpeg'),'-nostdin','-hide_banner','-loglevel','error','-protocol_whitelist','file,pipe',
                               '-i',str(source),'-map','0:v:0','-vf',filters,'-frames:v','1','-y',str(output)],
                              capture_output=True,timeout=40)
        if result.returncode or not output.is_file() or output.stat().st_size>25*1024*1024:
            raise ValueError('视频抽帧失败')
        if _sha(source)!=expected:raise ValueError('抽帧期间视频已变化')
        return str(directory),str(output),{'job_id':job_id,'take_id':take['id'],'source_sha256':expected,
                                          'movie':str(source),'shot':plan,'sample_times':[times[i] for i in indices],
                                          'duration':duration,'audio_track':audio_track,'sha256':_sha(output)}
    except BaseException:
        shutil.rmtree(directory,ignore_errors=True)
        raise
