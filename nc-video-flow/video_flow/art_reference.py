"""Versioned plans and acceptance for shared character/location references."""
import json
import re
import sqlite3
from pathlib import Path

from .art_bind import _approved, digest
from .art_plan import _plan
from .creative_write import source
from .engine import engine_lock, project_engine_dir, write_atomic
from .store import Conflict, uid


def validate_references(db,script_id,references):
    for ref in references:
        found=False;latest=None
        for row in db.execute("SELECT payload FROM events WHERE kind='art_reference' AND state='completed' ORDER BY rowid DESC"):
            p=json.loads(row['payload'])
            if latest is None and p.get('engine_asset_id')==ref.get('asset_id'):
                latest=p
            if (p.get('script_id'),p.get('engine_asset_id'),p.get('candidate_id'),p.get('asset_sha256')) == (script_id,ref.get('asset_id'),ref.get('candidate_id'),ref.get('sha256')):
                found=True
        if (not found or not latest or
            (latest.get('candidate_id'),latest.get('asset_sha256'))!=(ref.get('candidate_id'),ref.get('sha256'))):
            raise Conflict('共享参考图尚未在当前剧本版本中核对接纳，或当前选图与最近接纳记录不一致：'+str(ref.get('asset_id')))


def create_plan(store,project_id,script_id,asset_id,request_key,reuse=False,note=''):
    if not isinstance(script_id,str) or not script_id:raise ValueError('需要正式剧本 ID')
    if not isinstance(asset_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',asset_id):raise ValueError('参考图资产编号无效')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    if type(reuse) is not bool:raise ValueError('复用标记无效')
    if reuse and (not isinstance(note,str) or not note.strip()):raise ValueError('复用旧图需要记录实际检查证据')
    request={'script_id':script_id,'engine_asset_id':asset_id,'reuse':reuse,'note':note.strip() if isinstance(note,str) else ''}
    fingerprint=digest(json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode())
    eid='art-ref-plan-'+digest(request_key.encode());path=store.path_for(project_id);state=store.get(project_id)
    if state.get('source_conflict') or state.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    if state.get('script_id')!=script_id:raise Conflict('正式剧本版本已变化；原请求记录保留')
    root=project_engine_dir(state)
    with engine_lock(root):
        with store.connect(path,True) as db:
            row=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if row:
                old=json.loads(row['payload'])
                if old.get('request_fingerprint')!=fingerprint:raise Conflict('请求 ID 已用于不同参考图计划')
                if row['state']=='recorded':
                    actual_root,_,_,_=source(db,path,script_id)
                    if root!=actual_root:raise Conflict('引擎目录已变化')
                    if store.pending_storyboard_write(db):raise Conflict('已有写入结果待核对')
                    current=_plan(root,asset_id,'reference')
                    validate_references(db,script_id,current.get('references',[]))
                    original=old['plan']
                    if (current.get('fingerprint'),current.get('references'))!=(original.get('fingerprint'),original.get('references')):
                        raise Conflict('参考图计划的输入已变化，请重新检查并创建新计划')
                    if reuse:
                        candidate=_approved(root,asset_id,'reference')
                        if (candidate['id'],candidate['sha256'])!=(old.get('candidate_id'),old.get('candidate_sha256')):
                            raise Conflict('复用候选已变化，请重新检查并创建新计划')
                    from .art_plan import matching_candidates,uncertain_art_jobs
                    scope={k:request[k] for k in ('script_id','engine_asset_id')}
                    candidates=matching_candidates(db,root,asset_id,'art_ref_plan',scope,current.get('fingerprint'))
                    from .art_import import unresolved_isolated_import
                    if not reuse and not candidates and unresolved_isolated_import(db,'reference',script_id,asset_id):
                        raise Conflict('此参考图有导入冲突待核对，不能重复生成；其他工作可继续')
                    uncertain=uncertain_art_jobs(db,script_id)
                    return {'id':eid,**original,**({'existing_candidates':candidates} if candidates else {}),**({'uncertain_art_jobs':uncertain} if uncertain else {})}
                raise Conflict('参考图计划状态无效')
            actual_root,_,_,_=source(db,path,script_id)
            if root!=actual_root:raise Conflict('引擎目录已变化')
            if store.pending_storyboard_write(db):raise Conflict('已有写入结果待核对')
            plan=_plan(root,asset_id,'reference')
            if plan.get('kind') not in ('character','portrait','location','prop'):raise ValueError('不支持的共享参考图类型')
            validate_references(db,script_id,plan.get('references',[]))
            plan['mode']='reuse' if reuse else 'generate'
            payload={**request,'request_fingerprint':fingerprint,'plan':plan}
            if reuse:
                candidate=_approved(root,asset_id,'reference')
                payload['candidate_id']=candidate['id'];payload['candidate_sha256']=candidate['sha256']
                plan['candidate_id']=candidate['id'];plan['candidate_sha256']=candidate['sha256']
            store.event(db,'art_ref_plan',payload,'recorded',eid);store.touch(db)
            from .art_plan import matching_candidates,uncertain_art_jobs
            scope={k:request[k] for k in ('script_id','engine_asset_id')}
            candidates=matching_candidates(db,root,asset_id,'art_ref_plan',scope,plan.get('fingerprint'))
            from .art_import import unresolved_isolated_import
            if not reuse and not candidates and unresolved_isolated_import(db,'reference',script_id,asset_id):
                raise Conflict('此参考图有导入冲突待核对，不能重复生成；其他工作可继续')
            uncertain=uncertain_art_jobs(db,script_id)
            return {'id':eid,**plan,**({'existing_candidates':candidates} if candidates else {}),**({'uncertain_art_jobs':uncertain} if uncertain else {})}


def validate_plan(db,plan_id,script_id,asset_id,candidate):
    row=db.execute("SELECT payload FROM events WHERE id=? AND kind='art_ref_plan' AND state='recorded'",(plan_id,)).fetchone()
    if not row:raise Conflict('缺少可核对的参考图生成计划或复用记录')
    plan=json.loads(row['payload'])
    if plan.get('script_id')!=script_id or plan.get('engine_asset_id')!=asset_id:raise Conflict('参考图计划不属于当前剧本版本')
    if plan.get('reuse'):
        if not plan.get('note') or plan.get('candidate_id')!=candidate.get('id') or plan.get('candidate_sha256')!=candidate.get('sha256'):
            raise Conflict('参考图复用记录与当前候选不符')
    elif candidate.get('flow_plan_id')!=plan_id or candidate.get('fingerprint')!=plan.get('plan',{}).get('fingerprint'):
        raise Conflict('参考图候选缺少匹配的生成前计划')
    return plan


def select_candidate(store,project_id,script_id,asset_id,plan_id,candidate_id,expected,note,request_key):
    """Select a previously inspected reference candidate with a durable write intent."""
    if not isinstance(script_id,str) or not script_id:raise ValueError('需要正式剧本 ID')
    for value in (asset_id,candidate_id):
        if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',value):raise ValueError('美术资产或候选编号无效')
    if not isinstance(plan_id,str) or not re.fullmatch(r'art-ref-plan-[0-9a-f]{64}',plan_id):raise ValueError('需要参考图计划 ID')
    if not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected):raise ValueError('需要当前美术资产文件 SHA256')
    if not isinstance(note,str) or not note.strip():raise ValueError('需要实际检查依据')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    request={'script_id':script_id,'asset_id':asset_id,'plan_id':plan_id,'candidate_id':candidate_id,'expected':expected,'note':note.strip()}
    fingerprint=digest(json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode())
    eid='art-ref-select-'+digest(request_key.encode());path=store.path_for(project_id);state=store.get(project_id)
    if state.get('source_conflict') or state.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(state);file=root/'assets.json'
    with engine_lock(root):
        with store.connect(path,True) as db:
            old=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if old:
                saved=json.loads(old['payload'])
                if saved.get('fingerprint')!=fingerprint:raise Conflict('请求 ID 已用于其他候选选择')
                if old['state']=='completed':return {'id':eid,'state':'completed','candidate_id':candidate_id}
                raise Conflict('参考图选择结果待核对')
            actual,_,_,_=source(db,path,script_id)
            if actual!=root or store.pending_storyboard_write(db):raise Conflict('引擎输入变化或写入待核对')
            if file.is_symlink():raise Conflict('美术资产文件不能是符号链接')
            raw=file.read_bytes()
            if digest(raw)!=expected:raise Conflict('美术资产文件已变化，请重新读取')
            library=json.loads(raw);items=[x for x in library['items'] if x.get('id')==asset_id]
            if len(items)!=1 or items[0].get('kind') not in ('character','portrait','location','prop'):raise Conflict('参考资产不存在或类型无效')
            item=items[0];candidates=[c for c in item.get('candidates',[]) if c.get('id')==candidate_id]
            if len(candidates)!=1:raise Conflict('参考图候选不存在或不唯一')
            candidate=candidates[0];plan=validate_plan(db,plan_id,script_id,asset_id,candidate)
            current=_plan(root,asset_id,'reference')
            if current['fingerprint']!=plan['plan']['fingerprint'] or candidate.get('fingerprint')!=current['fingerprint']:
                raise Conflict('参考图计划输入已变化')
            validate_references(db,script_id,current.get('references',[]))
            ref=candidate.get('file')
            if not isinstance(ref,str) or not ref or ref.startswith('/') or '..' in ref.split('/'):raise Conflict('候选文件路径无效')
            image=(root/ref).resolve()
            if not image.is_relative_to(root.resolve()) or not image.is_file() or image.stat().st_size>25*1024*1024 or digest(image.read_bytes())!=candidate.get('sha256'):
                raise Conflict('参考图文件或摘要无效')
            if candidate.get('status') not in ('downloaded','approved'):raise Conflict('候选图片尚不可选择')
            candidate['status']='approved';candidate['review']=note.strip();item['selected']=candidate_id
            after=(json.dumps(library,ensure_ascii=False,indent=2)+'\n').encode()
            payload={**request,'fingerprint':fingerprint,'before_sha256':expected,'after_sha256':digest(after),'asset_sha256':candidate['sha256']}
            store.event(db,'art_ref_select',payload,'pending',eid);store.touch(db)
        with store.connect(path,True) as db:
            source(db,path,script_id)
            if file.is_symlink() or digest(file.read_bytes())!=expected or digest(image.read_bytes())!=payload['asset_sha256']:
                raise Conflict('选择前美术资产或图片已变化')
            validate_plan(db,plan_id,script_id,asset_id,candidate)
            write_atomic(file,after.decode('utf-8'))
            db.execute("UPDATE events SET state='completed',updated=datetime('now') WHERE id=? AND state='pending'",(eid,));store.touch(db)
    return {'id':eid,'state':'completed','candidate_id':candidate_id}


