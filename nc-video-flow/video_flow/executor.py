"""Submit one version-fenced video request through the existing engine."""
import json
import hashlib
import math
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from .engine import ENGINE, environment, python_binary, project_engine_dir
from .worker import redact
from .segment_control import SegmentPaused, require_active


def read_takes(production):
    path = production / 'tasks.json'
    if not path.is_file(): return []
    data = json.loads(path.read_text(encoding='utf-8'))
    return data.get('takes', [])


def preview_media_snapshot(production, shots, takes, config):
    """Fingerprint referenced media before and after rendering, including missing files."""
    refs=[]
    for shot in shots:
        refs.append(shot.get('first_frame'))
        refs.extend(cue.get('file') for cue in shot.get('sfx', []))
        speech=shot.get('speech') or {}
        refs.extend((speech.get('file'),speech.get('words_file')))
    refs.extend(take.get('file') for take in takes)
    refs.append((config.get('bgm') or {}).get('file'))
    if config.get('audio_mode')=='external':refs.append('audio/mix.wav')
    root=production.resolve();result={}
    for ref in refs:
        if not ref:continue
        if not isinstance(ref,str):raise ValueError('预览素材路径无效')
        if ref in result:continue
        try:
            path=(root/ref).resolve()
            if not path.is_relative_to(root):
                result[ref]='outside-project'
                continue
            digest=hashlib.sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda:stream.read(1024*1024),b''):digest.update(chunk)
            result[ref]=digest.hexdigest()
        except FileNotFoundError:
            result[ref]=None
        except (OSError, RuntimeError, ValueError):
            # A bad historical candidate must not prevent use of an intact take.
            # The engine still decides whether a candidate can actually be read.
            result[ref]='unreadable'
    return result


def skipped_newer_take_issues(production, clips, picks=None):
    """Explain why a provisional cut retained an older usable take."""
    takes=read_takes(production)
    root=production.resolve();issues=[]
    for clip in clips:
        selected=clip.get('take');shot=clip.get('shot')
        if selected and (picks or {}).get(shot)==selected:
            continue
        matching=[t for t in takes if t.get('shot_id')==shot]
        index=next((i for i,t in enumerate(matching) if t.get('id')==selected),None) if selected else -1
        if index is None:continue
        reasons=[];label='较新视频' if selected else '视频'
        for take in matching[index+1:]:
            state=take.get('status')
            if state in ('failed','submission_rejected'):
                reasons.append(label+'生成失败或被拒绝')
            elif state in ('submitting','submission_unknown','submitted','running','remote_succeeded'):
                reasons.append(label+'仍在处理或状态待核实')
            elif state in ('downloaded','approved') and not take.get('file'):
                reasons.append(label+'文件缺失或校验失败')
            elif take.get('file'):
                try:
                    path=(root/take['file']).resolve()
                    valid=path.is_relative_to(root) and path.is_file()
                    if valid:
                        digest=hashlib.sha256()
                        with path.open('rb') as stream:
                            for chunk in iter(lambda:stream.read(1024*1024),b''):digest.update(chunk)
                        valid=digest.hexdigest()==take.get('sha256')
                except (OSError,ValueError,TypeError):valid=False
                if not valid:reasons.append(label+'文件缺失或校验失败')
                else:reasons.append(label+'未用于本次剪辑，需核对')
        if reasons:
            suffix='预览沿用上一版' if selected else '预览使用占位画面'
            issues.append(str(shot)+'：'+'、'.join(dict.fromkeys(reasons))+'，'+suffix)
    return issues


def waiting_video_issues(project,clips,_existing):
    """Report queued/unknown jobs independently of engine-take warnings."""
    shots={s['engine_id']:s for s in project.get('shots',[]) if s.get('engine_id')}
    segments={s['id']:s for s in project.get('segments',[])}
    issues=[]
    for clip in clips:
        shot=clip.get('shot');shot_data=shots.get(shot)
        if not shot_data:continue
        shot_id=shot_data['id'];segment=segments.get(shot_data.get('segment_id'))
        jobs=[j for j in project.get('jobs',[]) if j.get('shot_id')==shot_id and
              j.get('kind') in ('video','video_retake') and j.get('state') in ('queued','submitting','submitted','running','unknown')]
        for current in (True,False):
            group=[j for j in jobs if (bool(segment and j.get('segment_version')==segment.get('version') and
                                            j.get('script_id')==segment.get('script_id')))==current]
            if not group:continue
            states={j['state'] for j in group}
            reason='视频任务状态待核实' if 'unknown' in states else '视频任务等待提交' if states=={'queued'} else '视频任务仍在处理'
            if not current:reason='旧版本'+reason
            suffix='预览使用已有视频' if clip.get('take') else '预览使用占位画面'
            issues.append(str(shot)+'：'+reason+'，'+suffix)
    return issues


