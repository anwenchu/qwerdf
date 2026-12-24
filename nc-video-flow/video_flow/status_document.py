"""Write one derived local status document from a single committed read snapshot."""
import json
import os
import re
import tempfile
from . import board_read


def collect(store, db, path):
    p = dict(db.execute('SELECT * FROM project').fetchone())
    from .settings import apply_next_video
    apply_next_video(db, p)
    from .parallel import status
    p['parallel'] = status(db,path,p)
    from .service_identity import single_run_status
    single = single_run_status(db)
    preview=db.execute("SELECT id,path FROM assets WHERE kind='preview' AND state IN ('candidate','selected') AND script_id=? ORDER BY rowid DESC LIMIT 1",(p['script_id'],)).fetchone()
    segments = [dict(x) for x in db.execute('SELECT * FROM segments ORDER BY position,id')]
    paper_cut = board_read.paper_cut_summary(db, p, segments)
    if p.get('duration_mode') == 'dynamic':
        from .duration_plan import summary
        p['duration_plan'] = summary(db, dict(p, path=path), segments)
    reviews = [dict(x) for x in db.execute('SELECT * FROM reviews ORDER BY rowid DESC')]
    store.annotate_storyboard_reviews(db,path,p,segments,reviews)
    store.annotate_frame_readiness(db,path,p,segments)
    excerpts = store.current_segment_scripts(db,segments,with_chapters=True)
    jobs = [dict(x) for x in db.execute('SELECT * FROM jobs ORDER BY rowid DESC LIMIT 12')]
    outstanding=[dict(x) for x in db.execute("""SELECT j.id,j.kind,j.state,j.segment_id,j.shot_id,j.segment_version,j.script_id,j.updated,j.request_key,j.detail,
        sh.engine_id FROM jobs j LEFT JOIN shots sh ON sh.id=j.shot_id
        WHERE j.state IN ('queued','running','submitting','submitted','unknown')
        AND j.kind IN ('codex','script','director','art','review','video','video_retake','edit') ORDER BY j.rowid""")]
    visual_requests=[];visual_scopes=set()
    for row in db.execute("SELECT id,state,payload,updated FROM events WHERE kind='visual_request' ORDER BY rowid DESC"):
        try:
            request=json.loads(row['payload'])['request']
            scope=(request['shot_id'],request.get('version'),request.get('script_id'),
                   json.dumps(request.get('candidate'),ensure_ascii=False,sort_keys=True))
        except (ValueError,TypeError,KeyError):continue
        if scope in visual_scopes:continue
        visual_scopes.add(scope)
        if row['state'] in ('running','unknown','failed'):visual_requests.append(dict(row))
    shot_names={row['id']:row['engine_id'] for row in db.execute('SELECT id,engine_id FROM shots')}
    board_read.annotate_media(db, path, p, segments, board_read.media_rows(db),
                              db.execute('SELECT id,segment_id FROM shots'))
    codex_ids={row['id'] for row in db.execute("SELECT id FROM jobs WHERE kind='codex'")}
    store.annotate_stale_video_confirmation(segments,outstanding)
    pending=[dict(x) for x in db.execute("""SELECT id,kind,state,payload,error FROM events WHERE kind IN
        ('script_confirmed','script_impact_pending','script_sync_pending','timeline_sync_pending',
         'video_settings_sync_pending','video_settings_next','coordination_required',
         'rollback_requested','video_result','preview_failed','local_continuation','preview_ready')
        AND state IN ('pending','sending','accepted','queued_local','delivery_unknown','delivery_rejected')
        OR (kind IN ('storyboard_write','creative_write','art_bind','art_reference','art_ref_select','art_frame_select','art_import','asset_file_restored') AND state IN ('pending','conflict'))
        OR (kind IN ('production_plan','engine_review') AND state IN ('pending','conflict','not_started'))
        OR (kind='local_continuation' AND state='claimed' AND json_valid(payload)
            AND json_extract(payload,'$.reason') IN ('仅继续未阻断段落','旧视频可替换预览占位') AND EXISTS
            (SELECT 1 FROM jobs j WHERE j.kind='codex' AND j.state IN ('queued','running','unknown')
             AND (j.request_key='local:'||events.id OR j.request_key LIKE 'local:'||events.id||':retry:%')))
        OR (kind='video_dispatch' AND state IN ('pending','claimed','failed','unknown') AND EXISTS
            (SELECT 1 FROM jobs j WHERE events.id='video-dispatch-'||j.id AND j.state IN ('queued','submitting','submitted','running','unknown')))
        OR (kind='video_dispatch' AND state='conflict')
        OR (kind IN ('rollback_requested','video_result','preview_failed','local_continuation') AND state='conflict') ORDER BY rowid""")]
    return dict(project=p, single=single, preview=preview, release_review=board_read.catalog_release(db,path,p), segments=segments, excerpts=excerpts,
                pending=pending, outstanding=outstanding, visual_requests=visual_requests,
                codex_ids=codex_ids, shot_names=shot_names, jobs=jobs, paper_cut=paper_cut)


