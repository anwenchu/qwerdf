"""Controlled, recoverable writes of the project's creative handoff."""
import hashlib
import json
import re

from .engine import engine_lock, project_engine_dir, write_atomic
from .production_script import beat_ids, verify
from .store import Conflict


def digest(data):return hashlib.sha256(data).hexdigest()


def source(db, path, script_id, *, allow_paused=False):
    project=db.execute('SELECT * FROM project').fetchone()
    if (project['paused'] and not allow_paused) or project['legacy'] or project['state']=='讨论':raise Conflict('项目已暂停或剧本尚在讨论')
    if not allow_paused:
        from .segment_control import require_active
        require_active(db, None)
    if project['script_id']!=script_id:raise Conflict('正式剧本版本已变化')
    if db.execute("SELECT 1 FROM events WHERE kind IN ('script_impact_pending','script_sync_pending') AND state='pending'").fetchone():raise Conflict('剧本影响或同步尚未核对')
    root=project_engine_dir({**dict(project),'path':str(path)})
    workflow=root/'workflow.json'
    try:
        hold=json.loads(workflow.read_text(encoding='utf-8')).get('hold') if workflow.is_file() else None
        text,marker=verify(db,root,script_id)
        engine_project=json.loads((root/'project.json').read_text(encoding='utf-8'))
    except Conflict:raise
    except (OSError,ValueError,UnicodeError,TypeError,AttributeError) as exc:raise Conflict('无法核对引擎剧本或创作设置') from exc
    if hold:raise Conflict('引擎停止标记仍生效')
    if not isinstance(engine_project,dict):raise Conflict('引擎创作设置格式无效')
    return root,text,marker['sha256'],engine_project


def _story(project, story, beats):
    """Check the same story contract used by the director before mutating the handoff."""
    if 'film_review' not in project:
        return
    import subprocess
    from .child_environment import environment
    from .engine import ENGINE, python_binary
    source = ("import sys,json,film_story\n"
              "p,story,beats=json.load(sys.stdin)\n"
              "if isinstance(story,dict) and 'callbacks' in story and not hasattr(film_story,'validate_callbacks'):\n"
              "    raise ValueError('当前共享引擎不支持跨场呼应，请先同步 AutoDrama-Lite')\n"
              "if film_story.enabled(p): film_story.validate_story(story,beats)")
    settings = {key: project.get(key) for key in ('film_review','creative_version','creative_policy')}
    try:
        result = subprocess.run([python_binary(), '-B', '-c', source], cwd=ENGINE/'skills/nc-drama/scripts',
                                input=json.dumps([settings,story,beats]), capture_output=True,
                                env=environment(), text=True, timeout=10)
    except (OSError,subprocess.SubprocessError) as exc:
        raise Conflict('无法核对整片创作设计') from exc
    if result.returncode:
        detail=(result.stderr.strip().splitlines() or ['未返回原因'])[-1]
        raise Conflict('整片创作设计未通过：'+detail[:360])


def scope_versions(db,affected):
    rows=db.execute('SELECT id,version,script_id FROM segments ORDER BY id').fetchall()
    by_id={r['id']:r for r in rows}
    if affected is not None:
        if not isinstance(affected,list) or any(not isinstance(x,str) for x in affected) or len(set(affected))!=len(affected):raise ValueError('受影响段落列表无效')
        if any(x not in by_id for x in affected):raise ValueError('受影响段落不存在')
        rows=[by_id[x] for x in affected]
    return [{'id':r['id'],'version':r['version'],'script_id':r['script_id']} for r in rows]


def invalidate(store,db,project_id,affected=None):
    segments=db.execute('SELECT * FROM segments').fetchall()
    if affected is not None:segments=[r for r in segments if r['id'] in affected]
    for row in segments:
        store.invalidate_creative_segment(db,row,'创作交接或人物风格已变化，需要重新审查')
        db.execute("UPDATE assets SET state='needs_review' WHERE segment_id=? AND kind IN ('image','video','reference') AND state IN ('candidate','selected')",(row['id'],))
    if affected is None:
        db.execute("UPDATE assets SET state='needs_review' WHERE segment_id IS NULL AND kind IN ('image','video','reference') AND state IN ('candidate','selected')")
    if segments:store.invalidate_previews(db)
    if segments:store.schedule_art_followup(db,project_id,[r['id'] for r in segments],reason='创作设定变更需重新制作')