def failed_video_issues(project,clips,existing):
    """Report current-version failed jobs even when no engine take was created."""
    shots={s.get('engine_id'):s for s in project.get('shots',[]) if s.get('engine_id')}
    segments={s.get('id'):s for s in project.get('segments',[])}
    issues=[]
    for clip in clips:
        shot_id=clip.get('shot');shot=shots.get(shot_id)
        segment=segments.get(shot.get('segment_id')) if shot else None
        if not segment:continue
        jobs=[j for j in project.get('jobs',[]) if j.get('shot_id')==shot['id'] and j.get('kind') in ('video','video_retake')]
        selected=clip.get('take')
        selected_index=next((i for i,j in enumerate(jobs) if selected and j.get('engine_take')==selected),None)
        failures=[j for i,j in enumerate(jobs) if j.get('state')=='failed' and
                  j.get('segment_version')==segment.get('version') and j.get('script_id')==segment.get('script_id') and
                  (selected_index is None or i<selected_index)]
        if not failures:continue
        if any(str(x).startswith(str(shot_id)+'：') and '生成失败或被拒绝' in str(x) for x in existing):continue
        detail=str(failures[0].get('detail') or '').replace('\n',' ').replace('\r',' ').strip()[:180]
        reason='当前版本的视频任务失败'+('：'+detail if detail else '')
        suffix='预览使用已有视频' if selected else '预览使用占位画面'
        issues.append(str(shot_id)+'：'+reason+'，'+suffix)
    return issues


def preview_timeline_issues(project, manifest):
    """Describe timing assumptions of the engine's sequential provisional cut."""
    import math
    issues=[]
    try:
        target=float(project['duration']);duration=float(manifest['timeline_duration'])
        # For fixed raw clips delivery checks exact frames per shot. Rounding
        # each planned window down can add up to more than 50 ms across a cut.
        if not project.get('api_seconds') and math.isfinite(target) and math.isfinite(duration) and abs(duration-target)>0.05:
            issues.append(f'预览拼接时长 {duration:g} 秒，项目目标 {target:g} 秒，需核对剪辑范围')
        segments=sorted(project.get('segments',[]),key=lambda s:s['position'])
        previous=0.0
        for segment in segments:
            start,end=float(segment['start']),float(segment['end'])
            if not math.isfinite(start) or not math.isfinite(end):continue
            delta=start-previous
            if delta>0.05:
                issues.append(f"段落 {segment['position']} 前有时间空隙；预览按镜头顺序拼接，需核对")
            elif delta < -0.05:
                issues.append(f"段落 {segment['position']} 与前段时间重叠；预览按镜头顺序拼接，转场待核对")
            previous=max(previous,end)
    except (KeyError,TypeError,ValueError,OverflowError):
        issues.append('无法核对预览与段落时间轴，需检查剪辑范围')
    return issues


