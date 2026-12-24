"""Review existing cuts in place. No editor, paid transport, workflow transition or model approval."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

from .av_evidence import apply_evidence
from . import av_history, av_inputs
from .av_media import digest, local_probe, motion_samples, packet_hashes, read_json, sha
from .dialogue_audio import analyze_audio
from .dialogue_timing import dialogue_windows
from .engine import project_engine_dir, write_atomic
from .local_performance import annotate

CACHE=Path(__file__).resolve().parents[1]/'work'/'av-reviews'
SUMMARY_VERSION=2  # Older summaries measured planned dialogue at unedited speed.
HANDOFF=('type','time_space','character_eyeline','action_props','visual_bridge','sound_bridge','orientation_cue')
RISK_TEXT={
    'stale_input':'素材不属于当前输入版本', 'unverified_input':'无法核实素材输入版本',
    'padded':'原片时长不足，预览使用末帧补足', 'placeholder':'使用占位画面',
    'missing_audio':'原始素材缺少音轨', 'decode_failure':'存在解码失败的候选，请核对实际取用版本',
}


def _number(x):
    return type(x) in (int,float) and -86400 < x < 86400 and math.isfinite(x)


def _rows(data,name):
    rows=data.get(name,[])
    if not isinstance(rows,list) or any(not isinstance(r,dict) for r in rows):
        raise ValueError('无效的审片清单 '+name)
    return rows


def _issue(row,code,message,level='warning',t=None):
    row['issues'].append(dict(code=code,level=level,message=message,
        time=round(t if t is not None else row.get('time',row.get('start',0)),4)))


def _local(root,rel):
    if not isinstance(rel,str) or not rel or Path(rel).is_absolute():
        raise ValueError('审片文件必须位于项目内')
    f=root/rel
    if f.is_symlink() or not f.resolve().is_relative_to(root) or not f.is_file():
        raise ValueError('审片文件不存在或路径不安全')
    return f.resolve()


def _clip_risks(item, clip, duration):
    """Keep the renderer's original reasons. Legacy manifests only had prose."""
    issues=item.get('issues',[])
    risks=item.get('risks',[])
    if any(not isinstance(rows,list) or any(not isinstance(x,str) for x in rows) for rows in (issues,risks)):
        raise ValueError('镜头风险或问题格式无效')
    risks=list(dict.fromkeys(risks))
    rendered={}
    for code, phrase in [('stale_input','不属于当前输入版本'), ('unverified_input','无法核实素材输入版本'),
                         ('padded','末帧占位补足'), ('decode_failure','解码失败'), ('missing_audio','缺少音轨'),
                         ('missing_audio','没有原声音轨')]:
        reason=next((text for text in issues if phrase in text),None)
        if reason:
            rendered[code]=reason
            if code not in risks:risks.append(code)
    padding=_rows(item,'padding')
    for span in padding:
        a,b=span.get('start'),span.get('end')
        if not (_number(a) and _number(b) and 0<=a<b<=duration+1e-5):
            raise ValueError('补帧区间必须位于本镜内')
    if padding and 'padded' not in risks:risks.append('padded')
    if clip['placeholder'] and 'placeholder' not in risks:risks.append('placeholder')
    clip.update(risks=risks,manifest_issues=issues,review=item.get('review'),
                placeholder_kind=item.get('placeholder_kind'),padding=padding,
                source_path=item.get('source_path'),manifest_source_sha256=item.get('source_sha256'),
                manifest_input_fingerprint=item.get('input_fingerprint'),
                frame_count=item.get('frame_count'))
    for reason in issues:
        if reason not in rendered.values():_issue(clip,'manifest_issue',reason)
    for code in risks:
        if code=='placeholder' and clip['placeholder']:continue
        time=clip['start']+padding[0]['start'] if code=='padded' and padding else clip['start']
        _issue(clip,'manifest_'+code,rendered.get(code) or RISK_TEXT.get(code,'清单含待核对风险 '+code),t=time)


