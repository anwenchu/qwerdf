"""One immutable authorization per managed video job and local receipt recovery.

Do not store prompts, pixels, credentials or signed media URLs in authorizations.
The engine recomputes the digests from its actual request under its operation lock.
"""
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
from decimal import Decimal
from pathlib import Path

from . import api_timing, settings
from .engine import engine_lock, environment, project_engine_dir
from .segment_control import SegmentPaused, require_active
from .single_run import RESERVATION, matches_project, policy
from .store import Conflict, amount, now, uid

TARGET = settings.TARGETS['grok']
EVENT = 'video_authorization'
ACCEPTED = ('submitted', 'running', 'remote_succeeded', 'downloaded', 'approved', 'failed')
REJECTED_HTTP = (400, 401, 403, 404, 405, 413, 415, 422, 429)


def require_target(config):
    kind = config.get('kind') if isinstance(config, dict) else None
    target = settings.TARGETS.get(kind) if isinstance(kind, str) else None
    if not target or any(config.get(k) != v for k, v in target.items()):
        raise Conflict('受管视频仅允许官方 xAI 或火山方舟接口及对应密钥名')
    model = config.get('model')
    if model is not None and (not isinstance(model, str) or settings.MODELS.get(model, (None,))[0] != kind):
        raise Conflict('视频模型与供应商不匹配')


def digest(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def request_evidence(config, body, fingerprint):
    """Called both before the plan is redacted and on the final, unredacted body."""
    require_target(config)
    return {'body_sha256': digest(body), 'provider_sha256': digest(config), 'input_sha256': fingerprint,
            'aspect_ratio': body.get('aspect_ratio', body.get('ratio'))}


def spec_values(data):
    model, resolution = settings.validate(data['model'], data['resolution'])
    duration = Decimal(str(data['duration']))
    count = data['image_count']
    if (not duration.is_finite() or not settings.MODELS[model][1] <= duration <= 15
            or duration != int(duration) or type(count) is not int or count not in (0, 1)):
        raise Conflict('视频时长或首帧数量不符合模型要求')
    return model, resolution, duration, count


def spec(body):
    count = int(bool(body.get('image')))
    if 'content' in body:
        content = body['content']
        if (not isinstance(content, list) or len(content) not in (1, 2) or count
                or content[0].get('type') != 'text' or not content[0].get('text')
                or (len(content) == 2 and (content[1].get('type') != 'image_url'
                    or content[1].get('role') != 'first_frame' or not content[1].get('image_url', {}).get('url')))):
            raise Conflict('视频请求的提示词或首帧无法核对')
        count = len(content) - 1
    return spec_values(dict(body, image_count=count))


def request_spec(body):
    model, resolution, duration, count = spec(body)
    return dict(model=model, resolution=resolution, duration=int(duration), image_count=count)


def check_shot_spec(project, path, engine_id, request):
    if spec_values(request)[:2] != (project['video_model'], project['video_resolution']):
        raise Conflict('视频请求与当前项目规格不一致')
    if not api_timing.dynamic(project):
        if project['api_seconds'] and spec_values(request)[2] != project['api_seconds']:
            raise Conflict('视频请求时长与项目单次 API 设置不一致')
        return
    try:
        root = project_engine_dir(dict(project, path=path))
        matches = [s for s in _records(root, 'shots.json', 'shots') if s.get('id') == engine_id]
        if not engine_id or len(matches) != 1:
            raise Conflict('无法定位唯一的原片时长，请核对镜头编号')
        shot = matches[0]
        api_timing.validate_shot(project['api_seconds'], shot, dynamic=True, native=api_timing.native_audio(root))
        expected = (project['video_model'], project['video_resolution'], shot['seconds'], int(bool(shot.get('first_frame'))))
        if spec_values(request) != expected:
            raise Conflict(f'{engine_id} 请求与当前原片秒数、首帧输入或视频规格不符，请刷新后重新确认')
    except Conflict:
        raise
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError) as exc:
        raise Conflict(f'{engine_id} 原片时长或规格无法核对') from exc


