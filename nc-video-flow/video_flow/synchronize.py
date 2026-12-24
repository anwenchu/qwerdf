"""Reconcile committed settings with the engine without overwriting unknown edits."""
import json
import subprocess
from .engine import prepare, sync_video_settings
from .store import now


def _result(store, project_id, event_id, error, field, expected):
    path=store.path_for(project_id)
    with store.connect(path, True) as db:
        row=db.execute('SELECT script_id FROM project').fetchone()
        if row[field] != expected:
            return
        if error:
            result=db.execute("UPDATE events SET error=?,updated=? WHERE id=? AND state='pending' AND error!=?", (str(error),now(),event_id,str(error)))
        else:
            result=db.execute("UPDATE events SET state='completed',error='',updated=? WHERE id=? AND state='pending'", (now(),event_id))
        if result.rowcount: store.touch(db)


def sync_scripts(store, project_id):
    project=store.get(project_id)
    if project['paused'] or project['legacy'] or project['state'] == '讨论': return
    pending=store.events(project_id,'script_sync_pending','pending')
    current=next((e for e in pending if json.loads(e['payload']).get('script_id')==project['script_id']),None)
    if not current: return
    try: prepare(project)
    except (ValueError,OSError) as exc: _result(store,project_id,current['id'],exc,'script_id',project['script_id']); return
    _result(store,project_id,current['id'],None,'script_id',project['script_id'])


def sync_video(store, project_id):
    """Serialize the local provider write with edits and claims. The engine lock never waits."""
    from .settings import pending_video, submitting, validate
    path = store.path_for(project_id)
    with store.connect(path, True) as db:
        event = pending_video(db)
        if not event:
            return True
        project = dict(db.execute('SELECT * FROM project').fetchone(), path=str(path))
        if project['legacy'] or submitting(db):
            return False
        try:
            data = json.loads(event['payload'])
            target = validate(data['model'], data['resolution'])
            if event['kind'] == 'video_settings_next':
                project['video_model'], project['video_resolution'] = target
            elif (project['video_model'],project['video_resolution']) != target:
                raise ValueError('待同步的视频设置与项目不一致')
            sync_video_settings(project)
        except (ValueError,OSError,KeyError,TypeError,AttributeError,subprocess.TimeoutExpired) as exc:
            error = str(exc) if isinstance(exc, ValueError) else '视频供应商配置暂时无法同步'
            result = db.execute("UPDATE events SET error=?,updated=? WHERE id=? AND error!=?",
                                (error,now(),event['id'],error))
            if result.rowcount:
                store.touch(db)
            return False
        if event['kind'] == 'video_settings_next':
            db.execute('UPDATE project SET video_model=?,video_resolution=?',target)
        db.execute("UPDATE events SET state='completed',error='',updated=? WHERE id=?", (now(),event['id']))
        store.touch(db)
        return True


def monitor(store, stop):
    handlers={'script_sync_pending':sync_scripts,
              'video_settings_sync_pending':sync_video,'video_settings_next':sync_video}
    while not stop.wait(5):
        try: projects=store.list(pending=tuple(handlers))
        except Exception: continue
        for project in projects:
            if project.get('legacy'): continue
            for kind,sync in handlers.items():
                if kind not in project['_pending']:continue
                try: sync(store,project['id'])
                except Exception:
                    # A damaged project or one failed operation must not starve
                    # other projects or unrelated settings in the same project.
                    continue
