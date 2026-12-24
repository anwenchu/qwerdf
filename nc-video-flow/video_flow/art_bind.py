"""Version-fenced binding of an already inspected engine frame."""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from .engine import ENGINE, engine_lock, project_engine_dir, python_binary, write_atomic
from .store import Conflict, uid


def digest(data):return hashlib.sha256(data).hexdigest()


def _context(db,path,segment_id,shot_id,version,script_id,*,allow_paused=False,engine_asset_id=None,editing=False):
    project=db.execute('SELECT * FROM project').fetchone()
    segment=db.execute('SELECT * FROM segments WHERE id=?',(segment_id,)).fetchone()
    shot=db.execute('SELECT * FROM shots WHERE id=? AND segment_id=?',(shot_id,segment_id)).fetchone()
    if (project['paused'] and not allow_paused) or project['legacy'] or project['state']=='讨论':raise Conflict('项目已暂停或剧本尚在讨论')
    if not segment or segment['version']!=version or segment['script_id']!=script_id:raise Conflict('段落或剧本版本已变化')
    if not allow_paused:
        from .segment_control import require_active
        require_active(db, segment_id)
    if segment['stage']=='视频':
        from .frame_patch import require_target
        patch=require_target(db,path,segment_id,shot_id,version,script_id)
        if (editing or engine_asset_id is not None) and engine_asset_id!=patch['engine_asset_id']:
            raise Conflict('定向修复只能使用该镜原有的独占首帧定义')
        if editing and db.execute("""SELECT 1 FROM events WHERE kind='art_bind' AND state='completed'
                AND json_extract(payload,'$.frame_patch_id')=?""",(patch['id'],)).fetchone():
            raise Conflict('本次定向修复已绑定新首帧，不能再次替换')
        segment=dict(segment,frame_patch=patch)
    elif segment['stage']!='首帧':raise Conflict('段落不在首帧阶段')
    if not shot or not shot['engine_id']:raise Conflict('镜头尚未绑定引擎镜号')
    from .store import Store
    problem=Store.storyboard_review_problem(db,path,project,segment)
    if problem:raise Conflict(problem)
    if db.execute("SELECT 1 FROM events WHERE kind IN ('script_impact_pending','script_sync_pending') AND state='pending'").fetchone():raise Conflict('剧本影响或同步尚未核对')
    root=project_engine_dir({**dict(project),'path':str(path)})
    workflow=root/'workflow.json'
    try:hold=json.loads(workflow.read_text(encoding='utf-8')).get('hold') if workflow.is_file() else None
    except (OSError,ValueError,TypeError,AttributeError) as exc:raise Conflict('无法核对引擎停止状态') from exc
    if hold:raise Conflict('引擎停止标记仍生效')
    return project,segment,shot,root


def _check_selection(db, patch, plan_id, candidate):
    row=db.execute("""SELECT payload FROM events WHERE kind='art_frame_select' AND state='completed'
        AND json_extract(payload,'$.frame_patch_id')=? ORDER BY rowid DESC LIMIT 1""",(patch['id'],)).fetchone()
    expected=dict(shot_id=patch['shot_id'],engine_asset_id=patch['engine_asset_id'],plan_id=plan_id,
                  candidate_id=candidate['id'],asset_sha256=candidate['sha256'])
    saved=json.loads(row[0]) if row else {}
    if any(saved.get(k)!=v for k,v in expected.items()):
        raise Conflict('定向修复需要在本次任务内实际检查并选择的新候选')


def require_automatic_inputs(db,path,project,segment):
    if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1' and os.environ.get('VIDEO_FLOW_SIMULATION')!='1':
        from .store import Store
        Store.require_automatic_storyboard_inputs(db,path,project,segment)
        Store.require_downstream_shot_reviews(db,path,project,segment)