def timeline(raw, *, manifest=None):
    """Use the renderer's actual clip order and timebase, never today's planned seconds."""
    if not 1<=len(raw)<=500:raise ValueError('无效的镜头数量')
    clips=[]
    seen=set()
    start=0.
    v2=(manifest or {}).get('manifest_version')==2
    fps=manifest.get('fps') if v2 else None
    if v2 and (not _number(fps) or not 0<fps<=240):raise ValueError('清单帧率无效')
    frames=0
    for item in raw:
        shot=item.get('shot')
        dur=item.get('duration')
        source=item.get('in',0)
        placeholder=item.get('placeholder',False)
        take=item.get('take')
        if (not isinstance(shot,str) or not shot.strip() or len(shot)>128 or shot in seen
            or not _number(dur) or not .001<=dur<=3600 or start+dur>7200
            or not _number(source) or source<0 or type(placeholder)!=bool
            or (take is not None and not isinstance(take,str))):
            raise ValueError('重复镜号、时长或入出点无效')
        seen.add(shot)
        end=round(start+dur,6)
        if v2:
            count=item.get('frame_count')
            if type(count) is not int or count<=0 or abs(count/fps-dur)>1e-5:
                raise ValueError('镜头帧数与时长不符')
            frames+=count
            end=round(frames/fps,6)
        out=item.get('out',round(source+dur,6))
        if not _number(out) or out<=source:raise ValueError('镜头出点无效')
        clip=dict(shot=shot,start=start,end=end,take=take,source_in=source,source_out=out,
                  placeholder=placeholder,issues=[],manifest_version=2 if v2 else 1)
        if 'audio_in' in item:
            clip['audio_in'] = item['audio_in']
        decision=item.get('decision')
        if isinstance(decision,dict) and 'lines' in decision:
            marks=decision['lines']
            clip['decision']={'lines':[
                {k:m.get(k) if isinstance(m,dict) and _number(m.get(k)) else None for k in ('start','end')}
                for m in marks] if isinstance(marks,list) else None}
        _clip_risks(item,clip,dur)
        clips.append(clip)
        start=end
    if v2 and manifest.get('frame_count',frames)!=frames:raise ValueError('清单总帧数不符')
    return clips


def _manifest(root,movie,workflow,media_sha):
    side=movie.with_suffix('.json')
    if side.exists() or side.is_symlink():
        data=read_json(side)
        if data.get('preview') is not True:
            raise ValueError('需使用引擎导出的预览和同名原始剪辑清单')
        if data.get('manifest_version')==2 and data.get('output_sha256')!=media_sha:
            raise ValueError('预览与剪辑清单摘要不符')
        return timeline(_rows(data,'clips'),manifest=data),'preview'
    # Older pilot/sequence movies have no sidecar. Use only the uniquely
    # identifiable contiguous manifest range used by workflow.assemble.
    entries=[c for c in _rows(workflow,'cuts') if c.get('file')==str(movie.relative_to(root))
             and c.get('sha256')==media_sha and c.get('kind') in ('pilot','sequence')]
    if len(entries)!=1:raise ValueError('缺少能与样片摘要唯一对应的剪辑记录')
    cut=entries[0]
    if not all(isinstance(cut.get(k),list) for k in ('shots','takes')) or len(cut['shots'])!=len(cut['takes']):
        raise ValueError('样片镜号及候选不匹配')
    keys=list(zip(cut['shots'],cut['takes']))
    if not keys or not all(isinstance(a,str) and isinstance(b,str) for a,b in keys):
        raise ValueError('样片缺少指定候选')
    if cut.get('manifest_version')==2:
        rows=_rows(cut,'clips')
        if [(r.get('shot'),r.get('take')) for r in rows]!=keys or any(r.get('placeholder') for r in rows):
            raise ValueError('样片清单中的镜号、候选或顺序不符')
        return timeline(rows,manifest=cut),'sequence'
    matches=[]
    for f in movie.parent.glob('preview-*.json'):
        if f.is_symlink():continue
        try:
            data=read_json(f)
            if data.get('preview') is not True:continue
            rows=_rows(data,'clips')
        except (OSError,ValueError):continue
        for idx in range(len(rows)-len(keys)+1):
            subset=rows[idx:idx+len(keys)]
            if [(r.get('shot'),r.get('take')) for r in subset]==keys and not any(r.get('placeholder') for r in subset):
                matches.append(subset)
    if len(matches)!=1:raise ValueError('无法唯一还原样片入出点，禁止按当前分镜猜测')
    return timeline(matches[0]),'sequence'