def preview_silent_dialogue_issues(output, shots, clips, ffmpeg):
    """Use the same measured windows as the review, preserving the preview's public messages."""
    from .dialogue_audio import analyze_audio
    from .dialogue_timing import dialogue_windows
    error='对白音量检查未完成，需试听核对'
    timeline=[];issues=[];offset=0.;has_windows=False
    try:
        by_id={s['id']:s for s in shots}
        for clip in clips:
            name=clip['shot']
            shot=by_id.get(name,{})
            source=float(clip.get('in',0))
            duration=float(clip['duration'])
            planned=float(shot.get('seconds',duration))
            if not all(map(math.isfinite,(source,duration,planned))) or source<0 or min(duration,planned)<=0:
                return [error]
            end=round(offset+duration,6)
            lines=shot.get('dialogue') or []
            out=float(clip.get('out',source+duration))
            if not math.isfinite(out) or out<=source:
                return [error]
            row=dict(shot=name,start=offset,end=end,source_in=source,source_out=out,
                     placeholder=bool(clip.get('placeholder')),dialogue=lines,
                     decision=clip.get('decision'),padding=clip.get('padding'))
            if 'audio_in' in clip:
                row['audio_in'] = clip['audio_in']
            timeline.append(row)
            # A missing take already has a placeholder finding. Keep its time
            # on the timeline without requesting a review of synthetic silence.
            if row['placeholder']:
                offset=end
                continue
            windows=dialogue_windows(lines,row,offset,end)
            # Legacy manifests lack the source out point. Only an explicit
            # range can establish that an edit retained every dialogue window.
            if (lines and (source>0 or out<planned-.05)
                    and ('out' not in clip or not all(w.get('complete') for w in windows))):
                issues.append(f'{name}：镜头已裁切，对白规划时间需重新核对')
            for win in windows:
                label='标注' if win['timing_source']=='marked' else '规划'
                if win['trimmed']:
                    issues.append(f'{name}：对白{label}区间被裁切，需试听核对')
                # A complete, marked exclamation can be shorter than the
                # half-second silence heuristic. It still has a usable window.
                if win['start'] is None or (win['end']-win['start']<.5 and not (
                        win.get('complete') and win['timing_source']=='marked')):
                    issues.append(f'{name}：对白缺少可用时间窗口，静音检查未覆盖')
                elif win['end']-win['start'] >= .5:
                    has_windows=True
            offset=end
        if has_windows:
            for row in analyze_audio(output,timeline,ffmpeg=ffmpeg):
                for window in row['dialogue_windows']:
                    if window['start'] is None or window['end']-window['start']<.5:continue
                    if window['silence_ratio'] is None:issues.append(error)
                    elif window['silence_ratio']>=.9:
                        label='标注' if window['timing_source']=='marked' else '规划'
                        issues.append(f"{row['shot']}：对白{label}区间近乎静音，需试听核对")
    except (OSError,KeyError,ValueError,TypeError,AttributeError,OverflowError):
        issues.append(error)
    return list(dict.fromkeys(issues))


