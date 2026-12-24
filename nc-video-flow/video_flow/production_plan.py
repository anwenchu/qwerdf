"""Persist a Codex-authored production plan through the real engine."""
import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path

from .creative_write import source
from .engine import ENGINE,engine_lock,project_engine_dir,python_binary
from .production_script import manifest, verify
from .store import Conflict


def partial_scope(db, path, project):
    """Only a contiguous run of fully registered segments may use a shorter shot list."""
    from .parallel import enabled
    from .parallel_context import basis
    if not enabled(db):
        return None
    rows = db.execute("""SELECT s.id,s.paused,s.status,count(h.id) AS n FROM segments s
                         LEFT JOIN shots h ON s.id=h.segment_id GROUP BY s.id ORDER BY s.position""").fetchall()
    missing = [r for r in rows if not r['n']]
    if not missing:
        return None
    if any(not r['paused'] and r['status'] != 'blocked' for r in missing):
        raise Conflict('请先补齐所有活动段的真实分镜，再登记制作计划')
    indexes = [i for i, r in enumerate(rows) if r['n']]
    if not indexes or indexes[-1] - indexes[0] + 1 != len(indexes):
        raise Conflict('现有镜头未形成连续段组，不能跨过缺镜段伪造交接')
    shots = db.execute("""SELECT h.engine_id FROM shots h JOIN segments s ON s.id=h.segment_id
                          ORDER BY s.position,h.position,h.id""").fetchall()
    return {'basis': basis(db, path, project), 'deferred': [r['id'] for r in missing],
            'included': [rows[i]['id'] for i in indexes], 'shots': [r[0] for r in shots]}


def validate_coverage(db, path, project, config, scopes, board, *, preflight=False):
    """Final assembly keeps the full-board check. Preflight must match the actual registered scope."""
    from .api_timing import validate_board
    from .av_media import digest, read_json
    from .parallel import enabled
    partial = partial_scope(db, path, project)
    if partial and any('chapter' in s for s in scopes):
        raise Conflict('跨章角色与交接须全片核对，请先完整登记各章分镜')
    validate_board(db, project, config, scopes, board, deferred=partial['deferred'] if partial else ())
    parallel = enabled(db)
    if parallel:
        from .parallel_context import require_cast
        require_cast(db,board,config.get('characters',[]))
    if preflight:
        row = db.execute("""SELECT payload FROM events WHERE kind='production_plan' AND state='completed'
                            AND json_extract(payload,'$.script_id')=? ORDER BY rowid DESC LIMIT 1""",
                         (project['script_id'],)).fetchone()
        saved = json.loads(row[0]) if row else {}
        if parallel or saved.get('partial_scope'):
            root = project_engine_dir(dict(project, path=path))
            plan = read_json(root / 'workflow.json').get('plan')
            if (not plan or saved.get('partial_scope') != partial or digest(plan) != saved.get('plan_sha256')):
                raise Conflict('制作计划已变化或未登记，请按实际分镜重新统一计划与审查')
    return partial


