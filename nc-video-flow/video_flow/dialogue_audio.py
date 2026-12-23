"""Local measurements of preview audio. No speech, speaker or lip-sync verdicts."""
from __future__ import annotations

import math
import subprocess
import tempfile
from array import array
from pathlib import Path

from .engine import environment


_RATE = 48000
_BLOCK = 1440  # 30 ms, all channels measured separately before aggregation
_STEP = _BLOCK / _RATE
_QUIET = -55.0
_EDGE = .12
_MAX_SECONDS = 7200
_MAX_INTERVALS = 32


def _number(value):
    try:
        n = float(value)
        if not isinstance(value, bool) and math.isfinite(n):
            return n
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def _decode(video, duration, ffmpeg):
    """Spool only ffmpeg statistics, never PCM. Two float arrays cost <1 MiB/hour."""
    if not 0 < duration <= _MAX_SECONDS:
        return 'unavailable', None
    env = environment(provider=False)
    filters = (f'aresample={_RATE}:async=1:first_pts=0,atrim=end={duration:.6f},'
               f'asetnsamples=n={_BLOCK}:p=0,'
               'astats=metadata=1:reset=1:measure_perchannel=none:'
               'measure_overall=RMS_level+Peak_level+Number_of_samples,ametadata=print:file=-')
    cmd = [str(ffmpeg or env.get('FFMPEG_BIN') or 'ffmpeg'), '-nostdin', '-hide_banner',
           '-loglevel', 'error', '-nostats', '-protocol_whitelist', 'file,pipe',
           *(['-f','mov'] if Path(video).suffix.lower()=='.mp4' else []),
           '-t', f'{duration:.6f}', '-i', str(Path(video).absolute()), '-map', '0:a:0',
           '-vn', '-sn', '-dn', '-af', filters, '-f', 'null', '-']
    levels, peaks = array('f'), array('f')
    try:
        with tempfile.TemporaryFile() as log, tempfile.TemporaryFile() as err:
            result = subprocess.run(cmd, stdout=log, stderr=err, env=env, timeout=120)
            err.seek(0)
            error = err.read(4096)
            if result.returncode or error:
                if b'matches no streams' in error or b'does not contain any stream' in error:
                    return 'no_audio', None
                return 'unavailable', None
            log.seek(0)
            fields = {}
            for line in log:
                if not line.startswith(b'lavfi.astats.Overall.'):
                    continue
                key, _, value = line.strip().partition(b'=')
                fields[key.rsplit(b'.', 1)[1]] = float(value)
                if len(fields) == 3:
                    level, peak, count = (fields[k] for k in (b'RMS_level', b'Peak_level', b'Number_of_samples'))
                    if not (level < math.inf and peak < math.inf and 0 < count <= _BLOCK):
                        return 'unavailable', None
                    levels.append(max(-120., level))
                    peaks.append(max(-120., peak))
                    fields.clear()
                    if len(levels) > math.ceil(duration / _STEP) + 1:
                        return 'unavailable', None
        if not levels or fields:
            return 'unavailable', None
        return 'measured', (levels, peaks, (len(levels) - 1) * _STEP + count / _RATE)
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return 'unavailable', None


def _measure(track, start, end, *, intervals=False):
    """Weight partial 30 ms blocks by their overlap with the requested window."""
    levels, peaks, covered = track
    end = min(end, covered)
    if end <= start:
        return None
    peak = -120.
    power = quiet = high = 0.
    first_high = None
    spans = []
    truncated = False
    since = None
    for i in range(int(start / _STEP), min(len(levels), math.ceil(end / _STEP))):
        lo, hi = max(start, i * _STEP), min(end, (i + 1) * _STEP)
        if hi <= lo:
            continue
        power += (hi - lo) * 10 ** (levels[i] / 10)
        peak = max(peak, peaks[i])
        if peaks[i] >= -.1:
            if first_high is None:
                first_high = lo
            high += hi - lo
        if levels[i] < _QUIET:
            quiet += hi - lo
            if since is None:
                since = lo
        if intervals and since is not None and (levels[i] >= _QUIET or hi >= end):
            stop = lo if levels[i] >= _QUIET else hi
            if stop - since >= .18 - 1e-6:
                if len(spans) < _MAX_INTERVALS:
                    spans.append({'start': round(since, 3), 'end': round(stop, 3)})
                else:
                    truncated = True
            since = None
    return dict(rms_dbfs=round(10 * math.log10(max(1e-12, power / (end - start))), 1),
                peak_dbfs=round(peak, 1), silence_ratio=round(quiet / (end - start), 3),
                silence_intervals=spans, silence_truncated=truncated, high_peak_seconds=round(high, 3),
                first_high=first_high)


def _issue(row, code, level, message, time):
    row['issues'].append(dict(code=code, level=level, message=message, time=round(time, 3)))


def dialogue_window(line, start, end, source_in=0):
    """Map the planned source interval to preview time without claiming it was heard."""
    at = _number(line.get('at')) if isinstance(line, dict) else None
    until = _number(line.get('until')) if isinstance(line, dict) else None
    source_in = _number(source_in)
    if at is None or until is None or not 0 <= at < until or source_in is None or source_in < 0:
        return dict(at=None, until=None, start=None, end=None, trimmed=None, cut_at=None)
    a, b = start + (at - source_in), start + (until - source_in)
    lo, hi = round(max(start, a), 6), round(min(end, b), 6)
    trimmed = lo - a > .050001 or b - hi > .050001 or hi <= lo
    return dict(at=at, until=until, start=lo if lo < hi else None, end=hi if lo < hi else None,
                trimmed=trimmed, cut_at=(start if a < start else end) if trimmed else None)


