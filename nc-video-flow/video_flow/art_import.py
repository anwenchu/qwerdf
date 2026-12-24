"""Versioned image import with durable intent and two-file reconciliation."""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from .engine import ENGINE,engine_lock,project_engine_dir,write_atomic
from .store import Conflict
from .visual_observation import _image_bytes


def inspect_source(project_dir, relative_path):
    """Snapshot a project-local image and validate the actual decoded pixels.

    The caller must still verify its production plan and current versions before
    any write. Returning bytes avoids a later change to the source path being
    confused with the image that was checked.
    """
    _, raw = _image_bytes(project_dir, relative_path)
    if raw.startswith(b'\x89PNG\r\n\x1a\n'):
        ext = '.png'
    elif raw.startswith(b'\xff\xd8\xff'):
        ext = '.jpg'
    elif raw.startswith(b'RIFF') and raw[8:12] == b'WEBP':
        ext = '.webp'
    else:
        raise ValueError('图片只支持 PNG、JPEG 或 WebP')
    binary = ENGINE/'.venv/bin/ffmpeg'
    ffmpeg = str(binary) if binary.is_file() else 'ffmpeg'
    try:
        with tempfile.TemporaryDirectory(prefix='flow-import-check-') as temporary:
            snapshot = Path(temporary)/('image'+ext)
            snapshot.write_bytes(raw)
            checked = subprocess.run([ffmpeg,'-v','error','-protocol_whitelist','file,pipe','-i',str(snapshot),
                                      '-frames:v','1','-f','null','-'],capture_output=True,timeout=30)
            if checked.returncode:raise ValueError('图片无法解码')
    except (OSError,subprocess.TimeoutExpired) as exc:
        raise ValueError('无法验证图片解码') from exc
    return {'sha256':hashlib.sha256(raw).hexdigest(),'extension':ext,'bytes':raw}


def unresolved_isolated_import(db,scope,script_id,asset_id,segment_id=None,shot_id=None,version=None):
    """An unresolved isolated import may not be replaced for the same inputs."""
    for row in db.execute("SELECT payload FROM events WHERE kind='art_import' AND state='conflict'"):
        try:
            payload=json.loads(row['payload']);request=payload['request']
            if payload.get('isolation_safe') is not True:continue
            if (request.get('scope'),request.get('script_id'),request.get('asset_id'))!=(scope,script_id,asset_id):continue
            if scope=='reference' or (request.get('segment_id'),request.get('shot_id'),request.get('version'))==(segment_id,shot_id,version):
                return True
        except (ValueError,TypeError,KeyError,AttributeError):continue
    return False


def _isolatable(root,payload,require_before=True):
    """Prove the candidate is unreferenced before allowing unrelated work."""
    try:
        file=root/'assets.json';candidate=payload['candidate'];target=candidate['file'];identifier=candidate['id']
        if file.is_symlink():return False
        if require_before and hashlib.sha256(file.read_bytes()).hexdigest()!=payload['before_sha256']:return False
        def contains(value):
            if isinstance(value,str):return target in value or identifier in value
            if isinstance(value,list):return any(contains(x) for x in value)
            if isinstance(value,dict):return any(contains(k) or contains(v) for k,v in value.items())
            return False
        for name in ('assets.json','shots.json','project.json','creative.json','workflow.json'):
            candidate_file=root/name
            if candidate_file.is_symlink():return False
            if name in ('creative.json','workflow.json') and not candidate_file.exists():continue
            document=json.loads(candidate_file.read_bytes())
            if not isinstance(document,dict):return False
            if name=='assets.json':
                items=document.get('items')
                if (not isinstance(items,list) or any(not isinstance(x,dict) or not isinstance(x.get('id'),str)
                    or not isinstance(x.get('candidates',[]),list) or any(not isinstance(c,dict) for c in x.get('candidates',[])) for x in items)
                    or len({x['id'] for x in items})!=len(items)):return False
            if name=='shots.json' and (not isinstance(document.get('shots'),list) or any(not isinstance(x,dict) for x in document['shots'])):return False
            if contains(document):return False
        return True
    except (OSError,ValueError,TypeError,KeyError,AttributeError):return False