def _approved(root, asset_id, scope='frame'):
    """Run the engine's own reference/approval checks under the caller's lock."""
    code="""import json,sys
from pathlib import Path
from common import read
from art import approved_asset,item_for
root=Path(sys.argv[1]);aid=sys.argv[2];scope=sys.argv[3]
item=item_for(root,aid)
if (scope=='frame') != (item.get('kind')=='frame'): raise ValueError('美术资产类型与操作范围不一致')
print(json.dumps(approved_asset(root,read(root/'project.json'),aid),ensure_ascii=False))
"""
    from .child_environment import environment as local_environment
    env=local_environment()
    env['PYTHONPATH']=str(ENGINE/'skills/nc-drama/scripts')
    try:
        result=subprocess.run([python_binary(),'-c',code,str(root),asset_id,scope],cwd=root,env=env,
                              capture_output=True,text=True,timeout=20)
        if result.returncode:raise Conflict('首帧尚未通过实际检查，或参考图／文件已变化')
        candidate=json.loads(result.stdout)
    except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
        if isinstance(exc,Conflict):raise
        raise Conflict('无法核对首帧及其参考图') from exc
    return candidate


def _register(db,payload):
    if payload.get('frame_patch_id'):
        db.execute("""UPDATE assets SET state='historical' WHERE segment_id=? AND shot_id=?
            AND kind='image' AND script_id=? AND path=? AND state IN ('candidate','selected')
            AND id!=?""",(payload['segment_id'],payload['shot_id'],payload['script_id'],
                           payload['previous_asset_path'],payload['asset_record_id']))
    db.execute("""INSERT OR IGNORE INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,review,created,issues)
                  VALUES(?,?,?,'image',?,?,?,'candidate','uninspected',datetime('now'),'')""",
               (payload['asset_record_id'],payload['segment_id'],payload['shot_id'],payload['asset_path'],payload['script_id'],payload['version']))


