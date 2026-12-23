"""Controlled edits to creative fields of an engine project configuration."""
import json
import re

from .creative_write import digest, invalidate, source, scope_versions
from .engine import engine_lock, project_engine_dir, write_atomic
from .store import Conflict

ALLOWED={'style','characters','story_mode','audio_mode'}


def apply(store, project_id, script_id, expected, changes, note, request_key, affected=None):
    if not isinstance(script_id,str) or not script_id:raise ValueError('需要正式剧本 ID')
    if not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected):raise ValueError('需要项目设置文件的 SHA256')
    if not isinstance(note,str) or not note.strip():raise ValueError('需要记录修改原因')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    if not isinstance(changes,dict) or not changes or set(changes)-ALLOWED:raise ValueError('只允许修改风格、人物和叙事／声音模式')
    if 'style' in changes and (not isinstance(changes['style'],str) or not changes['style'].strip()):raise ValueError('风格不能为空')
    if 'story_mode' in changes and changes['story_mode'] not in ('dialogue','narrated','mixed'):raise ValueError('叙事模式无效')
    if 'audio_mode' in changes and changes['audio_mode'] not in ('native','external','narration'):raise ValueError('声音模式无效')
    if 'characters' in changes:
        chars=changes['characters']
        if not isinstance(chars,list) or any(not isinstance(c,dict) for c in chars):raise ValueError('人物必须为对象列表')
        ids=[c.get('id') for c in chars]
        if any(not isinstance(i,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',i) for i in ids) or len(set(ids))!=len(ids):raise ValueError('人物 ID 无效或重复')
        if any(not isinstance(c.get('name'),str) or not c['name'].strip() for c in chars):raise ValueError('每个人物需要名称')
    request={'script_id':script_id,'expected':expected,'changes':changes,'note':note.strip()}
    if affected is not None:request['affected']=affected
    fingerprint=digest(json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode())
    eid='context-write-'+digest(request_key.encode());path=store.path_for(project_id)
    status=store.get(project_id)
    if status.get('source_conflict') or status.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(status);file=root/'project.json'
    with engine_lock(root):
        with store.connect(path,True) as db:
            existing=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if existing:
                payload=json.loads(existing['payload'])
                if payload.get('fingerprint')!=fingerprint:raise Conflict('请求 ID 已用于不同的创作设置')
                if existing['state']=='completed':return {'id':eid,'state':'completed','sha256':payload['after_sha256']}
                raise Conflict('该请求尚未完成或已中止，请先核对记录')
            actual_root,_,_,project=source(db,path,script_id)
            if actual_root!=root:raise Conflict('引擎目录已变化')
            if store.pending_storyboard_write(db):raise Conflict('已有创作或分镜写入结果待核对')
            if file.is_symlink():raise Conflict('引擎项目设置不能是符号链接')
            raw=file.read_bytes()
            if digest(raw)!=expected or json.loads(raw)!=project:raise Conflict('引擎项目设置已变化，请重新读取')
            applied=dict(changes)
            if 'characters' in applied:
                old_cast=project.get('characters',[])
                if not isinstance(old_cast,list) or any(not isinstance(c,dict) or not isinstance(c.get('id'),str) for c in old_cast):raise Conflict('现有人物设置格式无效')
                old_by_id={c['id']:c for c in old_cast}
                if len(old_by_id)!=len(old_cast):raise Conflict('现有人物 ID 重复')
                updated=[]
                for item in applied['characters']:
                    entry=dict(item);old=old_by_id.get(entry['id'],{})
                    if 'reference' in entry and entry['reference']!=old.get('reference'):raise ValueError('人物参考图由美术流程管理，不能在此修改')
                    if 'reference' in old:entry['reference']=old['reference']
                    else:entry.pop('reference',None)
                    updated.append(entry)
                applied['characters']=updated
            before={key:{'exists':key in project,'value':project.get(key)} for key in applied}
            if affected is not None:scope_versions(db,affected)
            global_change=any(key in applied and applied[key]!=project.get(key) for key in ('style','story_mode','audio_mode'))
            effective=None if global_change else affected
            versions=scope_versions(db,effective)
            updated={**project,**applied};unchanged=updated==project
            after=(json.dumps(updated,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode()
            payload={'fingerprint':fingerprint,'script_id':script_id,'before_sha256':expected,
                     'after_sha256':expected if unchanged else digest(after),'note':note.strip(),
                     'before':before,'after':applied,'target':'project.json','affected':effective,'scope_versions':versions}
            store.event(db,'creative_write',payload,'completed' if unchanged else 'pending',eid);store.touch(db)
            if unchanged:return {'id':eid,'state':'completed','sha256':expected}
        with store.connect(path,True) as db:
            _,_,_,current=source(db,path,script_id)
            if current!=project or digest(file.read_bytes())!=expected:raise Conflict('写入前引擎项目设置已变化')
            if scope_versions(db,effective)!=versions:raise Conflict('受影响段落版本已变化')
            write_atomic(file,after.decode('utf-8'))
            db.execute("UPDATE events SET state='completed',updated=datetime('now') WHERE id=? AND state='pending'",(eid,))
            invalidate(store,db,project_id,effective);store.touch(db)
    return {'id':eid,'state':'completed','sha256':payload['after_sha256']}
