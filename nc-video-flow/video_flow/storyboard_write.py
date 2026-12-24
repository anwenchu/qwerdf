"""Versioned, locked writes to a segment's registered engine storyboard."""
import hashlib
import json
import re
import sqlite3
from pathlib import Path

from .engine import engine_lock, project_engine_dir, write_atomic
from .production_script import segment_records, verify
from .store import Conflict

PROTECTED={'id','first_frame','frame_history','art_refs','selected_take','speech','timeline','directed','frame_prompt'}
BLOCKING=('pending','conflict')


def pending(db):
    from .store import Store
    return Store.pending_storyboard_write(db)


def _context(db, path, segment_id, version, script_id, *, read_only=False):
    from .segment_control import require_active
    require_active(db, None)
    p=db.execute('SELECT * FROM project').fetchone()
    s=db.execute('SELECT * FROM segments WHERE id=?',(segment_id,)).fetchone()
    if p['paused'] or p['legacy'] or p['state']=='讨论':raise Conflict('项目已暂停或剧本尚在讨论')
    if db.execute("SELECT 1 FROM events WHERE kind IN ('script_impact_pending','script_sync_pending') AND state='pending'").fetchone():
        raise Conflict('剧本影响或同步尚未核对')
    if not s or s['version']!=version or s['script_id']!=script_id:raise Conflict('段落或剧本版本已变化')
    if s['stage']!='分镜':
        from .frame_patch import active
        if not read_only or not active(db,segment_id):raise Conflict('请先回退到分镜阶段')
        require_active(db,segment_id)
    root=project_engine_dir({**dict(p),'path':str(path)})
    workflow=root/'workflow.json'
    if workflow.is_file():
        try:
            if json.loads(workflow.read_text(encoding='utf-8')).get('hold'):raise Conflict('引擎停止标记仍生效')
        except (OSError,json.JSONDecodeError,AttributeError,TypeError) as exc:raise Conflict('无法核对引擎停止状态') from exc
    return p,s,root


def _hash(data):return hashlib.sha256(data).hexdigest()


def _script_context(db, project, segment):
    """An excerpt can be corrected without changing the stage version or board."""
    from .production_script import selected_starts
    records=segment_records(db,[segment])
    sid=segment['id']
    record=records.get(sid) or {}
    if not project['api_seconds'] and sid not in records and db.execute('SELECT COUNT(*) FROM segments').fetchone()[0]==1:
        script=db.execute('SELECT content FROM scripts WHERE id=?',(segment['script_id'],)).fetchone()
        if not script:raise Conflict('段落剧本版本不存在')
        record={'excerpt':script['content'],'start':0,'end':len(script['content'])}
    scope=[project['script_id'],selected_starts(db,project['script_id']),record,
           segment['position'],segment['start'],segment['end']]
    return record,_hash(json.dumps(scope,sort_keys=True,separators=(',',':')).encode())


def snapshot(store, project_id, segment_id, version, script_id):
    """Capture one segment and its exact board base for a later guarded write.

    A snapshot is read-only. It does not authorize concurrent writers: callers
    must still submit changes through apply(), which checks the versions,
    current board, neighboring shots and shared metadata under the engine lock.
    """
    if type(version) is not int or not isinstance(script_id,str):
        raise ValueError('需要段落版本和剧本 ID')
    path=store.path_for(project_id)
    status=store.get(project_id)
    if status.get('source_conflict') or status.get('engine_hold'):
        raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(status)
    if not root.is_dir():raise Conflict('引擎项目尚未准备，暂不能读取分镜快照')
    with engine_lock(root):
        with store.connect(path) as db:
            db.execute('BEGIN')
            project,segment,actual_root=_context(db,path,segment_id,version,script_id,read_only=True)
            if root!=actual_root:raise Conflict('引擎目录已变化')
            if pending(db):raise Conflict('已有分镜写入结果待核对')
            file=root/'shots.json'
            if file.is_symlink():raise Conflict('引擎分镜不能是符号链接')
            try:
                raw=file.read_bytes();text=raw.decode('utf-8');board=json.loads(text)
                shots=board['shots']
                if not isinstance(shots,list) or any(not isinstance(x,dict) or not isinstance(x.get('id'),str) for x in shots):raise ValueError()
                if len({x['id'] for x in shots})!=len(shots):raise ValueError()
            except (OSError,ValueError,KeyError,TypeError,UnicodeError) as exc:
                raise Conflict('无法读取引擎分镜') from exc
            ids=[r['engine_id'] for r in db.execute('SELECT engine_id FROM shots WHERE segment_id=? ORDER BY position,id',(segment_id,))]
            if not ids or any(not i for i in ids) or len(set(ids))!=len(ids) or not set(ids).issubset({x['id'] for x in shots}):
                raise Conflict('段落镜头尚未完整绑定引擎分镜')
            record,scope_sha256=_script_context(db,project,segment)
            return {'project_id':project_id,'segment_id':segment_id,'version':segment['version'],'script_id':segment['script_id'],
                    'project_script_id':project['script_id'],'segment_script':record.get('excerpt',''),
                    'source_start':record.get('start'),'source_end':record.get('end'),
                    'scope_sha256':scope_sha256,
                    'shot_ids':ids,'board_sha256':_hash(raw),'base_storyboard':text}