def apply(store, project_id, script_id, expected, content, note, request_key, affected=None):
    if not isinstance(script_id,str) or not script_id:raise ValueError('需要正式剧本 ID')
    if not isinstance(expected,str) or not (expected=='missing' or re.fullmatch(r'[0-9a-f]{64}',expected)):raise ValueError('需要当前创作文件 SHA256 或 missing')
    if not isinstance(content,dict) or content.get('version')!=1:raise ValueError('创作交接必须为 version 1 对象')
    if not isinstance(note,str) or not note.strip():raise ValueError('需要记录修改原因')
    if not isinstance(request_key,str) or not request_key.strip() or len(request_key)>200:raise ValueError('需要唯一请求 ID')
    request={'script_id':script_id,'expected':expected,'content':content,'note':note.strip()}
    if affected is not None:request['affected']=affected
    fingerprint=digest(json.dumps(request,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode())
    eid='creative-write-'+digest(request_key.encode());path=store.path_for(project_id)
    status=store.get(project_id)
    if status.get('source_conflict') or status.get('engine_hold'):raise Conflict('项目来源或停止状态需先核对')
    root=project_engine_dir(status)
    with engine_lock(root):
        with store.connect(path,True) as db:
            existing=db.execute('SELECT state,payload FROM events WHERE id=?',(eid,)).fetchone()
            if existing:
                payload=json.loads(existing['payload'])
                if payload.get('fingerprint')!=fingerprint:raise Conflict('请求 ID 已用于不同的创作修改')
                if existing['state']=='completed':return {'id':eid,'state':'completed','sha256':payload['after_sha256']}
                raise Conflict('该请求尚未完成或已中止，请先核对记录')
            actual_root,script_text,script_hash,engine_project=source(db,path,script_id)
            if actual_root!=root:raise Conflict('引擎目录已变化')
            if store.pending_storyboard_write(db):raise Conflict('已有创作或分镜写入结果待核对')
            from .paper_cut import current, needs_plan
            project = db.execute('SELECT * FROM project').fetchone()
            if needs_plan(db, project) and not current(db, script_id):
                raise Conflict('请先用 paper-cut 登记全稿纸面分镜，再完成创作交接')
            versions=scope_versions(db,affected)
            if content.get('script_sha256')!=script_hash:raise Conflict('创作交接未绑定实际正式剧本')
            beats=content.get('beats');characters=content.get('characters')
            expected_beats=beat_ids(script_text)
            if not isinstance(beats,list) or any(not isinstance(x,dict) for x in beats) or [x.get('id') for x in beats]!=expected_beats:
                raise Conflict('创作节拍与剧本编号不一致')
            cast=engine_project.get('characters',[])
            if not isinstance(characters,list) or any(not isinstance(x,dict) for x in characters) or not isinstance(cast,list) or any(not isinstance(x,dict) for x in cast) or [x.get('id') for x in characters]!=[x.get('id') for x in cast]:
                raise Conflict('创作人物与引擎人物设置不一致')
            _story(engine_project,content.get('story'),expected_beats)
            file=root/'creative.json'
            if file.is_symlink():raise Conflict('创作交接不能是符号链接')
            try:raw=file.read_bytes();before_hash=digest(raw);before=json.loads(raw)
            except FileNotFoundError:before_hash='missing';before=None
            except (OSError,ValueError) as exc:raise Conflict('无法读取现有创作交接') from exc
            if before_hash!=expected:raise Conflict('创作交接已变化，请重新读取')
            after=(json.dumps(content,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode()
            unchanged=before==content
            payload={'fingerprint':fingerprint,'script_id':script_id,'before_sha256':expected,
                     'after_sha256':expected if unchanged else digest(after),'note':note.strip(),'before':before,'after':content,'target':'creative.json',
                     'affected':affected,'scope_versions':versions}
            store.event(db,'creative_write',payload,'completed' if unchanged else 'pending',eid);store.touch(db)
            if unchanged:return {'id':eid,'state':'completed','sha256':expected}
        with store.connect(path,True) as db:
            _,_,_,current_project=source(db,path,script_id)
            if current_project!=engine_project:raise Conflict('引擎人物或创作设置已变化')
            if scope_versions(db,affected)!=versions:raise Conflict('受影响段落版本已变化')
            try:current=digest(file.read_bytes())
            except FileNotFoundError:current='missing'
            if current!=expected:raise Conflict('写入前创作交接已变化')
            write_atomic(file,after.decode('utf-8'))
            db.execute("UPDATE events SET state='completed',updated=datetime('now') WHERE id=? AND state='pending'",(eid,))
            invalidate(store,db,project_id,affected);store.touch(db)
    return {'id':eid,'state':'completed','sha256':payload['after_sha256']}