def _record(db, job_id):
    row = db.execute("SELECT payload FROM events WHERE id=? AND kind=? AND state='recorded'",
                     ('video-authorization-' + job_id, EVENT)).fetchone()
    if not row:
        raise Conflict('没有可核验的原始视频授权')
    return json.loads(row['payload'])


def _issuer(path, project_id):
    from .service_identity import active_identity
    owner = active_identity(path)
    if not owner or (owner.get('scope'), owner.get('only_project')) not in (
            ('workspace', None), ('single_run', project_id)):
        raise Conflict('当前项目不在有效服务实例的提交授权范围内')
    return owner


def _manifest(db, job_id, engine_id, evidence, request, issued_at, issuer):
    job = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
    project = db.execute('SELECT * FROM project').fetchone()
    if not job or job['state'] != 'submitting' or job['kind'] not in ('video', 'video_retake'):
        raise Conflict('没有可提交的视频任务')
    require_active(db,job['segment_id'])
    from .video_policy import check_kind
    check_kind(db,job['shot_id'],job['kind'],job['issue_key'],job_id)
    path=Path(db.execute('PRAGMA database_list').fetchone()['file']).parent
    from .parallel import require_payment
    require_payment(db,path,project,job['segment_id'],job['shot_id'])
    if job['kind']=='video':
        from . import action_match
        action_match.check(db,path,project,job['shot_id'],job_id=job_id)
    from .retake import verify
    confirmation = verify(db,job)
    segment = db.execute('SELECT * FROM segments WHERE id=?', (job['segment_id'],)).fetchone()
    shot = db.execute('SELECT * FROM shots WHERE id=?', (job['shot_id'],)).fetchone()
    if (not project or project['paused'] or project['state'] == '讨论' or not segment or
            segment['stage'] != '视频' or segment['version'] != job['segment_version'] or
            segment['script_id'] != job['script_id'] or not shot or shot['segment_id'] != segment['id']
            or not engine_id or shot['engine_id'] != engine_id):
        raise Conflict('项目、镜头或段落版本已改变')
    if not all(re.fullmatch('[0-9a-f]{64}', evidence[k])
               for k in ('body_sha256', 'provider_sha256', 'input_sha256')):
        raise Conflict('视频请求缺少输入摘要')
    check_shot_spec(project, path, engine_id, request)
    if confirmation and confirmation['spec'] != request:
        raise Conflict('用户确认的视频规格已变化，请重新确认')
    run = policy(db)
    retake = job['kind'] == 'video_retake'
    if run or retake:
        if json.loads(job['detail'])['spec'] != request:
            raise Conflict('视频规格已变化')
    if run:
        from .run_control import terminal
        if (terminal(db) or job['script_id'] != project['script_id'] or run.get('duration') != spec_values(request)[2]
                or run.get('aspect') != evidence.get('aspect_ratio')
                or not matches_project(run, project)):
            raise Conflict('单次运行已结束或原授权规格缺失、已变化')
        reservation = db.execute("SELECT payload FROM events WHERE id=? AND kind='single_run_reservation' AND state='reserved'",
                                 (RESERVATION,)).fetchone()
        reserved = json.loads(reservation['payload']) if reservation else {}
        if (retake or reserved.get('job_id') != job_id or reserved.get('run_id') != run['run_id']
                or reserved.get('spec') != request):
            raise Conflict('视频请求与单次授权不符')
    return {
        'version': 3, 'issued_at': issued_at, 'project_id': project['id'], 'issuer': issuer,
        'confirmation': confirmation, 'source':confirmation['source'] if confirmation else ('single_run' if run else 'initial'),
        'run_id': run['run_id'] if run else project['script_id'], 'job_id': job_id,
        'project_script_id': project['script_id'], 'script_id': job['script_id'],
        'segment_id': job['segment_id'], 'segment_version': job['segment_version'],
        'shot_id': engine_id, 'shot_key': job['shot_id'], 'retake': retake,
        'issue_key': job['issue_key'] if retake else None, 'target': settings.TARGETS[settings.MODELS[request['model']][0]],
        'evidence': evidence, 'spec': request,
    }