def _check_held_structure(db, root, project, segment, group, changes, created, native):
    """Paused sources can fill empty timeline slots, never replace actual direction."""
    from . import paper_cut, production_script, scoped_preflight
    allowed = {'seconds','edit','beat_refs','beat_part','characters','start_state','end_state'}
    if set(created) != set(changes) or any(set(fields) - allowed for fields in changes.values()):
        raise Conflict('暂停段只能补齐缺失的镜头结构，不能覆盖已有分镜或写入精修内容')
    try:
        _, marker = verify(db, root, project['script_id'])
        scopes = production_script.manifest(db, project, marker)
        cast = {c['id'] for c in json.loads((root/'project.json').read_text()).get('characters', [])}
    except Conflict:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Conflict('无法核对当前全片剧本及角色设定') from exc
    if not paper_cut.bound(db, project, scopes, marker):
        raise Conflict('缺少与当前剧本及段落一致的预剪，不能补写暂停段')
    for shot in group:
        ids = shot.get('characters')
        if not isinstance(ids, list) or any(not isinstance(cid, str) or cid not in cast for cid in ids):
            raise Conflict('暂停段须使用全片登记的角色，无角色时填写空数组')
    scope = next(s for s in scopes if s['id'] == segment['id'])
    scoped_preflight.check_segment(group, scope, native=native)