def _managed_plan(production, engine_id):
    from .payment import request_spec
    script = ENGINE / 'skills/nc-drama/scripts/video.py'
    result = subprocess.run([python_binary(), str(script), 'plan', str(production), engine_id, '--managed-plan'],
                            cwd=production, env=environment(provider=False), capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError('无法核对引擎视频请求，未提交')
    body = json.loads(result.stdout)
    return body, request_spec(body)


def submit(store, project_id, job_id):
    from .compatibility import require_compatible
    from .store import VideoSettingsPending
    from .synchronize import sync_video
    require_compatible()
    if not sync_video(store,project_id):
        raise VideoSettingsPending('视频设置正在同步，保留排队任务')
    project = store.get(project_id)
    production = project_engine_dir(project)
    provider=production/'provider.json'
    if provider.is_symlink():
        raise ValueError('供应商设置不能是符号链接')
    if provider.is_file():
        try:
            from .payment import require_target
            actual=json.loads(provider.read_text(encoding='utf-8'))
            require_target(actual)
            if (actual.get('model'),actual.get('resolution')) != (project['video_model'],project['video_resolution']):
                with store.connect(store.path_for(project_id)) as db:
                    current = db.execute('SELECT video_model,video_resolution FROM project').fetchone()
                    if tuple(current) != (project['video_model'],project['video_resolution']):
                        raise VideoSettingsPending('视频规格已更新，保留排队任务')
                raise ValueError('引擎视频配置与项目设置不一致，请先同步')
        except (OSError,TypeError,json.JSONDecodeError) as exc:
            raise ValueError('无法核对引擎视频配置') from exc
    from .single_run import policy
    with store.connect(store.path_for(project_id)) as db:
        target = next((j for j in project['jobs'] if j['id'] == job_id), None)
        if target and target['state']=='queued':
            require_active(db,target['segment_id'])
        single_policy=policy(db)
        if single_policy and not store.owns_run(db):
            from .store import Conflict
            raise Conflict('单次项目仅允许对应的单项目服务核对和登记视频规格')
    planned = None
    if single_policy:
        from .store import Conflict
        if not target or target['state'] != 'queued' or target['kind'] != 'video':
            raise Conflict('单次执行不能重试或重复提交')
        shot = next(s for s in project['shots'] if s['id'] == target['shot_id'])
        planned = _managed_plan(production, shot['engine_id'])
        from .runtime_settings import require_enabled
        require_enabled()
    single_spec = planned[1] if planned else None
    try:
        job = store.begin_video_submission(project_id, job_id, require_storyboard=True, single_run_spec=single_spec)
    except (SegmentPaused, VideoSettingsPending):
        raise
    except ValueError as exc:
        store.note_queued_video_block(project_id, job_id, str(exc))
        raise
    try:
        return _submit_claimed(store,project_id,job_id,project,production,job,planned)
    except Exception:
        # Any unanticipated failure after the durable submission claim may
        # have happened after a provider accepted the request. Never guess.
        if not store.mark_submitting_unknown(project_id,job_id):
            raise


def _submit_claimed(store,project_id,job_id,project,production,job,planned=None):
    script = ENGINE / 'skills/nc-drama/scripts/video.py'
    if not script.is_file() or not production.is_dir():
        store.video_receipt(project_id, job_id, 'failed', detail='引擎项目尚未准备，未提交视频')
        return
    try:
        original_takes = read_takes(production)
        before = {t['id'] for t in original_takes}
    except (OSError, ValueError, KeyError):
        store.video_receipt(project_id, job_id, 'failed', detail='无法读取引擎任务记录，未提交视频')
        return
    cmd = [python_binary(), str(script), 'submit', str(production), job['engine_id']]
    if job['kind'] == 'video_retake': cmd += ['--retake', '--issue-key', job['issue_key']]
    from .payment import authorize, matching_take, no_submission_trace, spec, spec_values
    try:
        body, current_spec = planned or _managed_plan(production, job['engine_id'])
        detail = job.get('detail') or ''
        confirmation = json.loads(detail).get('retry_confirmation') if '"retry_confirmation"' in detail else None
        if confirmation and confirmation['plan_id'] != _retry_id(
                project, confirmation['retry_of'], job, job['kind'], body, current_spec, confirmation.get('asset'),
                confirmation['previous_job']):
            from .store import Conflict
            raise Conflict('重试规格已变化，请刷新后重新确认')
        if job['kind'] == 'video_retake' or planned:
            reserved = json.loads(job['detail'])['spec']
            if spec(body) != spec_values(reserved):
                raise ValueError('引擎规格与确认不符')
        from .runtime_settings import require_enabled
        require_enabled()
        if not store.validate_video_handoff(project_id,job_id):
            return
        authorization = authorize(store, project_id, job, body['_managed_request'], current_spec)
        if authorization is None:
            return
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError, subprocess.TimeoutExpired) as exc:
        from .store import Conflict
        reason = str(exc) if isinstance(exc, Conflict) else '视频规格或请求摘要无法核对'
        store.video_receipt(project_id, job_id, 'failed', detail=reason + '；未提交')
        return
    env = environment(provider=authorization['target']['kind'])
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    # The engine consumes this one-use, shot-specific handoff under its project lock.
    # The database task is already in `submitting`; crashes stay unknown, never replayed.
    from .submission_permit import issue
    try:
        with issue(production,authorization,env):
            for attempt in range(4):
                if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1' or os.environ.get('VIDEO_FLOW_SIMULATION')=='1':
                    store.video_receipt(project_id,job_id,'failed',detail='自动制作已关闭；引擎尚未取得锁，视频未提交')
                    return
                if attempt and not store.validate_video_handoff(project_id,job_id):return
                result = subprocess.run(cmd, cwd=production, env=env, capture_output=True, text=True, timeout=75)
                # This exact engine error is raised before the project lock is
                # acquired and before any provider request can be made. Other
                # errors and all timeouts remain non-retryable here.
                busy=(result.returncode!=0 and not result.stdout.strip() and
                      result.stderr.strip()=='项目正在执行另一命令；崩溃遗留锁须确认无进程后删除')
                if not busy or attempt==3:break
                time.sleep((.25,.5,1)[attempt])
        error = redact(result.stderr.strip() or result.stdout.strip(), env)[-600:]
    except FileExistsError:
        store.video_receipt(project_id, job_id, 'failed', detail='存在未清理的提交许可，未提交；请核查原任务')
        return
    except (subprocess.TimeoutExpired, OSError):
        store.video_receipt(project_id, job_id, 'unknown', detail='提交结果未知，先核对引擎和远端任务，不能重复提交')
        return
    try:
        if not (production/'tasks.json').is_file():
            raise ValueError('引擎任务记录缺失')
        takes = read_takes(production)
        take = matching_take(takes, authorization)
        preflight_failed = (not take and result.returncode != 0 and takes == original_takes
                            and no_submission_trace(production,authorization,original_takes))
    except (OSError, ValueError, KeyError):
        store.video_receipt(project_id, job_id, 'unknown', detail='无法读取提交记录，先核对远端任务')
        return
    if take and take.get('id') not in before:
        status = take.get('status')
        if status in ('submitted', 'running', 'remote_succeeded', 'downloaded'):
            store.video_receipt(project_id, job_id, 'submitted', take['id'], take.get('remote_id'), '已提交，等待远端结果')
        elif status == 'submission_rejected':
            store.video_receipt(project_id, job_id, 'failed', take['id'], detail='供应商明确拒绝：' + error)
        else:
            store.video_receipt(project_id, job_id, 'unknown', take['id'], detail='提交结果未知，先核对远端任务')
    elif preflight_failed:
        store.video_receipt(project_id, job_id, 'failed', detail='提交前检查未通过：' + error)
    else:
        store.video_receipt(project_id, job_id, 'unknown', detail='提交记录不唯一或响应异常，先核对远端任务')


