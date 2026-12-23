"""An explicitly scoped, one-submission production run; no automatic retakes."""
import json
from .api_timing import dynamic
from .store import Store, Conflict, amount, uid

POLICY = 'single-run-policy'
RESERVATION = 'single-run-reservation'
GATE = 'single-run-authorization-gate'


def policy(db):
    row = db.execute("SELECT payload FROM events WHERE id=? AND kind='single_run_policy'", (POLICY,)).fetchone()
    if not row:return None
    data=json.loads(row['payload'])
    if not data.get('run_id'):
        data['run_id']=db.execute('SELECT id FROM project').fetchone()['id']
    return data


def fixed_spec(project):
    """The one-use policy locks one duration before individual shots exist."""
    if dynamic(project):
        raise Conflict('单次执行仅支持固定时长，不能将动态时长上限作为授权秒数')
    return {'model':project['video_model'], 'resolution':project['video_resolution'],
            'duration':project['api_seconds'] or project['duration'], 'aspect':project['aspect']}


def matches_project(run, project):
    return all(run.get(k) == v for k,v in fixed_spec(project).items())


def configure(store, project_id, limit):
    limit = str(amount(limit))
    with store.connect(store.path_for(project_id), True) as db:
        project=db.execute('SELECT * FROM project').fetchone()
        spec=fixed_spec(project)
        existing = policy(db)
        if existing:
            if existing['limit'] != limit:
                raise Conflict('单次执行上限已固定，不能重新启动以修改预算')
            store._configured_runs.add(existing['run_id'])
            return
        if db.execute("SELECT 1 FROM jobs WHERE kind IN ('video','video_retake')").fetchone():
            raise Conflict('单次执行必须在创建视频任务之前配置')
        if project['legacy'] or db.execute("SELECT 1 FROM jobs WHERE state IN ('queued','running','submitting','submitted','unknown')").fetchone():
            raise Conflict('旧项目或已经有在途、结果不明的任务，不能切换单次策略')
        store.event(db, 'single_run_policy', {'limit':limit, 'max_submissions':1, 'run_id':uid('run-'),
                    'script_id':project['script_id'], **spec, 'retakes':False}, 'recorded', POLICY)
        store.touch(db)
        run_id = policy(db)['run_id']
    store._configured_runs.add(run_id)


def reserve(store, db, job, quote):
    config = policy(db)
    if not config:
        return
    from .run_control import terminal
    if terminal(db) or db.execute('SELECT 1 FROM events WHERE id=?', (RESERVATION,)).fetchone():
        raise Conflict('本项目唯一提交机会已使用，失败或状态不明也不得重发')
    if job['kind'] != 'video':
        raise Conflict('单次执行不允许视频重做')
    if not isinstance(quote, dict) or not 0 < amount(quote.get('amount')) <= amount(config['limit']):
        raise Conflict('视频报价缺失或超过本次总费用上限')
    project = db.execute('SELECT * FROM project').fetchone()
    if (not matches_project(config, project)
            or quote.get('model') != config['model'] or quote.get('resolution') != config['resolution']
            or amount(quote.get('duration')) != config['duration']):
        raise Conflict('单次执行报价与授权规格不符，未预留费用')
    store.event(db, 'single_run_reservation', {'job_id':job['id'], 'pricing':quote, 'run_id':config['run_id']},
                'reserved', RESERVATION)
    # Only this positive marker, never a missing permit alone, proves that a
    # modern run stopped before authorization. Issuance changes it atomically.
    store.event(db, 'video_authorization_gate', {'job_id':job['id'], 'run_id':config['run_id']},
                'unissued', GATE)
    db.execute('UPDATE jobs SET cost=?,detail=? WHERE id=?',
               (str(amount(quote['amount'])), json.dumps({'pricing':quote}), job['id']))


def mark_issued(db, manifest):
    from .store import now
    if manifest['single_run_limit'] is None:
        return
    changed = db.execute("""UPDATE events SET state='issued',updated=? WHERE id=?
        AND kind='video_authorization_gate' AND state='unissued'
        AND json_extract(payload,'$.job_id')=? AND json_extract(payload,'$.run_id')=?""",
        (now(),GATE,manifest['job_id'],manifest['run_id'])).rowcount
    if changed != 1:
        raise Conflict('单次执行缺少可核验的未签发记录，不能授权')


def finish_interrupted(store, db, project_id):
    """Finalize an interrupted submission, including startup after receipt recovery."""
    from .run_control import terminal, finish_single
    run=policy(db)
    if not run or terminal(db):
        return
    job=db.execute("SELECT * FROM jobs WHERE kind IN ('video','video_retake') AND state='unknown'").fetchone()
    if not job:
        return
    gate=db.execute("""SELECT 1 FROM events g JOIN events r
        WHERE g.id=? AND g.kind='video_authorization_gate' AND g.state='unissued'
        AND r.id=? AND r.kind='single_run_reservation' AND r.state='reserved'
        AND json_valid(g.payload) AND json_valid(r.payload)
        AND json_extract(g.payload,'$.run_id')=? AND json_extract(r.payload,'$.run_id')=?
        AND json_extract(g.payload,'$.job_id')=? AND json_extract(r.payload,'$.job_id')=?
        AND NOT EXISTS (SELECT 1 FROM events WHERE kind='video_authorization' OR id=?)""",
        (GATE,RESERVATION,run['run_id'],run['run_id'],job['id'],job['id'],'video-authorization-'+job['id'])).fetchone()
    if gate and not job['remote_id'] and not job['engine_take'] and job['acceptance']=='unknown':
        store._settle_unaccepted(db,project_id,job,'提交中断，付款许可尚未签发，视频未发送，本轮不重试')
    else:
        finish_single(store,db,'unknown','提交中断后视频受理情况待核实，保留预留，不会重发',job['id'])


class ScopedStore(Store):
    """Keep every service API and monitor restricted to one existing project."""
    def __init__(self, root, project_id):
        super().__init__(root)
        self.only_project = project_id
        self.only_path = super().path_for(project_id)

    def path_for(self, project_id):
        if project_id != self.only_project:
            raise PermissionError('本次服务仅允许已授权项目')
        if super().path_for(project_id) != self.only_path:
            raise Conflict('授权项目目录已变化，不能继续单次执行')
        return self.only_path

    def create(self, *args, **kwargs):
        raise PermissionError('单项目执行服务不能创建其他项目')