def authorize(store, project_id, job, evidence, request):
    """Issue once, or return None if a pause deferred this unsent job."""
    path = store.path_for(project_id)
    issuer = _issuer(path, project_id)
    if issuer.get('pid') != os.getpid() or issuer != getattr(store, 'service_identity', None):
        raise Conflict('仅持有项目目录锁的工作台服务可以签发视频许可')
    from .runtime_settings import issuing
    with issuing(), store.connect(path, True) as db:
        if not store.owns_run(db):
            raise Conflict('单次项目仅允许原单项目服务签发视频许可')
        try:
            manifest = _manifest(db, job['id'], job['engine_id'], evidence, request, now(), issuer)
        except SegmentPaused:
            # The pause may have committed just after validate_video_handoff.
            # Do not roll back the same-job deferral by raising out of this transaction.
            current = db.execute('SELECT * FROM jobs WHERE id=?',(job['id'],)).fetchone()
            if current and store.defer_unissued_video(db, current):
                return None
            raise
        if manifest['project_id'] != project_id:
            raise Conflict('视频请求所属项目已变化')
        from .single_run import mark_issued
        mark_issued(db,manifest)
        store.event(db, EVENT, manifest, 'recorded', 'video-authorization-' + job['id'])
        store.touch(db)
    return manifest


def verify_final(db_path, permit, config, body, fingerprint):
    """Only invoked by the engine before recording a take, while holding the engine lock."""
    evidence = request_evidence(config, body, fingerprint)
    expected = permit.get('authorization')
    if (not isinstance(expected, dict) or expected.get('evidence') != evidence or
            expected.get('job_id') != permit.get('job_id') or expected.get('shot_id') != permit.get('shot_id') or
            expected.get('issue_key') != permit.get('issue_key') or expected.get('retake') is not permit.get('retake') or
            expected.get('version') != 3 or expected.get('target') != settings.TARGETS[config['kind']] or
            (config.get('model'),config.get('resolution')) != (body['model'],body['resolution']) or
            request_spec(body) != expected.get('spec')):
        raise Conflict('最终视频请求与一次性许可不一致')
    actual = expected['spec']
    with sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        from .project_registry import verify_payment
        verify_payment(db_path, db)
        saved = _record(db, permit['job_id'])
        issuer = _issuer(Path(db_path).parent, saved['project_id'])
        current = _manifest(db, permit['job_id'], permit['shot_id'], evidence, actual, expected['issued_at'], issuer)
        if digest(saved) != digest(expected) or digest(current) != digest(saved):
            raise Conflict('最终视频请求不符合原始授权')
    return 0, digest(saved)


def matching_take(takes, manifest):
    """Use only the original job, its exact request digest, and a unique remote receipt."""
    candidates = [t for t in takes if t.get('managed_job_id') == manifest['job_id']]
    if len(candidates) != 1:
        return None
    take = candidates[0]
    take_id = take.get('id')
    if (not isinstance(take_id, str) or not take_id.strip() or
            sum(t.get('id') == take_id for t in takes) != 1 or
            take.get('request_sha256') != digest(manifest) or take.get('shot_id') != manifest['shot_id'] or
            take.get('fingerprint') != manifest['evidence']['input_sha256'] or
            digest(take.get('provider')) != manifest['evidence']['provider_sha256']):
        return None
    require_target(take['provider'])
    if take.get('status') in ACCEPTED:
        remote = take.get('remote_id')
        if (not isinstance(remote, str) or not remote.strip() or remote != remote.strip()
                or sum(t.get('remote_id') == remote for t in takes) != 1):
            return None
    return take


def _check_job(db, job, manifest):
    project = db.execute('SELECT * FROM project').fetchone()
    shot = db.execute('SELECT engine_id,segment_id FROM shots WHERE id=?', (job['shot_id'],)).fetchone()
    if (not shot or manifest['job_id'] != job['id'] or manifest['project_id'] != project['id']
            or manifest['shot_key'] != job['shot_id'] or manifest['shot_id'] != shot['engine_id']
            or manifest['segment_id'] != job['segment_id'] or shot['segment_id'] != job['segment_id']
            or manifest['segment_version'] != job['segment_version'] or manifest['script_id'] != job['script_id']
            or manifest['retake'] != (job['kind'] == 'video_retake')
            or manifest['issue_key'] != (job['issue_key'] or None)):
        raise Conflict('原始视频许可与镜头任务不匹配')
    return project