def poll(store, project_id, job_id):
    """Only follow the original receipt, even when the engine replaces its files."""
    from .payment import complete_download, digest, poll_snapshot

    def invoke(action, production, job, take):
        try:
            env = environment(provider=take.get('provider', {}).get('kind') if action=='poll' else False)
            env['PYTHONDONTWRITEBYTECODE'] = '1'
            for name in ('ffmpeg', 'ffprobe'):
                binary = ENGINE / '.venv/bin' / name
                if binary.is_file(): env[name.upper()+'_BIN'] = str(binary)
            module='video_flow.poll_remote' if action=='poll' else 'video_flow.download_remote'
            command=[python_binary(),'-m',module,str(production),job['engine_id'],job['engine_take'],digest(take)]
            return subprocess.run(command,cwd=production,env=env,capture_output=True,text=True,timeout=75)
        except (subprocess.TimeoutExpired, OSError):
            return None

    try:
        production, job, take = poll_snapshot(store,project_id,job_id)
        for action, states, reason in (
                ('poll', ('submitted','running'), '远端状态查询暂时失败；保留原任务，稍后重试查询'),
                ('download', ('remote_succeeded',), '视频已生成，但下载暂时失败；保留原任务，稍后重试下载')):
            if take['status'] not in states:
                continue
            result = invoke(action,production,job,take)
            if result is None or result.returncode:
                store.note_video_monitor(project_id,job_id,reason)
                return
            production, job, take = poll_snapshot(store,project_id,job_id)
        if take['status'] in ('downloaded','approved'):
            complete_download(store,project_id,job_id,production,take)
        elif take['status'] == 'failed':
            store.update_job(project_id,job_id,'failed',detail='远端视频任务失败；请检查原因')
        elif take['status'] == 'running' and job['state'] != 'running':
            store.update_job(project_id,job_id,'running',detail='视频生成中')
        elif take['status'] in ('submitted','running'):
            store.note_video_monitor(project_id,job_id,'视频生成中' if take['status']=='running' else '视频已提交，等待生成')
    except (OSError,ValueError,KeyError,TypeError,AttributeError,subprocess.TimeoutExpired):
        store.note_video_monitor(project_id,job_id,'原任务回执、账目或下载文件暂无法核实；保留原任务，不重复提交')


def _poll_project(store, project_id, after=None):
    try:
        project = store.polling_project(project_id)
        jobs = project['jobs']
        if any(j['kind'] in ('video','video_retake') and j['state']=='unknown' for j in jobs):
            from .payment import recover_project
            if recover_project(store, project):
                jobs = store.polling_project(project_id)['jobs']
    except Exception: return after
    jobs=[j for j in jobs if j['kind'] in ('video','video_retake') and j['state'] in ('submitted','running')]
    if not jobs:return None
    ids=[j['id'] for j in jobs]
    # The previous job can finish between rounds. If it disappeared, begin at
    # the start of the fresh list; no completed task is ever resubmitted.
    if after in ids:
        index=(ids.index(after)+1)%len(jobs)
        jobs=jobs[index:]+jobs[:index]
    first=jobs[0]['id']
    def one(job):
        try:poll(store,project_id,job['id'])
        except Exception:
            # Do not leak exception text, alter the remote task, or hide a
            # monitoring failure while unrelated shots continue.
            try:store.note_video_monitor(project_id,job['id'],'视频状态检查意外中断；保留原任务，稍后重试查询')
            except Exception:pass
    with ThreadPoolExecutor(max_workers=min(4,len(jobs))) as pool:
        list(pool.map(one,jobs))
    return first


