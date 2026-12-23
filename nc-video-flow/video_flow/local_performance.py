"""Attach local, timestamped playback hints. Never infer identity or a review status."""
from __future__ import annotations

import math
import re
import unicodedata
from difflib import SequenceMatcher

from .dialogue_timing import dialogue_windows


def _num(x):
    return type(x) in (float, int) and -1e8 < x < 1e8 and math.isfinite(x)


def _observations(probe, key):
    if isinstance(probe, dict) and probe.get('state') == 'measured' and isinstance(probe.get(key), list):
        return [x for x in probe[key] if isinstance(x, dict)]
    return None


def _tokens(text):
    text = unicodedata.normalize('NFKC', text).casefold()
    return re.findall(r'[\u3400-\u9fff]|[^\W_\u3400-\u9fff]+', text)


def _join(words):
    text = ' '.join(w['word'] for w in words)
    return re.sub(r'(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])', '', text)


def _issue(clip, code, time, message, level='info'):
    clip['issues'].append(dict(code='local_' + code, level=level, time=round(time, 3), message=message))


def _windows(clip, lines):
    """Standalone probes may also receive explicit, already edited start/end pairs."""
    start, end = clip['start'], clip['end']
    windows = dialogue_windows(lines, clip, start, end)
    for line, window in zip(lines, windows):
        a, b = window['start'], window['end']
        if ('timing_source' not in line and 'at' not in line and 'until' not in line
                and 'decision' not in clip and not clip.get('padding')):
            a, b = line.get('start'), line.get('end')
        yield (a, b) if _num(a) and _num(b) and start <= a < b <= end else None


def _low(word):
    return word['confidence'] is None or word['confidence'] < .6


def _speech(clip, lines, windows, measured):
    words = clip['speech_segments']
    if not measured:
        if lines:
            _issue(clip, 'speech_unavailable', clip['start'], '本机语音识别不可用，需逐句回听')
        return
    weak = [w for w in words if _low(w)]
    if weak:
        w = weak[0]
        _issue(clip, 'speech_uncertain', max(w['start'], clip['start']),
               f'“{w["word"][:32]}”识别置信度不足，需回听核对', 'warning')
    if not lines and words:
        _issue(clip, 'unexpected_speech', max(clip['start'], words[0]['start']),
               '这段未记录对白，识别到疑似语音，需排查环境声或跨镜对白')
    for index, (line, window) in enumerate(zip(lines, windows), 1):
        if window is None:
            if not words:
                _issue(clip, 'speech_unconfirmed', clip['start'], f'第 {index} 句缺有效时窗，需逐句回听')
            continue
        a, b = window
        selected = [w for w in words if w['start'] < b + .15 and w['end'] > a - .15]
        if not selected:
            _issue(clip, 'speech_unconfirmed', a, f'第 {index} 句附近没有识别文字，不能确定是否漏说，需回听')
            continue
        text = line.get('text')
        if not isinstance(text, str) or not text.strip():
            continue
        expected = _tokens(text)
        observed = _tokens(_join(selected))
        if not expected or not observed or max(len(expected), len(observed)) > 512:
            continue
        # A matching prefix followed by an absent clause is more actionable than
        # a whole-line similarity score. Rewind over an uncertain final ASR span.
        parts = [s.strip() for s in re.split(r'[。！？.!?；;]+', text) if s.strip()]
        tail = _tokens(parts[-1]) if len(parts) > 1 else []
        if len(tail) >= 2 and len(expected) - len(tail) >= 3:
            prefix = expected[:-len(tail)]
            if (SequenceMatcher(None, prefix, observed, autojunk=False).ratio() >= .75
                    and observed[-len(tail):] != tail and not set(tail).intersection(observed[len(prefix):])):
                last = selected[-1]
                seek = last['start'] if _low(last) else min(last['end'], b - .3)
                _issue(clip, 'speech_tail_unconfirmed', max(a, seek),
                       f'识别结果未覆盖末句“{parts[-1][:48]}”，可能漏识或漏说，请回听至剪点', 'warning')
                continue
        if (len(expected) >= 3 and not all(_low(w) for w in selected)
                and SequenceMatcher(None, expected, observed, autojunk=False).ratio() < .45):
            _issue(clip, 'speech_difference', a, f'第 {index} 句与自动识别文字差异较大，需回听核对', 'warning')


