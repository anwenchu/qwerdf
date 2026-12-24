"""Detached local editor. Its only side effect beyond rendering is an atomic exit receipt."""
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile


def output_path(production, job_id):
    if not re.fullmatch(r'j[0-9a-f]{32}',job_id):
        raise ValueError('预览任务编号无效')
    directory=production/'outputs'
    if directory.resolve()!=directory or not directory.is_dir():
        raise ValueError('预览目录必须在引擎项目内')
    return directory/('preview-'+job_id+'.mp4')


def sha(path):
    if not path.is_file() or path.is_symlink() or not path.stat().st_size:
        raise ValueError('缺少本次剪辑输出或清单')
    digest=hashlib.sha256()
    with path.open('rb') as stream:
        for data in iter(lambda:stream.read(1024*1024),b''):
            digest.update(data)
    return digest.hexdigest()


def record_exit(job_id, production, drafts, code, detail=''):
    if drafts.resolve()!=drafts or not drafts.is_dir():
        raise ValueError('无法保存本地剪辑凭据')
    proof={'job_id':job_id,'exit_code':code,'detail':detail[-500:]}
    if code==0:
        try:
            output=output_path(production,job_id)
            proof.update(output_sha256=sha(output),manifest_sha256=sha(output.with_suffix('.json')))
        except (OSError,ValueError):
            proof['detail']='剪辑进程已退出，未找到有效输出或清单'
    fd,tmp=tempfile.mkstemp(dir=drafts,prefix='.edit-result-')
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as stream:
            json.dump(proof,stream,ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp,drafts/('edit-'+job_id+'.result.json'))
    finally:
        if os.path.exists(tmp):os.unlink(tmp)


def render_picks(editor, production, job_id):
    """Apply pins in memory. Unfilmed shots still use the usual preview placeholders."""
    sys.path.insert(0,str(Path(editor).parent))
    from common import load, lock
    from edit import render
    root = Path(production)
    picks = json.load(sys.stdin)
    with lock(root):
        _, project, data = load(root)
        for shot in data['shots']:
            if shot['id'] in picks:
                shot['selected_take'] = picks[shot['id']]
        render(root, project, data, preview=True, preview_job_id=job_id,
               preflight_shots=list(picks) if (project.get('auto_flow') or {}).get('authorized') else None)


def main():
    _,job_id,production,drafts,editor,descriptor,*options=sys.argv
    if options not in ([],['--decisions'],['--picks']):raise ValueError('剪辑参数无效')
    production,drafts=Path(production),Path(drafts)
    # Inherit the same locked descriptor through the editor. A service restart
    # must not release it while either the supervisor or editor still runs.
    fd=int(descriptor)
    os.fstat(fd)
    output=output_path(production,job_id)
    if any(os.path.lexists(p) for p in (output,output.with_suffix('.json'))):
        record_exit(job_id,production,drafts,1,'该任务输出已存在，未覆盖')
        return
    try:
        command = ([sys.executable,'-I','-B',__file__,'--render-picks',editor,str(production),job_id]
                   if options==['--picks'] else
                   [sys.executable,'-B',editor,str(production),'--preview','--preview-job-id',job_id,
                    *(['--decisions','-'] if options else [])])
        child=subprocess.Popen(command,
            cwd=production,stdin=None if options else subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            start_new_session=True,pass_fds=(fd,))
        try:
            child.wait(timeout=900)
        except subprocess.TimeoutExpired:
            try:os.killpg(child.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            child.wait()
            record_exit(job_id,production,drafts,child.returncode,'本地剪辑超时，进程已退出')
            return
        # Never copy arbitrary editor stderr (possibly including project data)
        # to the exit file. Surface a bounded, local failure classification.
        reason='本地编辑器未完成渲染' if child.returncode else ''
        record_exit(job_id,production,drafts,child.returncode,reason)
    except OSError:
        record_exit(job_id,production,drafts,1,'本地剪辑启动或收尾失败')


if __name__=='__main__':
    if sys.argv[1:2]==['--render-picks']:
        render_picks(*sys.argv[2:])
    else:
        main()
