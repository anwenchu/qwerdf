"""Manual, local-only selection edits. No production claim, asset promotion or billing."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import subprocess

from . import delivery, engine
from .av_media import read_json, sha
from .preview_runner import output_path
from .store import Conflict, uid


def _sources(db, project, root):
    """Map only current assets to their original downloaded takes, never a preview."""
    board = read_json(root/'shots.json')['shots']
    shots = {s['id']: s for s in board}
    takes = read_json(root/'tasks.json')['takes']
    by_take = {t['id']: t for t in takes}
    if len(shots) != len(board) or len(by_take) != len(takes):
        raise ValueError('分镜或视频编号重复')
    proof = {row[0]: json.loads(row[1]) for row in db.execute(
        """SELECT id,payload FROM events WHERE kind='video_download_verified' AND state='recorded'""")}
    assets = {a['id']:a for a in project['assets'] if a['kind']=='video' and a.get('usable')}
    choices = {}
    for job in project['jobs']:
        if job['kind'] not in ('video','video_retake') or job['state'] != 'completed':
            continue
        receipt = proof.get('video-download-'+job['id'], {})
        asset = assets.get(receipt.get('asset_id'))
        take = by_take.get(job['engine_take'])
        if not asset or not take or take.get('status') not in ('downloaded','approved'):
            continue
        if any(job[k] != asset[k] for k in ('segment_id','shot_id','segment_version','script_id')):
            continue
        expected = dict(job_id=job['id'], asset_id=asset['id'], shot_key=asset['shot_id'], shot_id=take['shot_id'],
                        engine_take=take['id'], sha256=take['sha256'], path=asset['path'], script_id=asset['script_id'],
                        segment_id=asset['segment_id'], segment_version=asset['segment_version'])
        if any(receipt.get(k) != v for k,v in expected.items()):
            continue
        file = root/take['file']
        if (file != Path(project['path'])/asset['path'] or not file.is_relative_to(root)
                or file.resolve() != file or Path(take['file']).is_absolute()):
            continue
        choices.setdefault(asset['shot_id'], []).append((asset, take))
    return shots, choices


def _clips(segment, refs, board, choices):
    clips = []
    for ref in refs:
        name = ref['engine_id']
        shot = board.get(name)
        if not shot:
            raise ValueError(f'{name or ref["title"]} 缺少分镜')
        matching = [(a,t) for a,t in choices.get(ref['id'], ()) if a['segment_id'] == segment['id']
                    and t['shot_id']==name and shot.get('selected_take') in (None, '', t['id'])]
        selected = [(a,t) for a,t in matching if a['state']=='selected']
        if len(selected or matching) != 1:
            raise ValueError(f'{name} 缺少唯一可核验的当前原片')
        asset, take = (selected or matching)[0]
        clips.append(dict(shot=name, take=take['id'], source_sha256=take['sha256']))
    return clips


def collect(db, project):
    """Compute eligibility and ordered source references from the same board snapshot."""
    refs, sources = {}, {}
    for shot in project['shots']:
        refs.setdefault(shot['segment_id'], []).append(shot)
    data = None
    for segment in project['segments']:
        sid = segment['id']
        segment['cut_ready'] = False
        try:
            if project['legacy'] or project.get('single_run'):
                raise ValueError('旧项目和单次执行不能单独剪片')
            if not refs.get(sid):
                raise ValueError('待登记本段分镜')
            if segment['media']['videos'] != len(refs[sid]):
                raise ValueError(f"本段视频 {segment['media']['videos']}/{len(refs[sid])}，请先核对缺少的原片")
            if data is None:
                data = _sources(db, project, engine.project_engine_dir(project))
            sources[sid] = _clips(segment, refs[sid], *data)
            segment.update(cut_ready=True, cut_reason='')
        except ValueError as exc:
            segment['cut_reason'] = str(exc) if type(exc) is ValueError else '分镜文件待核对'
        except (OSError, KeyError, TypeError, AttributeError, RuntimeError):
            segment['cut_reason'] = '原片与下载记录待核对'
    return sources


def _info(pid, record):
    key = record['id']
    return dict(id=key, url=f'/api/projects/{pid}/segment-cut/{key}', filename=f'剪片-{key}.mp4',
                segments=record['segments'], duration=record['duration'])


def annotate(db, project):
    collect(db, project)
    row = db.execute("SELECT payload FROM events WHERE kind='segment_cut' AND state='completed' ORDER BY rowid DESC LIMIT 1").fetchone()
    if row:
        project['segment_cut'] = _info(project['id'], json.loads(row[0]))


def _target(path, key):
    if not re.fullmatch('j[0-9a-f]{32}', key):
        raise ValueError('剪片编号无效')
    file = path/'outputs'/f'segment-cut-{key}.mp4'
    if file.resolve() != file or file.is_symlink():
        raise ValueError('剪片目录或文件无效')
    return file


def movie(store, pid, key):
    path = store.path_for(pid)
    file = _target(path, key)
    with store.connect(path) as db:
        row = db.execute("SELECT payload FROM events WHERE id=? AND kind='segment_cut' AND state='completed'",
                         ('cut-'+key,)).fetchone()
    if not row or not file.is_file() or sha(file) != json.loads(row[0])['sha256']:
        raise Conflict('剪片不存在或文件已变化')
    return file


def _render(root, key, clips):
    script = engine.ENGINE/'skills/nc-drama/scripts'
    code = """import json,sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from common import read