def select_candidate(store,project_id,segment_id,shot_id,version,script_id,engine_asset_id,plan_id,candidate_id,expected,note,request_key):
    """Select a checked frame candidate using the segment's own version."""
    if type(version) is not int or not isinstance(script_id,str):raise ValueError('需要段落和剧本版本')
    for value in (engine_asset_id,candidate_id):
        if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',value):raise ValueError('美术资产或候选编号无效')
    if not isinstance(plan_id,str) or not re.fullmatch(r'art-plan-[0-9a-f]{64}',plan_id):raise ValueError('需要首帧计划 ID')
    if not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected):raise ValueError('需要美术资产文件 SHA256')
    if not isinstance(note,str) or not note.strip():raise ValueError('需要实际检查依据')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    request={'segment_id':segment_id,'shot_id':shot_id,'version':version,'script_id':script_id,'engine_asset_id':engine_asset_id,
             'plan_id':plan_id,'candidate_id':candidate_id,'expected':expected,'note':note.strip()}
    fingerprint=digest(json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode())
    eid='art-frame-select-'+digest(request_key.encode());path=store.path_for(project_id);state=store.get(project_id)
    if state.get('source_conflict') or state.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(state);file=root/'assets.json'
    with engine_lock(root):
        with store.connect(path,True) as db:
            old=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if old:
                saved=json.loads(old['payload'])
                if saved.get('fingerprint')!=fingerprint:raise Conflict('请求 ID 已用于其他首帧选择')
                if old['state']=='completed':return {'id':eid,'state':'completed','candidate_id':candidate_id}
                raise Conflict('首帧选择结果待核对')
            project,segment,_,actual=_context(db,path,segment_id,shot_id,version,script_id,engine_asset_id=engine_asset_id,editing=True)
            require_automatic_inputs(db,path,project,segment)
            if actual!=root or store.pending_storyboard_write(db):raise Conflict('引擎输入变化或写入待核对')
            if file.is_symlink():raise Conflict('美术资产文件不能是符号链接')
            raw=file.read_bytes()
            if digest(raw)!=expected:raise Conflict('美术资产文件已变化，请重新读取')
            library=json.loads(raw);items=[x for x in library['items'] if x.get('id')==engine_asset_id]
            if len(items)!=1 or items[0].get('kind')!='frame':raise Conflict('首帧资产不存在或类型无效')
            item=items[0];candidates=[c for c in item.get('candidates',[]) if c.get('id')==candidate_id]
            from .art_plan import _historical_candidate,_plan,validate as validate_plan,validate_frame_refs
            row=db.execute("SELECT payload FROM events WHERE kind='art_plan' AND state='recorded' AND id=?",(plan_id,)).fetchone()
            original=json.loads(row[0]) if row else {}
            if original.get('source_candidate_id'):
                checked=_historical_candidate(db,root,original,original['plan'],plan_id)
                if checked['id']!=candidate_id:raise Conflict('候选编号与复用计划不符')
                if not candidates and checked['source']=='reuse':
                    item['candidates'].append(checked)
                    candidates=[checked]
            if len(candidates)!=1:raise Conflict('首帧候选不存在或不唯一')
            candidate=candidates[0]
            plan=validate_plan(db,plan_id,segment_id,shot_id,version,script_id,engine_asset_id,candidate)
            current=_plan(root,engine_asset_id)
            if candidate.get('fingerprint')!=current['fingerprint']:raise Conflict('首帧计划输入已变化')
            validate_frame_refs(db,plan,current)
            ref=candidate.get('file')
            if not isinstance(ref,str) or not ref or ref.startswith('/') or '..' in ref.split('/'):raise Conflict('候选文件路径无效')
            image=(root/ref).resolve()
            if not image.is_relative_to(root.resolve()) or not image.is_file() or image.stat().st_size>25*1024*1024 or digest(image.read_bytes())!=candidate.get('sha256'):
                raise Conflict('首帧文件或摘要无效')
            if candidate.get('status') not in ('downloaded','approved'):raise Conflict('候选图片尚不可选择')
            candidate['status']='approved';candidate['review']=note.strip();item['selected']=candidate_id
            after=(json.dumps(library,ensure_ascii=False,indent=2)+'\n').encode()
            payload={**request,'fingerprint':fingerprint,'before_sha256':expected,'after_sha256':digest(after),'asset_sha256':candidate['sha256']}
            if segment['stage']=='视频':payload['frame_patch_id']=segment['frame_patch']['id']
            store.event(db,'art_frame_select',payload,'pending',eid);store.touch(db)
        with store.connect(path,True) as db:
            project,segment,_,_=_context(db,path,segment_id,shot_id,version,script_id,engine_asset_id=engine_asset_id,editing=True)
            require_automatic_inputs(db,path,project,segment)
            if file.is_symlink() or digest(file.read_bytes())!=expected or digest(image.read_bytes())!=payload['asset_sha256']:
                raise Conflict('选择前美术资产或图片已变化')
            validate_plan(db,plan_id,segment_id,shot_id,version,script_id,engine_asset_id,candidate)
            write_atomic(file,after.decode('utf-8'))
            db.execute("UPDATE events SET state='completed',updated=datetime('now') WHERE id=? AND state='pending'",(eid,));store.touch(db)
    return {'id':eid,'state':'completed','candidate_id':candidate_id}