def _mouth(clip, lines, windows, measured):
    samples = clip['mouth_samples']
    visible = [line for line in lines if line.get('delivery') == 'on_screen']
    if not lines:
        clip['mouth_note'] = '未记录对白，口部变化不能证明有人说话。'
        return
    if not visible:
        clip['mouth_note'] = ('仅计划同场画外声，需回听声源并查看听者反应。'
                              if all(line.get('delivery') == 'offscreen_in_scene' for line in lines)
                              else '画内或画外发声方式未明确，需回看。')
        return
    visible_windows = [w for line, w in zip(lines, windows) if w and line.get('delivery') == 'on_screen']
    selected = [s for s in samples if any(a <= s['time'] < b for a, b in visible_windows)]
    count = sum(bool(s['faces']) for s in selected)
    if not measured or count < 2:
        clip['mouth_note'] = '画内对白时段口部采样不足，需回看。'
        return
    notes=[]
    for index,(line,window) in enumerate(zip(lines,windows),1):
        if line.get('delivery')!='on_screen' or not window:continue
        a,b=window
        # Never compare two different lines across a speaker change.
        best=_largest_opening([x for x in selected if a<=x['time']<b])
        if not best:continue
        _,lo,hi,x=best
        place='左侧' if x<.4 else '右侧' if x>.6 else '中部'
        label=f'第 {index} 句时窗内' if len(lines)>1 else ''
        note=f'{label}{lo:.2f}–{hi:.2f} 秒画面{place}口部开合变化较大'
        notes.append(note)
        _issue(clip,'mouth_replay',lo,note+'，需回看说话人和口型')
        line['mouth_cue']=dict(start=lo,end=hi,position=place,
                               replay_start=max(clip['start'],round(lo-.36,3)),
                               replay_end=min(clip['end'],round(hi+.36,3)))
    clip['mouth_note']=('。'.join(notes)+'。请对照原声复核。' if notes else
                        f'有 {count} 帧可见口部，未定位可靠的变化时刻，需回看。')


def _largest_opening(selected):
    # Adjacent spatially close landmarks are playback candidates, not face IDs.
    best = None
    for before, after in zip(selected, selected[1:]):
        if not 0 < after['time'] - before['time'] <= .16:
            continue
        for p in before['faces']:
            nearby = [q for q in after['faces'] if .65 < q['w'] / p['w'] < 1.55
                      and math.hypot(q['x'] - p['x'], q['y'] - p['y']) < min(.10, p['w'] * .5)]
            if len(nearby) == 1:
                change = abs(nearby[0]['open'] - p['open'])
                if change >= .05 and (best is None or change > best[0]):
                    best = (change, before['time'], after['time'], p['x'])
    return best


def annotate(clips, speech, faces):
    """Refresh only local probe fields in-place. Times stay in preview seconds."""
    raw_words, raw_frames = _observations(speech, 'words'), _observations(faces, 'frames')
    words, frames = [], []
    for w in raw_words or ():
        a, b, text, conf = (w.get(k) for k in ('start', 'end', 'word', 'confidence'))
        if _num(a) and _num(b) and 0 <= a < b and isinstance(text, str) and text.strip():
            words.append(dict(start=round(a, 6), end=round(b, 6), word=text.strip(),
                              confidence=round(conf, 6) if _num(conf) and 0 <= conf <= 1 else None))
    for frame in raw_frames or ():
        t = frame.get('time')
        if not _num(t) or t < 0 or not isinstance(frame.get('faces'), list):
            continue
        valid = []
        for obs in frame['faces']:
            if not isinstance(obs, dict):
                continue
            face = {k: obs.get(k) for k in ('x', 'y', 'w', 'open')}
            if (all(_num(v) for v in face.values()) and 0 < face['w'] <= 1 and face['open'] >= 0
                    and 0 <= face['x'] <= 1 and 0 <= face['y'] <= 1):
                valid.append({k: round(v, 5) for k, v in face.items()})
        frames.append(dict(time=round(t, 6), faces=valid))
    frames.sort(key=lambda f: f['time'])
    words.sort(key=lambda w: w['start'])
    for i, clip in enumerate(clips):
        clip.update(transcript='', speech_segments=[], mouth_samples=[], mouth_note='',
                    issues=[x for x in clip.get('issues', []) if not x.get('code', '').startswith('local_')])
        lines = [line for line in clip.get('dialogue') or [] if isinstance(line, dict)]
        for line in lines:line.pop('mouth_cue',None)
        a, b = clip.get('start'), clip.get('end')
        if clip.get('placeholder') or not (_num(a) and _num(b) and 0 <= a < b):
            continue
        # Assign each word only once, even when its estimated duration crosses a cut.
        clip['speech_segments'] = [w for w in words if a <= (w['start'] + w['end']) / 2 < b]
        clip['transcript'] = _join(clip['speech_segments'])
        clip['mouth_samples'] = [f for f in frames if a <= f['time'] < b]
        windows = list(_windows(clip, lines))
        _speech(clip, lines, windows, raw_words is not None)
        _mouth(clip, lines, windows, raw_frames is not None)
        if i and not clips[i-1].get('placeholder') and clips[i-1].get('end') == a:
            if any(w['start'] < a - .03 and w['end'] > a + .03 for w in words):
                _issue(clip, 'speech_cross_cut', a, '识别词时窗跨越剪点，需回听声音衔接')
    return clips