def monitor(store, stop, interval=15):
    # Each project has one scheduler; its remote queries may run concurrently.
    active={}
    positions={}
    cursor=0
    pool=ThreadPoolExecutor(max_workers=4,thread_name_prefix='video-status')
    try:
        while not stop.wait(interval):
            for pid,future in list(active.items()):
                if future.done():
                    try: positions[pid]=future.result()
                    except Exception: pass
                    del active[pid]
            try:
                projects=store.list()
            except Exception:
                continue
            if projects:
                cursor%=len(projects)
                ordered=projects[cursor:]+projects[:cursor]
                cursor=(cursor+4)%len(projects)
            else: ordered=[]
            for project in ordered:
                if len(active)>=4: break
                if not project.get('legacy') and project['id'] not in active:
                    active[project['id']]=pool.submit(_poll_project,store,project['id'],positions.get(project['id']))
    finally:
        pool.shutdown(wait=False)


def start_preview_thread(store,project_id,job):
    """Use the same local runner and failure handoff for a human or a scheduler."""
    import threading
    job_id=job['id']
    def run():
        try:
            render_preview(store,project_id,job_id,job)
        except Exception as exc:
            # Keep exception contents private and never overwrite a completed task.
            store.fail_running_preview(project_id,job_id,'本地预览意外中断（'+type(exc).__name__+'）')
    try:
        threading.Thread(target=run,daemon=True,name='preview-render').start()
    except RuntimeError:
        store.fail_running_preview(project_id,job_id,'无法启动本地预览线程')
        raise