def recover_selections(store, projects=None):
    """Reconcile an interrupted frame selection without rewriting assets."""
    for project in (store.list() if projects is None else projects):
        if project.get('legacy'):continue
        path=Path(project['path'])
        try:
            if projects is None:
                with store.connect(path) as db:
                    if not db.execute("SELECT 1 FROM events WHERE kind='art_frame_select' AND state='pending'").fetchone():continue
            root=project_engine_dir(project)
            with engine_lock(root),store.connect(path,True) as db:
                current_project=db.execute('SELECT paused,legacy,state FROM project').fetchone()
                if current_project['paused'] or current_project['legacy'] or current_project['state']=='讨论':continue
                for row in db.execute("SELECT id,payload FROM events WHERE kind='art_frame_select' AND state='pending'").fetchall():
                    try:
                        payload=json.loads(row['payload']);file=root/'assets.json'
                        if file.is_symlink():raise ValueError('invalid path')
                        actual=digest(file.read_bytes())
                        if actual==payload['after_sha256']:
                            p,segment,_,actual_root=_context(db,path,payload['segment_id'],payload['shot_id'],payload['version'],payload['script_id'],engine_asset_id=payload['engine_asset_id'],editing=True)
                            require_automatic_inputs(db,path,p,segment)
                            candidate=_approved(root,payload['engine_asset_id'])
                            from .art_plan import _plan,validate as validate_plan,validate_frame_refs
                            plan=validate_plan(db,payload['plan_id'],payload['segment_id'],payload['shot_id'],payload['version'],payload['script_id'],payload['engine_asset_id'],candidate)
                            current=_plan(root,payload['engine_asset_id'])
                            validate_frame_refs(db,plan,current)
                            if (actual_root!=root or candidate.get('id')!=payload['candidate_id'] or
                                candidate.get('sha256')!=payload['asset_sha256'] or candidate.get('review')!=payload['note'] or
                                current['fingerprint']!=candidate.get('fingerprint')):raise ValueError('candidate changed')
                            status='completed'
                        elif actual==payload['before_sha256']:status='aborted'
                        else:status='conflict'
                    except Conflict:continue
                    except (OSError,ValueError,TypeError,KeyError,AttributeError):status='conflict'
                    changed=db.execute("UPDATE events SET state=?,updated=datetime('now') WHERE id=? AND state='pending'",(status,row['id'])).rowcount
                    if changed:
                        store.touch(db)
                        if status=='completed' and store.has_segment_work(db):
                            store.schedule_art_followup(db,project['id'],[payload['segment_id']],reason='首帧选择已恢复')
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):continue