def recover_selections(store, projects=None):
    """Reconcile candidate selections by the recorded bytes and provenance."""
    for project in (store.list() if projects is None else projects):
        if project.get('legacy'):continue
        path=Path(project['path'])
        try:
            if projects is None:
                with store.connect(path) as db:
                    if not db.execute("SELECT 1 FROM events WHERE kind='art_ref_select' AND state='pending'").fetchone():continue
            root=project_engine_dir(project)
            with engine_lock(root),store.connect(path,True) as db:
                current_project=db.execute('SELECT paused,legacy,state FROM project').fetchone()
                if current_project['paused'] or current_project['legacy'] or current_project['state']=='讨论':continue
                for row in db.execute("SELECT id,payload FROM events WHERE kind='art_ref_select' AND state='pending'").fetchall():
                    try:
                        payload=json.loads(row['payload']);file=root/'assets.json'
                        if file.is_symlink():raise ValueError('invalid path')
                        actual=digest(file.read_bytes())
                        if actual==payload['after_sha256']:
                            actual_root,_,_,_=source(db,path,payload['script_id'])
                            candidate=_approved(root,payload['asset_id'],'reference')
                            plan=validate_plan(db,payload['plan_id'],payload['script_id'],payload['asset_id'],candidate)
                            current=_plan(root,payload['asset_id'],'reference')
                            validate_references(db,payload['script_id'],current.get('references',[]))
                            if (actual_root!=root or candidate.get('id')!=payload['candidate_id'] or
                                candidate.get('sha256')!=payload['asset_sha256'] or candidate.get('review')!=payload['note'] or
                                current['fingerprint']!=plan['plan']['fingerprint']):raise ValueError('candidate changed')
                            status='completed'
                        elif actual==payload['before_sha256']:status='aborted'
                        else:status='conflict'
                    except Conflict:continue
                    except (OSError,ValueError,TypeError,KeyError,AttributeError):status='conflict'
                    changed=db.execute("UPDATE events SET state=?,updated=datetime('now') WHERE id=? AND state='pending'",(status,row['id'])).rowcount
                    if changed:
                        store.touch(db)
                        if status=='completed' and store.has_segment_work(db):
                            store.schedule_art_followup(db,project['id'],[],reason='参考图选择已恢复')
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):continue