def _records(root, name, key):
    source = root / name
    if source.is_symlink() or not source.is_file():
        raise Conflict('引擎凭据文件缺失或路径无效')
    rows = json.loads(source.read_text(encoding='utf-8'))[key]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise Conflict('引擎凭据格式无效')
    return rows


def no_submission_trace(root, manifest, original_takes):
    """Only an unchanged task list and no related charge support a local preflight failure."""
    with engine_lock(root):
        current = _records(root,'tasks.json','takes')
        if current != original_takes:
            return False
        ledger = root/'charges.json'
        charges = _records(root,'charges.json','entries') if manifest.get('version') == 2 and (ledger.exists() or ledger.is_symlink()) else []
        request_hash = digest(manifest)
        return not any(r.get('managed_job_id') == manifest['job_id'] or r.get('request_sha256') == request_hash
                       for r in current + charges)


def _charge(root, manifest, take):
    entries = _records(root, 'charges.json', 'entries')
    matches = [e for e in entries if e.get('id') == take['id'] or e.get('managed_job_id') == manifest['job_id']
               or e.get('request_sha256') == take['request_sha256']]
    if len(matches) != 1:
        raise Conflict('视频账目不唯一')
    entry = matches[0]
    if (entry.get('id') != take['id'] or entry.get('managed_job_id') != manifest['job_id']
            or entry.get('request_sha256') != digest(manifest) or entry.get('kind','video') != 'video'
            or entry.get('auto_retake',manifest['retake']) is not manifest['retake']
            or amount(entry.get('reserved_usd', manifest['max_amount'])) != amount(manifest['max_amount'])):
        raise Conflict('引擎账目与原始授权不符')
    return entry


def verified_rejection(db, path, job, engine_take):
    """A local hint, 408, 5xx, timeout or missing settlement never releases funds."""
    manifest = _record(db, job['id'])
    project = _check_job(db, job, manifest)
    root = project_engine_dir({**dict(project), 'path': str(path)})
    take = matching_take(_records(root, 'tasks.json', 'takes'), manifest)
    if (not take or take['id'] != engine_take or take.get('status') != 'submission_rejected'
            or take.get('remote_id') or type(take.get('http_status')) is not int
            or take['http_status'] not in REJECTED_HTTP or take.get('retryable_after_correction') is not True
            or db.execute('SELECT 1 FROM jobs WHERE id!=? AND engine_take=?', (job['id'],engine_take)).fetchone()):
        return False
    if manifest.get('version') == 3:
        return True
    charge = _charge(root, manifest, take)
    return charge.get('state') == 'rejected' and amount(charge.get('settled_usd')) == 0


def _reconcile(store, path, job_id, takes):
    with store.connect(path, True) as db:
        job = db.execute("SELECT * FROM jobs WHERE id=? AND state='unknown' AND kind IN ('video','video_retake')",
                         (job_id,)).fetchone()
        if not job:
            return
        manifest = _record(db, job_id)
        project = _check_job(db, job, manifest)
        take = matching_take(takes, manifest)
        if take and take.get('status') == 'submission_rejected':
            if not verified_rejection(db, path, job, take['id']):
                return
            store._settle_unaccepted(db,project['id'],job,'已核对供应商明确拒收，未受理',take['id'])
            store.event(db, 'video_rejection_recovered', {'job_id':job_id, 'engine_take':take['id'],
                                                         'http_status':take['http_status']})
            return True
        if not take or take.get('status') not in ACCEPTED:
            return
        if ((job['engine_take'] and job['engine_take'] != take['id']) or
                (job['remote_id'] and job['remote_id'] != take['remote_id']) or
                db.execute("SELECT 1 FROM jobs WHERE id!=? AND (engine_take=? OR remote_id=?)",
                           (job_id, take['id'], take['remote_id'])).fetchone()):
            return
        db.execute("""UPDATE jobs SET state='submitted',acceptance='accepted',engine_take=?,remote_id=?,
                      detail='已核对原始视频回执，仅继续查询和下载',updated=? WHERE id=?""",
                   (take['id'], take['remote_id'], now(), job_id))
        db.execute("""UPDATE events SET state='completed',error='',updated=? WHERE id=? AND kind='video_dispatch'
                      AND state IN ('unknown','claimed')""", (now(), 'video-dispatch-' + job_id))
        store.event(db, 'video_receipt_recovered', {'job_id': job_id, 'engine_take': take['id']})
        store.touch(db)
        return True