def bind(store,project_id,segment_id,shot_id,version,script_id,engine_asset_id,expected,request_key,plan_id):
    if type(version) is not int or not isinstance(script_id,str):raise ValueError('需要段落和剧本版本')
    if not isinstance(engine_asset_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',engine_asset_id):raise ValueError('首帧资产编号无效')
    if not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected):raise ValueError('需要源分镜 SHA256')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    if not isinstance(plan_id,str) or not re.fullmatch(r'art-plan-[0-9a-f]{64}',plan_id):raise ValueError('需要生成前计划或旧图复用记录 ID')
    request={'segment_id':segment_id,'shot_id':shot_id,'version':version,'script_id':script_id,'engine_asset_id':engine_asset_id,'expected':expected,'plan_id':plan_id}
    fingerprint=digest(json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode())
    eid='art-bind-'+digest(request_key.encode());path=store.path_for(project_id);status=store.get(project_id)
    if status.get('source_conflict') or status.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(status)
    with engine_lock(root):
        with store.connect(path,True) as db:
            event=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if event:
                payload=json.loads(event['payload'])
                if payload['fingerprint']!=fingerprint:raise Conflict('请求 ID 已用于不同的首帧绑定')
                if event['state']=='completed':return {'id':eid,'asset_id':payload['asset_record_id'],'state':'completed'}
                raise Conflict('首帧绑定结果待核对')
            project,segment,shot,actual_root=_context(db,path,segment_id,shot_id,version,script_id,engine_asset_id=engine_asset_id,editing=True)
            require_automatic_inputs(db,path,project,segment)
            if actual_root!=root:raise Conflict('引擎目录已变化')
            if store.pending_storyboard_write(db):raise Conflict('已有写入结果待核对')
            file=root/'shots.json'
            if file.is_symlink():raise Conflict('引擎分镜不能是符号链接')
            raw=file.read_bytes()
            if digest(raw)!=expected:raise Conflict('引擎分镜已变化，请重新读取')
            data=json.loads(raw);library=json.loads((root/'assets.json').read_text(encoding='utf-8'))
            matches=[x for x in data['shots'] if x.get('id')==shot['engine_id']]
            if len(matches)!=1:raise Conflict('引擎镜头不存在或重复')
            candidate=_approved(root,engine_asset_id)
            from .art_plan import _plan,validate as validate_plan,validate_frame_refs
            plan=validate_plan(db,plan_id,segment_id,shot_id,version,script_id,engine_asset_id,candidate)
            validate_frame_refs(db,plan,_plan(root,engine_asset_id))
            image=(root/candidate['file']).resolve()
            if not image.is_relative_to(root.resolve()) or not image.is_file() or digest(image.read_bytes())!=candidate['sha256']:
                raise Conflict('首帧文件或校验值无效')
            kinds={x['id']:x['kind'] for x in library['items']}
            item=matches[0];previous={k:item.get(k) for k in ('first_frame','frame_history','art_refs','selected_take')}
            asset_path=str(image.relative_to(path.resolve()))
            if segment['stage']=='视频':
                patch=segment['frame_patch']
                _check_selection(db,patch,plan_id,candidate)
                previous_path=str((root/item['first_frame']).resolve().relative_to(path.resolve()))
                if previous_path==asset_path:raise Conflict('定向修复不能重新绑定原图')
            existing=db.execute("""SELECT id FROM assets WHERE segment_id=? AND shot_id=? AND kind='image' AND path=?
                AND script_id=? AND segment_version=? AND state IN ('candidate','selected') ORDER BY rowid DESC LIMIT 1""",
                (segment_id,shot_id,asset_path,script_id,version)).fetchone()
            if existing and item.get('first_frame')==candidate['file'] and engine_asset_id in item.get('art_refs',[]):
                payload={**request,'fingerprint':fingerprint,'before_sha256':expected,'after_sha256':expected,
                         'asset_record_id':existing['id'],'asset_path':asset_path,'asset_sha256':candidate['sha256'],
                         'candidate_id':candidate['id'],'before':previous}
                store.event(db,'art_bind',payload,'completed',eid);store.touch(db)
                return {'id':eid,'asset_id':existing['id'],'state':'completed'}
            if item.get('first_frame') and item['first_frame']!=candidate['file']:
                item.setdefault('frame_history',[]).append(item['first_frame'])
            item['first_frame']=candidate['file']
            if segment['stage']!='视频':
                item['art_refs']=list(dict.fromkeys([aid for aid in item.get('art_refs',[]) if kinds.get(aid)!='frame']+[engine_asset_id]))
                item['selected_take']=None
            after=(json.dumps(data,ensure_ascii=False,indent=2)+'\n').encode()
            payload={**request,'fingerprint':fingerprint,'before_sha256':expected,'after_sha256':digest(after),
                     'asset_record_id':uid('a'),'asset_path':asset_path,
                     'asset_sha256':candidate['sha256'],'candidate_id':candidate['id'],'before':previous}
            if segment['stage']=='视频':
                payload.update(frame_patch_id=patch['id'],previous_asset_path=previous_path)
            store.event(db,'art_bind',payload,'pending',eid);store.touch(db)
        with store.connect(path,True) as db:
            project,segment,_,_=_context(db,path,segment_id,shot_id,version,script_id,engine_asset_id=engine_asset_id,editing=True)
            require_automatic_inputs(db,path,project,segment)
            from .art_plan import validate as validate_plan
            validate_plan(db,plan_id,segment_id,shot_id,version,script_id,engine_asset_id,candidate)
            if digest(file.read_bytes())!=expected or digest(image.read_bytes())!=payload['asset_sha256']:
                raise Conflict('绑定前分镜或首帧已变化')
            write_atomic(file,after.decode('utf-8'));_register(db,payload)
            db.execute("UPDATE events SET state='completed',updated=datetime('now') WHERE id=? AND state='pending'",(eid,))
            store.invalidate_passed_review(db,segment,'已绑定新首帧，需要重新审查',frame_shot_id=shot_id)
            store.invalidate_previews(db);store.touch(db)
    return {'id':eid,'asset_id':payload['asset_record_id'],'state':'completed'}