def _dialogue(shot,c):
    lines=_rows(shot,'dialogue')
    windows=dialogue_windows(lines,c,c['start'],c['end'])
    return [dict(speaker=str(d.get('speaker') or ''),text=str(d.get('text') or ''),
                 delivery=str(d.get('delivery') or 'on_screen'),**window)
            for d,window in zip(lines,windows)]


def _source(root,takes,c):
    if c['placeholder']:
        _issue(c,'placeholder','清单标明此镜为占位，不能据此核实动作或原声','info')
        return None
    matching=[t for t in takes if t.get('id')==c['take'] and t.get('shot_id')==c['shot']]
    if len(matching)==1 and matching[0].get('sha256'):
        t=matching[0]
        try:
            file=_local(root,t.get('file'))
            if c['manifest_version']==2 and (c['manifest_source_sha256']!=t['sha256']
                    or c['source_path']!=t.get('file')
                    or (c['manifest_input_fingerprint'] is not None
                        and c['manifest_input_fingerprint']!=t.get('fingerprint'))):
                raise ValueError('原片与剪辑清单不符')
            if sha(file)==t['sha256']:
                c['source_path']=t['file']
                c['source_input_fingerprint']=t.get('fingerprint')
                return t['sha256']
        except (OSError,ValueError):pass
    _issue(c,'source_unverified','原始候选缺失、摘要改变或版本不唯一，只能查看现有预览')
    return None


def _cut(left,right,handoffs):
    t=left['end']
    pair=(left['shot'],right['shot'])
    items=[x for x in handoffs if (x.get('from'),x.get('to'))==pair]
    handoff={k:str(items[0].get(k) or '') for k in HANDOFF} if len(items)==1 else {}
    if handoff and items[0].get('match'):handoff['match']=str(items[0]['match'])
    cut=dict(from_shot=pair[0],to_shot=pair[1],time=t,seek=max(left['start'],t-1),
             end=min(right['end'],t+1),placeholder=left['placeholder'] or right['placeholder'],
             issues=[],handoff=handoff,signature=digest([left['signature'],right['signature'],handoff]),
             verifiable=left['verifiable'] and right['verifiable'])
    if cut['placeholder']:
        _issue(cut,'placeholder_cut','至少一侧是占位，无法核对真实接切','info')
    if not handoff.get('action_props') or not handoff.get('sound_bridge'):
        _issue(cut,'handoff_missing','缺少唯一的动作或声音交接设计，需对照两侧实片')
    cut['outgoing']=left.get('end_state','')
    cut['incoming']=right.get('start_state','')
    cut['pause_seconds']=None
    # Boundary levels and planned reaction windows are clues, never actual speech timings.
    if not cut['placeholder']:
        a,b=left['audio'],right['audio']
        boundary={'cut_level_jump','local_speech_cross_cut'}
        cut['issues'].extend(i for i in right['issues'] if i['code'] in boundary)
        right['issues']=[i for i in right['issues'] if i['code'] not in boundary]
        if a.get('tail_dbfs') is not None and b.get('head_dbfs') is not None:
            cut['level_delta_db']=round(b['head_dbfs']-a['tail_dbfs'],1)
        outgoing,incoming=left['dialogue'],right['dialogue']
        if outgoing and incoming and all(line.get('complete') for line in outgoing+incoming):
            x=max(line['end'] for line in outgoing)
            y=min(line['start'] for line in incoming)
            cut['pause_seconds']=round(y-x,3)
        lwords,rwords=left.get('speech_segments') or [],right.get('speech_segments') or []
        if lwords and rwords:
            gap=rwords[0]['start']-lwords[-1]['end']
            cut['asr_gap_seconds']=round(gap,3)
            if gap<.16:
                _issue(cut,'speech_boundary','识别到两侧语音贴近剪点，请回听是否抢话或截断尾音')
        if cut['pause_seconds'] is not None and cut['pause_seconds']<.18:
            observed=cut.get('asr_gap_seconds')
            hint='' if observed is None else f'，转录间隔约 {observed:.2f} 秒'
            _issue(cut,'reaction_tight',f"对白时窗间隔仅 {cut['pause_seconds']:.2f} 秒{hint}，回听句尾并检查听者反应",
                   'info' if observed is not None and observed>=.18 else 'warning')
    return cut


