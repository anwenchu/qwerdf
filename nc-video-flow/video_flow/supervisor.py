"""Detached Codex supervisor: keep a redacted log and a durable exit receipt."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from video_flow.worker import redact, redaction_environment


def _chapter_runtime(root, project_id):
    """The detached supervisor has no Store. Read only this project's current choice."""
    from contextlib import closing
    import sqlite3
    from video_flow.codex_runtime import settings
    from video_flow.store import DB_NAME

    path = root / DB_NAME
    if root.is_symlink() or path.is_symlink():
        raise ValueError('项目或数据库不能是符号链接')
    try:
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute('SELECT * FROM project WHERE id=?', (project_id,)).fetchone()
    except sqlite3.Error as exc:
        raise ValueError('无法读取章节制作模型') from exc
    if row is None:
        raise ValueError('章节制作项目已变化')
    return settings(model=row['codex_model'], effort=dict(row).get('codex_effort'),
                    speed=dict(row).get('codex_speed','standard'))


def main():
    if len(sys.argv)!=3:
        raise SystemExit('usage: supervisor JOB_ID SPEC')
    job_id, spec_path = sys.argv[1], Path(sys.argv[2])
    spec=json.loads(spec_path.read_text(encoding='utf-8'))
    if spec['job_id'] != job_id:
        raise SystemExit('job mismatch')
    log_path=spec_path.with_name('codex-'+job_id+'.jsonl')
    receipt=spec_path.with_name('codex-'+job_id+'.result.json')
    code=None
    error=''
    started=False
    sensitive=redaction_environment()
    from video_flow.child_environment import environment
    child_env=environment(codex=True)
    result=None
    turns=[]
    try:
        from video_flow.visual_attachments import validate_launch
        validate_launch(spec)
        with log_path.open('a',encoding='utf-8') as output:
            if spec.get('chapters') and not spec.get('visual_attachment_manifest'):
                from video_flow.chapter_direction import advise
                from video_flow.codex_runtime import model_flags

                # Each chapter reader starts its own CLI turn. Later waves and the
                # main writer can launch long after the initial job was recorded.
                # A pre-upgrade worker can launch this supervisor before its DB migration.
                project_id = os.environ['VIDEO_FLOW_PROJECT_ID'] if spec.get('live_chapter_models') else None

                def runtime_for(chapter):
                    current = _chapter_runtime(spec_path.parent.parent, project_id)
                    turns.append(dict(chapter=chapter, **current))
                    return current

                def progress(message):
                    event = dict(type='item.completed', source='chapter_direction',
                                 item=dict(type='agent_message', text=message))
                    output.write(json.dumps(event, ensure_ascii=False)+'\n')
                    output.flush()

                advice = advise(spec['command'][0], spec['chapters'], shared=spec.get('chapter_shared', ''),
                                runtime=spec.get('contract'), runtime_for=runtime_for if project_id else None,
                                progress=progress)
                spec['prompt'] = advice + spec['prompt']
                if project_id:
                    command = spec['command']
                    start = command.index('--model')
                    old = model_flags(spec['contract'])
                    if command[start:start+len(old)] != old:
                        raise ValueError('章节主任务的模型配置与启动记录不一致')
                    command[start:start+len(old)] = model_flags(runtime_for(None))
            process=subprocess.Popen(spec['command'],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT,text=True,bufsize=1,cwd=spec['cwd'],env=child_env)
            started=True
            if spec.get('visual_attachment_manifest'):
                from video_flow.visual_attachments import manifest_digest
                evidence=spec_path.with_name('codex-'+job_id+'.attachments.json')
                fd,tmp=tempfile.mkstemp(prefix='.codex-attachments-',dir=evidence.parent)
                try:
                    os.fchmod(fd,0o600)
                    with os.fdopen(fd,'w',encoding='utf-8') as out:
                        json.dump({'job_id':job_id,'manifest_sha256':manifest_digest(spec['visual_attachment_manifest'])},out)
                        out.flush();os.fsync(out.fileno())
                    os.replace(tmp,evidence)
                except OSError:
                    process.stdin.close();process.terminate()
                    try:code=process.wait(timeout=5)
                    except subprocess.TimeoutExpired:process.kill();code=process.wait()
                    raise
                finally:
                    if os.path.exists(tmp):os.unlink(tmp)
            process.stdin.write(spec['prompt']);process.stdin.close()
            for line in process.stdout:
                output.write(redact(line,sensitive));output.flush()
            process.stdout.close();code=process.wait()
            if code==0 and spec.get('contract'):
                from video_flow.codex_runtime import valid_result
                final=spec_path.with_name('codex-'+job_id+'.final.json')
                with os.fdopen(os.open(final,os.O_RDONLY|os.O_NOFOLLOW),'rb') as stream:
                    raw=stream.read(65537)
                if len(raw)>65536:raise ValueError('任务回执过大')
                candidate=json.loads(raw)
                if not valid_result(candidate):raise ValueError('任务回执格式无效')
                candidate['reason']=redact(candidate['reason'],sensitive)
                candidate['stage']=redact(candidate['stage'],sensitive)
                result=candidate
    except BaseException as exc:
        error=redact(str(exc),sensitive)[-500:]
    finally:
        from video_flow.visual_attachments import cleanup
        for directory in spec.get('visual_attachment_dirs') or [spec.get('visual_attachment_dir')]:cleanup(directory)
        fd,tmp=tempfile.mkstemp(prefix='.codex-result-',dir=receipt.parent)
        try:
            os.fchmod(fd,0o600)
            with os.fdopen(fd,'w',encoding='utf-8') as out:
                data={'job_id':job_id,'exit_code':code,'started':started,'error':error,'result':result}
                if turns:data['requested_turns']=turns
                json.dump(data,out,ensure_ascii=False)
                out.flush();os.fsync(out.fileno())
            os.replace(tmp,receipt)
            if spec.get('contract'):
                spec_path.with_name('codex-'+job_id+'.final.json').unlink(missing_ok=True)
        finally:
            if os.path.exists(tmp):os.unlink(tmp)


if __name__=='__main__': main()
