"""Build the pre-local-dispatch handoff shape for compatibility tests only."""


def as_legacy_handoff(store, project_id, event_id):
    with store.connect(store.path_for(project_id), True) as db:
        changed = db.execute("""UPDATE events SET payload=json_remove(payload,'$.dispatch')
            WHERE id=? AND kind='script_confirmed' AND state='pending'
            AND json_extract(payload,'$.dispatch')='local'""",(event_id,)).rowcount
        if changed != 1:
            raise AssertionError('expected one new pending script confirmation')
    return event_id


def confirm_legacy(store, project_id, script_id, event_id):
    store.confirm_script(project_id, script_id, event_id)
    return as_legacy_handoff(store, project_id, event_id)
