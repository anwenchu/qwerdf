"""Record a versioned frame plan or an explicitly reviewed reuse decision."""
import json
import os
import re
import subprocess

from .art_bind import _approved, _context, digest, require_automatic_inputs
from .engine import ENGINE, engine_lock, project_engine_dir, python_binary
from .store import Conflict


def _plan(root, asset_id, scope='frame'):
    code="""import json,sys
from pathlib import Path
from common import read,local
from art import item_for,signature,approved_asset
import art
root=Path(sys.argv[1]);aid=sys.argv[2];scope=sys.argv[3];p=read(root/'project.json');item=item_for(root,aid)
if (scope=='frame') != (item.get('kind')=='frame'):raise ValueError('美术资产类型与计划范围不一致')
refs=[]
for rid in item.get('references',[]):
 ref=approved_asset(root,p,rid);refs.append({'asset_id':rid,'candidate_id':ref['id'],'file':str(local(root,ref['file'])),'sha256':ref['sha256']})
if p.get('continuous_takes')==1:
 prompt=art.image_prompt(root,p,item)
else:
 prompt=p.get('style','')+'\\n'+(art.frame_prompt(p,item) if p.get('shot_design')==1 else item['prompt'])
print(json.dumps({'image_provider':'builtin','asset_id':aid,'kind':item.get('kind'),'prompt':prompt,
 'ratio':art.image_ratio(p,item) if hasattr(art,'image_ratio') else item.get('ratio',p['ratio']),'references':refs,'fingerprint':signature(root,p,item)},ensure_ascii=False))
"""
    from .child_environment import environment as local_environment
    env=local_environment()
    env['PYTHONPATH']=str(ENGINE/'skills/nc-drama/scripts')
    try:
        result=subprocess.run([python_binary(),'-c',code,str(root),asset_id,scope],cwd=root,env=env,capture_output=True,text=True,timeout=20)
        if result.returncode:raise Conflict('无法生成首帧计划，请核对参考图和美术资产')
        return json.loads(result.stdout)
    except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
        if isinstance(exc,Conflict):raise
        raise Conflict('无法核对首帧计划') from exc


def existing_candidates(root, asset_id, plan_ids):
    """Expose already imported results so a retry does not imply a new image."""
    try:
        library=json.loads((root/'assets.json').read_text(encoding='utf-8'))
        item=next(x for x in library['items'] if x.get('id')==asset_id)
        result=[]
        for candidate in item.get('candidates',[]):
            if candidate.get('flow_plan_id') not in plan_ids:continue
            file=candidate.get('file');valid=False
            if isinstance(file,str):
                path=(root/file).resolve()
                if path.is_relative_to(root.resolve()) and path.is_file():
                    valid=digest(path.read_bytes())==candidate.get('sha256')
            result.append({'id':candidate.get('id'),'plan_id':candidate.get('flow_plan_id'),'file':file,'status':candidate.get('status'),'file_valid':valid})
        return result
    except (OSError,ValueError,TypeError,KeyError,StopIteration,AttributeError) as exc:
        raise Conflict('无法核对计划已有的图片候选') from exc


def _patch_imports(db,patch_id):
    return db.execute("""SELECT state,payload FROM events WHERE kind='art_import' AND state!='aborted'
        AND json_extract(payload,'$.frame_patch_id')=?""",(patch_id,)).fetchall()


