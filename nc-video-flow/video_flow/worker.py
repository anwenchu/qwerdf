"""Starts a single Codex task for a claimed handoff, and records actual execution."""
from __future__ import annotations
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from . import compatibility

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CODEX = '/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex'


def _command_label(command, segments):
    """Summarize known CLI actions without exposing command arguments."""
    if not isinstance(command,str):return ''
    # The CLI's global project selector precedes the subcommand. Its value
    # may be quoted and contain spaces; inspect it only to find the action,
    # never include the path or other command arguments in progress text.
    argument=r'''(?:"[^"]*"|'[^']*'|[^\s;&|]+)'''
    selector=rf'(?:(?:--project-dir(?:\s+|=){argument}|--port(?:\s+|=)[0-9]+)\s+)*'
    match=re.search(r'(?:^|&&|\|\||;|\s-lc\s+[\'"])\s*(?:[\w./-]+/)?python[0-9.]*\s+(?:-B\s+)?-m\s+video_flow\.cli\s+'+selector+r'([a-z][a-z-]*)\b',command)
    labels={'status':'读取项目状态','progress':'核对当前进度','context':'读取段落和相邻交接','production-script':'核对制作稿与全片清单','paper-cut':'登记导演分镜与全片预剪','revision-context':'核对剧本版本','revise':'登记剧本修改',
            'creative':'更新创作设计','creative-settings':'更新人物与场景设定','production-plan':'登记制作计划',
            'segment':'登记段落','segment-script':'登记段落剧本','shot':'登记镜头','shots':'批量登记本段镜头','storyboard':'更新分镜','storyboard-snapshot':'读取分镜基准',
            'timeline':'调整段落时间与顺序','timeline-sync':'核对段落时间与顺序','shot-order':'调整镜头顺序',
            'art-plan':'规划首帧','art-ref-plan':'规划参考图','art-import':'导入图片候选',
            'art-select':'选择首帧候选','art-ref-select':'选择参考图候选','art-bind':'绑定首帧',
            'visual-observe':'发起首帧观察','visual-reference':'发起参考图观察','review':'登记审查',
            'engine-review':'登记引擎审查','advance':'推进段落阶段','job':'登记制作任务',
            'job-update':'更新任务状态','submit':'登记视频提交','retry':'请求视频重试',
            'resume-retry':'核对并恢复原重试计划','preview':'请求制作整片预览'}
    label=labels.get(match.group(1)) if match else None
    if not label:return ''
    ids=set(re.findall(r'(?<![a-z0-9])s[0-9a-f]{32}(?![a-z0-9])',command))
    matches=[s for s in segments if s.get('id') in ids and type(s.get('position')) is int]
    scope=('（段落 '+str(matches[0]['position']).zfill(2)+'）') if len(ids)==1 and len(matches)==1 else ''
    return label + scope


def command_progress(command, segments=()):
    return '正在'+(_command_label(command,segments) or '执行本地操作')+'；详情见 Codex 运行日志'


def _command_result(item, segments):
    label = _command_label(item.get('command'), segments)
    code = item.get('exit_code')
    if type(code) is int and code != 0:
        return (label or '本地操作') + f'失败（退出码 {code}），等待 Codex 处理'
    if label and type(code) is int:
        return '上一步已执行 · ' + label
    return '本地操作已结束；等待 Codex 继续'


def live_engine_lock(project):
    """Only classify a lock as actively held when its recorded PID is live."""
    try:
        from .engine import project_engine_dir
        lock=project_engine_dir(project)/'.operation.lock'
        if lock.is_symlink():return False
        with lock.open(encoding='ascii') as source:owner=source.read(33).strip()
        if not owner.isdecimal() or not 0<int(owner)<=2**31-1:return False
        os.kill(int(owner),0)
        return True
    except (OSError,ValueError,UnicodeError):return False


def redact(text, environment=None):
    result = str(text)
    for name, value in (environment or os.environ).items():
        if any(x in name.upper() for x in ('SECRET', 'TOKEN', 'API_KEY', 'WEBHOOK_KEY','WEBHOOK_URL')) and value and len(value) >= 8:
            result = result.replace(value, '[已隐藏]')
            result = result.replace(json.dumps(value,ensure_ascii=True)[1:-1], '[已隐藏]')
    result = re.sub(r'(?i)(authorization\s*[:=]\s*bearer\s+)[^\s\"\']+', r'\1[已隐藏]', result)
    result = re.sub(r'\b(?:sk-|xai-)[A-Za-z0-9_-]{12,}', '[已隐藏]', result)
    return result


