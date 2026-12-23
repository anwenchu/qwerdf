"""Verify a migrated hold release without modifying engine files or tasks."""
import hashlib
import json
from .engine import engine_lock
from .legacy_sync import FILES, _fingerprint, _snapshot, held_source_conflict
from .store import Conflict


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def stable(root):
    first=_snapshot(root);second=_snapshot(root)
    if _fingerprint(first)!=_fingerprint(second):raise Conflict('原项目文件正在变化，请稍后核对')
    return first


def capture(store, project_id):
    root=store.path_for(project_id)
    with engine_lock(root):
        project=store.get(project_id)
        if project['legacy'] or not project['paused'] or project['engine_dir']!='.':raise Conflict('仅暂停中的已迁移旧项目可记录基线')
        with store.connect(root,True) as db:
            migration=db.execute("SELECT payload FROM events WHERE kind='legacy_migrated' ORDER BY rowid DESC LIMIT 1").fetchone()
            if not migration:raise Conflict('找不到迁移记录')
            info=json.loads(migration['payload'])
            if not info.get('hold_preserved'):raise Conflict('迁移时没有保留停止标记')
            conflict=held_source_conflict(root,info['source_fingerprint'])
            if conflict:raise Conflict(conflict)
            data=stable(root);workflow=json.loads(data['workflow.json']);hold=workflow.get('hold')
            if not hold:raise Conflict('原停止标记已不存在，无法建立可信基线')
            conflict=held_source_conflict(root,info['source_fingerprint'])
            if conflict:raise Conflict(conflict)
            history=workflow.get('history',[])
            if not isinstance(history,list):raise Conflict('引擎历史记录格式无效')
            baseline={'hold_hash':digest(hold),'files':{name:hashlib.sha256(data[name]).hexdigest() for name in FILES if name!='workflow.json'},
                      'workflow_hash':digest({k:v for k,v in workflow.items() if k not in ('hold','history')}),
                      'history_hash':digest(history)}
            prior=db.execute("SELECT payload FROM events WHERE kind='hold_baseline' ORDER BY rowid DESC LIMIT 1").fetchone()
            if prior:
                previous=json.loads(prior['payload'])
                if any(baseline.get(k)!=v for k,v in previous.items()):raise Conflict('已有停止基线与当前状态不同，请先核对')
                if previous==baseline:return
            if _fingerprint(stable(root))!=_fingerprint(data):raise Conflict('记录基线期间来源已变化')
            store.event(db,'hold_baseline',baseline);store.touch(db)


def reconcile(store, project_id, note):
    if not isinstance(note,str) or not note.strip():raise ValueError('需要记录核对说明')
    root=store.path_for(project_id)
    with engine_lock(root), store.connect(root,True) as db:
        project=db.execute('SELECT * FROM project').fetchone()
        if project['legacy'] or not project['paused'] or project['engine_dir']!='.':raise Conflict('仅暂停中的已迁移旧项目可核对')
        record=db.execute("SELECT payload FROM events WHERE kind='hold_baseline' ORDER BY rowid DESC LIMIT 1").fetchone()
        if not record:raise Conflict('缺少停止标记原始基线，不能自动确认解除记录')
        baseline=json.loads(record['payload']);data=stable(root);workflow=json.loads(data['workflow.json'])
        if 'workflow_hash' not in baseline or 'history_hash' not in baseline:raise Conflict('停止基线缺少工作流校验，不能自动确认解除记录')
        if workflow.get('hold'):raise Conflict('引擎停止标记仍生效')
        history=workflow.get('history')
        if not isinstance(history,list) or not history or not isinstance(history[-1],dict):raise Conflict('缺少可核实的引擎解除记录')
        release=history[-1]
        if release.get('event')!='release' or not str(release.get('user_evidence') or '').strip() or digest(release.get('old_hold'))!=baseline['hold_hash']:
            raise Conflict('解除记录缺少真实依据或与原停止标记不一致')
        if digest({k:v for k,v in workflow.items() if k not in ('hold','history')})!=baseline['workflow_hash'] or digest(history[:-1])!=baseline['history_hash']:
            raise Conflict('引擎工作流或原有历史发生其他变化，需先核对')
        for name in FILES:
            if name!='workflow.json' and hashlib.sha256(data[name]).hexdigest()!=baseline['files'].get(name):
                raise Conflict('原项目来源已变化，需先核对：'+name)
        current=_fingerprint(data)
        if _fingerprint(stable(root))!=current:raise Conflict('核对期间原项目来源已变化')
        store.event(db,'hold_release_reconciled',{'source_fingerprint':current,'hold_hash':baseline['hold_hash'],
                    'release_hash':digest(release),'note':note.strip()})
        store.touch(db)


def matches(root, payload):
    try:return _fingerprint(stable(root))==payload['source_fingerprint']
    except (OSError,ValueError,TypeError,KeyError,Conflict):return False