def matching_candidates(db,root,asset_id,kind,scope,input_fingerprint):
    """Match prior generated plans for the same version and creative inputs."""
    ids=[];old_scripts=set()
    project_script=db.execute('SELECT script_id FROM project').fetchone()[0]
    for row in db.execute("SELECT id,payload FROM events WHERE kind=? AND state='recorded'",(kind,)):
        payload=json.loads(row['payload'])
        if payload.get('reuse') or any(payload.get(k)!=v for k,v in scope.items()):continue
        if payload.get('plan',{}).get('fingerprint')==input_fingerprint:
            ids.append(row['id'])
            if kind=='art_plan' and payload.get('project_script_id',payload.get('script_id'))!=project_script:
                old_scripts.add(row['id'])
    candidates=existing_candidates(root,asset_id,ids)
    if scope.get('frame_patch_id'):
        imports=_patch_imports(db,scope['frame_patch_id'])
        if imports or candidates:
            receipt=json.loads(imports[0]['payload']) if len(imports)==1 and imports[0]['state']=='completed' else {}
            if (len(candidates)!=1 or not candidates[0]['file_valid'] or
                    candidates[0]['id']!=receipt.get('candidate',{}).get('id') or
                    candidates[0]['plan_id']!=receipt.get('request',{}).get('plan_id')):
                raise Conflict('本轮首帧候选与导入凭据不符，不能重新出图')
    for candidate in candidates:
        if candidate['plan_id'] in old_scripts:candidate['requires_reuse_plan']=True
    return candidates


def validate_frame_refs(db,payload,current=None,*,retained_binding=False):
    """A retained segment keeps its script. Its new shared references use the final draft."""
    from .art_reference import validate_references
    project_script=db.execute('SELECT script_id FROM project').fetchone()[0]
    # Older plans only had a single script ID. Never silently assign those to a newer draft.
    # An existing, unchanged binding may be inspected after impact analysis. It still
    # needs the current shared approvals below. This does not authorize a new bind.
    if not retained_binding and payload.get('project_script_id',payload.get('script_id'))!=project_script:
        raise Conflict('首帧计划的正式剧本版本已变化，请核对原图并创建当前计划')
    original=payload['plan']
    refs=original.get('references',[])
    if current is not None and (current.get('fingerprint'),current.get('references',[]))!=(original.get('fingerprint'),refs):
        raise Conflict('首帧计划的输入已变化，请重新检查并创建新计划')
    validate_references(db,project_script,refs)


def uncertain_art_jobs(db,script_id,segment_id=None,shot_id=None,version=None):
    """Surface interrupted art work as a clue, not proof of an image request."""
    rows=db.execute("SELECT id,segment_id,shot_id,segment_version,detail,request_key FROM jobs WHERE kind='art' AND state='unknown' AND script_id=? ORDER BY rowid DESC",(script_id,))
    result=[]
    for row in rows:
        if segment_id is not None and (row['segment_id']!=segment_id or row['segment_version']!=version or row['shot_id'] not in (None,shot_id)):
            continue
        key=row['request_key'] or ''
        parts=key.split(':',2)
        result.append({'job_id':row['id'],'segment_id':row['segment_id'],'shot_id':row['shot_id'],
                       'segment_version':row['segment_version'],'detail':row['detail'],
                       'codex_job_id':parts[1] if len(parts)==3 and parts[0]=='progress' else None})
    return result


