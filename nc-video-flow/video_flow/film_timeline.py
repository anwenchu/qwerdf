"""Bounded second-pass viewing guide. No media I/O, scores or edit decisions."""
import math
import re


def _number(x):
    return type(x) in (int, float) and 0 <= x < math.inf


def _text(value, limit=18):
    if not isinstance(value, str):
        return ''
    text = ' '.join(value.split())
    return text[:limit] + ('…' if len(text) > limit else '')


def _dict(value):
    return value if isinstance(value, dict) else {}


def _windows(items, source, out, start, duration, *, planned):
    """Map complete source windows only. Never infer a landing from a cut-off beat."""
    if not isinstance(items, list):
        return [], False
    result = []
    keys = ('at', 'until') if planned else ('start', 'end')
    for item in items:
        a, b = (_dict(item).get(k) for k in keys)
        if _number(a) and _number(b) and source <= a < b <= out:
            scale = duration / (out - source)
            result.append((start + (a-source)*scale, start + (b-source)*scale, item))
    return sorted(result, key=lambda w: w[0]), len(result) == len(items)


def _edges(items):
    return items if len(items) <= 2 else [items[0], items[-1]]


def reveal_windows(clip, shot, duration):
    """Locate the director's three story beats in edited time, without guessing at sound."""
    reveal = _dict(_dict(shot.get('cinema')).get('reveal'))
    if not reveal or clip.get('placeholder') or clip.get('padding'):
        return []
    source = clip.get('in', 0)
    if not _number(source):
        return []
    out = clip.get('out', source + duration)
    if not _number(out) or out <= source:
        return []
    args = (source, out, 0, duration)
    cues, _ = _windows(_dict(shot.get('execution')).get('cues', []), *args, planned=True)
    lines = shot.get('dialogue', [])
    marks = _dict(clip.get('decision')).get('lines')
    # The editor records one source window per native line, in script order.
    if marks is not None:
        lines = [dict(_dict(mark), text=_dict(line).get('text')) for mark, line in zip(marks, lines)] if (
            isinstance(lines, list) and isinstance(marks, list) and len(marks) == len(lines)) else []
    dialogue, _ = _windows(lines, *args, planned=marks is None)
    result = []
    for role, label in (('hook', '开场'), ('turn', '转折'), ('payoff', '回报')):
        phrase = reveal.get(role)
        if not isinstance(phrase, str) or not phrase.strip():
            continue
        matches = {(a, b) for rows, field in ((cues, 'cue'), (dialogue, 'text'))
                   for a, b, item in rows if isinstance(item.get(field), str) and phrase.strip() in item[field]}
        # An ambiguous or unscheduled event can guide a whole-shot check only.
        result.append((label, _text(phrase), matches.pop() if len(matches) == 1 else None))
    return result


def _audio(av, sha, clips, duration):
    av = _dict(av)
    summary = _dict(av.get('summary', av))
    if (not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{64}', sha)
            or av.get('video_sha256') != sha or summary.get('shots') != len(clips)
            or summary.get('cuts') != len(clips)-1
            or not all(type(summary.get(k)) is int and summary[k] >= 0 for k in ('failed', 'unverified'))):
        return '缺同版音画检查，实听和同步待核。'
    note = f"同版音画检查未通过{summary['failed']}项，待核{summary['unverified']}项。"
    # A saved summary has no decoded levels. Never reconstruct them from dialogue plans.
    rows = av.get('clips')
    if isinstance(rows, list) and [_dict(r).get('shot') for r in rows] == [c['shot'] for c in clips]:
        quiet = []
        for r, c in zip(rows, clips):
            audio = _dict(r.get('audio'))
            spans = audio.get('silence_intervals')
            if c.get('placeholder') or audio.get('status') != 'measured' or not isinstance(spans, list):
                continue
            for span in spans:
                a, b = _dict(span).get('start'), _dict(span).get('end')
                if _number(a) and _number(b) and a < b <= duration:
                    quiet.append((b-a, a, b))
        if quiet:
            _, a, b = max(quiet)
            note += f'实测低电平片段 {a:.2f}–{b:.2f}，回听环境声和尾音。'
    findings = summary.get('findings')
    if isinstance(findings, list):
        for item in findings:
            t = _dict(item).get('time')
            if _number(t) and t <= duration and item.get('level') in ('blocker', 'warning'):
                note += f"优先回查 {t:.2f} 秒「{_text(item.get('message'), 38)}」。"
                break
    return note


