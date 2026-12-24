"""Map source seconds to an edited clip. Listening evidence is already in edit time."""
import math


def _span(a, b):
    return type(a) in (int, float) and type(b) in (int, float) and 0 <= a < b < math.inf


def project(a, b, source, out, start, end):
    """Unclipped bounds for a constant-speed edit, in preview seconds."""
    if not (_span(a, b) and _span(source, out) and _span(start, end)):
        return None
    scale = (end - start) / (out - source)
    return start + (a - source) * scale, start + (b - source) * scale


def _pair(row, left, right):
    if isinstance(row, dict) and _span(row.get(left), row.get(right)):
        return row[left], row[right]
    return None, None


def dialogue_windows(lines, clip, start, end):
    """One result per script line, preserving the plan separately from editor marks.

    Marks refer to source media in script order. An ambiguous assignment cannot
    safely fall back to plan times for a silence or sync finding.
    """
    source = clip.get('source_in', clip.get('in', 0))
    out = clip.get('source_out', clip.get('out'))
    if 'source_out' not in clip and 'out' not in clip and type(source) in (int, float):
        out = source + (end - start)
    if 'audio_in' in clip and _span(source, out):
        length = out - source
        source = clip['audio_in']
        out = source + length if type(source) in (int, float) else None
    decision = clip.get('decision')
    marked = isinstance(decision, dict) and 'lines' in decision
    marks = decision['lines'] if marked else None
    if marked:
        marks = ([_pair(m, 'start', 'end') for m in marks]
                 if isinstance(marks, list) and len(marks) == len(lines) else [])
        if any(a is None for a, _ in marks) or any(x[0] > y[0] for x, y in zip(marks, marks[1:])):
            marks = []
    result = []
    for i, line in enumerate(lines):
        plan = _pair(line, 'at', 'until')
        mark = marks[i] if marks else (None, None)
        a, b = mark if marked else plan
        window = dict(at=plan[0], until=plan[1], timing_source='unknown',
                      start=None, end=None, trimmed=None, cut_at=None)
        if marked:
            window.update(marked_start=mark[0], marked_end=mark[1])
        result.append(window)
        projected = project(a, b, source, out, start, end)
        if not projected or clip.get('placeholder') or clip.get('padding'):
            continue
        left, right = projected
        lo, hi = round(max(start, left), 6), round(min(end, right), 6)
        # Audio warnings tolerate 50 ms of edge jitter. Story beats require
        # both endpoints to survive, including a very short final syllable.
        trimmed = lo - left > .050001 or right - hi > .050001 or hi <= lo
        window.update(timing_source='marked' if marked else 'planned', trimmed=trimmed,
                      complete=source <= a < b <= out and lo < hi,
                      cut_at=(start if left < start else end) if trimmed else None)
        if lo < hi:
            window.update(start=lo, end=hi)
    return result


def dialogue_window(line, start, end, source_in=0, source_out=None):
    """Compatibility entry point for a single planned line at normal or edited speed."""
    clip = dict(source_in=source_in)
    if source_out is not None:
        clip['source_out'] = source_out
    return dialogue_windows([line], clip, start, end)[0]