def _historical_candidate(db,root,request,current,plan_id):
    """Recheck a specific imported frame and its references. Never copy the image."""
    from .visual_observation import _image_bytes
    cid=request['source_candidate_id']
    try:
        library=root/'assets.json'
        if library.is_symlink():raise ValueError()
        items=json.loads(library.read_bytes())['items']
        item,=[i for i in items if i['id']==request['engine_asset_id'] and i['kind']=='frame']
        source,=[c for c in item['candidates'] if c['id']==cid]
        if source['status'] not in ('downloaded','approved') or source.get('source')!='import':raise ValueError()
        rows=db.execute("""SELECT payload FROM events WHERE kind='art_import' AND state='completed'
            AND json_valid(payload) AND json_extract(payload,'$.candidate.id')=?""",(cid,)).fetchall()
        row,=rows
        receipt=json.loads(row[0])
        original=receipt['request']
        origin=source['flow_plan_id']
        if (original['scope']!='frame' or original['asset_id']!=item['id'] or original['plan_id']!=origin
                or original['source_sha256']!=source['sha256'] or original['version']>request['version']
                or any(receipt['candidate'][k]!=source[k] for k in ('id','file','sha256','fingerprint','flow_plan_id'))):
            raise ValueError()
        row=db.execute("SELECT payload FROM events WHERE kind='art_plan' AND state='recorded' AND id=?",(origin,)).fetchone()
        old=json.loads(row[0])
        if (old.get('reuse') or old['engine_asset_id']!=item['id'] or old['version']!=original['version']
                or any(old[k]!=request[k] or original[k]!=request[k] for k in ('segment_id','shot_id','script_id'))
                or old['plan']['fingerprint']!=source['fingerprint']):raise ValueError()
        def refs(plan):
            return [(r['asset_id'],r['candidate_id'],r['sha256']) for r in plan.get('references',[])]
        if refs(old['plan'])!=refs(current) or old['plan']['ratio']!=current['ratio']:
            raise Conflict('原候选的参考图或画幅已变化，不能直接复用')
        image,raw=_image_bytes(root,source['file'])
        if image!=root/source['file'] or digest(raw)!=source['sha256']:raise ValueError()
    except Conflict:raise
    except (OSError,ValueError,TypeError,AttributeError,KeyError,RuntimeError) as exc:
        raise Conflict('原候选、同镜导入记录或图片摘要不可核实') from exc
    if source['fingerprint']==current['fingerprint']:return source
    # The historical fingerprint describes the original generation. Keep that
    # record intact; only a reviewed selection can add a current-plan alias.
    return dict(id='R'+digest(plan_id.encode())[:32],source='reuse',
                source_candidate_id=cid,source_plan_id=origin,file=source['file'],sha256=source['sha256'],
                flow_plan_id=plan_id,fingerprint=current['fingerprint'],status='downloaded')


