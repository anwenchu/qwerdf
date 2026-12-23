"""Job-bound preview ownership and recovery. No launch or provider calls here."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import stat

from .engine import project_engine_dir
from .preview_runner import output_path, sha
from .store import Conflict, now


def _paths(path, job_id):
    drafts=path/'drafts'
    if drafts.resolve()!=drafts or not drafts.is_dir():
        raise Conflict('剪辑凭据目录无效')
    return drafts/('edit-'+job_id+'.lock'), drafts/('edit-'+job_id+'.result.json')


def _identity(fd):
    info=os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:
        raise Conflict('剪辑进程凭据文件无效')
    return [info.st_dev,info.st_ino]


@contextmanager
def launch(store,project_id,job,production,inputs):
    """Write the launch intent before any child, without holding SQLite during editing."""
    path=store.path_for(project_id)
    job_id=job['id']
    output=output_path(production,job_id)
    lock,receipt=_paths(path,job_id)
    if any(os.path.lexists(p) for p in (output,output.with_suffix('.json'),receipt)):
        raise Conflict('本次剪辑有同名文件，未覆盖')
    fd=os.open(lock,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        payload=dict(job_id=job_id,script_id=job['script_id'],lease=_identity(fd),
                     timeline_sha256=hashlib.sha256(job['input_snapshot'].encode()).hexdigest(),
                     output=str(output.relative_to(path)),inputs=inputs)
        with store.connect(path,True) as db:
            row=db.execute("""SELECT 1 FROM jobs j, project p WHERE j.id=? AND j.kind='edit'
                AND j.state='running' AND j.input_snapshot=? AND p.paused=0 AND p.state!='讨论'
                AND p.script_id=j.script_id""",(job_id,job['input_snapshot'])).fetchone()
            if not row:raise Conflict('剪辑任务已暂停或版本变化，未开始渲染')
            stale=store.is_provisional_edit(job) and (store.preview_overtaken(db,job)
                  or job['input_snapshot']!=store.timeline_snapshot(db))
            if stale:
                db.execute("UPDATE jobs SET state='cancelled',detail='已有新结果或时间轴变化，未渲染旧预览',updated=? WHERE id=?",
                           (now(),job_id))
            elif store.is_provisional_edit(job) and os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1':
                raise Conflict('自动制作已关闭，未开始渲染')
            changed=db.execute("""UPDATE events SET payload=?,state=?,updated=?
                WHERE id=? AND kind='preview_launch' AND state='preparing'""",
                (json.dumps(payload,ensure_ascii=False),'superseded' if stale else 'owned',now(),'preview-launch-'+job_id)).rowcount
            if not changed:raise Conflict('剪辑启动记录已变化，未重复启动')
            store.touch(db)
        yield None if stale else fd
    finally:
        # LOCK_UN would also drop the child's inherited lock after an interruption.
        os.close(fd)


def _read_exit(receipt,job_id,output):
    if receipt.is_symlink() or not receipt.is_file() or receipt.stat().st_size>8192:
        raise ValueError('原剪辑进程已结束，缺少可核验的退出凭据')
    proof=json.loads(receipt.read_text(encoding='utf-8'))
    if not isinstance(proof,dict) or proof.get('job_id')!=job_id or type(proof.get('exit_code')) is not int:
        raise ValueError('剪辑退出凭据与任务不符')
    if proof['exit_code']!=0:
        raise ValueError('本地剪辑已退出，退出码 '+str(proof['exit_code'])+'。'+str(proof.get('detail') or '')[:500])
    if (proof.get('output_sha256')!=sha(output)
            or proof.get('manifest_sha256')!=sha(output.with_suffix('.json'))):
        raise ValueError('本次剪辑的预览或清单摘要不匹配')
    return proof


def reconcile_preview(store,project_id,job_id,*,completed_launch=False):
    """An intact, unlocked inherited lease proves the original editor has stopped."""
    path=store.path_for(project_id)
    with store.connect(path) as db:
        job=db.execute("SELECT * FROM jobs WHERE id=? AND kind='edit'",(job_id,)).fetchone()
        launch_row=db.execute("SELECT * FROM events WHERE id=? AND kind='preview_launch'",
                              ('preview-launch-'+job_id,)).fetchone()
    eligible=('running','unknown') if completed_launch else ('unknown',)
    if not job or job['state'] not in eligible or not launch_row:return
    if launch_row['state']=='preparing' and job['state']=='unknown':
        # The service never committed the lease, so the editor could not run.
        store.update_job(project_id,job_id,'failed',detail='上次服务在取得剪辑凭据前中断，尚未开始渲染')
        return
    if launch_row['state']!='owned':return
    try:
        payload=json.loads(launch_row['payload'])
        lock,receipt=_paths(path,job_id)
        if (payload['job_id']!=job_id or payload['script_id']!=job['script_id']
                or payload['timeline_sha256']!=hashlib.sha256(job['input_snapshot'].encode()).hexdigest()):return
        fd=os.open(lock,os.O_NOFOLLOW|os.O_RDONLY|os.O_NONBLOCK)
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return
    try:
        try:
            if _identity(fd)!=payload['lease']:return
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except (OSError,KeyError,Conflict):return
        # Only one thread can inspect and publish this edit. Re-read the state
        # after locking to exclude a concurrent successful reconciliation.
        with store.connect(path,True) as db:
            current=db.execute("SELECT state FROM jobs WHERE id=?",(job_id,)).fetchone()
            if not current or current['state'] not in eligible:return
            if current['state']=='unknown':
                db.execute("UPDATE jobs SET state='running',detail='原剪辑进程已结束，正在核对输出',updated=? WHERE id=?",
                           (now(),job_id))
                store.touch(db)
        try:
            project=store.get(project_id)
            production=project_engine_dir(project)
            output=output_path(production,job_id)
            if str(output.relative_to(path))!=payload['output']:raise Conflict('剪辑输出路径变化')
            proof=_read_exit(receipt,job_id,output)
            from .executor import publish_preview
            publish_preview(store,project,job,production,output,payload['inputs'],proof)
        except (OSError,ValueError,TypeError,KeyError,AttributeError,RecursionError) as exc:
            store.update_job(project_id,job_id,'failed',detail='本地预览未完成：'+str(exc)[:500])
    finally:
        os.close(fd)