def write(path, *, project, single, preview, segments, excerpts, pending, outstanding,
          visual_requests, codex_ids, shot_names, jobs, release_review=None, paper_cut=None):
    from .store import asset_file_present, now
    p = project
    latest_preview = preview
    text = [f"# 项目状态：{p['name']}", '', f"- 项目 ID：{p['id']}", f"- 状态：{p['state']}",
            f"- 更新时间：{p['updated']}", f"- 状态版本：{p['version']}", f"- 正式剧本：{p['script_id'] or '尚未确认'}",
            f"- 暂停：{'是' if p['paused'] else '否'}", '',
            '> 此文件由项目服务生成；请通过服务操作，不要直接编辑。', '', '## 段落']
    text.insert(4, f"- 摘要生成时间：{now()}")
    text.insert(5, f"- 全局自动制作（摘要生成时）：{'开启' if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1' else '关闭'}；开始工作前以服务实时状态为准")
    from .settings import effective
    model,resolution=effective(p,path)
    from .codex_models import default_model
    text.insert(6, f"- 后续请求 · GPT {p.get('codex_model') or default_model()} · 视频 {model} / {resolution} · 图片使用内置 GPT Image")
    if p.get('parallel') and not single and not p.get('legacy'):
        parallel = p['parallel']
        cuts = [f"{edge['left_position']}→{edge['right_position']}" for edge in parallel['edges']
                if edge['state'] in ('pending','waiting')]
        text.insert(7, f"- 段落并发上限 {parallel['limit']} · 进行中 {len(parallel['active'])} · 排队 {len(parallel['waiting'])}")
        if cuts:
            text.insert(8,'- 待核对的跨段接点 ' + '、'.join(cuts))
    if single:
        text.insert(7, f"- 单次执行 {single['run_id']}｜提交机会已用 {single['used_submissions']}/1")
        if single['terminal']:
            reason=' '.join(single['terminal']['reason'].split())
            text.insert(8, f"- 单次执行已停止（{single['terminal']['outcome']}）｜{reason}")
    if preview:
        present=asset_file_present(path,preview['path'])
        label='文件存在，内容待检查' if present is True else '文件缺失，需核对' if present is False else '文件状态待核对'
        text.insert(7, f'- 当前预览：{label}')
        if release_review:
            text.insert(8, '- '+release_review['cut_label']+' · '+release_review['label'])
            viewer=release_review.get('screening')
            if viewer:
                lead='独立试看（AI 无声抽帧）'
                if viewer['state']=='observed':
                    leave=viewer['leave_at']
                    choice=(f'{leave:g} 秒想划走' if leave is not None else
                            '愿意继续看' if viewer['continue_watching'] else '观看意愿不明')
                    ending=viewer['ending']
                    if len(ending)>180:
                        ending=ending[:90]+'…'+ending[-90:]
                    summary=(choice+'。'+viewer['reason'][:110]+' 结尾感受 · '+ending
                             +' 优先核对 · '+viewer['priority'][:130])
                else:
                    summary=viewer['reason']
                text.insert(9,'- '+lead+' · '+re.sub(r'[<>`\[\]*_\\]','',summary))
            for key,lead in [('pending','待核'),('failed','未通过')]:
                if release_review[key]:
                    text.insert(9, '- '+lead+' · '+'、'.join(release_review[key]))
    try:
        from .engine import project_engine_dir
        workflow=project_engine_dir({**p,'path':str(path)})/'workflow.json'
        hold=json.loads(workflow.read_text(encoding='utf-8')).get('hold') if workflow.is_file() else None
        hold_text='已设置；请读取引擎 workflow.json 核对范围和原因，不可自行解除' if hold else '未发现；开始工作前重新读取 workflow.json'
    except (OSError,ValueError,TypeError,AttributeError):
        hold_text='无法读取，需先核对'
    text.insert(9, f'- 引擎停止标记（摘要生成时）：{hold_text}')
    if p.get('api_seconds'):
        info = ['动态时长，每条最多 15 秒' if p.get('duration_mode') == 'dynamic' else f"原片 {p['api_seconds']} 秒/条"]
        estimate = p.get('duration_plan')
        if estimate:
            source = '纸面规划' if estimate['source'] == 'plan' else '已写分镜'
            info.append(f"{source} {estimate['count']} 条原片共 {estimate['total_seconds']} 秒")
        if paper_cut:
            info.extend([f"{len(segments)} 个故事段", f"分镜 {paper_cut['shot_count']} 镜", f"预剪 {p['duration']:g} 秒"])
        elif not shot_names:
            info.append('待分镜估时')
        if paper_cut or shot_names:
            registered = sum(bool(s) for s in shot_names.values())
            if estimate and estimate['source'] == 'plan':
                info.append(f"正式登记 {registered}/{estimate['count']} 条，规划不触发生成")
            else:
                info.append(f"已登记原片计划 {registered} 条")
        if preview and present is True and release_review and release_review.get('timeline_duration'):
            info.append(f"预览 {round(release_review['timeline_duration'], 3):g} 秒")
        text.insert(7, '- ' + '｜'.join(info))
    if not segments:
        text.append('尚无段落。')
    held = [str(s['position']) for s in segments if s.get('paused')]
    if held:
        text.insert(7, '- 单独暂停的段落为 ' + '、'.join(held) + '。已提交任务保留，暂停期间不安排新素材和全片合剪。')
    chapter = None
    for s in segments:
        if s.get('chapter') and s['chapter'] != chapter:
            chapter = s['chapter']
            text.extend(['',f"### 第{chapter}章 {s['chapter_title']}".rstrip(),''])
        span = f"{s['start']:g}–{s['end']:g}秒"
        if p.get('api_seconds'):
            span = '预剪 ' + span if paper_cut else '原计划 ' + span if shot_names else '待分镜估时'
        text.append(f"- {s['position']}. {s['title']} ({span})｜{s['stage']}｜{'已暂停 · ' if s.get('paused') else ''}{s['status']}｜{s['issue'] or '无已记录问题'}")
        text.append(f"  > 段落 ID：{s['id']}｜版本：{s['version']}｜绑定剧本：{s['script_id'] or '尚未绑定'}")
        if s['storyboard_review_stale']:
            text.append('  > 待复审：'+s['storyboard_review_reason'])
        if s['frame_readiness_issue']:
            text.append('  > '+s['frame_readiness_issue'])
        media = s['media']
        text.append(f"  > 已登记镜头图 {media['registered_images']}/{media['shots']}｜已绑定首帧 {media['images']}/{media['shots']}｜已审首帧 {media['reviewed_images']}/{media['shots']}｜视频 {media['videos']}/{media['shots']}｜{media['generation_check']}")
        for label, count in (('文件缺失', media['missing']), ('文件状态待核实', media['unknown'])):
            if count:text.append(f'  > 素材{label} {count} 个；请通过服务核对，不代表需要重生成。')
        if excerpts.get(s['id']):
            text.extend('  > '+line for line in excerpts[s['id']].splitlines())
        elif s['id'] in excerpts:
            text.append('  > 段落原文范围待重新核对')
    text += ['', '## 未结束及待核实任务']
    segment_by_id={s['id']:s for s in segments}
    dispatches={event['id'][len('video-dispatch-'):]:event['state'] for event in pending
                if event['kind']=='video_dispatch' and event['id'].startswith('video-dispatch-')}
    from .worker import redact,redaction_environment
    secrets=redaction_environment()
    if not outstanding and not visual_requests:text.append('无。')
    for job in outstanding:
        segment=segment_by_id.get(job['segment_id'])
        scope=('段落 '+str(segment['position']) if segment else '项目')
        if job['engine_id']:scope+=' / '+job['engine_id']
        old=bool(segment and (job['segment_version']!=segment['version'] or job['script_id']!=segment['script_id']))
        state=job['state']
        if job['kind'] in ('video','video_retake') and state=='queued':
            state={'pending':'等待后台提交（尚未确认供应商受理）','claimed':'准备后台提交（尚未确认供应商受理）',
                   'failed':'提交前检查未通过','unknown':'提交结果待核实'}.get(dispatches.get(job['id']),'任务已创建，尚未请求提交')
        text.append(f"- {scope}｜{job['kind']}｜{state}{'｜旧版本' if old else ''}｜任务 {job['id']}｜更新 {job['updated']}")
        detail=job['detail'] or ''
        if detail.lstrip().startswith('{'):
            try:detail=json.loads(detail).get('blocked_reason','')
            except (ValueError,TypeError,AttributeError):detail=''
        if isinstance(detail,str) and detail.strip():
            safe_detail=redact(detail,secrets).replace('\r',' ').replace('\n',' ').strip()[:240]
            text.append('  > 工作说明：'+safe_detail)
        if job['kind'] in ('script','director','art','review') and job['state']=='unknown':
            match=re.match(r'^progress:(j[0-9a-f]{32}):',job['request_key'] or '')
            if match and match.group(1) in codex_ids:
                logfile=path/'drafts'/('codex-'+match.group(1)+'.jsonl')
                if logfile.is_file():text.append('  > 核对所属 Codex 记录：`drafts/'+logfile.name+'`；中断不代表素材已生成。')
                else:text.append('  > 所属 Codex 记录尚未找到；中断不代表素材已生成。')
    for event in visual_requests:
        try:
            request=json.loads(event['payload'])['request'];segment=segment_by_id.get(request.get('segment_id'))
            candidate=request.get('candidate') or {}
            scope=('参考图 '+str(candidate.get('engine_asset_id') or '未知') if request.get('scope')=='reference'
                   else ('段落 '+str(segment['position']) if segment else '项目')+' / '+str(shot_names.get(request.get('shot_id')) or '未知镜头'))
            if candidate.get('candidate_id'):scope+=' / 候选 '+str(candidate['candidate_id'])
            state={'running':'进行中','unknown':'结果待核实，不自动重复','failed':'失败，需要排查'}[event['state']]
            safe_scope=redact(scope,secrets).replace('\r',' ').replace('\n',' ')
            text.append('- '+safe_scope+'｜图片观察｜'+state+'｜任务 '+event['id']+'｜更新 '+event['updated'])
        except (ValueError,TypeError,KeyError,AttributeError):
            text.append('- 图片观察｜状态记录无法读取，需核实｜任务 '+event['id'])
    text += ['', '## 待处理事项']
    labels={'script_confirmed':'剧本交接','script_impact_pending':'剧本影响分析','script_sync_pending':'剧本同步',
            'timeline_sync_pending':'段落或镜头同步','video_settings_sync_pending':'视频设置同步','video_settings_next':'当前提交结束后切换视频设置',

            'coordination_required':'需要协调','rollback_requested':'段落回退待处理','video_result':'视频结果待复核',
            'preview_failed':'预览失败待排查','local_continuation':'Codex 本地续作待处理','preview_ready':'预览通知待交接',
            'storyboard_write':'分镜写入待核对','creative_write':'创作交接写入待核对','art_bind':'首帧绑定待核对','art_reference':'参考图接纳待核对','art_ref_select':'参考图选择待核对','art_frame_select':'首帧候选选择待核对','art_import':'图片导入待核对','asset_file_restored':'素材恢复待核对',
            'production_plan':'制作计划写入','engine_review':'引擎审查写入','video_dispatch':'视频后台提交'}
    if not pending:text.append('无。')
    for event in pending:
        label=labels[event['kind']]
        if event['kind']=='script_confirmed' and event['state'] in ('pending','queued_local'):
            try:
                if json.loads(event['payload']).get('dispatch')=='local':
                    label='单次定稿待明确领取' if single else '定稿待本机领取'
            except (ValueError,AttributeError,TypeError):pass
        if event['kind'] in ('rollback_requested','video_result','preview_failed','local_continuation') and event['state']=='conflict':
            text.append(f"- 本地续作记录损坏待核对｜事件 {event['id']}｜保留原记录，其他任务可继续")
            continue
        if event['kind']=='video_dispatch':
            label={'pending':'视频等待后台提交','claimed':'视频提交准备中','failed':'视频提交前检查未通过','unknown':'视频提交结果待核实','conflict':'视频提交队列记录损坏待核对'}.get(event['state'],label)
        if event['kind']=='preview_ready' and event['state']=='pending':
            current={s['id']:(s['version'],s['script_id']) for s in segments}
            waiting=any(j['kind'] in ('video','video_retake') and j['state'] in ('queued','submitting','submitted','running')
                        and current.get(j['segment_id'])==(j['segment_version'],j['script_id']) for j in outstanding)
            try:
                info=json.loads(event['payload'])
                preview=latest_preview if latest_preview and latest_preview['id']==info.get('asset_id') else None
            except (ValueError,TypeError,AttributeError):preview=None
            if preview:
                def old_check_pending():
                    for other in pending:
                        if other['kind']!='local_continuation' or other['state'] not in ('pending','claimed'):continue
                        try:check=json.loads(other['payload'])
                        except (ValueError,TypeError):continue
                        if not isinstance(check,dict) or check.get('reason')!='旧视频可替换预览占位' or check.get('preview_asset_id')!=info.get('asset_id'):continue
                        if other['state']=='pending':return True
                        if any(j['kind']=='codex' and j['state'] in ('queued','running') and
                               (j['request_key']=='local:'+other['id'] or (j['request_key'] or '').startswith('local:'+other['id']+':retry:')) for j in outstanding):return True
                    return False
                if asset_file_present(path,preview['path']) is not True:label='预览文件不可用，通知等待核对'
                elif p['paused']:label='预览可查看，项目暂停，通知等待恢复'
                elif os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1':label='预览可查看，自动制作关闭，通知尚未发送'
                elif old_check_pending():label='预览可查看，旧视频替换占位待核对，通知暂缓'
                elif waiting:label='预览可查看，等待当前视频结束后通知'
        if event['kind']=='local_continuation':
            try:
                info=json.loads(event['payload']);reason=info.get('reason')
                label={'预览文件不可用':'预览文件不可用，等待 Codex 核对','视频等待期间制作预览':'视频等待中，预览待制作','阻断期间制作预览':'段落阻断，临时预览待制作','旧视频可替换预览占位':'旧视频可否替换占位待核对','预览对白需核对':'预览对白问题待核对','预览时间轴需核对':'预览时间轴待核对',
                       '视频审查需复核':'视频审查待复核','素材文件需核对':'素材文件待核对','素材恢复冲突':'素材恢复冲突待排查',
                       '首帧候选无法观察':'首帧候选待排查','参考图候选无法观察':'参考图候选待排查','图片导入冲突需核对':'图片导入冲突待排查'}.get(reason,label)
                if reason=='仅继续未阻断段落' and info.get('script_id')==p['script_id']:
                    ids=info.get('segment_ids',[])
                    if isinstance(ids,list):
                        numbers=[str(s['position']) for s in segments if s['id'] in ids and
                                 s['status']!='blocked' and
                                 s['stage'] in ('剧本','分镜','首帧','视频','剪辑')]
                        if numbers:
                            parent=next((j for j in outstanding if j['kind']=='codex' and
                                (j['request_key']=='local:'+event['id'] or (j['request_key'] or '').startswith('local:'+event['id']+':retry:'))),None)
                            prefix=('Codex 任务待核实，目标段落：' if parent and parent['state']=='unknown' else
                                    'Codex 已领取，目标段落：' if parent else '等待继续未阻断段落：')
                            label=prefix+'、'.join(numbers)
            except (ValueError,TypeError,AttributeError):pass
        if event['kind']=='coordination_required':
            try:
                reason=json.loads(event['payload']).get('reason')
                if reason=='图片观察相同输入再次失败，需核对已有排查和任务状态':label='图片观察重复失败，需核对'
            except (ValueError,TypeError,AttributeError):pass
        if event['kind'] in ('production_plan','engine_review'):
            state={'pending':'进行中或结果待核实','not_started':'进程未启动，可修复后重试','conflict':'写入未完成，需核对'}[event['state']]
            detail=redact(event['error'] or '',secrets).replace('\r',' ').replace('\n',' ')
            text.append(f"- {label}｜{state}｜事件 {event['id']}"+(f"｜{detail}" if detail else ''))
        else:
            text.append(f"- {label}｜{event['state']}")
    text += ['', '## 最近任务']
    for j in jobs:
        text.append(f"- {j['kind']}｜{j['state']}｜{j['updated']}｜{redact(j['detail'] or '',secrets)}")
    fd, tmp = tempfile.mkstemp(prefix='.progress-', dir=path)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write('\n'.join(text) + '\n')
        os.replace(tmp, path / '项目状态.md')
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