from edit import render_selection
root = Path(sys.argv[2])
render_selection(root,read(root/'project.json'),read(root/'shots.json'),json.load(sys.stdin),sys.argv[3])
"""
    try:
        result = subprocess.run([engine.python_binary(), '-I', '-B', '-c', code, str(script), str(root), key],
                                input=json.dumps(clips), text=True, cwd=root, env=engine.environment(provider=False),
                                capture_output=True, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Conflict('本地剪辑未完成，请检查引擎和原片') from exc
    if result.returncode:
        raise Conflict('本地剪辑失败，请核对所选原片、剪点和音轨，未替换上次剪片')


def _snapshot(db, path, segment_ids, version=None):
    from . import board_read
    project = dict(db.execute('SELECT * FROM project').fetchone(), path=path)
    if version is not None and project['version'] != version:
        raise Conflict('项目已变化，请核对所选段落后再剪片')
    from .single_run import policy
    project.update(single_run=policy(db), assets=board_read.media_rows(db),
                   jobs=[dict(j) for j in db.execute("SELECT * FROM jobs WHERE kind IN ('video','video_retake')")])
    project['segments'] = segments = [dict(s) for s in db.execute('SELECT * FROM segments ORDER BY position,id')
                                      if s['id'] in segment_ids]
    if len(segments)!=len(segment_ids):
        raise Conflict('勾选中包含重复或已不存在的段落')
    project['shots'] = [dict(s) for s in db.execute('SELECT * FROM shots ORDER BY position,id') if s['segment_id'] in segment_ids]
    project['assets'] = [a for a in project['assets'] if a['segment_id'] in segment_ids]
    board_read.annotate_media(db, path, project, segments, project['assets'], project['shots'])
    groups = collect(db, project)
    ordered, clips = [], []
    for segment in segments:
        if not segment['cut_ready']:
            raise Conflict(f"第 {segment['position']} 段 · {segment['cut_reason']}")
        ordered.append((segment['id'],segment['position'],segment['version'],segment['script_id']))
        clips.extend(groups[segment['id']])
    return ordered, clips


@contextmanager
def _temporary_cut(root, key, clips):
    output = output_path(root, key)
    files = output, output.with_suffix('.json')
    if any(f.exists() or f.is_symlink() for f in files):
        raise Conflict('剪片临时文件已存在')
    try:
        _render(root, key, clips)
        yield output
    finally:
        # Only this request's private outputs, including an interrupted render.
        for file in files:
            file.unlink(missing_ok=True)


def create(store, pid, segment_ids, version):
    if (type(version) is not int or not isinstance(segment_ids,list) or not segment_ids
            or not all(isinstance(x,str) and x for x in segment_ids)):
        raise ValueError('请勾选一个或多个段落')
    path = store.path_for(pid)
    key = uid('j')
    target = _target(path, key)
    with store.connect(path) as db:
        root = engine.project_engine_dir(dict(db.execute('SELECT * FROM project').fetchone(), path=path))
    if not root.is_dir():
        raise Conflict('暂无可剪原片')
    with engine.engine_lock(root):
        with store.connect(path) as db:
            db.execute('BEGIN')
            ordered, clips = _snapshot(db, path, segment_ids, version)
        with _temporary_cut(root, key, clips) as output:
            record = delivery.capture(root, str(output.relative_to(root)), key)
            actual = record.get('clips', [])
            if not record['verified'] or len(actual) != len(clips):
                raise Conflict('剪片清单与所选原片不符，未发布剪片')
            for expected, clip in zip(clips, actual):
                if (clip['padding'] or clip['placeholder'] or clip['risks']
                        or any(clip[k] != v for k, v in expected.items())):
                    raise Conflict(f"{expected['shot']} 原片、剪点或声音待核对，未发布剪片")
            result = dict(id=key, segments=[s[1] for s in ordered], segment_ids=[s[0] for s in ordered],
                          duration=record['timeline_duration'], sha256=record['output_sha256'])
            with store.connect(path, True) as db:
                if (ordered, clips) != _snapshot(db, path, segment_ids):
                    raise Conflict('剪片时所选段落或素材已变化，未替换上次剪片')
                target.parent.mkdir(exist_ok=True)
                if target.exists() or target.with_suffix('.json').exists():
                    raise Conflict('剪片文件已存在')
                output.with_suffix('.json').rename(target.with_suffix('.json'))
                output.rename(target)
                store.event(db, 'segment_cut', result, 'completed', 'cut-'+key)
                store.touch(db)
            return _info(pid, result)