def _finish(report,evidence):
    result=apply_evidence(report,evidence or {})
    all_items=result['clips']+result['cuts']
    for row in all_items:
        if not row['verifiable'] and row['status']=='inspected':
            row['status']='partial'
            _issue(row,'local_unverified','来源、时长或音画轨证据不足，保留待检查','info')
    result['summary']=dict(shots=len(result['clips']),cuts=len(result['cuts']),
                           issues=sum(i['level']!='info' for x in all_items for i in x['issues']),
                           unverified=sum(x['status'] in ('partial','uninspected') for x in all_items),
                           failed=sum(x['status']=='failed' for x in all_items))
    result['review_scope']=dict(clips=[c['shot'] for c in result['clips'] if c['status']=='uninspected'
                                      or any(i.get('line_index') for i in c['issues'])],
                                cuts=[[c['from_shot'],c['to_shot']] for c in result['cuts'] if c['status']=='uninspected'],
                                retimed_clips=[],retimed_cuts=[])
    return result


def build_report(root,movie,*,evidence=None,measurements=None,locale=None):
    root=Path(root).resolve()
    video=Path(movie)
    if video.is_symlink() or not video.resolve().is_relative_to(root) or not video.is_file() or video.suffix.lower()!='.mp4':
        raise ValueError('需要项目内已有的 MP4 文件')
    video=video.resolve()
    media_sha=sha(video)
    workflow=read_json(root/'workflow.json',optional=True)
    clips,kind=_manifest(root,video,workflow,media_sha)
    board=_rows(read_json(root/'shots.json',optional=True),'shots')
    shots={s['id']:s for s in board if isinstance(s.get('id'),str)}
    if len(shots)!=len(board):raise ValueError('分镜编号不唯一')
    takes=_rows(read_json(root/'tasks.json',optional=True),'takes')
    plan=workflow.get('plan') or read_json(root/'production-plan.json',optional=True)
    if not isinstance(plan,dict):raise ValueError('制作计划无效')
    handoffs=_rows(plan,'handoffs')
    for c in clips:
        s=shots.get(c['shot'],{})
        c['source_sha256']=_source(root,takes,c)
        c['dialogue']=_dialogue(s,c)
        for k in ('action','start_state','end_state'):c[k]=str(s.get(k) or '')
        if not s:_issue(c,'missing_shot','当前分镜中没有对应镜号，无法确认原计划')
        elif _number(s.get('seconds')) and abs(s['seconds']-(c['end']-c['start']))>.05:
            _issue(c,'duration_version','当前分镜时长与片中取用长度不同，请按实际剪辑清单核对','info')
    current_inputs=av_inputs.current(root) if any(c.get('source_input_fingerprint') for c in clips) else {}
    packets=packet_hashes(video,clips)
    motion=motion_samples(video,clips)
    audio=analyze_audio(video,clips)
    from .performance_windows import locate
    for i,c in enumerate(clips):
        c['audio']=audio[i]
        c['issues'].extend(audio[i].pop('issues'))
        c['motion']=m=motion[i]
        c['packets']=packet=packets[i] if packets else {}
        if not c['placeholder']:
            if not packet.get('audio') and c['audio'].get('status')=='measured':
                _issue(c,'no_audio_packets','当前剪辑区间内无法定位原声音频包，需核实源文件与声画时间戳')
            if not packet.get('video') or not m.get('samples'):
                _issue(c,'no_video','实际画面或画面时间戳无法读取，需核实')
            elif m.get('samples',0)/m['fps']+.16<c['end']-c['start']:
                _issue(c,'short_video','实际解码画面未覆盖剪辑清单时长','blocker')
            if m.get('largest_change',0)>14 and m['time'] and c['start']+.18<m['time']<c['end']-.18:
                _issue(c,'internal_jump','镜内画面变化集中，检查道具位置、场景和动作是否突然改变',t=m['time'])
            if m.get('near_still_seconds',0)>=2:
                _issue(c,'held_frame','画面长时间接近静止，核对是有意留白还是缺少预期反应','info')
        risks=set(c['risks'])
        c['source_traceable']=bool(c['source_sha256'])
        c['render_input_current']=(False if 'stale_input' in risks else
                                   None if 'unverified_input' in risks or not c['source_traceable']
                                   else True if c['manifest_version']==2 else None)
        source=c.get('source_input_fingerprint')
        current=current_inputs.get(c['shot'])
        comparable=all(isinstance(s,str) and len(s)==64 and all(x in '0123456789abcdef' for x in s)
                       for s in (source,current))
        c['input_current']=(source==current if comparable else
                            False if c['render_input_current'] is False else None)
        if c['input_current'] is True:
            c['replays']=locate(shots.get(c['shot']),c,c['start'],c['end'],clips[-1]['end'])
            action=next((r for r in c['replays'] if r['label']=='动作与反馈'),None)
            if (action and m.get('samples',0)>=3 and m.get('largest_change',1)<.8
                    and m.get('near_still_seconds',0)<2):
                _issue(c,'held_frame','本镜计划有动作，抽样变化很小，回看动作落点与人物反馈','info',
                       t=max(c['start'],action['start']))
        if c['input_current'] is False and 'stale_input' not in risks:
            _issue(c,'current_input_changed','原片与当前创作输入不符，旧片观察仅供参考')
        elif c['input_current'] is None and c['manifest_version']==2 and 'unverified_input' not in risks:
            _issue(c,'current_input_unknown','无法比对当前创作输入，仅能核对已有片源','info')
        # This is coverage of source motion, never approval of the actor's performance.
        c['motion_complete']=bool(not c['placeholder'] and not c['placeholder_kind'] and not c['padding']
                and not risks.intersection(('padded','placeholder')) and packet.get('video') and m.get('samples')
                and not any(i['code']=='short_video' for i in c['issues']))
        c['verifiable']=bool(c['source_traceable'] and c['motion_complete'] and packet.get('audio')
                and not risks.intersection(('stale_input','unverified_input','missing_audio','decode_failure'))
                and c['shot'] in shots and c['audio'].get('status')=='measured'
                and c['input_current'] is not False
                and (c['manifest_version']!=2 or c['input_current'] is True))
        local={k:v for k,v in shots.get(c['shot'],{}).items() if k not in ('timeline','selected_take','status')}
        identity=[1,c['shot'],c['take'],c['source_sha256'],c['source_in'],c['source_out'],c['placeholder'],packet,local]
        # Preserve pre-v2 signatures for already inspected movies. New manifests
        # bind the exact original file, trim, padding and render-time caveats.
        if c['manifest_version']==2:
            identity.append([c[k] for k in ('source_path','manifest_source_sha256','frame_count',
                                           'padding','placeholder_kind','risks','manifest_issues')])
            if c['manifest_input_fingerprint'] is not None or (comparable and current!=source):
                identity.append([source,current])
        c['signature']=digest(identity)
    probe_file=_cache(root)/('probe-'+media_sha+'.json')
    if locale:
        measurements=local_probe(video,clips,locale)
        measurements['video_sha256']=media_sha
    elif measurements is None and probe_file.is_file():
        measurements=read_json(probe_file)
    if measurements:
        if measurements.get('video_sha256')!=media_sha:
            raise ValueError('识别记录与原片摘要不符')
        annotate(clips,measurements.get('speech',{}),measurements.get('faces',{}))
    if sha(video)!=media_sha:raise ValueError('审片时视频有变化，请重新读取')
    if locale and any(measurements.get(k,{}).get('state')=='measured' for k in ('speech','faces')):
        probe_file.parent.mkdir(parents=True,exist_ok=True)
        # A missing permission must not erase a previous successful transcript.
        if probe_file.is_file():
            previous=read_json(probe_file)
            if previous.get('video_sha256')==media_sha and previous.get('locale')==locale:
                for channel in ('speech','faces'):
                    if measurements.get(channel,{}).get('state')!='measured' and previous.get(channel,{}).get('state')=='measured':
                        measurements[channel]=previous[channel]
                annotate(clips,measurements.get('speech',{}),measurements.get('faces',{}))
        blob=json.dumps(measurements,ensure_ascii=False,allow_nan=False)
        if len(blob.encode('utf-8'))<=16*1024*1024:
            write_atomic(probe_file,blob)
    cuts=[_cut(a,b,handoffs) for a,b in zip(clips,clips[1:])]
    info=('切点按实际剪辑清单定位。对白窗口取自当前分镜，旧片可能与当前稿不同。'
          '音量、语音识别、口部关键点与抽帧仅用于定位。证据齐备也不等于成片验收。')
    report=dict(schema=1,title=root.name,video_sha256=media_sha,source=kind,duration=clips[-1]['end'],
                clips=clips,cuts=cuts,note=info,automatic_approval=False)
    return _finish(report,evidence)


