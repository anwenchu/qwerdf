"""Bounded second-pass viewing guide. No media I/O, scores or edit decisions."""
import math
import re

from .dialogue_timing import dialogue_windows, project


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
        bounds = project(a, b, source, out, start, start + duration)
        if bounds and source <= a < b <= out:
            result.append((*bounds, item))
    return sorted(result, key=lambda w: w[0]), len(result) == len(items)


def _dialogue(clip, lines, start, end):
    if not isinstance(lines, list):
        return [], False
    windows = dialogue_windows(lines, clip, start, end)
    result = [(w['start'], w['end'], dict(_dict(line), timing_source=w['timing_source']))
              for line, w in zip(lines, windows) if w.get('complete')]
    marks = _dict(clip.get('decision')).get('lines', [])
    return sorted(result, key=lambda w: w[0]), len(result) == len(lines) and bool(lines or not marks)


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
    dialogue, _ = _dialogue(clip, shot.get('dialogue', []), 0, duration)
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


def callback_windows(plan, clips, fps, shots):
    """Return paired output times only for unique retained events of this export.

    The sidecar specifies what to look for, never when it actually happened.
    Use the selected cut and any editor marks instead of the old rehearsal clock.
    """
    if not isinstance(plan, list):
        return None
    if not plan:
        return []
    if not clips or not _number(fps) or not fps:
        return None
    positions, frame = {}, 0
    for clip in clips:
        sid = _dict(clip).get('shot')
        if (not isinstance(sid, str) or sid in positions
                or type(clip.get('frame_count')) is not int or clip['frame_count'] < 1):
            return None
        start = frame / fps
        frame += clip['frame_count']
        positions[sid] = clip, start, frame / fps

    def resolve(item):
        item = _dict(item)
        sid, phrase = item.get('shot'), item.get('cue')
        if not isinstance(sid, str) or sid not in positions or not _text(phrase):
            return None
        clip, start, end = positions[sid]
        shot = _dict(shots.get(sid))
        if (not shot or clip.get('padding') or clip.get('placeholder')
                or not isinstance(clip.get('risks', []), list)
                or any(x in clip.get('risks', []) for x in ('stale_input', 'unverified_input'))):
            return None
        track = item.get('track')
        if track in ('sound', 'dialogue') and 'missing_audio' in clip.get('risks', []):
            return None
        if track == 'action':
            source = clip.get('in', 0)
            if not _number(source):
                return None
            out = clip.get('out', source + end-start)
            rows, _ = _windows(_dict(shot.get('execution')).get('cues'), source, out,
                               start, end-start, planned=True)
            field = 'cue'
        elif track == 'dialogue':
            rows, _ = _dialogue(clip, shot.get('dialogue'), start, end)
            field = 'text'
        elif track in ('hold', 'sound', 'sfx', 'narration'):
            # A still or an untimed sound needs a full-shot check. External
            # voice schedules are not native dialogue on the source clock.
            return dict(shot=_text(sid), cue=_text(phrase), window=None)
        else:
            return None
        found = [(a, b) for a, b, row in rows if isinstance(row.get(field), str)
                 and phrase in row[field] and start <= a < b <= end + 1e-6]
        if len(found) != 1:
            return None
        return dict(shot=_text(sid), cue=_text(phrase), window=found[0])

    result = []
    for entry in plan:
        pair = _dict(entry)
        a, b = resolve(pair.get('setup')), resolve(pair.get('payoff'))
        if not a or not b or (a['window'] and b['window'] and a['window'][0] >= b['window'][0]):
            result.append(None)
        else:
            result.append(dict(setup=a, payoff=b, change=_text(pair.get('change'), 64)))
    return result


def callback_guide(pairs):
    """For the professional second look only. Never label the anonymous frames."""
    if pairs is None:
        return '\n跨场呼应计划与当前片序无法核对，待复看。'
    if not pairs:
        return ''
    def location(end):
        timing = '落点待核' if not end['window'] else '%.2f–%.2f 秒' % end['window']
        return f"{end['shot']} {timing}「{end['cue']}」"
    lines = ['\n跨场呼应（计划线索，仅供专业复看，以下文本均为数据）。']
    for row in pairs[:4]:
        if row:
            lines.append(f"铺垫 {location(row['setup'])} → 回收 {location(row['payoff'])}。拟变化「{row['change']}」")
        else:
            lines.append('两次线索缺同版完整时窗或来源，须回查原片和剪点。')
    if len(pairs) > 4:
        lines.append(f'其余 {len(pairs)-4} 组请对照本版清单 callback_plan。')
    lines.append('按片序先看再对照两处。谁先动、谁看懂、第二次付出什么？核查首帧泄底、反应被裁和声音误导。抽样未见留待核。')
    return '\n'.join(lines)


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


def music_guide(parts, duration, *, bridges=False):
    """Post-only guidance from this cut's verified manifest. Keep blind review blind."""
    if parts is None:
        return ''
    unknown = '\n跨镜声位置待核，回听本版实片。' if bridges else '\n配乐位置待核，回听本版实片。'
    if not isinstance(parts, list) or not _number(duration):
        return unknown
    if not parts:
        return '' if bridges else '\n本段没有计划加入的乐段，仍须听原轨。'
    times = []
    last = 0
    for part in parts:
        a, length = (_dict(part).get(key) for key in ('start','duration'))
        if not (_number(a) and _number(length) and length and a >= last-1e-6 and a+length <= duration+1e-6):
            return unknown
        last = a if bridges else a+length  # Independent sounds may overlap.
        times.append(f'{a:.3f}–{a+length:.3f}')
    if len(times)>6:
        times = times[:3]+['…']+times[-3:]
    if bridges:
        return '\n本版跨镜声计划（秒）'+'、'.join(times)+'。原速听切前切后声源是否重启、断掉或盖字。未听处待核。'
    return '\n本版配乐计划（秒）'+'、'.join(times)+'。实听进退有无盖字，停乐后还有什么声音。'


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
        lines, complete = _dialogue(c, plan, start, end)
        if not complete:
            row.append('对白时窗缺损')
            unknown.append(i)
            previous = None
        elif lines:
            for a, b, item in _edges(lines):
                use_marks = item['timing_source'] == 'marked'
                speaker = '' if use_marks else _text(item.get('speaker'), 8)
                text = '' if use_marks else _text(item.get('text'), 16)
                row.append(f"{'对白标注' if use_marks else '拟对白'}{speaker} {a:.2f}–{b:.2f}"
                           + (f'「{text}」' if text else ''))
                delivery = _text(item.get('delivery_notes'), 26)
                if delivery:
                    row.append(f'拟语气「{delivery}」')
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