def create(store,project_id,segment_id,shot_id,version,script_id,asset_id,request_key,reuse=False,note='',candidate_id=None):
    if type(version) is not int or not isinstance(script_id,str):raise ValueError('需要段落和剧本版本')
    if not isinstance(asset_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',asset_id):raise ValueError('首帧资产编号无效')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    if type(reuse) is not bool:raise ValueError('复用标记无效')
    if reuse and (not isinstance(note,str) or not note.strip()):raise ValueError('复用旧图需要记录实际检查证据')
    request={'segment_id':segment_id,'shot_id':shot_id,'version':version,'script_id':script_id,
             'engine_asset_id':asset_id,'reuse':reuse,'note':note.strip() if isinstance(note,str) else ''}
    if candidate_id is not None:
        if not reuse or not isinstance(candidate_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',candidate_id):
            raise ValueError('指定旧候选需使用复用计划和有效的原候选编号')
        request['source_candidate_id']=candidate_id
    fingerprint=digest(json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode())
    eid='art-plan-'+digest(request_key.encode());path=store.path_for(project_id);state=store.get(project_id)
    if state.get('source_conflict') or state.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(state)
    with engine_lock(root):
        with store.connect(path,True) as db:
            existing=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            project,segment,_,actual_root=_context(db,path,segment_id,shot_id,version,script_id,
                                                  engine_asset_id=asset_id,editing=not existing)
            if not existing and segment['stage']=='视频':
                # A resumed worker can have a different request key. Only this
                # round's plan and its candidate may be returned to that worker.
                existing=db.execute("""SELECT id,state,payload FROM events WHERE kind='art_plan'
                    AND json_extract(payload,'$.frame_patch_id')=? ORDER BY rowid LIMIT 1""",
                    (segment['frame_patch']['id'],)).fetchone()
                if existing:eid=existing['id']
            if existing:
                payload=json.loads(existing['payload'])
                if payload.get('request_fingerprint')!=fingerprint:raise Conflict('请求 ID 已用于不同的首帧计划')
                if existing['state']=='recorded':
                    if segment['stage']=='视频' and (reuse or payload.get('frame_patch_id')!=segment['frame_patch']['id']):
                        raise Conflict('需要本次定向修复的全新首帧计划')
                    require_automatic_inputs(db,path,project,segment)
                    if root!=actual_root:raise Conflict('引擎目录已变化')
                    if store.pending_storyboard_write(db):raise Conflict('已有写入结果待核对')
                    current=_plan(root,asset_id)
                    validate_frame_refs(db,payload,current)
                    original=payload['plan']
                    if reuse:
                        candidate=(_historical_candidate(db,root,request,current,eid) if candidate_id
                                   else _approved(root,asset_id))
                        if (candidate['id'],candidate['sha256'])!=(payload.get('candidate_id'),payload.get('candidate_sha256')):
                            raise Conflict('复用候选已变化，请重新检查并创建新计划')
                    scope={k:request[k] for k in ('segment_id','shot_id','version','script_id','engine_asset_id')}
                    scope['frame_patch_id']=payload.get('frame_patch_id')
                    candidates=matching_candidates(db,root,asset_id,'art_plan',scope,current.get('fingerprint'))
                    from .art_import import unresolved_isolated_import
                    if not reuse and not candidates and unresolved_isolated_import(db,'frame',script_id,asset_id,segment_id,shot_id,version):
                        raise Conflict('此首帧有导入冲突待核对，不能重复生成；其他段落可继续')
                    uncertain=uncertain_art_jobs(db,script_id,segment_id,shot_id,version)
                    return {'id':eid,**original,**({'existing_candidates':candidates} if candidates else {}),**({'uncertain_art_jobs':uncertain} if uncertain else {})}
                raise Conflict('首帧计划状态无效')
            if segment['stage']=='视频' and reuse:
                raise Conflict('定向修复必须生成新图，不能通过复用计划重新绑定旧图')
            require_automatic_inputs(db,path,project,segment)
            if root!=actual_root:raise Conflict('引擎目录已变化')
            if store.pending_storyboard_write(db):raise Conflict('已有写入结果待核对')
            plan=_plan(root,asset_id)
            from .art_reference import validate_references
            validate_references(db,project['script_id'],plan.get('references',[]))
            shared = db.execute("""SELECT json_extract(payload,'$.shared_cast') FROM events
                WHERE kind='production_plan' AND state='completed' AND json_extract(payload,'$.script_id')=?
                ORDER BY rowid DESC LIMIT 1""",(project['script_id'],)).fetchone()
            if shared and shared[0]:
                from .chapters import require_cast_refs
                engine_id = db.execute('SELECT engine_id FROM shots WHERE id=?',(shot_id,)).fetchone()[0]
                require_cast_refs(json.loads(shared[0]).get(engine_id,()),
                                  [r['asset_id'] for r in plan.get('references',[])],engine_id)
            plan['mode']='reuse' if reuse else 'generate'
            plan.update(segment_script_id=script_id,project_script_id=project['script_id'])
            payload={**request,'project_script_id':project['script_id'],'request_fingerprint':fingerprint,'plan':plan}
            if segment['stage']=='视频':
                payload['frame_patch_id']=plan['frame_patch_id']=segment['frame_patch']['id']
                plan['frame_patch_round']=segment['frame_patch'].get('round',1)
            if reuse:
                candidate=(_historical_candidate(db,root,request,plan,eid) if candidate_id
                           else _approved(root,asset_id))
                if candidate_id:
                    plan['source_candidate_id']=candidate_id
                    plan['source_plan_id']=candidate.get('source_plan_id',candidate['flow_plan_id'])
                    plan['source_file']=candidate['file']
                payload['candidate_id']=candidate['id'];payload['candidate_sha256']=candidate['sha256']
                plan['candidate_id']=candidate['id'];plan['candidate_sha256']=candidate['sha256']
            store.event(db,'art_plan',payload,'recorded',eid);store.touch(db)
            scope={k:request[k] for k in ('segment_id','shot_id','version','script_id','engine_asset_id')}
            scope['frame_patch_id']=payload.get('frame_patch_id')
            candidates=matching_candidates(db,root,asset_id,'art_plan',scope,plan.get('fingerprint'))
            from .art_import import unresolved_isolated_import
            if not reuse and not candidates and unresolved_isolated_import(db,'frame',script_id,asset_id,segment_id,shot_id,version):
                raise Conflict('此首帧有导入冲突待核对，不能重复生成；其他段落可继续')
            uncertain=uncertain_art_jobs(db,script_id,segment_id,shot_id,version)
            return {'id':eid,**plan,**({'existing_candidates':candidates} if candidates else {}),**({'uncertain_art_jobs':uncertain} if uncertain else {})}


def validate(db,plan_id,segment_id,shot_id,version,script_id,asset_id,candidate,*,importing=False):
    row=db.execute("SELECT payload FROM events WHERE id=? AND kind='art_plan' AND state='recorded'",(plan_id,)).fetchone()
    if not row:raise Conflict('缺少可核对的首帧生成计划或复用记录')
    p=json.loads(row['payload'])
    expected=(segment_id,shot_id,version,script_id,asset_id)
    if tuple(p.get(k) for k in ('segment_id','shot_id','version','script_id','engine_asset_id'))!=expected:
        raise Conflict('首帧计划不属于当前段落或剧本版本')
    if p.get('frame_patch_id') or db.execute(
            "SELECT 1 FROM segments WHERE id=? AND stage='视频' AND version=?", (segment_id,version)).fetchone():
        from .frame_patch import active
        patch=active(db,segment_id)
        if (not patch or patch['id']!=p.get('frame_patch_id') or p.get('reuse')
                or (patch['shot_id'],patch['engine_asset_id'],patch['version'])!=(shot_id,asset_id,version)):
            raise Conflict('本次定向修复只接受目标镜头的新计划')
        if not candidate.get('sha256') or candidate['sha256']==patch['image_sha256']:
            raise Conflict('定向修复不能使用原首帧')
        if any(candidate.get('sha256')==old['sha256'] or candidate.get('id')==old['candidate_id']
               or plan_id==old['plan_id'] for old in patch.get('feedback',[])):
            raise Conflict('定向修复不能复用未通过复审的计划或候选图片')
        imports=_patch_imports(db,patch['id'])
        if importing:
            # A pending record is expected only when committing or recovering
            # the very same import intent under the engine lock.
            if imports and (len(imports)!=1 or imports[0]['state']!='pending'
                            or json.loads(imports[0]['payload'])['candidate']!=candidate):
                raise Conflict('本轮定向修复只允许导入一张新候选')
        else:
            receipt=json.loads(imports[0]['payload']) if len(imports)==1 and imports[0]['state']=='completed' else {}
            record=receipt.get('candidate',{})
            if (receipt.get('request',{}).get('plan_id')!=plan_id or
                    any(record.get(k)!=candidate.get(k) for k in ('id','sha256','file','fingerprint','flow_plan_id'))):
                raise Conflict('找不到定向修复候选对应的工作台导入凭据')
    validate_frame_refs(db,p)
    if p.get('reuse'):
        if not p.get('note') or p.get('candidate_id')!=candidate.get('id') or p.get('candidate_sha256')!=candidate.get('sha256'):
            raise Conflict('旧图复用记录与当前候选不符')
        if p.get('source_candidate_id'):
            plan=p['plan']
            if (candidate.get('file')!=plan['source_file'] or candidate.get('fingerprint')!=plan['fingerprint']
                    or (candidate['id']!=p['source_candidate_id'] and
                        (candidate.get('source')!='reuse' or candidate.get('flow_plan_id')!=plan_id or
                         candidate.get('source_candidate_id')!=p['source_candidate_id'] or
                         candidate.get('source_plan_id')!=plan['source_plan_id']))):
                raise Conflict('旧图复用来源与当前计划不符')
    elif candidate.get('flow_plan_id')!=plan_id or candidate.get('fingerprint')!=p.get('plan',{}).get('fingerprint'):
        raise Conflict('首帧候选缺少匹配的生成前计划')
    return p