def for_asset(store,pid,asset_id):
    project=store.get(pid)
    asset=next((x for x in project['assets'] if x['id']==asset_id and x['kind']=='preview'),None)
    if not asset:raise FileNotFoundError('预览不存在')
    movie=_local(Path(project['path']).resolve(),asset['path'])
    root=project_engine_dir(project)
    result=review_existing(root,movie)
    from .delivery import verify_binding
    verify_binding(asset,movie,media_sha=result['video_sha256'])
    # The dashboard and Codex need retake clues, not raw face coordinates.
    for c in result['clips']:
        c.pop('mouth_samples',None)
        c.pop('speech_segments',None)
    return result


def trial_plan(root,report,plan):
    """Bind non-destructive player instructions to one exact cut and verified sibling takes."""
    if not isinstance(plan,dict) or plan.get('video_sha256')!=report['video_sha256']:
        raise ValueError('试剪方案与原片摘要不符')
    if set(plan)-{'video_sha256','reframes','decisions','alternatives'}:
        raise ValueError('试剪方案包含无法识别的操作')
    reframes=_rows(plan,'reframes')
    decisions=_rows(plan,'decisions')
    alternatives=[]
    def window(item):
        a,b=item.get('start'),item.get('end')
        if not (_number(a) and _number(b) and 0<=a<b):
            raise ValueError('试剪时间无效')
        return a,b
    from .av_viewer import _reframes
    _reframes(reframes,report['duration'])
    for d in decisions:
        a,b=window(d)
        if b>report['duration']:raise ValueError('试剪超出原片')
        for clip in report['clips']:
            if clip['end']<=a or clip['start']>=b:continue
            for line in clip['dialogue']+clip.get('speech_segments',[]):
                x,y=line.get('start'),line.get('end')
                if x is None or y is None or (x<b and y>a):
                    raise ValueError('跳剪可能切掉计划对白或识别到的语音，请保留原声，优先调整取景')
    root=Path(root).resolve()
    for d in _rows(plan,'alternatives'):
        start,end=window(d)
        shot,take=d.get('shot'),d.get('take')
        if not isinstance(take,str) or not take or 'path' in d:
            raise ValueError('试播候选只接受原项目中的候选编号')
        source=next((c for c in report['clips'] if c['shot']==shot),None)
        takes=_rows(read_json(root/'tasks.json'),'takes')
        matches=[t for t in takes if t.get('id')==take and t.get('shot_id')==shot]
        if not source or source['take']==take or len(matches)!=1:
            raise ValueError('候选必须是当前镜头的另一版已有素材')
        path=_local(root,matches[0].get('file'))
        if path.suffix.lower()!='.mp4' or sha(path)!=matches[0].get('sha256'):
            raise ValueError('候选文件与登记的原片不符')
        alternatives.append(dict(shot=shot,take=take,path=str(path),start=start,end=end,note=d.get('note','')))
    return dict(report,reframes=reframes,decisions=decisions,alternatives=alternatives)


