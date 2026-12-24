"""Migrate a previously indexed project in place, while keeping it paused."""
import hashlib
import json
import os
from pathlib import Path

from .engine import engine_lock, write_atomic
from .legacy_sync import sync, _snapshot, _fingerprint
from .store import Conflict


def migrate(store, project_id, evidence):
    evidence = str(evidence or '').strip()
    if not evidence:
        raise ValueError('迁移需要用户要求的真实依据')
    root = store.path_for(project_id)
    # Stop cooperative engine writers while comparing the indexed state with its source.
    with engine_lock(root):
        sync(store, project_id)
        project = store.get(project_id)
        if not project['legacy']:
            return project  # Existing migration is idempotent.
        if not project['paused'] or project['engine_dir'] != '.':
            raise Conflict('只有已暂停且使用原目录的旧项目可迁移')
        if project['state'] != '旧项目·待核对':
            raise Conflict('旧项目来源发生变化，需要先核对再迁移')
        before = _snapshot(root)
        if not all(before[name] for name in ('project.json','shots.json','assets.json','tasks.json','workflow.json','script.md')):
            raise ValueError('旧项目缺少迁移所需的来源文件')
        script = next((x for x in project['scripts'] if x['id']==project['script_id']), None)
        if not script or script['state'] != 'imported' or script['content'] != before['script.md'].decode('utf-8'):
            raise Conflict('导入剧本与旧项目来源不一致')
        last = next((x for x in project['events'] if x['kind']=='legacy_sync'), None)
        if not last or json.loads(last['payload']).get('fingerprint') != _fingerprint(before) or json.loads(last['payload']).get('conflict'):
            raise Conflict('旧项目索引尚未完成同步')
        config = json.loads(before['project.json'])
        existing = config.get('auto_flow')
        if existing and existing.get('migration_project_id') != project_id:
            raise Conflict('引擎已有自动模式配置，不能自动覆盖')
        policy = {'version':1,'authorized':True,
                  'same_issue_limit':2,'evidence':evidence,'migration_project_id':project_id}
        if existing and {k:v for k,v in existing.items() if k!='retake_budget_usd'} != policy:
            raise Conflict('已有迁移配置与当前依据不一致')
        marker = root / '.flow-script.json'
        marker_data = {'script_id':script['id'],'sha256':hashlib.sha256(before['script.md']).hexdigest(),
                       'migration_project_id':project_id}
        if marker.exists() and json.loads(marker.read_text(encoding='utf-8')) != marker_data:
            raise Conflict('已有剧本同步记录不匹配，不能覆盖')
        previous_marker = marker.read_bytes() if marker.exists() else None
        backup = root / '.video-flow-pre-migration-project.json'
        if backup.exists() and backup.read_bytes() != before['project.json']:
            # An interrupted prior migration may have written the managed config already.
            if not existing or existing.get('migration_project_id') != project_id:
                raise Conflict('已有迁移前配置备份与当前配置不同，不能覆盖')
        if not backup.exists():
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, 'wb') as out:
                    out.write(before['project.json']); out.flush(); os.fsync(out.fileno())
            except BaseException:
                backup.unlink(missing_ok=True)
                raise
        config['auto_flow'] = policy
        new_config = json.dumps(config,ensure_ascii=False,indent=2) + '\n'
        try:
            with store.connect(root, True) as db:
                current = db.execute('SELECT * FROM project').fetchone()
                if not current['legacy'] or not current['paused'] or current['script_id'] != project['script_id']:
                    raise Conflict('迁移期间项目状态发生变化')
                if _fingerprint(_snapshot(root)) != _fingerprint(before):
                    raise Conflict('迁移期间旧项目来源发生变化')
                write_atomic(root/'project.json',new_config)
                write_atomic(marker,json.dumps(marker_data,ensure_ascii=False))
                db.execute("UPDATE project SET legacy=0,state='已接入·暂停',paused=1,video_model=?,video_resolution=?",
                           (project['video_model'],project['video_resolution']))
                db.execute("UPDATE segments SET issue='旧素材和原审查待核对；保留原停止标记' WHERE issue='旧项目只读接入；原有审查和未知任务需核对'")
                db.execute("UPDATE assets SET state='needs_review' WHERE state='原有绑定'")
                db.execute("UPDATE assets SET state='historical' WHERE state IN ('历史候选','历史选定参考','历史预览')")
                store.event(db,'legacy_migrated',{'source_fingerprint':_fingerprint(before),
                            'script_id':script['id'],
                            'hold_preserved':bool(json.loads(before['workflow.json']).get('hold')),
                            'unknown_tasks':sum(j['state']=='unknown' for j in project['jobs']),
                            'evidence':evidence})
                store.touch(db)
        except BaseException:
            # Roll back only our own writes; never overwrite an intervening edit.
            try:
                if (root/'project.json').read_text(encoding='utf-8') == new_config:
                    write_atomic(root/'project.json',before['project.json'].decode('utf-8'))
                if marker.exists() and json.loads(marker.read_text(encoding='utf-8')) == marker_data:
                    if previous_marker is None: marker.unlink()
                    else: write_atomic(marker,previous_marker.decode('utf-8'))
            except (OSError, ValueError):
                pass
            raise
    return store.get(project_id)
