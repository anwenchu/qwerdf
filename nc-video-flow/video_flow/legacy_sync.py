"""Refresh the read-only index of an existing AutoDrama project; never mutates its source files."""
import hashlib
import json
import time
from pathlib import Path
from .importer import _media, index_reference_history, legacy_video_state
from .store import now, uid

FILES = ('project.json', 'shots.json', 'assets.json', 'tasks.json', 'workflow.json', 'reviews.json', 'script.md')


def _snapshot(root):
    data = {}
    for name in FILES:
        path = root / name
        data[name] = path.read_bytes() if path.is_file() else b''
    return data


def _fingerprint(data):
    h = hashlib.sha256()
    for name in FILES:
        h.update(name.encode()); h.update(b'\0'); h.update(hashlib.sha256(data[name]).digest())
    return h.hexdigest()


def held_source_conflict(root, baseline):
    """Compare held migrated sources to their migration baseline without writing them."""
    try:
        first=_snapshot(root);second=_snapshot(root)
        if _fingerprint(first)!=_fingerprint(second):
            return '原项目文件正在变化，请稍后核对'
        backup=(root/'.video-flow-pre-migration-project.json').read_bytes()
        original=json.loads(backup);current=json.loads(first['project.json'])
        original.pop('auto_flow',None);current.pop('auto_flow',None)
        if original!=current:return '原项目配置发生变化，现有索引需核对'
        first['project.json']=backup
        if _fingerprint(first)!=baseline:return '原项目来源文件发生变化，现有索引需核对'
        return ''
    except (OSError,ValueError,TypeError,AttributeError):
        return '无法核对原项目来源文件，请检查备份及项目文件'