def _dialogue(row, lines, start, end, source_in, track):
    timed = []
    for index, line in enumerate(lines, 1):
        planned = dialogue_window(line,start,end,source_in)
        lo, hi = planned['start'], planned['end']
        window = dict(index=index, start=lo, end=hi, trimmed=planned['trimmed'], silence_ratio=None)
        row['dialogue_windows'].append(window)
        if planned['trimmed']:
            _issue(row, 'dialogue_trimmed', 'blocker' if lo is None else 'warning',
                   f'第 {index} 句计划时窗被完全剪去' if lo is None else f'第 {index} 句计划时窗被部分裁切，需试听',
                   planned['cut_at'])
        if lo is None:
            continue
        timed.append((lo, hi))
        if track is not None and hi <= track[2] + 1e-6:
            measurement = _measure(track, lo, hi)
            if measurement:
                ratio = measurement['silence_ratio']
                window['silence_ratio'] = ratio
                if ratio >= .9 and hi - lo >= .18:
                    _issue(row, 'silent_dialogue', 'blocker' if hi - lo >= .5 else 'warning',
                           f'第 {index} 句计划时窗内至少九成为低电平，需试听核对', lo)
    if any(w['trimmed'] is None for w in row['dialogue_windows']):
        _issue(row, 'dialogue_timing_missing', 'info', '对白缺少有效源时窗，无法逐句核对', start)
        if row['status'] == 'measured' and row['silence_ratio'] == 1 and end - start >= .5:
            _issue(row, 'silent_dialogue', 'warning', '有计划对白但全镜低电平，需试听核对', start)
    if timed and len(timed) == len(lines):
        last = max(b for _, b in timed)
        gap = row['reaction_gap_seconds'] = round(end - last, 3)
        if not any(w['trimmed'] for w in row['dialogue_windows']):
            if gap < .12:
                _issue(row, 'dialogue_near_cut', 'warning', '计划句尾距剪点不足 120 毫秒，需试听尾音', last)
            elif gap < .25:
                _issue(row, 'short_reaction_gap', 'info', '计划句尾到剪点的反应停顿不足 250 毫秒，需核对节奏', last)


def analyze_audio(video: Path, clips: list[dict], *, ffmpeg=None) -> list[dict]:
    """Return preview-time measurements aligned with clips, including placeholders.

    Silence is RMS below -55 dBFS, displayed spans must last at least 180 ms.
    Levels are floored at -120 dBFS. Sound includes music, noise and effects.
    """
    bounds = [(_number(c.get('start')), _number(c.get('end'))) for c in clips]
    duration = max((end for c, (start, end) in zip(clips, bounds) if not c.get('placeholder')
                    and None not in (start, end) and 0 <= start < end), default=0.)
    status, track = _decode(video, duration, ffmpeg) if duration else ('unavailable', None)
    rows = []
    for i, (clip, (start, end)) in enumerate(zip(clips, bounds)):
        row = dict(shot=clip.get('shot'), status=status, issues=[], rms_dbfs=None, peak_dbfs=None,
                   silence_ratio=None, silence_intervals=[], silence_truncated=False, head_active=None,
                   tail_active=None, head_dbfs=None, tail_dbfs=None, coverage_seconds=None,
                   high_peak_seconds=None, reaction_gap_seconds=None, dialogue_windows=[])
        rows.append(row)
        if clip.get('placeholder'):
            row['status'] = 'placeholder'
            _issue(row, 'placeholder_audio', 'info', '占位镜头没有可核对的原片声音', max(0., start or 0.))
            continue
        if None in (start, end) or not 0 <= start < end:
            row['status'] = 'unavailable'
            _issue(row, 'audio_timeline_invalid', 'warning', '预览时间无效，声音待核实', max(0., start or 0.))
            continue
        lines = clip.get('dialogue') or []
        if status == 'no_audio':
            _issue(row, 'missing_audio', 'blocker' if lines else 'warning', '预览文件没有音轨', start)
        elif track is None:
            _issue(row, 'audio_unavailable', 'warning', '无法读取预览音量，声音待核实', start)
        else:
            covered = track[2]
            row['coverage_seconds'] = round(max(0., min(end, covered) - start), 3)
            if covered < end - .001 or covered <= start:
                row['status'] = 'partial'
                _issue(row, 'audio_incomplete', 'warning', '音轨未覆盖整镜，缺失部分待核实', max(start, covered))
            metrics = _measure(track, start, end, intervals=True)
            if metrics:
                high_time = metrics.pop('first_high')
                row.update(metrics)
                if metrics['high_peak_seconds'] >= .09:
                    _issue(row, 'audio_peak', 'warning', '多帧峰值接近或超过 0 dBFS，需试听失真', high_time)
            for side, a, b in [('head', start, min(start + _EDGE, end)), ('tail', max(start, end - _EDGE), end)]:
                edge = _measure(track, a, b) if covered >= b - .001 else None
                if edge:
                    row[side + '_dbfs'] = edge['rms_dbfs']
                    row[side + '_active'] = edge['rms_dbfs'] >= _QUIET
            if i and row['head_active'] and rows[i - 1]['tail_active'] and abs(bounds[i - 1][1] - start) <= .001:
                delta = row['head_dbfs'] - rows[i - 1]['tail_dbfs']
                if abs(delta) >= 15:
                    _issue(row, 'cut_level_jump', 'warning', f'剪点前后 120 毫秒响度相差 {abs(delta):.1f} dB，需试听', start)
        _dialogue(row, lines, start, end, _number(clip.get('source_in', 0)), track)
    return rows