def render_preview(store, project_id, job_id, started_job=None):
    """Run the engine's provisional editor locally and index its actual result."""
    if started_job is None:
        try: job = store.begin_local_job(project_id, job_id, 'edit',managed_preview=True)
        except (ValueError, OSError):
            # A duplicate request may find the first render already running.
            # Never change another invocation's task state in that case.
            return
    else: job=started_job
    project = store.get(project_id)
    provisional=store.is_provisional_edit(job)
    if provisional and (project.get('source_conflict') or project.get('engine_hold')):
        store.fail_running_preview(project_id,job_id,'临时预览遇到来源冲突或引擎停止标记，需核对原始记录')
        return
    review_integrity_before=store.video_review_integrity_snapshot(project_id)
    production = project_engine_dir(project)
    script = ENGINE / 'skills/nc-drama/scripts/edit.py'
    if not script.is_file() or not production.is_dir():
        store.update_job(project_id, job_id, 'failed', detail='短剧引擎项目未准备，无法剪辑')
        return
    try:
        expected=[shot.get('engine_id') for shot in project['shots']]
        shot_bytes=(production/'shots.json').read_bytes()
        input_bytes={'shots.json':shot_bytes,**{name:(production/name).read_bytes()
                              for name in ('tasks.json','project.json')}}
        engine_inputs={name:hashlib.sha256(content).hexdigest() for name,content in input_bytes.items()}
        shots=json.loads(shot_bytes).get('shots',[])
        actual=[shot.get('id') for shot in shots]
        config=json.loads(input_bytes['project.json'])
        mode=config.get('auto_flow') or {}
        if provisional and (mode.get('version')!=1 or mode.get('authorized') is not True):
            raise ValueError('短剧引擎未启用受管预览，未渲染')
        takes=json.loads(input_bytes['tasks.json']).get('takes',[])
        if provisional:
            # Several takes per shot are normal. Reusing one identifier makes the cut unverifiable.
            timeline=set(actual)
            ids=[t['id'] for t in takes if t.get('shot_id') in timeline and t.get('id')]
            if len(ids)!=len(set(ids)):
                raise ValueError('预览候选编号重复，无法唯一确定原片，请先核对选片')
        media_snapshot=preview_media_snapshot(production,shots,takes,config)
        if not expected or any(not shot for shot in expected) or len(set(expected))!=len(expected):
            raise ValueError('看板镜头尚未完整绑定引擎镜号')
        if actual != expected:
            raise ValueError('看板段落／镜头顺序与引擎分镜不一致，请先核对并同步，未导出预览')
    except (OSError,ValueError,TypeError,AttributeError) as exc:
        store.update_job(project_id,job_id,'failed',detail='本地预览未完成：'+str(exc))
        return
    from . import preview_recovery, preview_runner, source_edit
    env=environment(provider=False)
    env['PYTHONDONTWRITEBYTECODE']='1'
    inputs={'order':actual,'engine':engine_inputs,'media':media_snapshot,'review':review_integrity_before}
    try:
        decisions=source_edit.payload(store,project_id,job)
        cut = json.loads(decisions) if decisions else {}
        clips = cut.get('clips')
        from .take_choice import preview_picks
        picks=preview_picks(project,clips)
        if picks:
            inputs['take_picks']=picks
        if project.get('api_seconds'):
            with store.connect(Path(project['path'])) as db:
                source_edit.validate_cut(db, project, config, {'shots': shots}, clips, version=cut.get('version', 1))
        if decisions:
            if cut['version'] == 2:
                inputs['cut_version'] = 2
            inputs['cut_decisions_sha256']=hashlib.sha256(decisions).hexdigest()
            inputs['source_fps']=source_edit.frame_rate(config.get('fps'))
            inputs['source_windows']=source_edit.windows(clips,inputs['source_fps'])
        (production/'outputs').mkdir(exist_ok=True)
        with preview_recovery.launch(store,project_id,job,production,inputs) as fd:
            if fd is None:return
            # Keep the runner alive across a service restart. It holds the lease
            # through edit.py and persists the receipt before releasing it.
            subprocess.run([python_binary(),'-I','-B',str(Path(preview_runner.__file__).resolve()),
                            job_id,str(production),str(Path(project['path'])/'drafts'),str(script),str(fd),
                            *(['--decisions'] if decisions else ['--picks'] if picks else [])],
                           cwd=production,env=env,start_new_session=True,pass_fds=(fd,),
                           **({'input':decisions or json.dumps(picks).encode()} if decisions or picks else {'stdin':subprocess.DEVNULL}),
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    except FileExistsError:
        # A concurrent invocation with the same ticket may already own the file.
        return
    except (OSError,ValueError,subprocess.SubprocessError) as exc:
        store.fail_running_preview(project_id,job_id,'本地预览启动失败：'+redact(exc,env)[-500:])
        return
    preview_recovery.reconcile_preview(store,project_id,job_id,completed_launch=True)


def publish_preview(store,project,job,production,output,inputs,proof):
    """Shared publication for first completion and verified post-restart completion."""
    project_id=project['id']
    job_id=job['id']
    actual=inputs['order']
    engine_inputs=inputs['engine']
    media_snapshot=inputs['media']
    manifest=json.loads(output.with_suffix('.json').read_text(encoding='utf-8'))
    if (manifest.get('preview') is not True or manifest.get('preview_job_id')!=job_id
            or manifest.get('output_sha256')!=proof['output_sha256']):
        raise ValueError('引擎输出或清单与本次剪辑任务不符')
    from . import source_edit
    source_edit.verify(inputs,manifest)
    clips=manifest.get('clips')
    if not isinstance(clips,list) or any(not isinstance(clip,dict) for clip in clips):
        raise ValueError('预览剪辑清单无效，需核对输出')
    manifest_order_matches=[clip.get('shot') for clip in clips]==actual
    issues=[]
    if not manifest_order_matches:issues.append('预览剪辑清单与看板镜头顺序不一致，不能作为当前预览')
    for clip in clips:
        if clip.get('issues'):
            issues.append(str(clip.get('shot')) + '：' + '、'.join(clip['issues']))
        if clip.get('review')=='uninspected':
            issues.append(str(clip.get('shot')) + '：动态和声音待检查')
    picks=inputs.get('take_picks',{})
    actual_takes={c.get('shot'):c.get('take') for c in clips}
    if any(actual_takes.get(name)!=take for name,take in picks.items()):
        raise ValueError('预览与选片不符，未发布')
    issues.extend(skipped_newer_take_issues(production,clips,picks))
    issues.extend(waiting_video_issues(project,clips,issues))
    issues.extend(failed_video_issues(project,clips,issues))
    issues.extend(preview_timeline_issues(project,manifest))
    review=store.video_review_integrity_snapshot(project_id)
    issues.extend(review[0])
    current={name:(production/name).read_bytes() for name in ('shots.json','tasks.json','project.json')}
    shots=json.loads(current['shots.json']).get('shots',[])
    config=json.loads(current['project.json'])
    takes=json.loads(current['tasks.json']).get('takes',[])
    engine_unchanged=(manifest_order_matches and inputs['review']==list(review)
        and {name:hashlib.sha256(content).hexdigest() for name,content in current.items()}==engine_inputs
        and media_snapshot==preview_media_snapshot(production,shots,takes,config))
    audio_issues=[]
    if engine_unchanged and config.get('audio_mode')=='native':
        audio_issues=preview_silent_dialogue_issues(output,shots,clips,environment(provider=False).get('FFMPEG_BIN','ffmpeg'))
        issues.extend(audio_issues)
    audio_fingerprint=hashlib.sha256(json.dumps([engine_inputs,media_snapshot,audio_issues],ensure_ascii=False,sort_keys=True).encode()).hexdigest() if audio_issues else None
    preview={'path':str(output.relative_to(Path(project['path']))),'script_id':job['script_id'],'issues':'；'.join(issues),
             'creative_version':config.get('creative_version',1),
             # Continuous takes share one edit pass. Keep the independent
             # silent screening only for projects that were built around it.
             'film_review':None if config.get('continuous_takes') == 1 else config.get('film_review'),
             'preview_job_id':job_id,'output_sha256':proof['output_sha256'],'manifest_sha256':proof['manifest_sha256']}
    store.finish_preview(project_id,job_id,preview=preview,engine_unchanged=engine_unchanged,
                         video_review_fingerprint=review[1],audio_issue_fingerprint=audio_fingerprint,
                         invalid_reason='' if manifest_order_matches else '预览剪辑清单与看板镜头顺序不一致，输出已留作历史')


def _retry_id(project, original, job, kind, body, spec, asset=None, previous_job=None):
    # The managed plan includes evidence of the actual prompt, provider and frame.
    fields = [project['id'], project['script_id'], project['video_model'], project['video_resolution'],
              original, previous_job, job['shot_id'], job['script_id'],
              job['segment_version'], kind, body, spec]
    if asset:
        fields.append(asset)
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def retry_plan(store, project_id, job_id):
    """Bind one source and target without constructing a full board or a synthetic failed job."""
    from .store import Conflict
    from .single_run import policy
    from .retake import target, previous_job, source
    from .video_policy import check_kind
    from .synchronize import sync_video
    if not sync_video(store,project_id):
        raise Conflict('视频设置正在同步，请稍后重新获取计划')
    path=store.path_for(project_id)
    with store.connect(path) as db:
        db.execute('BEGIN')
        if policy(db):
            raise Conflict('单次执行禁止重试视频')
        project=dict(db.execute('SELECT * FROM project').fetchone(),path=str(path))
        if project['legacy'] or project['paused'] or project['state']=='讨论':
            raise Conflict('项目暂停或尚未完成接入核对')
        intent,shot,segment=target(db,job_id)
        require_active(db,segment['id'])
        problem=store.storyboard_review_problem(db,path,project,segment)
        if problem:
            raise Conflict(problem)
        kind=intent['kind']
        check_kind(db,shot['id'],kind,intent['issue_key'])
        previous=previous_job(db,shot['id'])
        production=project_engine_dir(project)
        basis=source(db,path,production,shot,job_id) if kind=='video_retake' else None
    try:
        body, spec = _managed_plan(production, shot['engine_id'])
        plan_id = _retry_id(project,job_id,intent,kind,body,spec,basis,previous)
    except (OSError,ValueError,TypeError,KeyError,ArithmeticError,subprocess.TimeoutExpired) as exc:
        raise Conflict('无法核对视频规格，不能重试') from exc
    from .payment import check_shot_spec
    check_shot_spec(project,path,shot['engine_id'],spec)
    return {**intent,'plan_id':plan_id,'engine_id':shot['engine_id'],'asset':basis,'previous_job':previous,
            **spec,'spec':spec,'automatic':False}


def retry(store, project_id, job_id, request_key, *, expected_plan=None, source=None):
    existing=store.find_retry(project_id,job_id,request_key)
    if existing:return existing
    from .store import Conflict
    try:
        if not expected_plan:
            raise Conflict('缺少重试确认，请刷新后重新确认')
        plan=retry_plan(store,project_id,job_id)
        if expected_plan is not None and expected_plan != plan.get('plan_id'):
            raise Conflict('重试规格已变化，请刷新后重新确认')
    except Conflict:
        existing=store.find_retry(project_id,job_id,request_key)
        if existing:return existing
        raise
    plan['request_key']=request_key
    plan['retry_of']=job_id
    plan['confirmation_source']=source or 'board'
    return store.start_job(project_id,plan,require_version=True)