def apply(store,project_id,script_id,plan,expected_board_sha256,request_key):
    if not isinstance(plan,dict) or not plan:raise ValueError('需要实际制作计划')
    if not isinstance(expected_board_sha256,str) or len(expected_board_sha256)!=64:raise ValueError('需要当前分镜 SHA256')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    request={'script_id':script_id,'plan':plan,'expected_board_sha256':expected_board_sha256}
    fingerprint=hashlib.sha256(json.dumps(request,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()).hexdigest()
    eid='production-plan-'+hashlib.sha256(request_key.encode()).hexdigest();path=store.path_for(project_id)
    status=store.get(project_id)
    if status.get('source_conflict') or status.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(status)
    with engine_lock(root):
        with store.connect(path,True) as db:
            previous=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if not previous:
                for prior in db.execute("SELECT payload FROM events WHERE kind='production_plan' AND state='not_started'"):
                    if json.loads(prior['payload']).get('request_fingerprint')==fingerprint:
                        raise Conflict('相同制作计划已明确未启动，请使用原请求 ID 重试')
            if previous:
                old=json.loads(previous['payload'])
                if old.get('request_fingerprint')!=fingerprint:raise Conflict('请求 ID 已用于其他制作计划')
                if previous['state']=='completed':return {'id':eid,'state':'completed'}
                if previous['state']!='not_started':raise Conflict('制作计划结果需先核对，不能重复写入')
                if old.get('launch_attempts',1)>=2:raise Conflict('引擎启动已重试一次，请先检查环境')
            actual,_,_,config=source(db,path,script_id)
            if actual!=root or store.pending_storyboard_write(db):raise Conflict('引擎输入变化或写入待核对')
            board=root/'shots.json'
            if board.is_symlink() or hashlib.sha256(board.read_bytes()).hexdigest()!=expected_board_sha256:
                raise Conflict('分镜已变化，需重新核对制作计划')
            project=db.execute('SELECT * FROM project').fetchone()
            coverage={}
            if project['script_id']:
                _,mapping=verify(db,root,script_id)
                coverage={'source_sha256':mapping['source_sha256'],'script_sha256':mapping['sha256'],
                          'manifest':manifest(db,project,mapping)}
                if project['api_seconds']:
                    partial = validate_coverage(db, path, project, config, coverage['manifest'], json.loads(board.read_bytes()))
                    if partial:
                        coverage['partial_scope'] = partial
                if mapping.get('chapters'):
                    from .chapters import shared_cast
                    coverage['shared_cast'] = shared_cast(db,coverage['manifest'],config,
                                                          json.loads(board.read_bytes()),plan)
            workflow=root/'workflow.json'
            if workflow.is_symlink():raise Conflict('制作计划文件不能是符号链接')
            try:workflow_before=hashlib.sha256(workflow.read_bytes()).hexdigest()
            except FileNotFoundError:workflow_before='missing'
            if previous:
                if (old.get('partial_scope') != coverage.get('partial_scope')
                        or any(old.get(key)!=value for key,value in coverage.items())):
                    raise Conflict('制作计划的原文、段落或节拍归属已变化，请重新核对')
                if old.get('workflow_before_sha256')!=workflow_before:
                    raise Conflict('引擎制作计划已变化，需重新核对后再处理')
                old['launch_attempts']=old.get('launch_attempts',1)+1
                db.execute("UPDATE events SET state='pending',payload=?,error='',updated=datetime('now') WHERE id=?",(json.dumps(old,ensure_ascii=False),eid))
            else:
                store.event(db,'production_plan',{'request_fingerprint':fingerprint,'script_id':script_id,
                            **coverage,
                            'expected_board_sha256':expected_board_sha256,'launch_attempts':1,
                            'workflow_before_sha256':workflow_before,
                            'plan_sha256':hashlib.sha256(json.dumps(plan,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()).hexdigest()},'pending',eid)
            store.touch(db)
        code='''import json,sys\nfrom pathlib import Path\nfrom common import read\nfrom workflow import configure\nroot=Path(sys.argv[1]);p=read(root/'project.json');data=read(root/'shots.json');plan=json.load(sys.stdin)\nconfigure(root,p,data,plan)\nprint('ok')\n'''
        from .child_environment import environment as local_environment
        env=local_environment()
        env['PYTHONPATH']=str(ENGINE/'skills/nc-drama/scripts')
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
            stdout,stderr=process.communicate(input=json.dumps(plan,ensure_ascii=False),timeout=30)
        except subprocess.TimeoutExpired as exc:
            process.kill();process.communicate()
            raise Conflict('制作计划结果不明，请先核对原记录') from exc
        except OSError as exc:
            process.kill();process.wait()
            raise Conflict('制作计划结果不明，请先核对原记录') from exc
        result=subprocess.CompletedProcess(process.args,process.returncode,stdout,stderr)
        with store.connect(path,True) as db:
            detail = (result.stderr.strip().splitlines() or ['引擎检查未通过'])[-1][:500] if result.returncode else ''
            if not detail and coverage.get('partial_scope'):
                try:
                    current = db.execute('SELECT * FROM project').fetchone()
                    if (current['paused'] or current['script_id'] != script_id
                            or partial_scope(db, path, current) != coverage['partial_scope']
                            or board.is_symlink() or hashlib.sha256(board.read_bytes()).hexdigest() != expected_board_sha256):
                        detail = '登记期间段落范围或分镜已变化'
                except (Conflict, OSError) as exc:
                    detail = str(exc)
            if detail:
                db.execute("UPDATE events SET state='conflict',error=? WHERE id=?",(detail,eid));store.touch(db)
            else:
                db.execute("UPDATE events SET state='completed' WHERE id=?",(eid,));store.touch(db)
        if detail:raise Conflict('制作计划未完成：'+detail+'；先核对原记录')
        return {'id':eid,'state':'completed'}


def recover(store, projects=None):
    """Reconcile only a positively verified engine plan; never replay writes."""
    for project in (store.list() if projects is None else projects):
        if project.get('legacy'):continue
        path=Path(project['path'])
        try:
            if projects is None:
                with store.connect(path) as db:
                    if not db.execute("SELECT 1 FROM events WHERE kind='production_plan' AND state='pending'").fetchone():continue
            root=project_engine_dir(project)
            with engine_lock(root),store.connect(path,True) as db:
                rows=db.execute("SELECT id,payload FROM events WHERE kind='production_plan' AND state='pending'").fetchall()
                for row in rows:
                    try:
                        payload=json.loads(row['payload']);expected=payload['plan_sha256'];before=payload['workflow_before_sha256']
                        if not isinstance(expected,str) or len(expected)!=64 or not isinstance(before,str):continue
                        actual,_,_,_=source(db,path,payload['script_id'])
                        if actual!=root or store.pending_storyboard_write(db):continue
                        board=root/'shots.json';workflow=root/'workflow.json'
                        if board.is_symlink() or workflow.is_symlink():continue
                        if hashlib.sha256(board.read_bytes()).hexdigest()!=payload['expected_board_sha256']:continue
                        raw=workflow.read_bytes()
                        if hashlib.sha256(raw).hexdigest()==before:continue
                        state=json.loads(raw);plan=state['plan']
                        digest=hashlib.sha256(json.dumps(plan,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()).hexdigest()
                        if digest!=expected:continue
                        code="from pathlib import Path;import sys;from common import read;from workflow import ready;r=Path(sys.argv[1]);ready(r,read(r/'project.json'),read(r/'shots.json'))"
                        from .child_environment import environment as local_environment
                        env=local_environment()
                        env['PYTHONPATH']=str(ENGINE/'skills/nc-drama/scripts');env['PYTHONDONTWRITEBYTECODE']='1'
                        result=subprocess.run([python_binary(),'-c',code,str(root)],cwd=root,env=env,capture_output=True,timeout=20)
                        if result.returncode:continue
                        if workflow.is_symlink() or board.is_symlink() or workflow.read_bytes()!=raw:continue
                        if hashlib.sha256(board.read_bytes()).hexdigest()!=payload['expected_board_sha256']:continue
                        if source(db,path,payload['script_id'])[0]!=root:continue
                        if payload.get('partial_scope'):
                            current = db.execute('SELECT * FROM project').fetchone()
                            if partial_scope(db, path, current) != payload['partial_scope']:
                                continue
                        changed=db.execute("UPDATE events SET state='completed',error='',updated=datetime('now') WHERE id=? AND state='pending'",(row['id'],)).rowcount
                        if changed:
                            store.touch(db)
                            if store.has_segment_work(db):
                                store.schedule_art_followup(db,project['id'],[],reason='制作计划已恢复')
                    except (OSError,ValueError,TypeError,KeyError,subprocess.TimeoutExpired):continue
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):continue
