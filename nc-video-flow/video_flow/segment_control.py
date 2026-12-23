"""User-controlled holds, independent of stage, revision, review and project pause."""
from . import run_control
from .store import Conflict


class SegmentPaused(Conflict):
    pass


def paused(db, segment_id):
    return bool(segment_id and db.execute(
        'SELECT 1 FROM segments WHERE id=? AND paused=1', (segment_id,)).fetchone())


def any_paused(db):
    return bool(db.execute('SELECT 1 FROM segments WHERE paused=1 LIMIT 1').fetchone())


def all_paused(db):
    return any_paused(db) and not db.execute('SELECT 1 FROM segments WHERE paused=0 LIMIT 1').fetchone()


def eligible_ids(db, ids):
    active = {r[0] for r in db.execute('SELECT id FROM segments WHERE paused=0')}
    return [sid for sid in ids if sid in active]


def default_target(segments):
    """Finish production before returning to an earlier segment waiting for the edit."""
    active = [s for s in segments if not s.get('paused') and s.get('status') != 'blocked'
              and s.get('stage') != '完成']
    production = next((s for s in active if s.get('stage') != '剪辑'), None)
    if production or any(s.get('paused') for s in segments):
        return production
    return next(iter(active), None)


def require_active(db, segment_id):
    if paused(db, segment_id) or (not segment_id and all_paused(db)):
        raise SegmentPaused('段落已暂停，请在工作台继续后再制作')


def require_job(db, kind, segment_id):
    if kind == 'edit' and any_paused(db):
        raise SegmentPaused('有暂停的段落，整片剪辑暂缓。可勾选已有视频的段落单独剪片')
    if kind == 'review' and segment_id:
        # Older target-duration projects have no paper edit and prepare their
        # text storyboard project-wide. Media and stage transitions stay paused.
        text_review = db.execute("""SELECT 1 FROM segments WHERE id=? AND (stage='剧本' OR
                                  (stage='分镜' AND (SELECT api_seconds FROM project) IS NULL))""",
                                 (segment_id,)).fetchone()
        if text_review:
            return require_active(db, None)
    if kind in ('script', 'director'):
        require_active(db, None)  # Shared text planning is needed for the full timeline.
    else:
        require_active(db, segment_id)


def resume_if_needed(store, db, project, reason):
    """Use the existing handoff or wake the ordinary scheduler exactly once."""
    from .local_claim import next_event
    if (project['legacy'] or project['state'] == '讨论' or not project['script_id'] or all_paused(db)
            or run_control.current_handoff(db) or next_event(db, ready=False)
            or db.execute("SELECT 1 FROM jobs WHERE kind='codex' AND state IN ('queued','running','unknown')").fetchone()):
        return
    work = store.has_segment_work(db)
    if not work:
        if any_paused(db) or project['state']=='预览完成' or store.has_price_or_budget_wait(db):
            return
        if db.execute("""SELECT 1 FROM jobs WHERE kind IN ('video','video_retake')
                         AND state IN ('submitting','submitted','running','unknown')""").fetchone():
            return
    store.event(db, 'local_continuation', dict(project_id=project['id'], script_id=project['script_id'],
                fingerprint=store.production_fingerprint(db), attempt=1, reason=reason), 'pending')


def change(store, project_id, segment_id, action, version):
    from .single_run import policy
    if action not in ('pause', 'resume') or not isinstance(segment_id, str) or type(version) is not int:
        raise ValueError('需要段落、项目版本和暂停或继续操作')
    with store.connect(store.path_for(project_id), True) as db:
        project = db.execute('SELECT * FROM project').fetchone()
        if project['legacy'] or policy(db):
            raise Conflict('旧项目和单次执行不支持段落开关')
        if project['version'] != version:
            raise Conflict('项目已变化，请刷新后核对该段状态')
        segment = db.execute('SELECT * FROM segments WHERE id=?', (segment_id,)).fetchone()
        if not segment:
            raise Conflict('未找到当前项目中的段落')
        hold = action == 'pause'
        if bool(segment['paused']) != hold:
            db.execute('UPDATE segments SET paused=? WHERE id=?', (int(hold), segment_id))
            store.event(db, 'segment_paused' if hold else 'segment_resumed',
                        dict(segment_id=segment_id, position=segment['position'], script_id=segment['script_id']))
            if not project['paused']:
                resume_if_needed(store, db, project, '段落制作范围变更')
            store.touch(db)
        count, total = db.execute('SELECT sum(paused),count(*) FROM segments').fetchone()
        return dict(paused=hold, paused_count=count, total=total)