def apply(store, project_id, segment_id, version, script_id, expected, changes, note, request_key, metadata=None, base_storyboard=None, scope_sha256=None):
    if not isinstance(version,int) or isinstance(version,bool) or not isinstance(script_id,str):raise ValueError('需要段落版本和剧本 ID')
    if not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected):raise ValueError('需要源分镜文件的 SHA256')
    if not isinstance(note,str) or not note.strip():raise ValueError('需要记录修改原因')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    if not isinstance(changes,dict) or (not changes and not metadata):raise ValueError('需要提供镜头或分镜元数据修改')
    if metadata is not None and (not isinstance(metadata,dict) or not metadata or set(metadata)-{'script_sha256','required_beats'}):
        raise ValueError('分镜元数据只支持剧本 SHA256 和节拍编号')
    base=None
    if base_storyboard is not None:
        if not isinstance(base_storyboard,str) or _hash(base_storyboard.encode('utf-8'))!=expected:
            raise ValueError('分镜基准内容与 SHA256 不一致')
        try:base=json.loads(base_storyboard)
        except ValueError as exc:raise ValueError('分镜基准内容不是有效 JSON') from exc
        if not isinstance(base,dict) or not isinstance(base.get('shots'),list):raise ValueError('分镜基准格式无效')
    for shot_id, fields in changes.items():
        if not isinstance(shot_id,str) or not isinstance(fields,dict) or not fields:raise ValueError('镜头修改格式无效')
        if any(not isinstance(k,str) or not k or k in PROTECTED or k.startswith('_') for k in fields):raise ValueError('不能修改镜头 ID 或素材产物字段')
    request={'segment_id':segment_id,'version':version,'script_id':script_id,'expected':expected,'changes':changes,'note':note.strip()}
    if scope_sha256 is not None:request['scope_sha256']=scope_sha256
    if metadata is not None:request['metadata']=metadata
    fingerprint=_hash(json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode())
    requested_expected=expected
    eid='storyboard-write-'+_hash(request_key.encode())
    path=store.path_for(project_id)
    status=store.get(project_id)
    if status.get('source_conflict') or status.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(status)
    with engine_lock(root):
        with store.connect(path,True) as db:
            existing=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if existing:
                payload=json.loads(existing['payload'])
                if payload.get('fingerprint')!=fingerprint:raise Conflict('请求 ID 已用于不同的分镜修改')
                if existing['state']=='completed':return {'id':eid,'state':'completed','sha256':payload['after_sha256']}
                raise Conflict('该请求尚未完成或已中止，请先核对记录')
            p,s,actual_root=_context(db,path,segment_id,version,script_id)
            current_scope=_script_context(db,p,s)[1]
            if scope_sha256 is not None and scope_sha256!=current_scope:
                raise Conflict('分镜快照对应的剧本或段落范围已变化，请重新读取')
            if actual_root!=root:raise Conflict('引擎目录已变化')
            if pending(db):raise Conflict('已有分镜写入结果待核对')
            rows=db.execute('SELECT engine_id FROM shots WHERE segment_id=?',(segment_id,)).fetchall()
            allowed={r['engine_id'] for r in rows if r['engine_id']}
            if not set(changes).issubset(allowed):raise ValueError('修改包含不属于该段的镜头')
            file=root/'shots.json'
            if file.is_symlink():raise Conflict('引擎分镜不能是符号链接')
            try:
                raw=file.read_bytes();data=json.loads(raw);shots=data['shots']
                if not isinstance(shots,list):raise ValueError()
            except (OSError,ValueError,KeyError,TypeError) as exc:raise Conflict('无法读取引擎分镜') from exc
            actual_hash=_hash(raw)
            if actual_hash!=expected:
                # The complete original snapshot proves what this writer saw.
                # Rebase only when the segment, both adjacent shots, shot order
                # and all shared metadata are unchanged; other segments may
                # have changed. New shots and metadata edits require a reread.
                if base is None or metadata or any(sid not in {x.get('id') for x in shots if isinstance(x,dict)} for sid in changes):
                    raise Conflict('引擎分镜已变化，请重新读取')
                old_shots=base['shots']
                if (any(not isinstance(x,dict) or not isinstance(x.get('id'),str) for x in old_shots+shots)
                        or len({x['id'] for x in shots})!=len(shots)
                        or [x['id'] for x in old_shots]!=[x['id'] for x in shots]
                        or {k:v for k,v in base.items() if k!='shots'}!={k:v for k,v in data.items() if k!='shots'}):
                    raise Conflict('分镜顺序或共享设定已变化，请重新读取')
                indices=[i for i,x in enumerate(shots) if x['id'] in allowed]
                if not indices or {shots[i]['id'] for i in indices}!=allowed:raise Conflict('段落镜头不存在，请重新读取')
                context=set(indices)
                context.update(neighbor for i in indices for neighbor in (i-1,i+1) if 0<=neighbor<len(shots))
                if any(old_shots[i]!=shots[i] for i in context):
                    raise Conflict('本段或相邻镜头已变化，请重新读取并核对接切')
                expected=actual_hash
            old_metadata={}
            if metadata:
                try:
                    _,marker=verify(db,root,p['script_id'])
                except Conflict:raise
                except (OSError,ValueError,UnicodeError) as exc:raise Conflict('无法核对引擎剧本及同步记录') from exc
                script_hash=marker['sha256']
                if 'script_sha256' in metadata and metadata['script_sha256']!=script_hash:
                    raise Conflict('分镜剧本摘要与实际剧本不一致')
                beats=marker['required_beats']
                if 'required_beats' in metadata and metadata['required_beats']!=beats:
                    raise Conflict('分镜节拍编号与实际剧本不一致')
                old_metadata={k:{'exists':k in data,'value':data.get(k)} for k in metadata}
                data.update(metadata)
            ordered=[r['engine_id'] for r in db.execute("SELECT shots.engine_id FROM shots JOIN segments ON shots.segment_id=segments.id WHERE shots.engine_id IS NOT NULL ORDER BY segments.position,shots.position,shots.id")]
            existing_ids=[item.get('id') for item in shots if isinstance(item,dict)]
            if len(existing_ids)!=len(shots) or len(set(existing_ids))!=len(existing_ids):raise Conflict('引擎镜头格式错误或编号重复')
            created=[]
            for shot_id in changes:
                if shot_id not in existing_ids:
                    created.append(shot_id);shots.append({'id':shot_id})
            if created:
                # Never guess where unknown or out-of-order existing shots belong.
                if any(sid not in ordered for sid in existing_ids) or [sid for sid in ordered if sid in existing_ids]!=existing_ids:
                    raise Conflict('已有引擎镜头与看板顺序不一致，请先核对')
                rank={sid:i for i,sid in enumerate(ordered)}
                shots.sort(key=lambda item:rank[item['id']])
            from .api_timing import dynamic, native_audio, recommend_seconds, validate_group, validate_shot
            from .settings import minimum_seconds
            native = native_audio(root) if dynamic(p) else True
            planned = {}
            cfg = json.loads((root/'project.json').read_bytes()) if created and p['api_seconds'] else {}
            if created and (dynamic(p) or cfg.get('studio_direction') == 1):
                from .duration_plan import planned_lengths
                planned = planned_lengths(db, p, segment_id, [sid for sid in ordered if sid in allowed])
            inherited = {}
            if (planned and set(created) == allowed and not s['paused']
                    and all(clip.get('from_paper') and 'edit' in clip for clip in planned.values())
                    and cfg.get('continuous_takes') == 1):
                inherited = planned
                if dynamic(p) and all('edit' not in fields for fields in changes.values()):
                    changes = {sid: dict(fields, edit=planned[sid]['edit']) for sid, fields in changes.items()}
            if changes and not s['paused']:
                from .scene_direction import apply_direction
                changes = apply_direction(root, shots, changes, inherited)
            old={};new={}
            for shot_id, fields in changes.items():
                matches=[x for x in shots if isinstance(x,dict) and x.get('id')==shot_id]
                if len(matches)!=1:raise Conflict('引擎镜头不存在或重复')
                shot=matches[0]
                if dynamic(p) and (fields.get('seconds') == 'auto' or (shot_id in created and 'seconds' not in fields)):
                    length = max(minimum_seconds(p), recommend_seconds({**shot, **fields}, native=native))
                    plan = planned.get(shot_id)
                    if (plan and not plan.get('from_paper') and 'seconds' not in fields and fields['edit'] == plan['edit']
                            and fields.get('beat_refs') == plan.get('beat_refs')):
                        length = max(length, plan['seconds'])
                    fields = dict(fields, seconds=length)
                if (dynamic(p) and 'seconds' in fields and type(fields['seconds']) is int
                        and fields['seconds'] < minimum_seconds(p) and (shot_id in created or fields['seconds'] != shot.get('seconds'))):
                    raise Conflict(f"{shot_id} 当前模型原片至少 {minimum_seconds(p)} 秒，剪入范围用 edit.in 和 edit.out 指定")
                old[shot_id]={k:{'exists':k in shot,'value':shot.get(k)} for k in fields}
                shot.update(fields);new[shot_id]=fields
                if p['api_seconds']:
                    validate_shot(p['api_seconds'], shot, dynamic=dynamic(p), native=native)
            if p['api_seconds']:
                group = [item for item in shots if item.get('id') in allowed]
                if s['paused']:
                    if len(group) != len(allowed):
                        raise Conflict('暂停段需一次补全本段缺失的镜头结构')
                    _check_held_structure(db, root, p, s, group, changes, created, native)
                # An empty board can receive the coordinator's verified script metadata first.
                if allowed and len(group) == len(allowed):
                    validate_group(p['api_seconds'], s, group, dynamic=dynamic(p), native=native)
            if not created and all(old[sid][key]['exists'] and old[sid][key]['value']==value
                                   for sid,fields in new.items() for key,value in fields.items()) and all(
                                   old_metadata[k]['exists'] and old_metadata[k]['value']==v for k,v in (metadata or {}).items()):
                payload={'fingerprint':fingerprint,'segment_id':segment_id,'version':version,'script_id':script_id,
                         'before_sha256':expected,'after_sha256':expected,'note':note.strip(),'before':old,'after':new,'created':[],
                         'metadata_before':old_metadata,'metadata_after':metadata,'requested_before_sha256':requested_expected}
                store.event(db,'storyboard_write',payload,'completed',eid);store.touch(db)
                return {'id':eid,'state':'completed','sha256':expected}
            after=(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode()
            payload={'fingerprint':fingerprint,'segment_id':segment_id,'version':version,'script_id':script_id,
                     'before_sha256':expected,'after_sha256':_hash(after),'note':note.strip(),'before':old,'after':new,'created':created,
                     'metadata_before':old_metadata,'metadata_after':metadata,'requested_before_sha256':requested_expected}
            store.event(db,'storyboard_write',payload,'pending',eid);store.touch(db)
        try:
            with store.connect(path,True) as db:
                current,current_segment,_=_context(db,path,segment_id,version,script_id)
                if current_segment['paused'] != s['paused']:
                    raise Conflict('段落暂停状态已变更，请重新读取当前制作范围')
                if _script_context(db,current,current_segment)[1]!=current_scope:
                    raise Conflict('写入前剧本或段落范围已变化，请重新核对')
                if metadata and current['script_id']!=p['script_id']:
                    raise Conflict('写入前正式剧本已变化，请重新核对元数据')
                if _hash(file.read_bytes())!=expected:raise Conflict('写入前分镜已变化，请重新核对')
                write_atomic(file,after.decode('utf-8'))
                db.execute("UPDATE events SET state='completed',updated=datetime('now') WHERE id=? AND state='pending'",(eid,))
                store.invalidate_passed_review(db,s,'分镜内容已修改，需要重新审查')
                store.invalidate_previews(db);store.touch(db)
        except Exception:
            # Intent remains durable; recovery compares the real file before
            # deciding whether it was written. Never replay the write.
            raise
    return {'id':eid,'state':'completed','sha256':payload['after_sha256']}


def recover(store, projects=None):
    """Resolve interrupted writes by evidence; never write the storyboard."""
    for project in (store.list() if projects is None else projects):
        if project.get('legacy'):continue
        path=Path(project['path'])
        try:
            if projects is None:
                with store.connect(path) as db:
                    if not db.execute("SELECT 1 FROM events WHERE kind IN ('storyboard_write','creative_write','art_bind','art_reference') AND state='pending'").fetchone():continue
            root=project_engine_dir(project)
            with engine_lock(root):
                with store.connect(path,True) as db:
                    rows=db.execute("SELECT id,kind,payload FROM events WHERE kind IN ('storyboard_write','creative_write','art_bind','art_reference') AND state='pending'").fetchall()
                    for row in rows:
                        payload=json.loads(row['payload'])
                        target=payload.get('target','creative.json') if row['kind']=='creative_write' else 'project.json' if row['kind']=='art_reference' else 'shots.json'
                        if target not in ('creative.json','project.json','shots.json','assets.json'):
                            db.execute("UPDATE events SET state='conflict',updated=datetime('now') WHERE id=?",(row['id'],))
                            store.touch(db);continue
                        try:
                            target_path=root/target
                            if target_path.is_symlink():raise OSError('符号链接不能用于恢复')
                            actual=_hash(target_path.read_bytes())
                        except FileNotFoundError:actual='missing'
                        except OSError:actual='unreadable'
                        if actual==payload['after_sha256']:
                            if row['kind']=='art_reference':
                                from .art_bind import _approved
                                from .art_plan import _plan
                                from .art_reference import invalidate_impacts,register,validate_plan,validate_references
                                project_state=db.execute('SELECT script_id FROM project').fetchone()
                                asset=(path/payload['asset_path']).resolve()
                                try:
                                    selected=_approved(root,payload['engine_asset_id'],'reference')
                                    plan=validate_plan(db,payload['plan_id'],payload['script_id'],payload['engine_asset_id'],selected)
                                    current_plan=_plan(root,payload['engine_asset_id'],'reference')
                                    validate_references(db,payload['script_id'],current_plan.get('references',[]))
                                    valid=(project_state and project_state['script_id']==payload['script_id'] and asset.is_relative_to(path.resolve()) and asset.is_file()
                                           and _hash(asset.read_bytes())==payload['asset_sha256'] and selected.get('id')==payload['candidate_id']
                                           and selected.get('sha256')==payload['asset_sha256'] and current_plan['fingerprint']==plan['plan']['fingerprint'])
                                except (OSError,ValueError,TypeError,KeyError):valid=False
                                if valid:
                                    state='completed';affected=invalidate_impacts(store,db,root,payload);register(db,payload)
                                    if affected:store.schedule_art_followup(db,project['id'],affected)
                                else:state='conflict'
                            elif row['kind']=='art_bind':
                                from .art_bind import _approved, _register, _check_selection
                                segment=db.execute('SELECT * FROM segments WHERE id=?',(payload['segment_id'],)).fetchone()
                                shot=db.execute('SELECT * FROM shots WHERE id=? AND segment_id=?',(payload['shot_id'],payload['segment_id'])).fetchone()
                                asset=(path/payload['asset_path']).resolve()
                                patch_id=payload.get('frame_patch_id')
                                if patch_id and segment and (segment['paused'] or db.execute('SELECT paused FROM project').fetchone()[0]):
                                    continue
                                try:
                                    selected=_approved(root,payload['engine_asset_id'])
                                    from .art_plan import validate as validate_plan
                                    validate_plan(db,payload['plan_id'],payload['segment_id'],payload['shot_id'],payload['version'],payload['script_id'],payload['engine_asset_id'],selected)
                                    valid=(asset.is_relative_to(path.resolve()) and asset.is_file()
                                           and _hash(asset.read_bytes())==payload['asset_sha256']
                                           and selected.get('id')==payload['candidate_id']
                                           and selected.get('sha256')==payload['asset_sha256'])
                                    if valid and patch_id:
                                        from .frame_patch import require_target
                                        # The durable file matches this intent. Make it visible to
                                        # require_target in this transaction only; a failed check
                                        # changes the same row to conflict before commit.
                                        db.execute("UPDATE events SET state='completed' WHERE id=?",(row['id'],))
                                        patch=require_target(db,path,payload['segment_id'],payload['shot_id'],
                                                             payload['version'],payload['script_id'])
                                        _check_selection(db,patch,payload['plan_id'],selected)
                                        valid=(patch_id==patch['id'] and payload['previous_asset_path']==patch['image_path']
                                               and (root/selected['file']).resolve()==asset)
                                except (OSError,ValueError,TypeError,KeyError):valid=False
                                if segment and shot and segment['stage']==('视频' if patch_id else '首帧') and segment['version']==payload['version'] and segment['script_id']==payload['script_id'] and valid:
                                    state='completed';_register(db,payload)
                                    store.invalidate_passed_review(db,segment,'首帧绑定已恢复，需要重新审查',frame_shot_id=payload['shot_id']);store.invalidate_previews(db)
                                else:state='conflict'
                            elif row['kind']=='creative_write':
                                project_state=db.execute('SELECT script_id FROM project').fetchone()
                                if project_state and project_state['script_id']==payload['script_id']:
                                    if target=='assets.json':
                                        from .art_definitions import invalidate
                                        state='completed';affected=invalidate(store,db,root,payload)
                                        if affected:store.schedule_art_followup(db,project['id'],affected)
                                    else:
                                        from .creative_write import invalidate,scope_versions
                                        expected_scope=payload.get('scope_versions')
                                        try:scope_matches=expected_scope is None or scope_versions(db,payload.get('affected'))==expected_scope
                                        except ValueError:scope_matches=False
                                        if not scope_matches:
                                            state='conflict'
                                        else:
                                            state='completed'
                                            if target=='project.json' and set(payload.get('after') or {})=={'bgm'}:
                                                store.invalidate_previews(db)
                                            else:
                                                invalidate(store,db,project['id'],payload.get('affected'))
                                else:state='conflict'
                            else:
                                segment=db.execute('SELECT * FROM segments WHERE id=?',(payload['segment_id'],)).fetchone()
                                if segment and segment['stage']=='分镜' and segment['version']==payload['version'] and segment['script_id']==payload['script_id']:
                                    state='completed'
                                    store.invalidate_passed_review(db,segment,'分镜写入已恢复，需要重新审查')
                                    store.invalidate_previews(db)
                                else:state='conflict'
                        elif actual==payload['before_sha256']:state='aborted'
                        else:state='conflict'
                        db.execute("UPDATE events SET state=?,updated=datetime('now') WHERE id=?",(state,row['id']))
                        store.touch(db)
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):continue


def monitor(store, stop, interval=10):
    from .production_plan import recover as recover_production_plans
    from .engine_review import recover as recover_engine_reviews
    from .art_reference import recover_selections
    from .art_bind import recover_selections as recover_frame_selections
    from .art_import import recover as recover_imports
    handlers = [
        (recover, {'storyboard_write','creative_write','art_bind','art_reference'}),
        (recover_production_plans, {'production_plan'}), (recover_engine_reviews, {'engine_review'}),
        (recover_selections, {'art_ref_select'}), (recover_frame_selections, {'art_frame_select'}),
        (recover_imports, {'art_import'}),
    ]
    kinds = set().union(*(k for _,k in handlers))
    while not stop.wait(interval):
        try:projects=store.list(pending=kinds)
        except (OSError,ValueError,sqlite3.Error):continue
        for action, watches in handlers:
            batch=[p for p in projects if p['_pending'] & watches]
            if not batch:continue
            try:action(store, batch)
            except (OSError,ValueError,sqlite3.Error):continue