def recover_project(store, project):
    """A pre-crash engine can still be writing its receipt during startup."""
    if project.get('legacy'):
        return False
    recovered = False
    try:
        path = store.path_for(project['id'])
        if path.resolve() != Path(project['path']).resolve():
            return False
        with store.connect(path) as db:
            pending = db.execute("""SELECT j.id,e.payload FROM jobs j JOIN events e ON e.id='video-authorization-' || j.id
                                     WHERE j.kind IN ('video','video_retake') AND j.state='unknown'
                                     AND e.kind='video_authorization' AND e.state='recorded'""").fetchall()
        if not pending:
            return False
        from .submission_permit import quarantine_legacy
        quarantine_legacy(store,project,project_engine_dir(project))
        source = project_engine_dir(project) / 'tasks.json'
        if source.is_symlink() or not source.is_file():
            return False
        takes = json.loads(source.read_text(encoding='utf-8'))['takes']
        for row in pending:
            try:
                # An unconfirmed receipt must not cause a write or snapshot
                # refresh on each poll. Recheck inside the write transaction.
                take = matching_take(takes, json.loads(row['payload']))
                if take and take.get('status') in (*ACCEPTED, 'submission_rejected'):
                    with engine_lock(source.parent):
                        latest = _records(source.parent,'tasks.json','takes')
                        if matching_take(latest, json.loads(row['payload'])) == take and _reconcile(store, path, row['id'], latest):
                            recovered = True
            except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
                logging.warning('视频回执无法唯一核验，保留原状态，任务 %s', row['id'])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        logging.warning('视频回执恢复跳过不可核验的项目 %s', project['id'])
    return recovered


def recover(store):
    """Local only. Never queue a submission or guess a match for older jobs."""
    for project in store.list():
        recover_project(store, project)


def _bound_take(db, root, job_id):
    """Use the original accepted IDs, never the project's current candidate selection."""
    job = db.execute("""SELECT j.*,s.engine_id FROM jobs j JOIN shots s ON s.id=j.shot_id
                        AND s.segment_id=j.segment_id WHERE j.id=? AND j.kind IN ('video','video_retake')
                        AND j.state IN ('submitted','running')""", (job_id,)).fetchone()
    if not job or not job['engine_take'] or not job['remote_id'] or db.execute(
            'SELECT 1 FROM jobs WHERE id!=? AND (engine_take=? OR remote_id=?)',
            (job_id,job['engine_take'],job['remote_id'])).fetchone():
        raise Conflict('原受理回执缺失或重复')
    takes = _records(root,'tasks.json','takes')
    manifest = None
    if db.execute('SELECT 1 FROM events WHERE id=?', ('video-authorization-'+job_id,)).fetchone():
        manifest = _record(db,job_id)
        _check_job(db,job,manifest)
        take = matching_take(takes,manifest)
        if not take or take.get('status') not in ACCEPTED:
            raise Conflict('原授权与最新视频回执不符')
        if manifest.get('version') == 2:  # Original immutable legacy receipt.
            charge = _charge(root,manifest,take)
            if (charge.get('state') not in ('reserved','settled') or charge.get('kind') != 'video'
                    or 'reserved_usd' not in charge or 'auto_retake' not in charge
                    or (charge['state']=='settled' and amount(charge.get('settled_usd')) > amount(manifest['max_amount']))):
                raise Conflict('引擎受理账目不完整')
    else:
        # Older imports do not have service permits. They must still match the
        # stored shot/take/remote triple, and may never impersonate a managed job.
        candidates = [t for t in takes if t.get('id') == job['engine_take'] or t.get('remote_id') == job['remote_id']]
        if (len(candidates) != 1 or policy(db) or any(t.get('managed_job_id') == job_id for t in takes)
                or any(k in candidates[0] for k in ('managed_job_id','request_sha256'))):
            raise Conflict('无法确认旧项目候选身份')
        take = candidates[0]
    if ((take.get('id'),take.get('remote_id'),take.get('shot_id')) !=
            (job['engine_take'],job['remote_id'],job['engine_id']) or take.get('status') not in ACCEPTED):
        raise Conflict('候选、镜号或远端任务已改变')
    return job, take, manifest