def build(clips, fps, shots, *, target_seconds=None, av=None, video_sha256=None):
    """Use a verified manifest and only shots matched by edit_review._current_shots."""
    if (not clips or not _number(fps) or not fps
            or any(type(c.get('frame_count')) is not int or c['frame_count'] <= 0 for c in clips)):
        return '预览帧数或帧率缺失，无法定位整片节奏。'
    count = len(clips)
    total = sum(c['frame_count'] for c in clips)
    duration = total / fps
    header = f'复看定位（成片秒）共{count}镜，{total}帧，{duration:.2f}秒'
    if _number(target_seconds) and target_seconds:
        header += f'，目标{target_seconds:g}秒'
        if not math.isclose(duration, target_seconds, abs_tol=1e-6):
            header += f'，相差{duration-target_seconds:+.2f}秒'
    rows, gaps, unknown, key_shots = [], [], [], []
    offset = 0
    previous = None
    for i, c in enumerate(clips):
        start = offset / fps
        offset += c['frame_count']
        end = offset / fps
        name = _text(c['shot'], 12)
        row = [f'{start:.2f}–{end:.2f} {name}']
        shot = _dict(shots.get(c['shot']))
        source = c.get('in', 0)
        out = c.get('out', source + c['frame_count']/fps if _number(source) else None)
        if c.get('placeholder') or c.get('padding') or not shot or not (
                _number(source) and _number(out) and source < out):
            row.append('占位' if c.get('placeholder') else '补帧' if c.get('padding') else '缺同版排演或源区间')
            previous = None
            unknown.append(i)
            rows.append(' '.join(row))
            continue
        decision = _dict(c.get('decision'))
        cinema = _dict(shot.get('cinema'))
        args = (source, out, start, end-start)
        execution = _dict(shot.get('execution'))
        cues, intact = _windows(execution.get('cues', []), *args, planned=True)
        keeps, safe = _windows(decision.get('keep', []), *args, planned=False)
        if cinema.get('scene'):
            row.append(_text(cinema['scene'], 12))
        for label, phrase, window in reveal_windows(c, shot, end-start):
            key_shots.append(i)
            when = f'{start+window[0]:.2f}–{start+window[1]:.2f}' if window else '时刻待核'
            row.append(f'拟{label}{when}「{phrase}」')
        for a, b, item in _edges(cues):
            row.append(f"排演{a:.2f}–{b:.2f}「{_text(item.get('cue'))}」")
        for a, b, item in keeps[-1:] if cues else _edges(keeps):
            row.append(f"选剪{a:.2f}–{b:.2f}「{_text(item.get('action'))}」")
        if not cues and not keeps:
            hold = _text(execution.get('hold'))
            change = _text(cinema.get('dramatic_change'), 24)
            row.append(f'拟保持「{hold}」' if hold else f'拟变化「{change}」无时标' if change else '无动作时标')
        if not intact or not safe:
            row.append('动作时窗缺损')
        plan = shot.get('dialogue')
        marked = decision.get('lines')
        use_marks = bool(isinstance(plan, list) and plan and isinstance(marked, list) and len(marked) == len(plan))
        lines, complete = _windows(marked if use_marks else plan, *args, planned=not use_marks)
        if not complete or (marked and not use_marks):
            row.append('对白时窗缺损')
            unknown.append(i)
            previous = None
        elif lines:
            for a, b, item in _edges(lines):
                speaker = '' if use_marks else _text(item.get('speaker'), 8)
                text = '' if use_marks else _text(item.get('text'), 16)
                row.append(f"{'对白标注' if use_marks else '拟对白'}{speaker} {a:.2f}–{b:.2f}"
                           + (f'「{text}」' if text else ''))
            reaction = _text(_dict(plan[-1]).get('listener_reaction'))
            if reaction:
                row.append(f'拟反应「{reaction}」')
            for a, b, item in lines:
                if previous:
                    j, last = previous
                    gaps.append((a-last, j, i, last, a))
                if not previous or b > previous[1]:
                    previous = (i, b)
        if i < count-1:
            bridge = _text(_dict(shot.get('sound')).get('bridge'), 20)
            if bridge:
                row.append(f'拟接声「{bridge}」')
        rows.append(' '.join(row))

    # Cover the outer beats, an evidence break and contrasting reaction windows.
    focus = [0, count-1, *key_shots, *unknown[:1]]
    checks = []
    crossing = [g for g in gaps if g[1] != g[2]]
    for gap, j, i, a, b in sorted(_edges(sorted(crossing or gaps)), key=lambda g: g[3]):
        focus.extend([j, i])
        checks.append(f"{'跨镜' if i != j else '镜内'} {a:.2f}→{b:.2f}（{gap:+.2f}秒）")
    if previous:
        checks.append(f'末句窗尾 {previous[1]:.2f} 到收尾余 {duration-previous[1]:.2f} 秒')
    focus.extend(round((count-1)*i/7) for i in range(1, 7))
    selected = sorted(list(dict.fromkeys(focus))[:8])
    if count > len(selected):
        header += f'，节选{len(selected)}镜'
    if unknown:
        header += f'，{len(unknown)}镜缺有效对白或来源时窗'
    guide = [header + '。', _audio(av, video_sha256, clips, duration)]
    guide.extend(rows[i] for i in selected)
    if checks:
        guide.append('句间与反应定位 ' + '，'.join(checks) + '。')
    guide.append('排演和剪辑标注只供定位，句间不等于静音。对照初看，回听原声，核对动作落点、听者反应、跨场声画关系和结尾余味。比较保留与调整切点的效果，未实际看听处留待核。')
    return '\n'.join(guide)
