"""Validate an external audiovisual inspection against local clip and cut signatures.

Use arrays named clips and cuts, as in the report. Entries include signature and
the original shot or (from_shot, to_shot) key. All evidence times are seconds
relative to clip start or to the cut (negative before the cut), independent of
the source trim and the item's absolute position in this particular preview.

Both kinds take audio=[start,end], frames=[[time,observation], ...], rhythm and
optional issues=[{level,time,message}]. Clips take sound and lines containing
speaker, delivery, heard, start, end, reaction and (when visible) mouth. Cuts
take motion, props, eyeline, space_time and sound_bridge. A technical finding or
a partial observation can stand on its own. "inspected" describes the supplied
evidence, never a release approval or proof of what happened between samples.

When adding to saved evidence, line_index is one-based. Corrections need a
new timed reading and a resolution with the original issue_id, line_index and
re-listening evidence. For confirmed non-existent extra speech, add absent=true.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict
from copy import deepcopy
from .av_media import digest


def finding_id(signature, finding):
    """Use relative time so the same finding survives a pure timeline shift."""
    return digest([signature, finding.get('level'), finding.get('time'), finding.get('message')])[:24]

# A 0.5-second sampling cadence with room for variable frame rate and rounding.
MAX_GAP = .55
EDGE = .15
EPS = .001
LEVELS = ('info', 'warning', 'blocker')
DELIVERIES = ('on_screen', 'offscreen_in_scene')
CUT_FIELDS = {'motion':'两侧运动', 'props':'道具', 'eyeline':'视线', 'space_time':'时空',
              'sound_bridge':'声音衔接', 'rhythm':'剪点节奏'}
GENERIC = re.compile(r'(?:(?:音频|声音|声桥|画面|动作|视线|道具|口型|剪点|节奏|审查|审片|反应|声画|时空|运动|'
                     r'(?:第)?\d+(?:秒|帧)|frame\d+|audio|video|motion|rhythm|lip-?sync)[:：-]?)?'
                     r'(?:ok|pass(?:ed)?|yes|true|good|fine|normal|unknown|n/?a|none|null|todo|'
                     r'(?:全部|均|已|完全|基本|一切)?(?:通过|正常|合格|检查|核实|确认|观察|无异常|没有问题|无问题|无误|符合|一致|良好)|'
                     r'同上|略|无|不适用|待查|不清楚|未检查|无法判断)', re.I)
UNCLEAR = re.compile(r'\[?(?:unknown|inaudible|unclear|unintelligible|听不清|未听清|无法辨认|无法分辨|不确定|未知)\]?',re.I)


def _number(value):
    return type(value) in (int, float) and -1e9 < value < 1e9 and math.isfinite(value)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _observation(value):
    if not _text(value):
        return False
    clean = re.sub(r'[\s。！!，,?？.]+', '', value)
    return (len(clean) >= 3 and any(c.isalnum() for c in clean) and not GENERIC.fullmatch(clean)
            and not re.search(r'未(?:核实|查看|检查|试听|听到|实际)|待(?:核实|检查|确认|复核)|无法(?:确认|判断|核实)', clean))


def _words(text):
    # Ignore typography but retain amounts, signs, decimals and word boundaries.
    text = unicodedata.normalize('NFKC', text).casefold()
    text = re.sub(r'[。！？!?，、;；：“”"…]|(?<!\d)[.,]|[.,](?!\d)', ' ', text)
    return re.sub(r'(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])', '', ' '.join(text.split()))


def _frames(rows, low, high, cut):
    times, labels = [], set()
    if not isinstance(rows, list):
        return [], False
    for pair in rows:
        if not isinstance(pair, list) or len(pair) != 2:
            return [], False
        t, note = pair
        if (not _number(t) or not low-EPS <= t <= high+EPS or (times and t <= times[-1])
                or not _observation(note)):
            return [], False
        times.append(t)
        labels.add(note.strip())
    edge = min(EDGE, (high-low)/4)
    enough = (len(times) >= 3 and len(labels) >= 2 and times[0] <= low+edge+EPS
              and times[-1] >= high-edge-EPS and all(b-a <= MAX_GAP+EPS for a,b in zip(times,times[1:])))
    if cut:
        before, after = [t for t in times if t < 0], [t for t in times if t >= 0]
        enough = (enough and len(before) >= 2 and len(after) >= 2
                  and before[-1] >= -min(EDGE, -low/3)-EPS and after[0] <= min(EDGE, high/3)+EPS)
    return times, enough


def _lines(planned, heard, times, origin, duration, issue, missing):
    if not isinstance(heard, list):
        missing.append('逐句实听记录（无对白也需填空数组）')
        return
    if len(heard) != len(planned):
        missing.append('逐句对应的实听记录')
    previous = -EPS
    for index, line in enumerate(heard):
        label = f'第 {index+1} 句'
        if not isinstance(line, dict):
            missing.append(label+'记录')
            continue
        a, b = line.get('start'), line.get('end')
        if not (_number(a) and _number(b) and -EPS <= a < b <= duration+EPS and a >= previous):
            missing.append(label+'有序且有效的实听时码')
            continue
        previous = a
        text = line.get('heard')
        transcribed = _text(text) and _words(text) and not UNCLEAR.fullmatch(text.strip())
        if not transcribed:
            missing.append(label+'听到的原话')
        if index >= len(planned):
            if transcribed:
                issue('extra_line', 'blocker', label+'出现计划外语音，请核对', a, index+1)
            continue
        expected = planned[index]
        if not _text(expected.get('text')):
            missing.append(label+'剧本原文')
        elif transcribed and _words(text) != _words(expected['text']):
            issue('dialogue', 'blocker', label+'实听内容与剧本不符', a, index+1)
        speaker, delivery = line.get('speaker'), line.get('delivery')
        if not _text(speaker) or GENERIC.fullmatch(speaker.strip()) or UNCLEAR.fullmatch(speaker.strip()):
            missing.append(label+'实际说话人')
        elif speaker != expected.get('speaker'):
            issue('speaker', 'blocker', label+'说话人与剧本不符', a, index+1)
        if delivery not in DELIVERIES:
            missing.append(label+'画内或同场画外分类')
        elif delivery != (expected.get('delivery') or 'on_screen'):
            issue('delivery', 'blocker', label+'画内或画外声源与分镜不符', a, index+1)
        if delivery == 'on_screen':
            if not _observation(line.get('mouth')):
                missing.append(label+'口型观察')
            if sum(a-EPS <= t < b for t in times) < 2:
                missing.append(label+'发音时段至少两帧')
        if not _observation(line.get('reaction')):
            missing.append(label+'表演反应')
        start, end = expected.get('start'), expected.get('end')
        if _number(start) and _number(end) and (b+origin <= start or a+origin >= end):
            source = '剪辑标注' if expected.get('timing_source') == 'marked' else '计划'
            issue('timing', 'warning', label+f'实听时段与{source}窗口不重叠，请核对剪点', a)


def line_issue_id(signature, index, code):
    return digest([signature,'heard',index,code])[:24]


def line_conflicts(item, lines):
    """Reconstruct unresolved observations, including rows saved before line IDs existed."""
    conflicts={}
    def capture(code,level,message,t,index=None):
        if level=='blocker' and index is not None:
            key=line_issue_id(item['signature'],index,code)
            conflicts[key]=dict(issue_id=key,line_index=index,code=code,time=t,message=message)
    _lines(item.get('dialogue',[]),lines,[],item['start'],item['end']-item['start'],capture,[])
    return conflicts


def matching_line(item, index, line):
    """A correction needs a timed, intelligible reading of the specific scripted line."""
    if not isinstance(line,dict) or not 1<=index<=len(item.get('dialogue',[])):
        return False
    expected=item['dialogue'][index-1]
    start,end=line.get('start'),line.get('end')
    heard,speaker=line.get('heard'),line.get('speaker')
    return (_number(start) and _number(end) and -EPS<=start<end<=item['end']-item['start']+EPS
            and _text(heard) and not UNCLEAR.fullmatch(heard.strip()) and _words(heard)
            and _text(expected.get('text')) and _words(heard)==_words(expected['text'])
            and _text(speaker) and speaker==expected.get('speaker') and not UNCLEAR.fullmatch(speaker.strip())
            and line.get('delivery') in DELIVERIES and line['delivery']==(expected.get('delivery') or 'on_screen'))


def _inspect(item, entries, cut):
    origin = item['time'] if cut else item['start']
    low, high = (item['seek']-origin if cut else 0), item['end']-origin
    # Do not duplicate our previous findings when refreshing the same report.
    issues = item['issues'] = [i for i in item.get('issues',[]) if not i.get('code','').startswith('evidence_')]

    def issue(code, level, message, t=0, line_index=None):
        finding={'code':'evidence_'+code, 'level':level, 'message':message,
                 'time':round(origin + min(high,max(low,t)), 6)}
        if line_index is not None:
            key=line_issue_id(item['signature'],line_index,code)
            if any(i.get('issue_id')==key for i in issues):
                return
            finding.update(issue_id=key,line_index=line_index)
        issues.append(finding)

    def finish(status):
        item['status'] = 'failed' if any(i.get('level') == 'blocker' for i in issues) else status

    matches = [x for x in entries if _text(item.get('signature')) and x.get('signature') == item['signature']]
    if not matches:
        if entries:
            issue('stale', 'info', '审片证据与当前素材或剪点不匹配，需重查本项')
        return finish('uninspected')
    if len(matches)==1 and matches[0].get('resolutions'):
        item['resolutions']=deepcopy(matches[0]['resolutions'])
    missing = []
    # Findings remain useful even if the rest of the inspection is incomplete.
    for entry in matches:
        findings = entry.get('issues', [])
        if not isinstance(findings,list):
            missing.append('有效的问题记录')
            continue
        for finding in findings:
            if (not isinstance(finding,dict) or finding.get('level') not in LEVELS
                    or not _text(finding.get('message'))):
                missing.append('有效的问题详情')
                continue
            t = finding.get('time')
            message = finding['message'].strip()
            if not _number(t) or not low-EPS <= t <= high+EPS:
                missing.append('问题的有效时码')
                t, message = 0, '未定位具体时码，'+message
            issue('finding', finding['level'], message, t)
            issues[-1]['issue_id']=finding_id(item['signature'],finding)
    if item.get('placeholder'):
        issue('placeholder','info','涉及占位画面，实际素材仍待检查')
        return finish('uninspected')
    if len(matches) != 1:
        issue('ambiguous','warning','同一签名有重复记录，不能合并成完整审片证据')
        return finish('partial')
    evidence = matches[0]
    audio = evidence.get('audio')
    heard_all = (isinstance(audio,list) and len(audio)==2 and all(_number(t) for t in audio)
                 and audio[0]<audio[1] and abs(audio[0]-low) <= EPS and abs(audio[1]-high) <= EPS)
    if not heard_all:
        missing.append('完整实听时间范围')
    times, enough = _frames(evidence.get('frames'),low,high,cut)
    if not enough:
        missing.append('首尾及连续动作抽帧' if not cut else '切前切后两侧动作抽帧')
    fields = CUT_FIELDS if cut else {'sound':'实际声音观察', 'rhythm':'停顿与剪点节奏'}
    for key, name in fields.items():
        if not _observation(evidence.get(key)):
            missing.append(name)
    if not cut:
        _lines(item.get('dialogue',[]),evidence.get('lines'),times,origin,high,issue,missing)
        for problem in evidence.get('line_issues',[]):
            issue(problem['code'],'blocker',problem['message'],problem['time'],problem['line_index'])
    if missing:
        issue('incomplete','info','尚待核实：'+'、'.join(dict.fromkeys(missing)))
        observed = (times or heard_all or any(_observation(evidence.get(key)) for key in fields)
                    or (isinstance(evidence.get('lines'),list) and evidence['lines'])
                    or any(i.get('code')=='evidence_finding' for i in issues))
        return finish('partial' if observed else 'uninspected')
    finish('inspected')


def apply_evidence(report: dict, evidence: dict) -> dict:
    """Return a fresh report. Inputs, source media and production state are untouched."""
    result = deepcopy(report)
    for name, keys in [('clips',('shot',)), ('cuts',('from_shot','to_shot'))]:
        entries = evidence.get(name, []) if isinstance(evidence,dict) else []
        by_id = defaultdict(list)
        if isinstance(entries,list):
            for entry in entries:
                if isinstance(entry,dict) and all(_text(entry.get(k)) for k in keys):
                    by_id[tuple(entry[k] for k in keys)].append(entry)
        for item in result.get(name,[]):
            _inspect(item,by_id.get(tuple(item[k] for k in keys),[]),name=='cuts')
    return result