def poll_snapshot(store, project_id, job_id):
    path = store.path_for(project_id)
    with store.connect(path) as db:
        project = db.execute('SELECT * FROM project').fetchone()
        if project['id'] != project_id:
            raise Conflict('项目身份已变化')
        root = project_engine_dir({**dict(project), 'path':str(path)})
        job, take, _ = _bound_take(db, root, job_id)
        return root, dict(job), take


def _decodable(file):
    """Decode the video stream into ffmpeg's null sink. A container header is insufficient."""
    env = environment(provider=False)
    result = subprocess.run([env.get('FFMPEG_BIN','ffmpeg'),'-nostdin','-v','error','-xerror',
                             '-protocol_whitelist','file','-f','mov','-i',str(file),'-map','0:v:0',
                             '-an','-sn','-dn','-nostats','-progress','pipe:1','-f','null','-'],
                            timeout=60,env=env,capture_output=True)
    return result.returncode == 0 and bool(re.search(rb'(?m)^frame=\s*[1-9]\d*\s*$',result.stdout))


def _media(root, take):
    relative = Path(take['file'])
    file = root / relative
    if (relative.is_absolute() or '..' in relative.parts or file.suffix.lower() != '.mp4'
            or file.resolve() != file or not file.is_relative_to(root) or not file.is_file()
            or not re.fullmatch('[0-9a-f]{64}',take.get('sha256') or '')):
        raise Conflict('视频路径或文件摘要无效')
    h = hashlib.sha256()
    with file.open('rb') as data:
        for chunk in iter(lambda: data.read(512*1024), b''):
            h.update(chunk)
    if h.hexdigest() != take['sha256']:
        raise Conflict('视频文件与下载摘要不符')
    return file


def _proof(job, manifest, asset_id, path, sha):
    return {'job_id':job['id'], 'segment_id':job['segment_id'], 'segment_version':job['segment_version'],
            'script_id':job['script_id'], 'shot_id':job['engine_id'], 'shot_key':job['shot_id'],
            'engine_take':job['engine_take'], 'remote_id':job['remote_id'], 'asset_id':asset_id,
            'path':path, 'sha256':sha, 'run_id':manifest['run_id'] if manifest else None,
            'request_sha256':digest(manifest) if manifest else None}


