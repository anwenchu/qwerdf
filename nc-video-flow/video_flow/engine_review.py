"""Record an actual Codex review through the engine's own versioned checks."""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
from pathlib import Path

from .creative_write import source
from .engine import ENGINE,engine_lock,project_engine_dir,python_binary
from .scoped_preflight import review_refs
from .store import Conflict


def _file_digest(file):
    if file.is_symlink():raise Conflict('引擎审查文件不能是符号链接')
    try:return hashlib.sha256(file.read_bytes()).hexdigest()
    except FileNotFoundError:return 'missing'


def _json_digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def apply(store,project_id,script_id,stage,note,request_key,report=None,segment_id=None,version=None,segment_script_id=None):
    if stage not in ('script','director','art','preflight'):raise ValueError('引擎审查阶段无效')
    if not isinstance(note,str) or not note.strip():raise ValueError('需要实际审查依据')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    if stage in ('script','director'):
        if not isinstance(report,dict) or report.get('stage')!=stage or report.get('verdict')!='pass' or report.get('reviewer')!='codex':
            raise ValueError('需要 Codex 对当前输入的真实通过审查报告')
    elif report is not None or not isinstance(segment_id,str) or type(version) is not int or not isinstance(segment_script_id,str):
        raise ValueError('美术及生成前审查需要当前段落和版本')
    request={'script_id':script_id,'stage':stage,'note':note.strip(),'report':report,'segment_id':segment_id,'version':version,'segment_script_id':segment_script_id}
    encoded=json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
    fingerprint=hashlib.sha256(encoded).hexdigest();eid='engine-review-'+hashlib.sha256(request_key.encode()).hexdigest()
    path=store.path_for(project_id);status=store.get(project_id)
    if status.get('source_conflict') or status.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(status)
    with engine_lock(root):
        with store.connect(path,True) as db:
            previous=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if not previous:
                for prior in db.execute("SELECT payload FROM events WHERE kind='engine_review' AND state='not_started'"):
                    if json.loads(prior['payload']).get('request_fingerprint')==fingerprint:
                        raise Conflict('相同引擎审查已明确未启动，请使用原请求 ID 重试')
            if previous:
                old=json.loads(previous['payload'])
                if old.get('request_fingerprint')!=fingerprint:raise Conflict('请求 ID 已用于其他审查')
                if previous['state']=='completed':return {'id':eid,'state':'completed'}
                if previous['state']=='rejected':raise ValueError('原审查证据已被拒收，未写入。修正并复审后请使用新的请求编号。')
                if previous['state']!='not_started':raise Conflict('引擎审查结果需先核对，不能重复写入')
                if old.get('launch_attempts',1)>=2:raise Conflict('引擎启动已重试一次，请先检查环境')
            actual,_,_,_=source(db,path,script_id)
            if actual!=root or store.pending_storyboard_write(db):raise Conflict('引擎输入变化或写入待核对')
            shots=None
            if stage in ('art','preflight'):
                segment=db.execute('SELECT * FROM segments WHERE id=?',(segment_id,)).fetchone()
                if not segment or segment['version']!=version or segment['script_id']!=segment_script_id or segment['stage'] not in ('首帧','视频'):
                    raise Conflict('段落版本或阶段已变化')
                frame_version=version if segment['stage']=='首帧' else version-1
                problem=store.completed_frame_review_problem(db,path,db.execute('SELECT * FROM project').fetchone(),segment,frame_version)
                if problem:raise Conflict('首帧审查凭据不完整：'+problem)
                shots=[r['engine_id'] for r in db.execute('SELECT engine_id FROM shots WHERE segment_id=? ORDER BY position,id',(segment_id,))]
                if not shots or any(not x for x in shots):raise Conflict('段落镜头尚未完整绑定')
            projection=review_refs(db,root) if stage in ('director','preflight') else {}
            payload={'request_fingerprint':fingerprint,'stage':stage,'script_id':script_id,'segment_id':segment_id,'version':version,'launch_attempts':1}
            if report:
                payload['result_binding'] = report.get('binding')
            if shots is not None:
                payload.update(segment_script_id=segment_script_id,shots=shots)
            before={name:_file_digest(root/name) for name in ('reviews.json','creative-reviews.json')}
            payload['review_files_before']=before
            payload['note_sha256']=hashlib.sha256(note.strip().encode()).hexdigest()
            # Keep recoverable evidence only when it contains no known secret;
            # a redacted note cannot be used to reconstruct the exact review.
            from .worker import redact,redaction_environment
            if redact(note.strip(),redaction_environment())==note.strip():payload['recovery_note']=note.strip()
            if report is not None:
                payload['report_sha256']=hashlib.sha256(json.dumps(report,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()
            if previous:
                if old.get('review_files_before') is not None and old['review_files_before']!=before:
                    raise Conflict('引擎审查文件已变化，需先核对原记录')
                old['launch_attempts']=old.get('launch_attempts',1)+1
                db.execute("UPDATE events SET state='pending',payload=?,error='',updated=datetime('now') WHERE id=?",(json.dumps(old,ensure_ascii=False),eid))
            else:
                store.event(db,'engine_review',payload,'pending',eid)
            store.touch(db)
        code="""import json,sys
from pathlib import Path
from common import read
from quality import assess
from review import record
root=Path(sys.argv[1]);request=json.load(sys.stdin);p=read(root/'project.json');data=read(root/'shots.json')
if request.get('projection'):
    from film_story import ReviewProject
    p=ReviewProject(p,request['projection'])
report=request.get('report')
if report is not None:
    if request['stage'] in ('script','director') and p.get('creative_version')==2:
        from audience import AudienceEvidenceError
        from quality import DirectionError
        try:
            assess(root,p,data,report)
        except (AudienceEvidenceError,DirectionError) as exc:
            tag='audience' if isinstance(exc,AudienceEvidenceError) else 'director'
            print(tag+': '+' '.join(str(exc).split())[:440],file=sys.stderr)
            sys.exit(42)
    else:
        assess(root,p,data,report)
record(root,p,data,request['stage'],'pass',request['note'],report.get('findings',[]) if report else [],'codex',request.get('shots'))
print('ok')
"""
        from .child_environment import environment as local_environment
        env=local_environment()
        env['PYTHONPATH']=str(ENGINE/'skills/nc-drama/scripts')
        command={'stage':stage,'note':note.strip(),'report':report,'shots':shots,'projection':projection}
        try:
            process=subprocess.Popen([python_binary(),'-c',code,str(root)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE,text=True,cwd=root,env=env)
        except OSError as exc:
            with store.connect(path,True) as db:
                row=db.execute('SELECT payload FROM events WHERE id=?',(eid,)).fetchone()
                exhausted=json.loads(row['payload']).get('launch_attempts',1)>=2
                detail='引擎启动已重试一次，请先检查环境' if exhausted else '引擎进程未启动；修复环境后可使用原请求重试'
                db.execute("UPDATE events SET state=?,error=?,updated=datetime('now') WHERE id=? AND state='pending'",('conflict' if exhausted else 'not_started',detail,eid));store.touch(db)
            raise Conflict(detail) from exc
        try:
            stdout,stderr=process.communicate(input=json.dumps(command,ensure_ascii=False),timeout=30)
        except subprocess.TimeoutExpired as exc:
            process.kill();process.communicate()
            raise Conflict('引擎审查结果不明，请先核对原记录') from exc
        except OSError as exc:
            process.kill();process.wait()
            raise Conflict('引擎审查结果不明，请先核对原记录') from exc
        result=subprocess.CompletedProcess(process.args,process.returncode,stdout,stderr)
        with store.connect(path,True) as db:
            if result.returncode:
                detail=(result.stderr.strip().splitlines() or ['引擎检查未通过'])[-1][:500]
                # Rejection inside assess() persisted nothing. Keep the failed
                # attempt for audit, without a permanent 'unknown write' alert.
                tag,_,why=detail.partition(': ')
                rejected=(result.returncode==42 and (stage,tag) in (('script','audience'),('director','director'))
                          and all(_file_digest(root/name)==digest for name,digest in before.items()))
                if rejected:
                    label={'audience':'观众证据','director':'导演排演'}[tag]
                    detail=label+'未通过，尚未写入审查。'+why
                db.execute("UPDATE events SET state=?,error=? WHERE id=?",
                           ('rejected' if rejected else 'conflict',detail,eid));store.touch(db)
            else:
                db.execute("UPDATE events SET state='completed' WHERE id=?",(eid,));store.touch(db)
        if result.returncode:
            if rejected:raise ValueError(detail+'。按实际情况修订并复审后，用新的请求编号提交。')
            raise Conflict('引擎审查未完成：'+detail+'；先核对原记录')
        return {'id':eid,'state':'completed'}


def recover(store, projects=None):
    """Confirm only fully persisted, input-bound reviews; never replay writes."""
    for project in (store.list() if projects is None else projects):
        if project.get('legacy'):continue
        path=Path(project['path'])
        try:
            if projects is None:
                with store.connect(path) as db:
                    if not db.execute("SELECT 1 FROM events WHERE kind='engine_review' AND state='pending'").fetchone():continue
            root=project_engine_dir(project)
            with engine_lock(root),store.connect(path,True) as db:
                rows=db.execute("SELECT id,payload FROM events WHERE kind='engine_review' AND state='pending'").fetchall()
                for row in rows:
                    try:
                        p=json.loads(row['payload']);stage=p['stage'];before=p['review_files_before']
                        if stage not in ('script','director','art','preflight') or not p.get('note_sha256'):continue
                        if source(db,path,p['script_id'])[0]!=root or store.pending_storyboard_write(db):continue
                        scoped=stage in ('art','preflight')
                        if scoped:
                            shots=p['shots'];segment=db.execute('SELECT * FROM segments WHERE id=?',(p['segment_id'],)).fetchone()
                            if not isinstance(shots,list) or not shots or not segment or segment['version']!=p['version'] or segment['script_id']!=p['segment_script_id'] or segment['stage'] not in ('首帧','视频'):continue
                            current=[r['engine_id'] for r in db.execute('SELECT engine_id FROM shots WHERE segment_id=? ORDER BY position,id',(p['segment_id'],))]
                            if current!=shots:continue
                            frame_version=p['version'] if segment['stage']=='首帧' else p['version']-1
                            if store.completed_frame_review_problem(db,path,db.execute('SELECT * FROM project').fetchone(),segment,frame_version):continue
                        elif not p.get('report_sha256'):continue
                        names=('reviews.json',) if scoped else ('creative-reviews.json','reviews.json')
                        files={name:root/name for name in names}
                        if any(f.is_symlink() for f in files.values()):continue
                        raw={name:f.read_bytes() for name,f in files.items()}
                        if (not scoped and hashlib.sha256(raw['creative-reviews.json']).hexdigest()!=before['creative-reviews.json']
                                and hashlib.sha256(raw['reviews.json']).hexdigest()==before['reviews.json']
                                and not p.get('record_repair_attempted') and isinstance(p.get('recovery_note'),str)
                                and hashlib.sha256(p['recovery_note'].encode()).hexdigest()==p['note_sha256']):
                            history=json.loads(raw['creative-reviews.json'])['history']
                            assessment=next((r for r in reversed(history) if r.get('stage')==stage),None)
                            if not isinstance(assessment,dict):continue
                            assessment={k:v for k,v in assessment.items() if k!='at'}
                            if _json_digest(assessment)!=p['report_sha256']:continue
                            # Commit the one-shot launch intent before starting a
                            # process: a crash must never cause blind replay.
                            p['record_repair_attempted']=True
                            db.execute("UPDATE events SET payload=?,error='审查补写已尝试，结果待核实；不会自动重复启动',updated=datetime('now') WHERE id=? AND state='pending'",(json.dumps(p,ensure_ascii=False),row['id']))
                            store.touch(db);db.commit();db.execute('BEGIN IMMEDIATE')
                            if source(db,path,p['script_id'])[0]!=root or any(f.is_symlink() or f.read_bytes()!=raw[name] for name,f in files.items()):continue
                            projection=review_refs(db,root) if stage=='director' else {}
                            code="from pathlib import Path;import json,sys;from common import read;from review import record;from quality import assessment_status;from film_story import ReviewProject;r=Path(sys.argv[1]);x=json.load(sys.stdin);p=ReviewProject(read(r/'project.json'),x['projection']);d=read(r/'shots.json');assert assessment_status(r,p,d,x['stage'])=='pass';record(r,p,d,x['stage'],'pass',x['note'],x['findings'],'codex')"
                            from .child_environment import environment as local_environment
                            env=local_environment()
                            env['PYTHONPATH']=str(ENGINE/'skills/nc-drama/scripts');env['PYTHONDONTWRITEBYTECODE']='1'
                            subprocess.run([python_binary(),'-c',code,str(root)],input=json.dumps({'stage':stage,'note':p['recovery_note'],'findings':assessment.get('findings',[]),'projection':projection},ensure_ascii=False),text=True,cwd=root,env=env,capture_output=True,timeout=30)
                            # Re-read and verify through the ordinary two-file
                            # recovery path on the next monitor pass.
                            continue
                        if any(hashlib.sha256(raw[name]).hexdigest()==before[name] for name in names):continue
                        reviews=json.loads(raw['reviews.json'])
                        if scoped:
                            review=reviews['scoped_stages'][stage+':'+','.join(shots)]
                            if review.get('stage')!=stage or review.get('shots')!=shots:continue
                            findings=[]
                        else:
                            history=json.loads(raw['creative-reviews.json'])['history']
                            report=next((r for r in reversed(history) if r.get('stage')==stage),None)
                            if not isinstance(report,dict):continue
                            report={k:v for k,v in report.items() if k!='at'}
                            if _json_digest(report)!=p['report_sha256']:continue
                            review=reviews['stages'][stage];findings=report.get('findings',[])
                        if review.get('status')!='pass' or review.get('reviewer')!='codex' or review.get('findings')!=findings:continue
                        if hashlib.sha256(review['note'].encode()).hexdigest()!=p['note_sha256']:continue
                        projection=review_refs(db,root) if stage=='director' else {}
                        code="from pathlib import Path;import json,sys;from common import read;from review import stage_status,scoped_status;r=Path(sys.argv[1]);p=read(r/'project.json');d=read(r/'shots.json');s=sys.argv[2];"
                        if projection:
                            code+="from film_story import ReviewProject;p=ReviewProject(p,json.load(sys.stdin));"
                        code+="assert (scoped_status(r,p,d,s,json.loads(sys.argv[3])) if len(sys.argv)>3 else stage_status(r,p,d,s))=='pass'"
                        from .child_environment import environment as local_environment
                        env=local_environment()
                        env['PYTHONPATH']=str(ENGINE/'skills/nc-drama/scripts');env['PYTHONDONTWRITEBYTECODE']='1'
                        command=[python_binary(),'-c',code,str(root),stage]
                        if scoped:command.append(json.dumps(shots))
                        result=subprocess.run(command,cwd=root,env=env,input=json.dumps(projection).encode() if projection else None,capture_output=True,timeout=20)
                        if result.returncode or any(f.is_symlink() or f.read_bytes()!=raw[name] for name,f in files.items()):continue
                        if source(db,path,p['script_id'])[0]!=root:continue
                        changed=db.execute("UPDATE events SET state='completed',error='',updated=datetime('now') WHERE id=? AND state='pending'",(row['id'],)).rowcount
                        if changed:
                            store.touch(db)
                            if store.has_segment_work(db):store.schedule_art_followup(db,project['id'],[],reason='引擎审查已恢复')
                    except (OSError,ValueError,TypeError,KeyError,StopIteration,AttributeError,subprocess.TimeoutExpired):continue
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):continue
