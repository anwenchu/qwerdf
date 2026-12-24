"""Link an edit to its actual sources. Delivery does not imply creative approval."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from .av_media import read_json, sha
from .engine import project_engine_dir


def _file(root, relative):
    path = Path(relative)
    if path.is_absolute() or '..' in path.parts:
        raise ValueError('预览文件路径无效')
    target = root.resolve() / path
    if target.resolve() != target or not target.is_file():
        raise ValueError('预览或原片丢失、路径异常')
    return target


def capture(root, relative, job_id):
    """Read outside the SQLite write lock. Older previews stay viewable, never billable proof."""
    output = _file(root, relative)
    record = {'path': relative, 'output_sha256': sha(output), 'clips': [], 'verified': False}
    try:
        raw = _file(root, str(Path(relative).with_suffix('.json'))).read_bytes()
        record['manifest_sha256'] = hashlib.sha256(raw).hexdigest()
        sidecar = json.loads(raw)
        if sidecar.get('preview') is not True or not isinstance(sidecar.get('clips'), list):
            raise ValueError('预览清单缺少镜头')
        record.update({key: sidecar.get(key) for key in
                       ('fps', 'frame_count', 'timeline_duration', 'preview_job_id', 'manifest_version', 'cut_mode', 'cut_decisions_sha256', 'cut_version')})
        allowed = ('shot', 'take', 'source_path', 'source_sha256', 'in', 'out', 'duration', 'frame_count',
                   'padding', 'placeholder', 'placeholder_kind', 'issues', 'risks', 'review')
        record['clips'] = [{k: row.get(k) for k in allowed} for row in sidecar['clips']]
        if (sidecar.get('manifest_version') != 2 or sidecar.get('preview_job_id') != job_id
                or sidecar.get('output_sha256') != record['output_sha256']):
            raise ValueError('清单版本、剪辑任务或预览摘要不匹配')
        # The settlement, cut navigator and review page share one timebase and
        # one interpretation of legacy prose and machine-readable risks.
        from .av_review import timeline
        parsed = timeline(sidecar['clips'], manifest=sidecar)
        for clip, actual, raw_clip in zip(record['clips'], parsed, sidecar['clips']):
            if 'input_fingerprint' in raw_clip:
                clip['input_fingerprint'] = raw_clip['input_fingerprint']
            for field in ('audio_in', 'title'):
                if field in raw_clip:
                    clip[field] = raw_clip[field]
            if 'picture_frames' in raw_clip:
                clip['picture_frames'] = raw_clip['picture_frames']
            if (not isinstance(clip['placeholder'], bool)
                    or not all(isinstance(clip[key], list) for key in ('risks','issues','padding'))):
                raise ValueError('剪辑清单未完整记录占位和风险')
            clip['risks'] = actual['risks']
            if not clip['placeholder'] and (not clip['take'] or not clip['source_path']
                    or not clip['source_sha256'] or not 0 <= clip['in'] < clip['out']
                    or not math.isclose(clip['out'] - clip['in'], clip['duration'], abs_tol=1e-6)):
                raise ValueError('清单中的候选、来源或入出点无效')
        if (type(record['frame_count']) is not int
                or not math.isclose(record['timeline_duration'], parsed[-1]['end'], abs_tol=1e-6)):
            raise ValueError('预览总帧数与分镜清单不符')
        if sidecar.get('score_status') in ('none','muted','outside','external','mixed'):
            record['score_status'] = sidecar['score_status']
        record['verified'] = True
    except (OSError, ValueError, OverflowError, TypeError, KeyError, AttributeError, RecursionError):
        record['note'] = '缺少与本次剪辑任务和实际输出匹配的完整清单'
    return record


def publish(store, db, job, asset, record):
    from .run_control import run_id
    # One publication and one manifest per edit, in the same transaction.
    data = dict(record, job_id=job['id'], asset_id=asset['id'], script_id=job['script_id'],
                run_id=run_id(db, job['script_id']),
                timeline_sha256=hashlib.sha256(job['input_snapshot'].encode()).hexdigest())
    store.event(db, 'preview_manifest', data, 'recorded', 'manifest-' + asset['id'])


def cut_problem(db, project, manifest, path):
    """The same clip lengths must hold after a render, recovery or handoff."""
    if not project['api_seconds']:
        return ''
    if not manifest.get('verified'):
        return '缺少可核对每段时长的有效剪辑清单'
    from .source_edit import frame_rate, validate_cut
    try:
        root = project_engine_dir(dict(project, path=path))
        config = read_json(root / 'project.json')
        if frame_rate(manifest.get('fps')) != frame_rate(config.get('fps')):
            return '剪辑清单与项目帧率不符'
        validate_cut(db, project, config, read_json(root / 'shots.json'), manifest['clips'], rendered=True, version=manifest.get('cut_version', 1))
    except ValueError as exc:
        return str(exc)
    except (OSError, KeyError, TypeError, RecursionError, OverflowError):
        return '无法核对当前分镜和剪辑清单'
    return ''


def single_issue(store, db, project, asset, policy):
    """An immutable reservation, verified download and actual cut must name the same take."""
    from . import payment, single_run
    root = store.path_for(project['id'])
    row = db.execute("SELECT payload FROM events WHERE id=? AND kind='preview_manifest'",
                     ('manifest-' + asset['id'],)).fetchone()
    if not row:
        return '缺少本次预览的剪辑清单'
    try:
        manifest = json.loads(row['payload'])
        clips = manifest['clips']
        if any(c['placeholder'] or c['placeholder_kind'] or c['padding'] for c in clips):
            return '预览含占位或末帧补足，不能作为单次交付'
        if not manifest['verified']:
            return '预览未能核实剪辑任务、帧数与输出摘要'
        if (manifest['run_id'], manifest['script_id'], manifest['asset_id'], manifest['path']) != (
                policy['run_id'], project['script_id'], asset['id'], asset['path']):
            return '预览与本次运行或定稿版本不符'
        if manifest['timeline_sha256'] != hashlib.sha256(store.timeline_snapshot(db).encode()).hexdigest():
            return '导出后时间线已变化'
        problem = cut_problem(db, project, manifest, root)
        if problem:
            return problem
        for name, digest in ((manifest['path'], manifest['output_sha256']),
                             (str(Path(manifest['path']).with_suffix('.json')), manifest['manifest_sha256'])):
            if sha(_file(root, name)) != digest:
                return '导出后预览或剪辑清单已变化'
        reservation = db.execute("SELECT payload FROM events WHERE kind='single_run_reservation' AND id=?",
                                 (single_run.RESERVATION,)).fetchone()
        if not reservation:
            return '缺少本轮视频预留记录'
        reserved = json.loads(reservation['payload'])
        paid = payment.delivery_receipt(db, reserved['job_id'])
        if (not paid or paid['job_id'] != reserved['job_id'] or paid['script_id'] != project['script_id']
                or paid['run_id'] != policy['run_id'] or reserved['run_id'] != policy['run_id']):
            return '本轮下载凭据与预留、请求或剧本不匹配'
        # Single-run policy allows one request and one shot. Never certify a montage of unrelated takes.
        shots = db.execute('SELECT id,engine_id FROM shots').fetchall()
        if len(shots) != 1 or len(clips) != 1 or (shots[0]['id'], shots[0]['engine_id']) != (paid['shot_key'], paid['shot_id']):
            return '单次剪辑镜头与本轮任务不符'
        clip = clips[0]
        if (clip['shot'], clip['take'], clip['source_sha256']) != (paid['shot_id'], paid['engine_take'], paid['sha256']):
            return '剪入的镜头、候选或原片摘要不属于本轮视频'
        # Earlier v2 manifests omitted this field. For new ones it must be the
        # very input fingerprint used to authorize the paid engine request.
        if 'input_fingerprint' in clip and clip['input_fingerprint']!=paid['input_sha256']:
            return '剪入原片的创作输入与本轮视频授权不符'
        if any(risk in ('stale_input', 'unverified_input', 'padded', 'placeholder') for risk in clip['risks']):
            return '剪入的原片版本或完整性待核对'
        production = project_engine_dir(dict(project, path=str(root)))
        source = _file(production, clip['source_path'])
        if source != _file(root, paid['path']) or sha(source) != paid['sha256']:
            return '剪入原片的路径或文件内容已变化'
        if abs(manifest['timeline_duration'] - float(project['duration'])) > 1 / manifest['fps'] + 1e-6:
            return '实际剪辑时长与单次目标不符'
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, OverflowError):
        return '单次交付记录或原片无法核对'
    return None


def attach_bindings(db, assets):
    """Expose only the stable identifiers. Do not include full manifests in board polling."""
    previews = {row['id']:row for row in assets if row['kind']=='preview'}
    if not previews:
        return
    for row in db.execute("""SELECT id,payload FROM events WHERE kind='preview_manifest' AND state='recorded'"""):
        key = row['id'].removeprefix('manifest-')
        if key not in previews:
            continue
        asset = previews[key]
        asset['delivery'] = {}
        try:
            data = json.loads(row['payload'])
            if (data['asset_id'],data['script_id'],data['path']) == (key,asset['script_id'],asset['path']):
                asset['delivery'] = {k:data.get(k) for k in ('output_sha256','manifest_sha256','job_id','verified')}
                if data.get('verified') and 'score_status' in data:
                    asset['delivery']['score_status'] = data['score_status']
        except (KeyError, ValueError, TypeError, RecursionError):
            continue


def verify_binding(asset, movie, *, media_sha=None):
    """A self-consistent replacement MP4/sidecar pair is not the published edit."""
    if 'delivery' not in asset:
        return  # Historical assets predate indexed publication.
    binding = asset['delivery']
    side = movie.with_suffix('.json')
    if (movie.is_symlink() or side.is_symlink() or not side.is_file() or not binding
            or binding.get('manifest_sha256') != sha(side)
            or binding.get('output_sha256') != (media_sha or sha(movie))):
        raise ValueError('预览或剪辑清单与发布记录不符，已停止定位，请核对原输出')