def register(db,payload):
    db.execute("""INSERT OR IGNORE INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,review,created,issues)
        VALUES(?,NULL,NULL,'reference',?,?,NULL,'candidate','uninspected',datetime('now'),'')""",
        (payload['asset_record_id'],payload['asset_path'],payload['script_id']))


def invalidate_impacts(store,db,root,payload):
    previous=None
    for row in db.execute("SELECT payload FROM events WHERE kind='art_reference' AND state='completed' ORDER BY rowid DESC"):
        p=json.loads(row['payload'])
        if p.get('engine_asset_id')==payload['engine_asset_id']:
            previous=p;break
    if not previous or (previous.get('candidate_id'),previous.get('asset_sha256'))==(payload['candidate_id'],payload['asset_sha256']):return False
    try:
        library=json.loads((root/'assets.json').read_text(encoding='utf-8'))['items']
        shots=json.loads((root/'shots.json').read_text(encoding='utf-8'))['shots']
        deps={item['id']:item.get('references',[]) for item in library}
        affected={payload['engine_asset_id']}
        while True:
            expanded=affected|{aid for aid,refs in deps.items() if any(ref in affected for ref in refs)}
            if expanded==affected:break
            affected=expanded
        engine_ids={s['id'] for s in shots if any(a in affected for a in s.get('art_refs',[])) or payload['engine_asset_id'] in s.get('characters',[])}
        rows=db.execute('SELECT id,segment_id,engine_id FROM shots').fetchall()
        targets=[r for r in rows if r['engine_id'] in engine_ids]
    except (OSError,ValueError,TypeError,KeyError,AttributeError):
        targets=db.execute('SELECT id,segment_id,engine_id FROM shots').fetchall()
    for row in targets:
        db.execute("UPDATE assets SET state='needs_review' WHERE shot_id=? AND kind IN ('image','video') AND state IN ('candidate','selected')",(row['id'],))
    for sid in {r['segment_id'] for r in targets}:
        segment=db.execute('SELECT * FROM segments WHERE id=?',(sid,)).fetchone()
        if segment:store.invalidate_art_segment(db,segment,'共享参考图已变化，需要重新审查')
    db.execute("UPDATE assets SET state='needs_review' WHERE id=? AND state IN ('candidate','selected')",(previous.get('asset_record_id'),))
    store.invalidate_previews(db)
    return sorted({r['segment_id'] for r in targets})