def _cache(root):
    folder=CACHE/digest(str(Path(root).resolve()))
    if folder.is_symlink() or CACHE.is_symlink() or CACHE.parent.is_symlink():
        raise ValueError('审片缓存不得使用软链接')
    return folder


def _summary_file(root,movie):
    return _cache(root)/('summary-'+digest(str(movie.resolve()))+'.json')


def _stamp(root,movie,sources):
    """No decoder or file-content reads on the progress polling path."""
    paths=[movie,movie.with_suffix('.json'),*(root/k for k in
           ('shots.json','tasks.json','workflow.json','production-plan.json','project.json','assets.json'))]
    for relative in sources:
        if not isinstance(relative,str) or Path(relative).is_absolute() or '..' in Path(relative).parts:
            raise ValueError('审片源文件路径无效')
        paths.append(root/relative)
    result=[]
    for path in paths:
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError('审片材料路径已变化')
        try:
            stat=path.stat()
            result.append([stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns])
        except FileNotFoundError:
            result.append(None)
    return digest(result)


def saved_summary(root,movie,*,expected_sha256=None,expected_manifest=None):
    """Read only a previously saved summary that still matches the preview and local inputs."""
    try:
        root=Path(root).resolve()
        movie=Path(movie)
        if movie.is_symlink() or not movie.is_file() or not movie.resolve().is_relative_to(root):return None
        file=_summary_file(root,movie)
        if file.is_symlink() or not file.is_file() or file.stat().st_size>512*1024:return None
        record=read_json(file)
        summary=record['summary']
        if (record.get('line_history_version')!=SUMMARY_VERSION or not isinstance(summary,dict)
                or not isinstance(record['sources'],list) or len(record['sources'])>4000
                or not record.get('evidence_revision') or record['evidence_revision']!=av_history.revision(file.parent)
                or record['stamp']!=_stamp(root,movie,record['sources'])
                or (expected_sha256 is not None and summary['video_sha256']!=expected_sha256)
                or (expected_manifest is not None and record.get('manifest_sha256')!=expected_manifest)):
            return None
        if not isinstance(summary.get('video_sha256'),str) or len(summary['video_sha256'])!=64:return None
        if not all(type(summary.get(k)) is int and summary[k]>=0 for k in ('shots','cuts','failed','unverified','issues')):
            return None
        findings=_rows(summary,'findings')
        if len(findings)>12 or any(i.get('level') not in ('blocker','warning') or not _number(i.get('time'))
                                   or not isinstance(i.get('message'),str) for i in findings):
            return None
        return dict(summary,evidence_revision=record['evidence_revision'])
    except (OSError,ValueError,TypeError,AttributeError,KeyError,RuntimeError,OverflowError):
        return None