def sync(store, project_id):
    root=store.path_for(project_id); data=_snapshot(root); fingerprint=_fingerprint(data)
    if not all(data[name] for name in ('project.json','shots.json','assets.json','tasks.json','script.md')):
        raise ValueError('旧项目缺少状态文件')
    shots=json.loads(data['shots.json']).get('shots',[])
    asset_map={a.get('id'):a for a in json.loads(data['assets.json']).get('items',[])}
    tasks=json.loads(data['tasks.json']).get('takes',[])
    if _fingerprint(_snapshot(root)) != fingerprint:
        return  # A producer is writing; wait for a stable read.
    with store.connect(root, True) as db:
        project=db.execute('SELECT * FROM project').fetchone()
        if not project['legacy']: return
        last=db.execute("SELECT payload FROM events WHERE kind='legacy_sync' ORDER BY rowid DESC LIMIT 1").fetchone()
        if last and json.loads(last['payload']).get('fingerprint')==fingerprint:
            changed=False
            for source in tasks:
                if source.get('status') not in ('downloaded','approved') or not source.get('id'):continue
                existing_job=db.execute('SELECT state FROM jobs WHERE request_key=?',('legacy:'+source['id'],)).fetchone()
                if existing_job and existing_job['state']!=legacy_video_state(root,source)[0]:changed=True;break
            if not changed:return
        existing=db.execute('SELECT shots.* FROM shots JOIN segments ON shots.segment_id=segments.id ORDER BY segments.position,shots.position').fetchall()
        if [x['engine_id'] for x in existing] != [x.get('id') for x in shots]:
            db.execute("UPDATE project SET state='旧项目·分镜变化待核对'")
            store.event(db,'legacy_sync',{'fingerprint':fingerprint,'conflict':'镜头顺序或数量发生变化，未覆盖原索引'})
            store.touch(db); return
        source_groups=[]; cursor=0.0
        for source in shots:
            group=' / '.join(str(x) for x in (source.get('beat_refs') or ['未分节']))
            timeline=source.get('timeline') or {}
            start=float(timeline.get('start',cursor)); end=float(timeline.get('end',start+float(source.get('seconds',0))))
            if not source_groups or source_groups[-1]['title'] != group:
                source_groups.append({'title':group,'start':start,'end':end})
            else:
                source_groups[-1]['end']=end
            cursor=end
        mapped=[dict(x) for x in db.execute('SELECT title,start,end FROM segments ORDER BY position')]
        if mapped != source_groups:
            db.execute("UPDATE project SET state='旧项目·分段时间变化待核对'")
            store.event(db,'legacy_sync',{'fingerprint':fingerprint,'conflict':'段落节拍或时间发生变化，未覆盖原索引'})
            store.touch(db); return
        script=data['script.md'].decode('utf-8')
        previous=db.execute('SELECT content FROM scripts WHERE id=?',(project['script_id'],)).fetchone()
        if previous and previous['content'] != script:
            sid=uid('v');ts=now()
            db.execute('INSERT INTO scripts(id,content,state,note,created) VALUES(?,?,?,?,?)',(sid,script,'imported','旧项目来源剧本已更新，需核对',ts))
            db.execute("UPDATE project SET script_id=?,state='旧项目·剧本变化待核对'",(sid,))
            db.execute("UPDATE segments SET script_id=?,version=version+1,status='待核对',issue='旧项目剧本已变化，相关素材和审查待核对'",(sid,))
        project=db.execute('SELECT * FROM project').fetchone();ts=now()
        by_engine={x['engine_id']:x for x in existing}
        for source in shots:
            shot=by_engine[source['id']];frame=source.get('first_frame')
            db.execute('UPDATE shots SET title=? WHERE id=?',(source.get('purpose') or source['id'],shot['id']))
            if _media(root,frame):
                previous_frame=db.execute("SELECT id,path FROM assets WHERE shot_id=? AND kind='image' AND state='原有绑定'",(shot['id'],)).fetchall()
                if not any(a['path']==frame for a in previous_frame):
                    db.execute("UPDATE assets SET state='历史候选' WHERE shot_id=? AND kind='image' AND state='原有绑定'",(shot['id'],))
                    segment=db.execute('SELECT version FROM segments WHERE id=?',(shot['segment_id'],)).fetchone()
                    db.execute('INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,review,created) VALUES(?,?,?,?,?,?,?,?,?,?)',(uid('a'),shot['segment_id'],shot['id'],'image',frame,project['script_id'],segment['version'],'原有绑定','uninspected',ts))
            segment=db.execute('SELECT version FROM segments WHERE id=?',(shot['segment_id'],)).fetchone()
            index_reference_history(db,root,source,asset_map,shot['segment_id'],shot['id'],project['script_id'],segment['version'],ts)
        for source in tasks:
            shot=by_engine.get(source.get('shot_id')); take=source.get('id')
            if not shot or not take: continue
            state,detail=legacy_video_state(root,source)
            current=db.execute('SELECT id FROM jobs WHERE request_key=?',('legacy:'+take,)).fetchone()
            if current:
                db.execute('UPDATE jobs SET state=?,remote_id=?,detail=?,updated=? WHERE id=?',(state,source.get('remote_id'),detail,ts,current['id']))
            else:
                seg=db.execute('SELECT version FROM segments WHERE id=?',(shot['segment_id'],)).fetchone()
                db.execute('INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,remote_id,cost,created,updated,detail,request_key,engine_take) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (uid('j'),shot['segment_id'],shot['id'],'video',state,project['script_id'],seg['version'],source.get('remote_id'),'0',ts,ts,detail,'legacy:'+take,take))
            file=source.get('file')
            if _media(root,file) and not db.execute('SELECT 1 FROM assets WHERE path=? AND shot_id=?',(file,shot['id'])).fetchone():
                seg=db.execute('SELECT version FROM segments WHERE id=?',(shot['segment_id'],)).fetchone()
                db.execute('INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,review,created) VALUES(?,?,?,?,?,?,?,?,?,?)',(uid('a'),shot['segment_id'],shot['id'],'video',file,project['script_id'],seg['version'],'历史候选','uninspected',ts))
        store.event(db,'legacy_sync',{'fingerprint':fingerprint,'shots':len(shots),'takes':len(tasks)})
        store.touch(db)


def monitor(store, stop):
    while not stop.wait(10):
        for project in store.list():
            if not project.get('legacy'): continue
            try: sync(store,project['id'])
            except (OSError,ValueError,KeyError): pass