def accept(store,project_id,script_id,asset_id,plan_id,expected,request_key):
    if not isinstance(script_id,str) or not script_id:raise ValueError('需要正式剧本 ID')
    if not isinstance(asset_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',asset_id):raise ValueError('参考图资产编号无效')
    if not isinstance(plan_id,str) or not re.fullmatch(r'art-ref-plan-[0-9a-f]{64}',plan_id):raise ValueError('需要参考图计划或复用记录 ID')
    if not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected):raise ValueError('需要引擎项目设置 SHA256')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    request={'script_id':script_id,'engine_asset_id':asset_id,'plan_id':plan_id,'expected':expected}
    fingerprint=digest(json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode())
    eid='art-ref-accept-'+digest(request_key.encode());path=store.path_for(project_id);state=store.get(project_id)
    if state.get('source_conflict') or state.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    if state.get('script_id')!=script_id:raise Conflict('正式剧本版本已变化；原请求记录保留')
    root=project_engine_dir(state);file=root/'project.json'
    with engine_lock(root):
        with store.connect(path,True) as db:
            existing=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if existing:
                p=json.loads(existing['payload'])
                if p.get('fingerprint')!=fingerprint:raise Conflict('请求 ID 已用于不同参考图接纳')
                if existing['state']=='completed':return {'id':eid,'asset_id':p['asset_record_id'],'state':'completed'}
                raise Conflict('参考图接纳结果待核对')
            actual_root,_,_,project=source(db,path,script_id)
            if actual_root!=root:raise Conflict('引擎目录已变化')
            if store.pending_storyboard_write(db):raise Conflict('已有写入结果待核对')
            if file.is_symlink():raise Conflict('引擎项目设置不能是符号链接')
            raw=file.read_bytes()
            if digest(raw)!=expected or json.loads(raw)!=project:raise Conflict('引擎项目设置已变化')
            candidate=_approved(root,asset_id,'reference');plan=validate_plan(db,plan_id,script_id,asset_id,candidate)
            current_plan=_plan(root,asset_id,'reference')
            if current_plan['fingerprint']!=plan['plan']['fingerprint']:raise Conflict('参考图计划输入已变化')
            validate_references(db,script_id,current_plan.get('references',[]))
            image=(root/candidate['file']).resolve()
            if not image.is_relative_to(root.resolve()) or not image.is_file() or digest(image.read_bytes())!=candidate['sha256']:raise Conflict('参考图文件或校验值无效')
            before_reference=None
            if current_plan.get('kind')=='character':
                chars=[x for x in project.get('characters',[]) if x.get('id')==asset_id]
                if len(chars)!=1:raise Conflict('参考图角色与人物设置不一致')
                before_reference=chars[0].get('reference');chars[0]['reference']=candidate['file']
            after=(json.dumps(project,ensure_ascii=False,indent=2)+'\n').encode() if current_plan.get('kind')=='character' and before_reference!=candidate['file'] else raw
            asset_path=str(image.relative_to(path.resolve()))
            existing_asset=db.execute("SELECT id FROM assets WHERE kind='reference' AND segment_id IS NULL AND path=? AND script_id=? AND state IN ('candidate','selected') ORDER BY rowid DESC LIMIT 1",(asset_path,script_id)).fetchone()
            payload={**request,'fingerprint':fingerprint,'before_sha256':expected,'after_sha256':digest(after),
                     'asset_record_id':existing_asset['id'] if existing_asset else uid('a'),'asset_path':asset_path,
                     'asset_sha256':candidate['sha256'],'candidate_id':candidate['id'],'before_reference':before_reference}
            store.event(db,'art_reference',payload,'pending',eid);store.touch(db)
        with store.connect(path,True) as db:
            source(db,path,script_id)
            if digest(file.read_bytes())!=expected or digest(image.read_bytes())!=payload['asset_sha256']:raise Conflict('接纳前设置或参考图已变化')
            validate_plan(db,plan_id,script_id,asset_id,candidate)
            if after!=raw:write_atomic(file,after.decode('utf-8'))
            affected=invalidate_impacts(store,db,root,payload);register(db,payload)
            db.execute("UPDATE events SET state='completed',updated=datetime('now') WHERE id=? AND state='pending'",(eid,));store.touch(db)
            if affected:store.schedule_art_followup(db,project_id,affected)
    return {'id':eid,'asset_id':payload['asset_record_id'],'state':'completed'}
