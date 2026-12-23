"""Recover a missing bound image from an identical local copy, with a durable intent."""
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from pathlib import Path

from .engine import engine_lock,project_engine_dir
from .store import Conflict
from .visual_observation import _image_bytes


def _inputs(store,db,path,root,request):
    p=db.execute('SELECT * FROM project').fetchone()
    if p['paused'] or p['legacy'] or p['state']=='讨论':raise Conflict('项目已暂停或剧本尚在讨论')
    if project_engine_dir({**dict(p),'path':str(path)})!=root:raise Conflict('项目引擎目录已变化')
    try:
        workflow=root/'workflow.json'
        if workflow.is_file() and json.loads(workflow.read_text(encoding='utf-8')).get('hold'):
            raise Conflict('引擎停止标记仍生效')
    except (OSError,ValueError,TypeError,AttributeError) as exc:
        if isinstance(exc,Conflict):raise
        raise Conflict('无法核对引擎停止状态') from exc
    if store.pending_storyboard_write(db) or db.execute("SELECT 1 FROM events WHERE kind IN ('script_impact_pending','script_sync_pending') AND state='pending'").fetchone():
        raise Conflict('项目写入或剧本同步待核对')
    target=db.execute("SELECT * FROM assets WHERE id=? AND kind='image' AND state IN ('candidate','selected')",(request['asset_id'],)).fetchone()
    source=db.execute("SELECT * FROM assets WHERE id=? AND kind='image'",(request['source_id'],)).fetchone()
    if not target or not source:raise Conflict('目标或来源图片记录不存在')
    segment=db.execute('SELECT * FROM segments WHERE id=?',(target['segment_id'],)).fetchone()
    if not segment or segment['version']!=request['version'] or segment['script_id']!=request['script_id'] or target['script_id']!=request['script_id']:
        raise Conflict('段落或剧本版本已变化')
    events=db.execute("""SELECT json_extract(payload,'$.asset_sha256') FROM events WHERE kind='art_bind' AND state='completed'
        AND json_extract(payload,'$.asset_record_id')=? ORDER BY rowid DESC""",(request['asset_id'],)).fetchall()
    expected=events[0][0] if events else None
    if not isinstance(expected,str) or not re.fullmatch(r'[0-9a-f]{64}',expected):raise Conflict('缺少原图片的可信绑定摘要')
    try:_,content=_image_bytes(path,source['path'])
    except ValueError as exc:raise Conflict('来源图片不可读取') from exc
    if hashlib.sha256(content).hexdigest()!=expected:raise Conflict('来源图片与原图片摘要不同')
    target_path=Path(target['path'])
    if target_path.is_absolute() or '..' in target_path.parts:raise Conflict('目标路径无效')
    parent=(path/target_path).parent.resolve()
    if not parent.is_relative_to(path.resolve()) or not parent.is_dir():raise Conflict('目标目录不可用')
    dest=parent/target_path.name
    if dest.is_symlink() or dest.exists():raise Conflict('目标文件已存在，请先核对')
    return expected,content,parent,dest,str(target_path)


