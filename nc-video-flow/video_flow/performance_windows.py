"""Locate short real-time replays. Planning, measured signals and human observations stay distinct."""
import json
from pathlib import Path

from . import av_media, dialogue_audio
from .dialogue_timing import dialogue_windows, project


def locate(shot, clip, start, end, duration):
    """Use playback time, retaining the response even when it falls across a cut."""
    if clip.get('placeholder') or clip.get('padding') or not shot:
        return []
    source = clip.get('source_in', clip.get('in', 0))
    if type(source) not in (int,float) or not 0 <= start < end <= duration+.00001:
        return []
    out = clip.get('source_out', clip.get('out', end-start+source))
    windows = []
    def add(label, left, right):
        lo, hi = round(max(0, left), 3), round(min(duration, right), 3)
        if lo < hi:
            windows.append(dict(label=label, start=lo, end=hi))

    execution = shot.get('execution')
    cues = execution.get('cues') if isinstance(execution, dict) else None
    for cue in cues if isinstance(cues, list) else ():
        if not isinstance(cue, dict):continue
        bounds = project(cue.get('at'), cue.get('until'), source, out, start, end)
        if bounds and start <= bounds[0] < bounds[1] <= end:
            a, b = bounds
            add('动作与反馈', max(a-.2, b-1.1), b+.55)
    lines = shot.get('dialogue')
    if isinstance(lines, list):
        for row in dialogue_windows(lines, clip, start, end):
            if row.get('complete'):
                if row['end']-row['start'] > 1.2+1e-6:
                    add('起句与气口', row['start']-.35, row['start']+.85)
                add('收声与反应', max(row['start']-.15, row['end']-1.2), row['end']+.65)
    # A single expression or a held shot may carry the whole beat.
    if not windows:
        add('观察表演', max(start, end-1.5), end+.2)
    return windows


def highlights(rows):
    """Bound the model's second look while the local player keeps all the windows."""
    if not rows:return []
    rows=sorted(rows,key=lambda r:r['start'])
    selection=[rows[0],rows[-1]]
    for label in ('动作与反馈','收声与反应','起句与气口','观察表演'):
        match=next((r for r in reversed(rows) if r['label']==label),None)
        if match:selection.append(match)
    unique=[r for i,r in enumerate(selection) if r not in selection[:i]]
    return sorted(unique[:4],key=lambda r:r['start'])


def _guide(movie, windows):
    if not windows:return ''
    text='、'.join(f"{r['label']} {r['start']:g}–{r['end']:g} 秒" for r in windows)
    return ('\n原速回看同版文件 '+json.dumps(str(movie),ensure_ascii=False)+'。优先看听 '+text+
            '。先原速看因果与停顿，再慢看受力、眼神、收口和听者反应。'
            '具备本地音视频读取能力才报告实见实听，分开写时码与依据。仅有附图或信号时，格间动作、原声和口型留待核。')


def take(source):
    """Measure the actual short take once. No ASR, external calls or derived media."""
    try:
        movie=Path(source['movie'])
        duration=source['duration']
        if not 0<duration<=120 or not movie.is_file():return ''
        rows=locate(source.get('shot'),{},0,duration,duration)
        if not rows:
            rows=[dict(label='核对出点',start=max(0,duration-1.5),end=duration)]
        rows=highlights(rows)
        motion=av_media.motion_samples(movie,rows)
        state,track=dialogue_audio._decode(movie,duration,None) if source['audio_track'] else ('unavailable',None)
        if av_media.sha(movie)!=source['source_sha256']:return '\n原片变化，视听窗口失效，待核。'
        measured=[]
        for row,signal in zip(rows,motion):
            a,b=row['start'],row['end']
            audio=dialogue_audio._measure(track,a,b) if state=='measured' and track[2]+.03>=b else None
            level=f"{audio['rms_dbfs']:g} dBFS" if audio else '未测得'
            freeze=signal.get('near_still_seconds')
            held=f'{freeze:g} 秒' if freeze is not None and signal.get('samples',0)>1 else '未测得'
            measured.append(f'{a:g} 秒起，声音均方根 {level}，最长近静止 {held}')
        return _guide(movie,rows)+'\n实测定位参考，低电平不等于无对白，静止也可能是表演。'+'。'.join(measured)
    except (ValueError,KeyError,TypeError,OSError,OverflowError,AttributeError):
        return '\n原片原速复看窗口待核。'


def cut(sample):
    if not sample.get('movie'):return ''
    rows=[]
    frame=0
    fps=sample['fps']
    for clip in sample['clips']:
        start=frame/fps
        frame+=clip['frame_count']
        shot=sample['shots'].get(clip['shot'])
        rows.extend(locate(shot,clip,start,frame/fps,sample['duration']))
    return _guide(sample['movie'],highlights(rows))