def redaction_environment():
    """Load values only for supervisor redaction; never pass them to Codex."""
    values=dict(os.environ)
    if values.get('VIDEO_FLOW_SIMULATION')=='1':return values
    allowed={'XAI_API_KEY','ARK_API_KEY','VIDEO_FLOW_BOT_WEBHOOK_KEY','VIDEO_FLOW_BOT_WEBHOOK_URL'}
    config=ROOT/'.env'
    if config.is_file():
        try:
            for line in config.read_text(encoding='utf-8').splitlines():
                name,sep,value=line.strip().partition('=');name=name.strip()
                if sep and name in allowed and not values.get(name):values[name]=value.strip().strip('"\'')
        except OSError:
            pass
    return values


def _return_unstarted(store, project_id, job):
    """Return the original claim and wake any newly opened work in one transaction."""
    from .local_claim import claim_allowed
    from .scheduler import _origin, wake_open_work
    with store.connect(store.path_for(project_id), True) as db:
        if not store._return_unstarted_codex(db,job['id'],'启动前项目状态变化，未启动 Codex'):
            return
        p = db.execute('SELECT * FROM project').fetchone()
        if p['paused'] or p['script_id'] != job['script_id'] or claim_allowed(db,job):
            return
        wake_open_work(store,db,p,_origin(db,job))


def start(store, project_id, job_id):
    project = store.get(project_id)
    job = next(j for j in project['jobs'] if j['id'] == job_id)
    if job['state'] != 'queued':
        raise ValueError('Codex 任务已经启动或结束')
    if any(segment.get('paused') for segment in project.get('segments', [])):
        from .local_claim import claim_allowed
        with store.connect(store.path_for(project_id)) as db:
            allowed = claim_allowed(db, job)
        if not allowed:
            _return_unstarted(store, project_id, job)
            return
    if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION') != '1':
        if not store.return_unstarted_codex(project_id,job_id):
            store.update_job(project_id, job_id, 'failed', detail='自动制作已关闭；未启动 Codex')
        return
    codex = os.environ.get('VIDEO_FLOW_CODEX', DEFAULT_CODEX)
    if not Path(codex).is_file():
        store.update_job(project_id, job_id, 'failed', detail='找不到 Codex CLI，请检查本机安装')
        return
    engine = os.environ.get('VIDEO_FLOW_ENGINE', str(Path.home() / 'Downloads/github/AutoDrama-Lite'))
    capability = compatibility.status(engine)
    if not capability['compatible']:
        store.update_job(project_id, job_id, 'failed', detail=capability['reason'])
        return
    try:
        from .engine import prepare
        from .child_environment import environment as child_environment
        from .parallel_guard import isolated_worker
        if isolated_worker(store, project_id, job):
            from .engine import project_engine_dir
            production = project_engine_dir(project)
        else:
            production = prepare(project)
        child_env = child_environment(codex=True)
        child_env['PYTHONPATH']=str(ROOT)
        child_env['VIDEO_FLOW_PROJECT_PATH'] = project['path']
        child_env['VIDEO_FLOW_PROJECT_ID'] = project_id
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        if isinstance(exc, ValueError) and str(exc) == '短剧引擎正在执行操作，稍后重试':
            try:
                store.defer_codex_launch(project_id, job_id, '引擎正在执行其他操作，稍后自动重试',live_lock=live_engine_lock(project))
            except ValueError:
                store.update_job(project_id, job_id, 'failed', detail='引擎正在执行其他操作；交接状态已变化，请查看项目记录')
            return
        if isinstance(exc,ValueError) and str(exc)=='短剧引擎操作锁的进程无法找到，需核对中断写入和锁文件':
            store.update_job(project_id,job_id,'failed',detail='系统无法找到引擎操作锁的进程；需先核对中断写入和锁文件，未启动 Codex')
            return
        store.update_job(project_id, job_id, 'failed', detail='短剧项目准备失败：' + redact(exc))
        return
    from .task_context import prepare_task, VisualInputsChanged, VisualAttachmentUnavailable
    try:
        task = prepare_task(store, project, job, production, engine)
    except VisualInputsChanged:
        _return_unstarted(store, project_id, job)
        return
    except VisualAttachmentUnavailable:
        store.defer_codex_launch(project_id, job_id, '无法读取完整审查附图，未启动 Codex', limit=2)
        return
    _launch(store, project, job, engine, codex, child_env, task)