def restore(store,project_id,asset_id,source_id,version,script_id,request_key):
    if not all(isinstance(x,str) and x for x in (asset_id,source_id,script_id,request_key)) or type(version) is not int:
        raise ValueError('需要素材、来源、段落版本和请求 ID')
    if len(request_key)>200 or asset_id==source_id:raise ValueError('恢复请求无效')
    eid='asset-restore-'+hashlib.sha256(request_key.encode()).hexdigest()
    request={'asset_id':asset_id,'source_id':source_id,'version':version,'script_id':script_id}
    path=store.path_for(project_id);state=store.get(project_id)
    if state.get('source_conflict') or state.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(state)
    with engine_lock(root):
        with store.connect(path,True) as db:
            existing=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if existing:
                old=json.loads(existing['payload'])
                if old.get('request')!=request:raise Conflict('请求 ID 已用于其他素材恢复')
                if existing['state']=='completed':return {'id':eid,'state':'completed','asset_id':asset_id}
                raise Conflict('素材恢复结果待核对')
            expected,_,_,_,target_path=_inputs(store,db,path,root,request)
            store.event(db,'asset_file_restored',{'request':request,'sha256':expected,'target_path':target_path},'pending',eid)
            store.touch(db)
        with store.connect(path,True) as db:
            digest,content,parent,dest,current_path=_inputs(store,db,path,root,request)
            if digest!=expected or current_path!=target_path:raise Conflict('恢复前素材记录已变化')
            fd,tmp=tempfile.mkstemp(prefix='.flow-restore-',dir=parent)
            try:
                with os.fdopen(fd,'wb') as out:
                    out.write(content);out.flush();os.fsync(out.fileno())
                try:os.link(tmp,dest,follow_symlinks=False)
                except FileExistsError as exc:raise Conflict('目标文件已出现，未覆盖') from exc
            finally:
                try:os.unlink(tmp)
                except FileNotFoundError:pass
            db.execute("UPDATE events SET state='completed',updated=datetime('now') WHERE id=? AND state='pending'",(eid,))
            store.touch(db)
    return {'id':eid,'state':'completed','asset_id':asset_id}


def recover(store):
    """Resolve pending intents from observed bytes; never copy or overwrite."""
    for project in store.list():
        if project.get('legacy'):continue
        path=Path(project['path'])
        try:
            with store.connect(path) as db:
                if not db.execute("SELECT 1 FROM events WHERE kind='asset_file_restored' AND state IN ('pending','conflict')").fetchone():continue
            root=project_engine_dir(project)
            with engine_lock(root),store.connect(path,True) as db:
                for row in db.execute("SELECT id,state,payload FROM events WHERE kind='asset_file_restored' AND state IN ('pending','conflict')").fetchall():
                    try:
                        payload=json.loads(row['payload']);request=payload['request'];rel=Path(payload['target_path'])
                        expected=payload['sha256']
                        if rel.is_absolute() or '..' in rel.parts or not re.fullmatch(r'[0-9a-f]{64}',expected):raise ValueError()
                        target=db.execute('SELECT path,segment_id,script_id,state FROM assets WHERE id=?',(request['asset_id'],)).fetchone()
                        segment=db.execute('SELECT version,script_id FROM segments WHERE id=?',(target['segment_id'],)).fetchone() if target else None
                        binding=db.execute("""SELECT json_extract(payload,'$.asset_sha256') FROM events
                            WHERE kind='art_bind' AND state='completed' AND json_extract(payload,'$.asset_record_id')=?
                            ORDER BY rowid DESC LIMIT 1""",(request['asset_id'],)).fetchone()
                        raw=path/rel
                        if raw.is_symlink():raise ValueError()
                        dest=raw.resolve()
                        if not dest.is_relative_to(path.resolve()) or not target or target['path']!=str(rel):raise ValueError()
                        if not dest.exists():state='aborted' if row['state']=='pending' else 'conflict'
                        elif (not dest.is_file() or not binding or binding[0]!=expected or target['state'] not in ('candidate','selected') or not segment or segment['version']!=request['version'] or
                              segment['script_id']!=request['script_id'] or target['script_id']!=request['script_id']):state='conflict'
                        else:
                            _,content=_image_bytes(path,str(rel))
                            state='completed' if hashlib.sha256(content).hexdigest()==expected else 'conflict'
                    except (OSError,ValueError,TypeError,KeyError,RuntimeError):state='conflict'
                    if state==row['state']:continue
                    db.execute("UPDATE events SET state=?,updated=datetime('now') WHERE id=?",(state,row['id']))
                    store.touch(db)
        except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):continue


def monitor(store,stop,interval=10):
    while not stop.wait(interval):
        try:recover(store)
        except (OSError,ValueError,sqlite3.Error):continue
