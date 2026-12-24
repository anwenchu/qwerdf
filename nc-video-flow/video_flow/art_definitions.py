"""Controlled updates to art inputs without replacing generated candidates."""
import json
import re

from .creative_write import digest, source
from .engine import engine_lock, project_engine_dir, write_atomic
from .store import Conflict

FIELDS={'id','kind','description','prompt','ratio','references'}


def invalidate(store,db,root,payload):
    changed=set(payload.get('changed_ids',[]))
    if not changed:return False
    try:
        library=json.loads((root/'assets.json').read_text(encoding='utf-8'))['items']
        shots=json.loads((root/'shots.json').read_text(encoding='utf-8'))['shots']
        affected=set(changed)
        while True:
            expanded=affected|{i['id'] for i in library if any(ref in affected for ref in i.get('references',[]))}
            if expanded==affected:break
            affected=expanded
        engine_ids={s['id'] for s in shots if any(a in affected for a in s.get('art_refs',[])) or any(c in affected for c in s.get('characters',[]))}
        targets=[r for r in db.execute('SELECT id,segment_id,engine_id FROM shots') if r['engine_id'] in engine_ids]
    except (OSError,ValueError,TypeError,KeyError,AttributeError):
        targets=db.execute('SELECT id,segment_id,engine_id FROM shots').fetchall();affected=changed
    for row in targets:
        db.execute("UPDATE assets SET state='needs_review' WHERE shot_id=? AND kind IN ('image','video') AND state IN ('candidate','selected')",(row['id'],))
    for sid in {r['segment_id'] for r in targets}:
        seg=db.execute('SELECT * FROM segments WHERE id=?',(sid,)).fetchone()
        if seg:store.invalidate_art_segment(db,seg,'美术设定已变化，需要重新审查')
    for row in db.execute("SELECT payload FROM events WHERE kind='art_reference' AND state='completed'"):
        ref=json.loads(row['payload'])
        if ref.get('engine_asset_id') in affected:
            db.execute("UPDATE assets SET state='needs_review' WHERE id=? AND state IN ('candidate','selected')",(ref.get('asset_record_id'),))
    store.invalidate_previews(db)
    return sorted({r['segment_id'] for r in targets})


def apply(store,project_id,script_id,expected,items,note,request_key):
    if not isinstance(script_id,str) or not script_id:raise ValueError('需要正式剧本 ID')
    if not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected):raise ValueError('需要当前美术资产文件 SHA256')
    if not isinstance(note,str) or not note.strip():raise ValueError('需要记录修改原因')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    if not isinstance(items,list) or not items:raise ValueError('需要美术资产定义列表')
    for item in items:
        if not isinstance(item,dict) or set(item)-FIELDS or not {'id','kind','prompt','references'}<=set(item):raise ValueError('美术定义字段无效，不能写入候选或选择结果')
        if not isinstance(item['id'],str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',item['id']):raise ValueError('美术资产编号无效')
        if item['kind'] not in ('character','portrait','location','prop','frame'):raise ValueError('美术资产类型无效')
        if not isinstance(item['prompt'],str) or not item['prompt'].strip():raise ValueError('美术提示词不能为空')
        if 'description' in item and not isinstance(item['description'],str):raise ValueError('美术描述无效')
        ratios = ('9:16','16:9','1:1','2:3') if item['kind'] in ('character','portrait') else ('9:16','16:9','1:1')
        if 'ratio' in item and item['ratio'] not in ratios:raise ValueError('美术画幅无效')
        refs=item['references']
        if not isinstance(refs,list) or any(not isinstance(r,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',r) for r in refs) or len(set(refs))!=len(refs):raise ValueError('参考资产列表无效')
    if len({i['id'] for i in items})!=len(items):raise ValueError('美术资产编号重复')
    req={'script_id':script_id,'expected':expected,'items':items,'note':note.strip()}
    fp=digest(json.dumps(req,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode())
    eid='art-definitions-'+digest(request_key.encode());path=store.path_for(project_id);status=store.get(project_id)
    if status.get('source_conflict') or status.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(status);file=root/'assets.json'
    with engine_lock(root):
        with store.connect(path,True) as db:
            existing=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if existing:
                old=json.loads(existing['payload'])
                if old.get('fingerprint')!=fp:raise Conflict('请求 ID 已用于不同的美术定义')
                if existing['state']=='completed':return {'id':eid,'state':'completed','sha256':old['after_sha256']}
                raise Conflict('美术定义写入结果待核对')
            actual,_,_,_=source(db,path,script_id)
            if actual!=root:raise Conflict('引擎目录已变化')
            if store.pending_storyboard_write(db):raise Conflict('已有写入结果待核对')
            if file.is_symlink():raise Conflict('美术资产文件不能是符号链接')
            try:raw=file.read_bytes();library=json.loads(raw);existing_items=library['items']
            except (OSError,ValueError,KeyError,TypeError) as exc:raise Conflict('无法读取美术资产文件') from exc
            if digest(raw)!=expected:raise Conflict('美术资产文件已变化，请重新读取')
            if not isinstance(existing_items,list) or any(not isinstance(i,dict) or not isinstance(i.get('id'),str) for i in existing_items):raise Conflict('现有美术资产格式无效')
            by_id={i['id']:i for i in existing_items}
            if len(by_id)!=len(existing_items):raise Conflict('现有美术资产编号重复')
            from .scene_direction import resolve_frames
            items = resolve_frames(root, items)
            changed=[];before={}
            for item in items:
                old=by_id.get(item['id'])
                if old and old.get('kind')!=item['kind']:raise Conflict('已有美术资产不能更改类型')
                if old is None:
                    old={};existing_items.append(old);by_id[item['id']]=old
                before[item['id']]={k:old.get(k) for k in FIELDS if k in old}
                if any(old.get(k)!=v for k,v in item.items()):
                    if old:changed.append(item['id'])
                    old.update(item)
            for item in existing_items:
                if any(ref not in by_id for ref in item.get('references',[])):raise ValueError('美术引用包含不存在的资产')
            visiting=set();visited=set()
            def visit(aid):
                if aid in visiting:raise ValueError('美术引用存在循环')
                if aid in visited:return
                visiting.add(aid)
                for ref in by_id[aid].get('references',[]):visit(ref)
                visiting.remove(aid);visited.add(aid)
            for aid in by_id:visit(aid)
            after=(json.dumps(library,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode()
            unchanged=library==json.loads(raw)
            payload={'fingerprint':fp,'script_id':script_id,'target':'assets.json','product_kind':'art_definitions','before_sha256':expected,
                'after_sha256':expected if unchanged else digest(after),'note':note.strip(),'before':before,'after':items,'changed_ids':changed}
            store.event(db,'creative_write',payload,'completed' if unchanged else 'pending',eid);store.touch(db)
            if unchanged:return {'id':eid,'state':'completed','sha256':expected}
        with store.connect(path,True) as db:
            source(db,path,script_id)
            if digest(file.read_bytes())!=expected:raise Conflict('写入前美术资产已变化')
            write_atomic(file,after.decode('utf-8'))
            affected=invalidate(store,db,root,payload)
            db.execute("UPDATE events SET state='completed',updated=datetime('now') WHERE id=? AND state='pending'",(eid,));store.touch(db)
            if affected:store.schedule_art_followup(db,project_id,affected)
    return {'id':eid,'state':'completed','sha256':payload['after_sha256']}