def _save_summary(root,movie,report,dependencies=()):
    if av_history.revision(_cache(root)) is None:
        av_history.invalidate(_cache(root))
    sources=sorted(set(dependencies)|{c['source_path'] for c in report['clips'] if c.get('source_path') and c['source_traceable']})
    findings=[]
    for item in report['clips']+report['cuts']:
        keys={k:item[k] for k in ('shot','from_shot','to_shot') if k in item}
        for i in item['issues']:
            if i['level'] in ('blocker','warning'):
                refs={k:i[k] for k in ('issue_id','line_index') if k in i}
                findings.append(dict(keys,**refs,code=i['code'],level=i['level'],time=i['time'],message=i['message'][:240]))
    findings.sort(key=lambda i:(i['level']!='blocker',i['time']))
    data=dict(line_history_version=SUMMARY_VERSION,summary=dict(report['summary'],video_sha256=report['video_sha256'],findings=findings[:12]),
              stamp=_stamp(root,movie,sources),sources=sources,evidence_revision=av_history.revision(_cache(root)))
    side=movie.with_suffix('.json')
    if side.is_file():
        data['manifest_sha256']=sha(side)
    write_atomic(_summary_file(root,movie),json.dumps(data,ensure_ascii=False,allow_nan=False))


def review_existing(root,movie,*,evidence=None,locale=None,save=False):
    # Keep each content version in its own file. Earlier flat records remain read-only.
    root=Path(root).resolve()
    movie=Path(movie)
    folder=_cache(root)
    deps=av_inputs.dependencies(root) if save else []
    before=_stamp(root,movie,deps) if save else None
    result=build_report(root,movie,locale=locale)
    with av_history.writer(folder,save):
        return _review_records(root,movie,folder,result,evidence,save,before,deps)