def create(store,project_id,scope,script_id,asset_id,plan_id,source_path,expected,request_key,
           segment_id=None,shot_id=None,version=None):
    """Import checked local bytes with a durable intent; never generate media."""
    if scope not in ('frame','reference'):raise ValueError('图片范围无效')
    if not isinstance(script_id,str) or not script_id:raise ValueError('需要剧本版本')
    if not isinstance(asset_id,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',asset_id):raise ValueError('美术资产编号无效')
    prefix='art-plan-' if scope=='frame' else 'art-ref-plan-'
    if not isinstance(plan_id,str) or not re.fullmatch(re.escape(prefix)+r'[0-9a-f]{64}',plan_id):raise ValueError('需要匹配的生成计划')
    if not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected):raise ValueError('需要美术资产文件 SHA256')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    if scope=='frame' and (type(version) is not int or not isinstance(segment_id,str) or not isinstance(shot_id,str)):
        raise ValueError('首帧导入需要段落、镜头和版本')
    path=store.path_for(project_id)
    snapshot=inspect_source(path,source_path)
    if scope=='frame' and len(snapshot['bytes'])>20*1024*1024:
        raise ValueError('首帧超过视频引擎 20MB 上限，请压缩后导入')
    request={'scope':scope,'script_id':script_id,'asset_id':asset_id,'plan_id':plan_id,'source_path':source_path,
             'source_sha256':snapshot['sha256'],'expected':expected,'segment_id':segment_id,'shot_id':shot_id,'version':version}
    fingerprint=hashlib.sha256(json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    keyhash=hashlib.sha256(request_key.encode()).hexdigest();eid='art-import-'+keyhash;candidate_id='A'+keyhash[:32]
    state=store.get(project_id)
    if state.get('source_conflict') or state.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(state);file=root/'assets.json';folder=root/'assets';target=folder/(candidate_id+snapshot['extension'])
    from .art_plan import _plan,validate as validate_frame
    from .art_reference import validate_plan as validate_reference,validate_references
    from .art_bind import _context,require_automatic_inputs
    from .creative_write import source
    def context(db):
        if scope=='frame':
            p,segment,_,actual=_context(db,path,segment_id,shot_id,version,script_id,engine_asset_id=asset_id,editing=True)
            require_automatic_inputs(db,path,p,segment)
        else:actual,_,_,_=source(db,path,script_id)
        if actual!=root:raise Conflict('引擎目录已变化')
    with engine_lock(root):
        with store.connect(path,True) as db:
            old=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if old:
                saved=json.loads(old['payload'])
                if saved.get('fingerprint')!=fingerprint:raise Conflict('请求 ID 已用于其他图片导入')
                if saved.get('frame_patch_id') and db.execute("""SELECT 1 FROM events WHERE kind='frame_patch'
                        AND id=? AND state='iterated'""",(saved['frame_patch_id'],)).fetchone():
                    raise Conflict('旧轮次候选仅供对照，不能作为本轮导入结果')
                if old['state']=='completed':return {'id':eid,'state':'completed','candidate_id':candidate_id}
                raise Conflict('图片导入结果待核对，不能重复导入')
            context(db)
            if store.pending_storyboard_write(db):raise Conflict('已有写入结果待核对')
            if unresolved_isolated_import(db,scope,script_id,asset_id,segment_id,shot_id,version):
                raise Conflict('此素材已有图片导入待核对，不能重复导入或生成')
            if file.is_symlink() or folder.is_symlink() or not folder.is_dir() or target.exists() or target.is_symlink():
                raise Conflict('美术目录或目标文件不可用')
            raw=file.read_bytes()
            if hashlib.sha256(raw).hexdigest()!=expected:raise Conflict('美术资产文件已变化，请重新读取')
            library=json.loads(raw);items=[x for x in library['items'] if x.get('id')==asset_id]
            if (len(items)!=1 or (items[0].get('kind')=='frame')!=(scope=='frame') or
                items[0].get('kind') not in ('frame','character','portrait','location','prop')):raise Conflict('美术资产范围不匹配')
            item=items[0];current=_plan(root,asset_id,scope)
            candidate={'id':candidate_id,'fingerprint':current['fingerprint'],'status':'downloaded','source':'import',
                       'plan_fingerprint':current['fingerprint'],'flow_plan_id':plan_id,'file':str(target.relative_to(root)),
                       'sha256':snapshot['sha256']}
            if scope=='frame':
                from .art_plan import validate_frame_refs
                plan=validate_frame(db,plan_id,segment_id,shot_id,version,script_id,asset_id,candidate,importing=True)
                validate_frame_refs(db,plan,current)
            else:
                validate_references(db,script_id,current.get('references',[]))
                plan=validate_reference(db,plan_id,script_id,asset_id,candidate)
            if plan.get('reuse'):raise Conflict('复用计划不能导入新图片')
            if any(x.get('sha256')==snapshot['sha256'] for x in item.get('candidates',[])):
                raise Conflict('相同图片已导入，请检查已有候选')
            item.setdefault('candidates',[]).append(candidate)
            after=(json.dumps(library,ensure_ascii=False,indent=2)+'\n').encode()
            payload={'fingerprint':fingerprint,'request':request,'candidate':candidate,'before_sha256':expected,
                     'after_sha256':hashlib.sha256(after).hexdigest()}
            if scope=='frame' and plan.get('frame_patch_id'):payload['frame_patch_id']=plan['frame_patch_id']
            store.event(db,'art_import',payload,'pending',eid);store.touch(db)
        with store.connect(path,True) as db:
            context(db)
            if file.is_symlink() or hashlib.sha256(file.read_bytes()).hexdigest()!=expected or target.exists() or target.is_symlink():
                raise Conflict('导入前美术资产或目标文件已变化')
            latest=_plan(root,asset_id,scope)
            if scope=='frame':
                if plan.get('frame_patch_id'):
                    validate_frame(db,plan_id,segment_id,shot_id,version,script_id,asset_id,candidate,importing=True)
                validate_frame_refs(db,plan,latest)
            if latest['fingerprint']!=current['fingerprint']:raise Conflict('导入前计划已变化')
            fd,tmp=tempfile.mkstemp(prefix='.flow-image-',dir=folder)
            try:
                with os.fdopen(fd,'wb') as out:out.write(snapshot['bytes']);out.flush();os.fsync(out.fileno())
                try:os.link(tmp,target,follow_symlinks=False)
                except FileExistsError as exc:raise Conflict('目标文件已出现，未覆盖') from exc
            finally:
                try:os.unlink(tmp)
                except FileNotFoundError:pass
            write_atomic(file,after.decode('utf-8'))
            db.execute("UPDATE events SET state='completed',updated=datetime('now') WHERE id=? AND state='pending'",(eid,));store.touch(db)
    return {'id':eid,'state':'completed','candidate_id':candidate_id}


def recover(store, projects=None):
    """Reconcile pending imports from both files; never create or delete media."""
    from .art_plan import _plan,validate as validate_frame
    from .art_reference import validate_plan as validate_reference,validate_references
    from .art_bind import _context,require_automatic_inputs
    from .creative_write import source
    def validate(db,path,root,request,candidate):
        if request['scope']=='frame':
            p,segment,_,actual_root=_context(db,path,request['segment_id'],request['shot_id'],request['version'],request['script_id'],engine_asset_id=request['asset_id'],editing=True)
            require_automatic_inputs(db,path,p,segment)
            plan=validate_frame(db,request['plan_id'],request['segment_id'],request['shot_id'],request['version'],request['script_id'],request['asset_id'],candidate,importing=True)
        elif request['scope']=='reference':
            actual_root,_,_,_=source(db,path,request['script_id'])
            validate_reference(db,request['plan_id'],request['script_id'],request['asset_id'],candidate)
        else:raise ValueError('invalid scope')
        if actual_root!=root:raise ValueError('engine changed')
        current_plan=_plan(root,request['asset_id'],request['scope'])
        if request['scope']=='frame':
            from .art_plan import validate_frame_refs
            validate_frame_refs(db,plan,current_plan)
        else:validate_references(db,request['script_id'],current_plan.get('references',[]))
        if current_plan['fingerprint']!=candidate['fingerprint']:raise ValueError('plan changed')
    for project in (store.list() if projects is None else projects):
        if project.get('legacy'):continue
        path=Path(project['path'])
        try:
            if projects is None:
                with store.connect(path) as db:
                    if not db.execute("SELECT 1 FROM events WHERE kind='art_import' AND state='pending'").fetchone():continue
            root=project_engine_dir(project)
            with engine_lock(root),store.connect(path,True) as db:
                current=db.execute('SELECT paused,legacy,state FROM project').fetchone()
                if current['paused'] or current['legacy'] or current['state']=='讨论':continue
                workflow=root/'workflow.json'
                if workflow.is_symlink():continue
                if workflow.is_file():
                    try:
                        if json.loads(workflow.read_text(encoding='utf-8')).get('hold'):continue
                    except (OSError,ValueError,TypeError,AttributeError):continue
                rows=db.execute("SELECT id,payload FROM events WHERE kind='art_import' AND state='pending'").fetchall()
                for row in rows:
                    payload=None;request=None
                    try:
                        payload=json.loads(row['payload']);request=payload['request'];candidate=payload['candidate']
                        file=root/'assets.json';folder=root/'assets';ref=Path(candidate['file'])
                        if file.is_symlink() or folder.is_symlink() or ref.is_absolute() or len(ref.parts)!=2 or ref.parts[0]!='assets' or ref.parts[1] in ('.','..'):
                            raise ValueError('invalid path')
                        target=root/ref
                        if target.is_symlink():raise ValueError('invalid target')
                        actual=hashlib.sha256(file.read_bytes()).hexdigest()
                        if actual==payload['before_sha256'] and not target.exists():status='aborted'
                        elif actual==payload['before_sha256'] and target.is_file():
                            _,content=_image_bytes(root,str(ref))
                            if hashlib.sha256(content).hexdigest()!=candidate['sha256']:raise ValueError('image changed')
                            validate(db,path,root,request,candidate)
                            library=json.loads(file.read_bytes());items=[x for x in library['items'] if x.get('id')==request['asset_id']]
                            if len(items)!=1 or any(c.get('id')==candidate['id'] or c.get('sha256')==candidate['sha256'] for c in items[0].get('candidates',[])):
                                raise ValueError('candidate already exists')
                            items[0].setdefault('candidates',[]).append(candidate)
                            after=(json.dumps(library,ensure_ascii=False,indent=2)+'\n').encode()
                            if hashlib.sha256(after).hexdigest()!=payload['after_sha256']:raise ValueError('candidate library changed')
                            if file.is_symlink() or target.is_symlink() or hashlib.sha256(file.read_bytes()).hexdigest()!=payload['before_sha256']:
                                raise ValueError('candidate library changed before recovery')
                            _,current_image=_image_bytes(root,str(ref))
                            if hashlib.sha256(current_image).hexdigest()!=candidate['sha256']:raise ValueError('image changed before recovery')
                            try:write_atomic(file,after.decode('utf-8'))
                            except OSError:
                                if hashlib.sha256(file.read_bytes()).hexdigest()!=payload['after_sha256']:raise
                            status='completed'
                        elif actual==payload['after_sha256'] and target.is_file():
                            _,content=_image_bytes(root,str(ref))
                            if hashlib.sha256(content).hexdigest()!=candidate['sha256']:raise ValueError('image changed')
                            validate(db,path,root,request,candidate)
                            library=json.loads(file.read_bytes());items=[x for x in library['items'] if x.get('id')==request['asset_id']]
                            if len(items)!=1 or sum(c==candidate for c in items[0].get('candidates',[]))!=1:raise ValueError('candidate changed')
                            status='completed'
                        else:status='conflict'
                    except Conflict:
                        if not isinstance(payload,dict) or not _isolatable(root,payload,require_before=False):continue
                        status='conflict'
                    except (OSError,ValueError,TypeError,KeyError,AttributeError):
                        if not isinstance(payload,dict) or not isinstance(request,dict):continue
                        status='conflict'
                    if status=='conflict' and _isolatable(root,payload,require_before=False):payload['isolation_safe']=True
                    changed=db.execute("UPDATE events SET state=?,payload=?,updated=datetime('now') WHERE id=? AND state='pending'",(status,json.dumps(payload,ensure_ascii=False),row['id'])).rowcount
                    if changed:
                        store.touch(db)
                        if status=='completed' and store.has_segment_work(db):
                            segments=[request['segment_id']] if request.get('segment_id') else []
                            store.schedule_art_followup(db,project['id'],segments,reason='图片导入已恢复')
                        elif status=='conflict' and payload.get('isolation_safe') is True:
                            p=db.execute('SELECT script_id FROM project').fetchone()
                            diagnostic='art-import-diagnostic-'+row['id']
                            if p['script_id'] and not db.execute('SELECT 1 FROM events WHERE id=?',(diagnostic,)).fetchone():
                                store.event(db,'local_continuation',{'project_id':project['id'],'script_id':p['script_id'],
                                    'reason':'图片导入冲突需核对','import_event_id':row['id'],
                                    'segment_ids':[request['segment_id']] if request.get('segment_id') else []},'pending',diagnostic)
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):continue
