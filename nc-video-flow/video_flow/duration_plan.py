"""Timing estimates. A plan never creates storyboard rows or authorizes a job."""
import json
import math

from . import api_timing, paper_cut
from .engine import project_engine_dir


def take_list(project, group):
    """Draft one source per setup. No submission."""
    from .settings import minimum_seconds
    minimum = minimum_seconds(project)
    limit = project['api_seconds']
    clips = []
    for n, shot in enumerate(group['shots'], 1):
        length = shot['seconds']
        # Reserve a dialogue handle until the performance schedule is written.
        seconds = max(minimum, math.ceil(length + .75 - 1e-9)) if api_timing.dynamic(project) else limit
        row = dict(position=n, **{k:v for k,v in shot.items() if k != 'seconds'})
        if length > limit or seconds > limit:
            row.update(split_at_pause=True, kept_seconds=length)
        else:
            row.update(edit={'in': 0, 'out': length}, seconds=seconds)
        clips.append(row)
    return clips


def adopt(store, project_id, version, allocation):
    """Migrate a paused paper edit before production, preserving every story segment."""
    from . import production_script, single_run
    from .av_media import read_json
    from .store import Conflict
    path = store.path_for(project_id)
    with store._timeline_write(path) as db:
        project = dict(db.execute('SELECT * FROM project').fetchone(), path=path)
        if (not project['paused'] or project['legacy'] or not project['api_seconds']
                or single_run.policy(db) or project['script_id'] != allocation['script_id']
                or allocation.get('approval_for_generation') is not False):
            raise Conflict('仅限暂停中、同一剧本且尚未制作的普通项目登记时长估算')
        if (store.pending_storyboard_write(db) or db.execute("""SELECT 1 FROM shots UNION ALL
                SELECT 1 FROM jobs WHERE state NOT IN ('completed','failed','cancelled') UNION ALL
                SELECT 1 FROM events WHERE state IN ('pending','unknown','conflict','running','submitting',
                    'submitted','queued','queued_local','sending','claimed_local') OR (state='claimed' AND NOT EXISTS (
                    SELECT 1 FROM jobs WHERE kind='codex' AND state IN ('failed','completed','cancelled')
                    AND request_key IN ('handoff:'||events.id,'local:'||events.id))) LIMIT 1""").fetchone()):
            raise Conflict('已有任务或分镜，不能整表修改时长')
        root = project_engine_dir(project)
        for filename, field in (('shots.json','shots'), ('tasks.json','takes'), ('assets.json','items')):
            if read_json(root / filename).get(field) != []:
                raise Conflict('已有制作记录，不能整表修改时长')
        _, marker = production_script.verify(db, root, project['script_id'])
        segments = db.execute('SELECT * FROM segments ORDER BY position').fetchall()
        paper = paper_cut.current(db, project['script_id'])
        groups = allocation['segments']
        if (not paper_cut.matches(paper, project, segments) or marker['sha256'] != paper['script_sha256']
                or paper['fingerprint'] != allocation['paper_cut_fingerprint']
                or [s['id'] for s in segments] != [g['id'] for g in groups]):
            raise Conflict('时长估算与当前预剪不符')
        paper_cut._check_replace(db, project, segments, version)
        from .settings import minimum_seconds
        ids = set()
        for segment, group in zip(segments, groups):
            for clip in group['clips']:
                if type(clip.get('seconds')) is int and clip['seconds'] < minimum_seconds(project):
                    raise ValueError(f"当前模型原片至少 {minimum_seconds(project)} 秒")
                if not clip['id'] or clip['id'] in ids:
                    raise ValueError('原片计划编号缺失或重复')
                ids.add(clip['id'])
            api_timing.validate_group(api_timing.MAX_SECONDS, segment, group['clips'], dynamic=True)
        before = None if api_timing.dynamic(project) else len(ids) * project['api_seconds']
        db.execute("UPDATE project SET duration_mode='dynamic',api_seconds=?", (api_timing.MAX_SECONDS,))
        store.event(db, 'duration_plan', dict(allocation, baseline_seconds=before))
        store.touch(db)


def saved(db, project, segments, paper=None):
    if not api_timing.dynamic(project) or not segments:
        return None
    row = db.execute("""SELECT payload FROM events WHERE kind='duration_plan' AND state='recorded'
                        ORDER BY rowid DESC LIMIT 1""").fetchone()
    if not row:
        return None
    data = json.loads(row[0])
    if data['script_id'] != project['script_id']:
        return None
    paper = paper or paper_cut.current(db, project['script_id'])
    if (paper_cut.matches(paper, project, segments) and data['paper_cut_fingerprint'] == paper['fingerprint']
            and [s['id'] for s in data['segments']] == [s['id'] for s in segments]):
        return data


def planned_lengths(db, project, segment_id, engine_ids):
    """Use existing allocations first. A new one-to-one shoot can inherit paper windows."""
    segments = db.execute('SELECT * FROM segments ORDER BY position').fetchall()
    paper = paper_cut.current(db, project['script_id'])
    data = saved(db, project, segments, paper)
    if data:
        clips = next(group['clips'] for group in data['segments'] if group['id'] == segment_id)
    elif paper_cut.matches(paper, project, segments):
        group = next(g for g in paper['segments'] if g['id'] == segment_id)
        clips = [dict(c, from_paper=True) for c in take_list(project, group)]
    else:
        return {}
    return dict(zip(engine_ids, clips)) if len(engine_ids) == len(clips) else {}


def _from_board(db, project, segments):
    if not db.execute('SELECT 1 FROM shots LIMIT 1').fetchone():
        return []
    root = project_engine_dir(project)
    native = api_timing.native_audio(root)
    board = root / 'shots.json'
    if board.is_symlink():
        return []
    raw = json.loads(board.read_bytes())['shots']
    by_id = {shot['id']: shot for shot in raw}
    if len(by_id) != len(raw):
        return []
    groups = {}
    for ref in db.execute('SELECT segment_id,engine_id,title FROM shots ORDER BY position,id'):
        groups.setdefault(ref['segment_id'], []).append(ref)
    result = []
    for segment in segments:
        refs = groups.get(segment['id'])
        if not refs or any(r['engine_id'] not in by_id for r in refs):
            continue
        shots = [by_id[r['engine_id']] for r in refs]
        api_timing.validate_group(project['api_seconds'], segment, shots, dynamic=True, native=native)
        clips = [dict(id=shot['id'], title=ref['title'], seconds=shot['seconds'], edit=shot['edit'],
                      paper_range='', reason='') for shot, ref in zip(shots, refs)]
        result.append(dict(id=segment['id'], clips=clips))
    return result


def summary(db, project, segments):
    if not api_timing.dynamic(project) or not segments:
        return None
    try:
        data = saved(db, project, segments)
        groups = _from_board(db, project, segments)
        source = 'storyboard'
        if not groups and data:
            groups = data['segments']
            source = 'plan'
        if not groups:
            return None
        for group in groups:
            clips = group['clips']
            count, total = len(clips), sum(c['seconds'] for c in clips)
            group.update(count=count, total_seconds=total,
                         kept_seconds=math.fsum(map(api_timing.kept_seconds, clips)))
        count = sum(g['count'] for g in groups)
        total = sum(g['total_seconds'] for g in groups)
        previous = data.get('baseline_seconds') if data and source == 'plan' else None
        return dict(source=source, count=count, total_seconds=total, segments=groups,
                    kept_seconds=math.fsum(g['kept_seconds'] for g in groups),
                    baseline_seconds=previous)
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        # An incomplete edit cannot give a meaningful estimate or block the dashboard.
        return None