def _review_records(root,movie,folder,result,evidence,save,before,deps):
    if evidence is not None and (not isinstance(evidence,dict) or set(evidence)-{'clips','cuts'}):
        raise ValueError('审片证据仅接受 clips 和 cuts 数组')
    records={}
    writes=[]
    scope=dict(clips=[],cuts=[],retimed_clips=[],retimed_cuts=[])
    for name,keys in [('clips',('shot',)),('cuts',('from_shot','to_shot'))]:
        records[name]=[]
        supplied={}
        for row in _rows(evidence or {},name):
            key=tuple(row.get(k) for k in keys)
            if not all(isinstance(v,str) for v in key) or key in supplied:
                raise ValueError('审片记录缺少镜号或存在重复')
            supplied[key]=row
        for item in result[name]:
            key=tuple(item[k] for k in keys)
            label=key[0] if name=='clips' else list(key)
            bucket=folder/digest([name,key])
            if bucket.is_symlink():raise ValueError('审片缓存不得使用软链接')
            legacy=bucket.with_suffix('.json')
            current=bucket/(item['signature']+'.json')
            origin=item['start'] if name=='clips' else item['time']
            row=None
            if current.is_symlink() or legacy.is_symlink():raise ValueError('证据文件不得使用软链接')
            if current.is_file():
                row=read_json(current)
                if tuple(row.get(k) for k in keys)!=key or row.get('signature')!=item['signature']:
                    raise ValueError('审片缓存与镜头签名不符')
                if key not in supplied and row.get('recorded_origin')!=origin:scope['retimed_'+name].append(label)
            elif legacy.is_file():
                row=read_json(legacy)
            elif bucket.is_dir():
                # Report stale evidence without loading another version's observations.
                row=dict(zip(keys,key))
            row=av_history.with_line_history(item,row)
            if key in supplied:
                update=supplied.pop(key)
                if update.get('signature')!=item['signature']:raise ValueError('证据引用的镜头或剪点已改变')
                row=av_history.merge(row,update,origin,save=save,item=item)
                writes.append((current,row))
            if row is None:
                scope[name].append(label)
                continue
            if row.get('signature')!=item['signature']:scope[name].append(label)
            records[name].append(row)
        if supplied:raise ValueError('证据含当前影片之外的镜头或切点')
    result=_finish(result,records)
    for name in ('clips','cuts'):
        for label in result['review_scope'][name]:
            if label not in scope[name]:scope[name].append(label)
    pending=set(scope['clips'])
    scope['clips']=[clip['shot'] for clip in result['clips'] if clip['shot'] in pending]
    result['review_scope']=scope
    if save and writes:
        if before!=_stamp(root,movie,deps) or sha(movie)!=result['video_sha256']:
            raise ValueError('保存审片前影片或依据已变化')
        encoded=[(f,json.dumps(row,ensure_ascii=False,allow_nan=False)) for f,row in writes]
        if any(len(text.encode('utf-8'))>16*1024*1024 for _,text in encoded):
            raise ValueError('同一镜头的审片历史过大，已保留原记录')
        av_history.invalidate(folder)
        for f,text in encoded:
            f.parent.mkdir(parents=True,exist_ok=True)
            write_atomic(f,text)
        _save_summary(root,movie,result,deps)
    return result


def main():
    parser=argparse.ArgumentParser(description='只读分析已有预览或序列，绝不生成视频')
    parser.add_argument('movie',type=Path)
    parser.add_argument('--engine-dir',type=Path)
    parser.add_argument('--locale',help='启用本机 Speech 和 Vision，例如 zh-CN 或 en-US')
    parser.add_argument('--evidence',type=Path,help='实际审片记录 JSON')
    parser.add_argument('--trial',type=Path,help='与该片摘要绑定的取景、跳剪和同镜候选试播表，仅供离线页面')
    parser.add_argument('--save-evidence',action='store_true',help='记录至工作台本机审片目录')
    parser.add_argument('--output',type=Path)
    parser.add_argument('--html',type=Path)
    args=parser.parse_args()
    if args.save_evidence and not args.evidence:parser.error('缺少 --evidence')
    for target,suffix in [(args.output,'.json'),(args.html,'.html')]:
        if target and (target.suffix!=suffix or target.exists() or target.is_symlink()):
            parser.error('只允许新建独立的 '+suffix+' 报告，不覆盖已有文件')
    root=args.engine_dir or args.movie.resolve().parents[1]
    report=review_existing(root,args.movie,evidence=read_json(args.evidence) if args.evidence else None,
                           locale=args.locale,save=args.save_evidence)
    if args.trial:
        report=trial_plan(root,report,read_json(args.trial))
    if args.output:write_atomic(args.output,json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False))
    if args.html:
        from .av_viewer import render_html
        render_html(report,args.movie.resolve(),args.html)
    print(json.dumps(report['summary'] if args.output or args.html else report,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
