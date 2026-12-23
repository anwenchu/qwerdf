"""Reconcile committed settings with the engine without overwriting unknown edits."""
import json
from .engine import prepare, sync_budget, sync_video_settings
from .store import now


def _result(store, project_id, event_id, error, field, expected):
    path=store.path_for(project_id)
    with store.connect(path, True) as db:
        row=db.execute('SELECT script_id,budget FROM project').fetchone()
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


def sync_budgets(store, project_id):
    project=store.get(project_id)
    if project['legacy']: return
    pending=store.events(project_id,'budget_sync_pending','pending')
    current=next((e for e in pending if json.loads(e['payload']).get('budget')==project['budget']),None)
    if not current: return
    try: sync_budget(project)
    except (ValueError,OSError) as exc: _result(store,project_id,current['id'],exc,'budget',project['budget']); return
    _result(store,project_id,current['id'],None,'budget',project['budget'])


def sync_video(store, project_id):
    project=store.get(project_id)
    if project['legacy']:return
    pending=store.events(project_id,'video_settings_sync_pending','pending')
    target={'model':project['video_model'],'resolution':project['video_resolution']}
    event=next((e for e in pending if json.loads(e['payload'])==target),None)
    if not event:return
    error=''
    try:sync_video_settings(project)
    except (ValueError,OSError) as exc:error=str(exc)
    with store.connect(store.path_for(project_id),True) as db:
        current=db.execute('SELECT video_model,video_resolution FROM project').fetchone()
        if (current['video_model'],current['video_resolution'])!=(target['model'],target['resolution']):return
        if error:
            result=db.execute("UPDATE events SET error=?,updated=? WHERE id=? AND state='pending' AND error!=?",(error,now(),event['id'],error))
        else:
            result=db.execute("UPDATE events SET state='completed',error='',updated=? WHERE id=? AND state='pending'",(now(),event['id']))
        if result.rowcount:store.touch(db)


def monitor(store, stop):
    handlers={'script_sync_pending':sync_scripts,'budget_sync_pending':sync_budgets,
              'video_settings_sync_pending':sync_video}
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