def complete_download(store, project_id, job_id, root, expected):
    """Decode outside both locks. Recheck the file and receipt before one atomic publication."""
    file = _media(root,expected)
    if not _decodable(file):
        raise Conflict('下载结果缺少可解码视频')
    path = store.path_for(project_id)
    relative = str(file.relative_to(path.resolve()))
    with engine_lock(root):
        _media(root,expected)
        with store.connect(path, True) as db:
            job, take, manifest = _bound_take(db,root,job_id)
            project = db.execute('SELECT * FROM project').fetchone()
            if (project['id'] != project_id or project_engine_dir({**dict(project),'path':str(path)}) != root
                    or take != expected or take['status'] not in ('downloaded','approved')):
                raise Conflict('解码期间素材或任务已变化')
            rows = db.execute("""SELECT id FROM assets WHERE kind='video' AND path=? AND segment_id=?
                                 AND shot_id=? AND segment_version=? AND script_id=?""",
                              (relative,job['segment_id'],job['shot_id'],job['segment_version'],job['script_id'])).fetchall()
            if len(rows)>1:
                raise Conflict('候选的视频资产重复，需核对')
            if rows:
                asset_id = rows[0]['id']
            else:
                seg = db.execute('SELECT * FROM segments WHERE id=?',(job['segment_id'],)).fetchone()
                current = (seg['version'],seg['script_id']) == (job['segment_version'],job['script_id'])
                asset_id = uid('a')
                db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,state,review,created)
                              VALUES(?,?,?,'video',?,?,?,?,'uninspected',?)""",
                           (asset_id,job['segment_id'],job['shot_id'],relative,job['script_id'],
                            job['segment_version'],'candidate' if current else 'historical',now()))
                if current:
                    store.invalidate_previews(db)
                    if seg['stage']=='视频':
                        store.invalidate_passed_review(db,seg,'当前阶段新增素材，需要重新审查整个段落')
            store.event(db,'video_download_verified',_proof(job,manifest,asset_id,relative,take['sha256']),
                        'recorded','video-download-'+job_id)
            db.execute("UPDATE jobs SET state='completed',detail=?,updated=? WHERE id=?",
                       ('已下载，动态和声音尚需实际检查',now(),job_id))
            from .run_control import terminal
            if not terminal(db):
                store.video_result_event(db,job,'completed',path)
            store.touch(db)


def delivery_receipt(db, job_id):
    """Return a service-verified, completed single-run receipt or no delivery evidence."""
    try:
        run = policy(db)
        reservation = db.execute("SELECT payload FROM events WHERE id=? AND kind='single_run_reservation' AND state='reserved'",
                                 (RESERVATION,)).fetchone()
        bound = json.loads(reservation['payload']) if reservation else {}
        if not run or bound.get('job_id') != job_id or bound.get('run_id')!=run['run_id']:
            return None
        job = db.execute("""SELECT j.*,s.engine_id FROM jobs j JOIN shots s ON s.id=j.shot_id WHERE j.id=?
                          AND j.kind='video' AND j.state='completed' AND j.acceptance='accepted'""",(job_id,)).fetchone()
        row = db.execute("SELECT payload FROM events WHERE id=? AND kind='video_download_verified' AND state='recorded'",
                         ('video-download-'+job_id,)).fetchone()
        if not job or not row:
            return None
        manifest = _record(db,job_id)
        project = _check_job(db,job,manifest)
        request = manifest.get('spec') or manifest['quote']
        reserved = bound.get('spec') or bound['pricing']
        if (manifest['run_id'] != run['run_id']
                or manifest['project_script_id'] != project['script_id'] or job['script_id'] != project['script_id']
                or manifest['evidence']['aspect_ratio'] != run['aspect'] or manifest['target'] != settings.TARGETS[settings.MODELS[run['model']][0]]
                or not matches_project(run, project)
                or spec_values(request) != spec_values(reserved)
                or spec_values(request)[:3] != (run['model'],run['resolution'],run['duration'])):
            return None
        proof = json.loads(row['payload'])
        # A normal stage advance carries effective_version; a rollback, replacement
        # or late download leaves the original proof intact but ineligible for delivery.
        asset = db.execute("""SELECT a.path FROM assets a JOIN segments s ON s.id=a.segment_id
                              AND s.script_id=a.script_id AND s.version=COALESCE(a.effective_version,a.segment_version)
                              WHERE a.id=? AND a.kind='video' AND a.segment_id=? AND a.shot_id=?
                              AND a.segment_version=? AND a.script_id=? AND a.state IN ('candidate','selected')""",
                           (proof['asset_id'],job['segment_id'],job['shot_id'],job['segment_version'],job['script_id'])).fetchone()
        if (asset and re.fullmatch('[0-9a-f]{64}',proof['sha256'])
                and proof == _proof(job,manifest,proof['asset_id'],asset['path'],proof['sha256'])):
            # Expose the authorized input after verifying the immutable receipt.
            # Preserve the exact pre-upgrade download event for historical checks.
            return {**proof,'input_sha256':manifest['evidence']['input_sha256']}
    except (KeyError,ValueError,TypeError,AttributeError,ArithmeticError):
        return None
    return None