def _launch(store, project, job, engine, codex, child_env, task):
    project_id, job_id = project['id'], job['id']
    from .codex_runtime import flags, launch_paths, project_options, result_prompt, settings, SCHEMA
    drafts=Path(project['path'])/'drafts'
    spec=drafts/('codex-'+job_id+'.spec.json')
    result_file=drafts/('codex-'+job_id+'.final.json')
    run_policy=project.get('single_run')
    try:
        staging,paths=launch_paths(project['path'],engine,job_id,task.images)
        from .parallel_guard import isolate, isolated_worker
        if isolated_worker(store, project_id, job):
            isolate(project,job,paths,child_env)
        runtime=settings(**project_options(store, drafts.parent))
        if result_file.is_symlink() or result_file.exists():
            raise ValueError('已有制作回执，禁止重复启动')
    except (OSError,ValueError):
        task.cleanup()
        store.update_job(project_id,job_id,'failed',detail='模型配置、临时目录或回执文件不安全，未启动')
        return
    contract={'job_id':job_id,'script_id':job['script_id'],
              'run_id':run_policy['run_id'] if run_policy else job['script_id'],**runtime,
              'paused_segments':[s['id'] for s in project.get('segments',[]) if s.get('paused')]}
    prompt = task.prompt + result_prompt(contract,staging,run_policy,project)
    command=[codex,'exec','--json','--skip-git-repo-check',*flags(runtime,paths),
             '-C',str(staging),'--output-schema',str(SCHEMA),'--output-last-message',str(result_file)]
    if task.images:command+=['--image',*task.images]
    command+=['-']
    from .store import Conflict
    if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION') != '1':
        task.cleanup()
        if not store.return_unstarted_codex(project_id,job_id):
            store.update_job(project_id,job_id,'failed',detail='自动制作已关闭；未启动 Codex')
        return
    try:store.begin_codex_launch(project_id,job_id,contract=contract)
    except Conflict:
        task.cleanup()
        _return_unstarted(store,project_id,job)
        return
    try:
        fd=os.open(spec,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
        with os.fdopen(fd,'w',encoding='utf-8') as out:
            json.dump({'job_id':job_id,'command':command,'cwd':str(staging),'prompt':prompt,'contract':contract,
                       'visual_attachment_dir':task.directories[0] if task.directories else None,
                       'visual_attachment_dirs':task.directories,
                       'chapters':task.chapters,'chapter_shared':task.chapter_shared,
                       'live_chapter_models':bool(task.chapters),
                       'requires_review_images':task.requires_review_images,
                       'visual_attachment_manifest':task.manifest},out,ensure_ascii=False)
            out.flush();os.fsync(out.fileno())
        if task.chapters:
            # Only the supervisor needs these defaults when it starts later waves.
            # Its child_environment allowlist strips them from the actual CLI.
            for key in ('VIDEO_FLOW_CODEX_MODEL', 'VIDEO_FLOW_CODEX_EFFORT', 'VIDEO_FLOW_CODEX_VISION_EFFORT'):
                if key in os.environ:
                    child_env[key] = os.environ[key]
        process = subprocess.Popen([sys.executable,'-B','-m','video_flow.supervisor',job_id,str(spec)],
                                   stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                   start_new_session=True,env=child_env,cwd=ROOT)
    except FileExistsError:
        task.cleanup()
        store.update_job(project_id,job_id,'unknown',detail='已存在该任务启动记录，需核对进程；不会重复启动')
        return
    except OSError as exc:
        task.cleanup()
        store.update_job(project_id,job_id,'failed',detail='Codex 启动失败：'+redact(exc))
        return
    # If recording the supervisor fails, let start_claimed mark an unverified
    # launch as unknown. The child may still write its durable receipt.
    store.attach_codex_supervisor(project_id,job_id,process.pid)

    def reap():
        # Only the shared supervisor monitor polls. A waiting parent reaps its
        # own child immediately and checks the durable receipt once on exit.
        try:
            process.wait()
            reconcile(store,project_id,job_id)
        except (OSError,ValueError,sqlite3.Error):
            pass  # The durable receipt remains available to the monitor.

    threading.Thread(target=reap,daemon=True,name='codex-'+job_id).start()


def _stream_disconnected(drafts, job_id, receipt):
    """A retry warning or model text is not a failed turn. Require the terminal CLI event."""
    if (receipt.get('started') is not True or receipt['exit_code']<=0
            or receipt.get('result') is not None or receipt.get('error')):
        return False
    try:
        with os.fdopen(os.open(drafts/('codex-'+job_id+'.jsonl'),os.O_RDONLY|os.O_NOFOLLOW),'rb') as stream:
            size=os.fstat(stream.fileno()).st_size
            stream.seek(max(0,size-65536))
            terminal=json.loads(stream.read(65536).splitlines()[-1])
        message=terminal.get('error',{}).get('message')
        return (terminal.get('type')=='turn.failed' and isinstance(message,str)
                and message.lower().startswith('stream disconnected before completion'))
    except (OSError,ValueError,IndexError,AttributeError,RecursionError):
        return False


def reconcile(store, project_id, job_id):
    """Read a durable receipt or verify the same supervisor; never start a process."""
    path=store.path_for(project_id)
    with store.connect(path) as db:
        job=db.execute("SELECT * FROM jobs WHERE id=? AND kind='codex'",(job_id,)).fetchone()
    if not job or job['state'] in ('completed','failed','cancelled'):
        store._observed_supervisors.pop(job_id,None)
        return True
    drafts=path/'drafts'
    if drafts.is_symlink() or drafts.resolve()!=drafts.absolute():return False
    receipt=drafts/('codex-'+job_id+'.result.json')
    if receipt.is_file() or receipt.is_symlink():
        try:
            with os.fdopen(os.open(receipt,os.O_RDONLY|os.O_NOFOLLOW),'rb') as stream:
                raw=stream.read(131073)
            if len(raw)>131072:raise ValueError('回执过大')
            data=json.loads(raw)
            if not isinstance(data,dict) or data.get('job_id')!=job_id:raise ValueError('Codex 回执不匹配')
        except (OSError,ValueError,RecursionError):
            store.update_job(project_id,job_id,'unknown',detail='Codex 回执损坏或与本次任务不符，待核实，禁止重复启动',
                             invalid_receipt=True)
            return True
        code=data.get('exit_code')
        if type(code) is int and ('started' not in data or data['started'] is True):
            recoverable=False
            detail=f'Codex 进程退出码 {code}；请查看项目记录和实际成果'
            if code!=0:
                from .single_run import policy
                with store.connect(path) as db:
                    recoverable=not policy(db) and job['state']!='unknown'
                if _stream_disconnected(drafts,job_id,data):
                    detail='Codex 网络连接中断，重连耗尽，本轮已退出'
                    if recoverable:recoverable='stream_disconnected'
            store._observed_supervisors.pop(job_id,None)
            store.update_job(project_id,job_id,'completed' if code==0 else 'failed',
                             detail=detail,
                             recoverable_exit=recoverable,
                             result=data.get('result'),process_exit=code)
        elif data.get('started') is False and code is None:
            # The supervisor positively recorded that no child was created.
            # Older receipts without this field remain unknown.
            store.update_job(project_id,job_id,'failed',detail='Codex 未能启动：'+redact(data.get('error') or '无法启动进程'))
        else:
            store.update_job(project_id,job_id,'unknown',detail='Codex 运行结果不明，请查看运行日志；不会重复启动',
                             invalid_receipt=True)
        return True
    pid=job['supervisor_pid']
    if not pid: return False
    log=drafts/('codex-'+job_id+'.jsonl')
    try:
        if log.is_symlink():return False
        info=log.stat()
        stamp=(info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
    except FileNotFoundError:
        stamp=None
    cache=store._observed_supervisors
    last=cache.get(job_id)
    if job['state']=='running' and last and last[:2]==(pid,stamp) and time.monotonic()-last[2]<5:
        return False
    try:
        proc=subprocess.run(['ps','-p',str(pid),'-o','command='],capture_output=True,text=True,timeout=3)
        live=proc.returncode==0 and 'video_flow.supervisor' in proc.stdout and job_id in proc.stdout
    except (OSError,subprocess.TimeoutExpired):
        return False  # An observation failure is not proof the process stopped.
    if not live:
        if job['state']!='unknown':store.update_job(project_id,job_id,'unknown',detail='Codex 进程无法核实且缺少结束回执；不会重复启动')
        return False
    detail='Codex 运行中，进程 '+str(pid)
    if stamp and log.is_file() and (not last or last[1]!=stamp or job['state']!='running'):
        with store.connect(path) as db:
            segments=[dict(r) for r in db.execute('SELECT id,position FROM segments')]
        with os.fdopen(os.open(log,os.O_RDONLY|os.O_NOFOLLOW),'rb') as stream:
            stream.seek(max(0,stamp[1]-65536))
            for line in stream.read().decode('utf-8',errors='replace').splitlines():
                try:
                    event=json.loads(line);item=event.get('item',{})
                    if event.get('type')=='thread.started':detail='Codex 会话 '+str(event.get('thread_id',''))
                    elif event.get('type')=='error' and 'stream disconnected' in str(event.get('message','')).lower():
                        count=re.search(r'(\d+/\d+)',event['message'])
                        detail='Codex 网络连接中断，正在重连'+('（'+count[1]+'）' if count else '')
                    elif event.get('type')=='item.started' and item.get('type')=='command_execution':detail=command_progress(item.get('command'),segments)
                    elif event.get('type')=='item.completed' and item.get('type')=='command_execution':
                        detail=_command_result(item,segments)
                    elif event.get('type')=='item.completed' and item.get('type')=='agent_message' and str(item.get('text','')).strip():detail=str(item['text']).strip()[-500:]
                except (ValueError,TypeError,AttributeError): pass
    elif stamp and last and last[1]==stamp:
        detail=job['detail']
    if job['state']!='running' or job['detail']!=detail:
        store.update_job(project_id,job_id,'running',detail=detail)
    if job['state']=='unknown':
        store.restore_live_codex_progress(project_id,job_id)
    if len(cache)>=256:
        cache.pop(next(iter(cache),None),None)
    cache[job_id]=(pid,stamp,time.monotonic())
    return False


def reconcile_job(store, project_id, job_id):
    """Re-read service-owned evidence. Callers cannot submit a verdict or a file."""
    from .store import Conflict
    path=store.path_for(project_id)
    def read():
        with store.connect(path) as db:
            row=db.execute("SELECT id,kind,state,detail FROM jobs WHERE id=?",(job_id,)).fetchone()
        if not row or row['kind'] not in ('codex','edit'):
            raise Conflict('仅可核对本项目的 Codex 或本地剪辑任务')
        return dict(row)
    job=read()
    if job['state'] in ('unknown','running'):
        if job['kind']=='codex':
            reconcile(store,project_id,job_id)
        elif job['state']=='unknown':
            from .preview_recovery import reconcile_preview
            reconcile_preview(store,project_id,job_id)
        job=read()
    job['detail']=redact(job['detail'],redaction_environment())
    if job['state']=='unknown':
        with store.connect(path) as db:
            exited=db.execute("SELECT 1 FROM events WHERE kind='codex_exit' AND id=? AND state='recorded'",
                              ('exit-'+job_id,)).fetchone()
        job['reason']=('已确认 Codex 进程退出，制作结果仍待核实。单次执行已结束，不会重复启动。'
                       if exited else '尚无可核验的退出证据或原进程仍在运行，保留任务，不重复启动。')
    return job


def recover_local_exits(store,project_id,*,on_restart=False):
    """Recover old unknown-result jobs and renderers without relaunching either."""
    with store.connect(store.path_for(project_id)) as db:
        jobs=db.execute("""SELECT id,kind FROM jobs WHERE state='unknown' AND (
            (kind='edit' AND EXISTS (SELECT 1 FROM events WHERE id='preview-launch-'||jobs.id))
            OR (kind='codex' AND (? OR EXISTS (SELECT 1 FROM events WHERE id='result-'||jobs.id AND state='unknown'))
                AND NOT EXISTS (SELECT 1 FROM events WHERE id='exit-'||jobs.id)))""",(int(on_restart),)).fetchall()
    for job in jobs:
        try:
            if job['kind']=='edit':
                from .preview_recovery import reconcile_preview
                reconcile_preview(store,project_id,job['id'])
            else:
                receipt=store.path_for(project_id)/'drafts'/('codex-'+job['id']+'.result.json')
                if receipt.is_file():reconcile(store,project_id,job['id'])
        except (OSError,ValueError,sqlite3.Error):
            continue


def monitor_supervisors(store, stop):
    while not stop.wait(2):
        try: projects=store.list()
        except (OSError,ValueError,sqlite3.Error): continue
        for project in projects:
            try:
                if project.get('legacy'): continue
                recover_local_exits(store,project['id'])
                with store.connect(Path(project['path'])) as db:
                    jobs=db.execute("""SELECT id FROM jobs WHERE kind='codex' AND state IN ('running','unknown')
                        AND NOT EXISTS(SELECT 1 FROM events WHERE id='result-'||jobs.id)""").fetchall()
                for job in jobs:
                    try:reconcile(store,project['id'],job['id'])
                    except (OSError,ValueError):pass
            except (OSError,ValueError,sqlite3.Error):
                continue


def start_claimed(store, project_id, job_id):
    """Recover from unexpected launcher errors without duplicating a started child."""
    try:
        start(store,project_id,job_id)
    except Exception:
        try:
            job=next((j for j in store.get(project_id)['jobs'] if j['id']==job_id and j['kind']=='codex'),None)
            if job and job['state']=='queued':
                store.defer_codex_launch(project_id,job_id,'Codex 启动前发生异常，稍后自动重试')
            elif job and job['state']=='running' and not job.get('supervisor_pid'):
                store.update_job(project_id,job_id,'unknown',detail='Codex 启动结果待核实；不会重复启动')
        except (OSError,ValueError,sqlite3.Error):
            # No proof of launch state: keep the original persisted task.
            pass


def claim_next_continuation(store,project_id,limit=8):
    """Skip only events that the store actually superseded; stop at a blocker."""
    for _ in range(limit):
        before=store.next_local_event_id(project_id)
        if before is None:return None
        claim=store.claim_rollback(project_id)
        if claim:return claim
        after=store.next_local_event_id(project_id)
        if after==before or after is None:return None
    return None


def _start_group(store, project_id, claim):
    # Launch supervisors in order, without waiting for their independent workers.
    # Keep at most one launcher per project. Each claim rereads the user's limit.
    for slot in range(6):
        start_claimed(store,project_id,claim['job_id'])
        if not claim.get('event_id','').startswith('parallel-'):
            return
        with store.connect(store.path_for(project_id)) as db:
            if not db.execute("SELECT 1 FROM jobs WHERE id=? AND state='running'",(claim['job_id'],)).fetchone():
                return
            if not db.execute("SELECT 1 FROM events WHERE id GLOB 'parallel-*' AND state='pending'").fetchone():
                return
        if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1' or slot == 5:
            return
        claim = store.claim_rollback(project_id)
        if not claim:return
        if claim.get('edit'):
            from .executor import start_preview_thread
            start_preview_thread(store,project_id,claim['edit'])
            return


def monitor_rollbacks(store, stop):
    active={};cursor=0;pool=ThreadPoolExecutor(max_workers=4,thread_name_prefix='codex-launch')
    try:
        while not stop.wait(5):
            active={pid:future for pid,future in active.items() if not future.done()}
            if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION') != '1' or not compatibility.status()['compatible']:continue
            if os.environ.get('VIDEO_FLOW_SIMULATION')=='1' and os.environ.get('VIDEO_FLOW_SIMULATION_ONE_SHOT')=='1':
                continue  # An isolated webhook acceptance test must never auto-launch a second Codex.
            try:projects=store.list()
            except Exception:continue
            if projects:
                cursor%=len(projects);ordered=projects[cursor:]+projects[:cursor];cursor=(cursor+4)%len(projects)
            else:ordered=[]
            for project in ordered:
                if len(active)>=4:break
                pid=project['id']
                if project.get('legacy') or project.get('paused') or pid in active:continue
                try:
                    claim=store.claim_waiting_handoff(pid) or claim_next_continuation(store,pid)
                    if claim and claim.get('edit'):
                        from .executor import start_preview_thread
                        start_preview_thread(store,pid,claim['edit'])
                    elif claim:
                        try:active[pid]=pool.submit(_start_group,store,pid,claim)
                        except RuntimeError:
                            store.defer_codex_launch(pid,claim['job_id'],'Codex 启动调度暂不可用，稍后自动重试')
                except Exception:
                    # Preserve persisted claims and continue considering other projects.
                    continue
    finally:pool.shutdown(wait=False)
