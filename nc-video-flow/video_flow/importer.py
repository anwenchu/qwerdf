"""Import an existing AutoDrama project as a paused, non-destructive read-only snapshot."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from .store import DB_NAME, SCHEMA, Store, amount, now, uid, Conflict

SOURCE_FILES = ('project.json', 'shots.json', 'assets.json', 'tasks.json', 'workflow.json', 'reviews.json', 'script.md')


def filehash(path):
    if not path.exists(): return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _media(root, relative):
    if not relative or not isinstance(relative, str): return False
    p = Path(relative)
    if p.is_absolute(): return False
    target = (root / p).resolve()
    return target.is_relative_to(root) and target.is_file()


def legacy_video_state(root, take):
    states={'submitted':'submitted','running':'running','submitting':'unknown','submission_unknown':'unknown',
            'remote_succeeded':'submitted','downloaded':'completed','approved':'completed',
            'submission_rejected':'failed','failed':'failed'}
    status=take.get('status')
    if status in ('downloaded','approved') and not _media(root,take.get('file')):
        return 'unknown', '旧任务：'+str(status)+'；记录称已下载，但文件缺失或路径不可用，待核对'
    return states.get(status,'unknown'), '旧任务：'+str(status or '未知')+'；审核结论需核对'


def preview_kind(file, target_seconds):
    """Only label a historical video as a full preview if its real duration matches."""
    ffprobe = os.environ.get('FFPROBE_BIN', str(Path.home() / 'Downloads/github/AutoDrama-Lite/.venv/bin/ffprobe'))
    try:
        result = subprocess.run([ffprobe, '-v', 'error', '-show_entries', 'format=duration', '-of',
                                 'default=noprint_wrappers=1:nokey=1', str(file)],
                                capture_output=True, text=True, timeout=15)
        duration = float(result.stdout.strip())
        if result.returncode == 0 and abs(duration - float(target_seconds)) <= max(2, float(target_seconds)*.03):
            return 'preview'
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return 'fragment'


def index_reference_history(db, root, source_shot, asset_map, segment_id, shot_id, script_id, version, timestamp):
    """Index every existing referenced candidate, including referenced character/scene assets."""
    stack = list(source_shot.get('art_refs') or [])
    seen = set()
    while stack:
        ref = stack.pop()
        if ref in seen: continue
        seen.add(ref)
        item = asset_map.get(ref) or {}
        stack.extend(x for x in item.get('references', []) if isinstance(x, str))
        kind = 'image' if item.get('kind') == 'frame' else 'reference'
        for candidate in item.get('candidates', []):
            relative = candidate.get('file')
            if not _media(root, relative): continue
            if db.execute('SELECT 1 FROM assets WHERE shot_id=? AND path=?', (shot_id, relative)).fetchone(): continue
            state = '历史选定参考' if candidate.get('id') == item.get('selected') else '历史候选'
            db.execute('INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,review,created) VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (uid('a'),segment_id,shot_id,kind,relative,script_id,version,state,'uninspected',timestamp))


def import_legacy(store, project_path, retake_budget):
    root = Path(project_path).expanduser().resolve()
    if root.parent != store.root or not root.is_dir():
        raise ValueError('旧项目必须是当前项目根目录下的直接子目录')
    if (root / DB_NAME).exists():
        with sqlite3.connect(root / DB_NAME) as db:
            row = db.execute('SELECT id FROM project').fetchone()
        if not row: raise Conflict('已有看板状态文件无法读取')
        return store.get(row[0])
    if (root / '项目状态.md').exists():
        raise Conflict('旧项目已有同名状态文件，不能自动覆盖')
    fd = None; lockpath = root / '.operation.lock'; tmp = None; owns_lock = False
    try:
        try:
            fd = os.open(lockpath, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            owns_lock = True
        except FileExistsError:
            raise Conflict('旧项目正在使用或存在操作锁，请先核实')
        os.write(fd, str(os.getpid()).encode()); os.close(fd); fd = None
        hashes = {name:filehash(root/name) for name in SOURCE_FILES}
        if any(hashes[x] is None for x in ('project.json','shots.json','assets.json','tasks.json','script.md')):
            raise ValueError('缺少旧项目必要文件，不能导入')
        project=json.loads((root/'project.json').read_text(encoding='utf-8'))
        shots=json.loads((root/'shots.json').read_text(encoding='utf-8')).get('shots',[])
        assets=json.loads((root/'assets.json').read_text(encoding='utf-8')).get('items',[])
        tasks=json.loads((root/'tasks.json').read_text(encoding='utf-8')).get('takes',[])
        workflow=json.loads((root/'workflow.json').read_text(encoding='utf-8')) if (root/'workflow.json').exists() else {}
        script=(root/'script.md').read_text(encoding='utf-8')
        if not shots or not all(s.get('id') for s in shots): raise ValueError('旧项目没有可识别的镜头')
        budget=str(amount(retake_budget)); pid=uid('p'); sid=uid('v'); ts=now()
        outfd, tmppath=tempfile.mkstemp(prefix='.video-flow-import-',suffix='.sqlite3',dir=root)
        os.close(outfd);tmp=Path(tmppath)
        db=sqlite3.connect(tmp); db.row_factory=sqlite3.Row
        try:
            db.executescript(SCHEMA)
            db.execute('INSERT INTO project(id,name,duration,aspect,budget,state,paused,script_id,created,updated,legacy,engine_dir) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                       (pid,project.get('title') or root.name,int(project.get('target_seconds') or 60),project.get('ratio') or '9:16',budget,'旧项目·待核对',1,sid,ts,ts,1,'.'))
            db.execute('INSERT INTO scripts(id,content,state,note,created) VALUES(?,?,?,?,?)',
                       (sid,script,'imported','从旧项目原样导入；未改变原有审核结论',ts))
            asset_map={x.get('id'):x for x in assets}
            shot_ids={}; segment_for={}; previous=None; segment_id=None; position=0; seg_shots=0; cursor=0.0
            for shot in shots:
                refs=shot.get('beat_refs') or []
                group=tuple(str(x) for x in refs) or ('未分节',)
                timeline=shot.get('timeline') or {}
                start=float(timeline.get('start',cursor)); end=float(timeline.get('end',start+float(shot.get('seconds',0))))
                if end <= start: raise ValueError('旧项目镜头时间无效：'+str(shot['id']))
                if group != previous:
                    position+=1;segment_id=uid('s');seg_shots=0
                    title=' / '.join(group)
                    db.execute('INSERT INTO segments(id,position,title,start,end,stage,status,script_id,issue) VALUES(?,?,?,?,?,?,?,?,?)',
                               (segment_id,position,title,start,end,'分镜','待核对',sid,'旧项目只读接入；原有审查和未知任务需核对'))
                    previous=group
                else:
                    db.execute('UPDATE segments SET end=? WHERE id=?',(end,segment_id))
                seg_shots+=1; hid=uid('h'); shot_ids[shot['id']]=hid;segment_for[shot['id']]=segment_id
                db.execute('INSERT INTO shots(id,segment_id,position,title,engine_id,status,issue) VALUES(?,?,?,?,?,?,?)',
                           (hid,segment_id,seg_shots,shot.get('purpose') or shot['id'],shot['id'],'待核对',''))
                frame=shot.get('first_frame')
                if _media(root,frame):
                    db.execute('INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,review,created) VALUES(?,?,?,?,?,?,?,?,?,?)',
                               (uid('a'),segment_id,hid,'image',frame,sid,1,'原有绑定','uninspected',ts))
                index_reference_history(db,root,shot,asset_map,segment_id,hid,sid,1,ts)
                cursor=end
            for t in tasks:
                sh=t.get('shot_id');hid=shot_ids.get(sh);seg=segment_for.get(sh)
                if not hid: continue
                state,detail=legacy_video_state(root,t);take=t.get('id') or uid('old')
                db.execute('INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,remote_id,cost,created,updated,detail,request_key,engine_take) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                           (uid('j'),seg,hid,'video',state,sid,1,t.get('remote_id'),'0',ts,ts,detail,'legacy:'+take,take))
                if _media(root,t.get('file')):
                    db.execute('INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,review,created) VALUES(?,?,?,?,?,?,?,?,?,?)',
                               (uid('a'),seg,hid,'video',t['file'],sid,1,'历史候选','uninspected',ts))
            for f in sorted((root/'outputs').glob('*.mp4'), key=lambda x: x.stat().st_mtime) if (root/'outputs').is_dir() else []:
                rel=str(f.relative_to(root))
                if _media(root,rel):
                    kind=preview_kind(f,project.get('target_seconds') or 60)
                    db.execute('INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,review,created) VALUES(?,?,?,?,?,?,?,?,?,?)',(uid('a'),None,None,kind,rel,sid,None,'历史预览','uninspected',ts))
            info={'shots':len(shots),'assets':len(assets),'takes':len(tasks),'hold':bool(workflow.get('hold')),
                  'unknown':sum(1 for t in tasks if t.get('shot_id') in shot_ids and legacy_video_state(root,t)[0]=='unknown'),
                  'timeline_seconds':cursor,'target_seconds':project.get('target_seconds')}
            db.execute('INSERT INTO events(id,kind,payload,state,created,updated,error) VALUES(?,?,?,?,?,?,?)',
                       (uid('e'),'legacy_import',json.dumps(info,ensure_ascii=False),'recorded',ts,ts,''))
            db.commit()
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        finally: db.close()
        if hashes != {name:filehash(root/name) for name in SOURCE_FILES}:
            raise Conflict('导入期间旧项目发生变化，未写入看板状态，请重试')
        # link() fails if another process created the destination, unlike replace().
        os.link(tmp, root / DB_NAME)
        tmp.unlink();tmp=None
        store.refresh_snapshot(root)
        return store.get(pid)
    finally:
        if fd is not None: os.close(fd)
        if tmp is not None:
            tmp.unlink(missing_ok=True)
            Path(str(tmp)+'-wal').unlink(missing_ok=True);Path(str(tmp)+'-shm').unlink(missing_ok=True)
        if owns_lock and lockpath.exists():
            # Only remove a lock created by this invocation.
            try:
                if lockpath.read_text() == str(os.getpid()): lockpath.unlink()
            except OSError: pass


def reclassify_previews(store, project_id):
    """Repair imported preview labels only; original media and engine records stay untouched."""
    root = store.path_for(project_id)
    with store.connect(root, True) as db:
        project = db.execute('SELECT * FROM project').fetchone()
        if not project['legacy']:
            raise Conflict('只能修正旧项目的导入预览')
        rows = db.execute("SELECT id,path FROM assets WHERE kind IN ('preview','fragment') AND segment_id IS NULL").fetchall()
        for asset in rows:
            target = (root / asset['path']).resolve()
            if not target.is_relative_to(root) or not target.is_file():
                continue
            db.execute('UPDATE assets SET kind=? WHERE id=?', (preview_kind(target, project['duration']), asset['id']))
        store.touch(db)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('project');p.add_argument('--root',required=True);p.add_argument('--retake-budget',required=True)
    a=p.parse_args(); result=import_legacy(Store(a.root),a.project,a.retake_budget)
    print(json.dumps({'project_id':result['id'],'path':result['path'],'state':result['state'],
                      'segments':len(result['segments']),'shots':len(result['shots']),
                      'assets':len(result['assets']),'jobs':len(result['jobs'])},ensure_ascii=False))

if __name__=='__main__': main()
