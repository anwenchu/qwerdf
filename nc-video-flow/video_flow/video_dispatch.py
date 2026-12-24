"""Durable, explicitly requested video submission queue."""
import json
import logging
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from .store import Conflict, VideoSettingsPending, now
from .run_control import finish_single
from .segment_control import SegmentPaused, paused, require_active


def capacity(db, project):
    """Remote slots outlive a short local claim. Unknown submissions may still be running."""
    used = db.execute("""SELECT count(*) FROM jobs WHERE kind IN ('video','video_retake')
        AND state IN ('submitting','submitted','running','unknown')""").fetchone()[0]
    return max(0, project['segment_concurrency'] - used)


def require_capacity(db, project):
    """Recheck under the submission write transaction if the limit changed after claim."""
    if not capacity(db, project):
        raise VideoSettingsPending('已达项目视频并发上限，保留排队任务')


def _dependencies(db, path, project):
    """Only wait silently for an actual predecessor in progress, never for a broken chain."""
    from .action_match import dependencies
    from .engine import project_engine_dir
    try:
        links = dependencies(project_engine_dir(dict(project,path=path)))
    except (ValueError, OSError, KeyError, TypeError, AttributeError, RuntimeError):
        # A malformed plan still reaches the mandatory preflight and its repair handoff.
        return set(), set()
    if not links:
        return set(), set()
    shots = db.execute("""SELECT h.id,h.engine_id,
        EXISTS(SELECT 1 FROM jobs j LEFT JOIN events e ON e.id='video-dispatch-'||j.id
            WHERE j.shot_id=h.id AND j.kind IN ('video','video_retake') AND
            (j.state IN ('submitting','submitted','running') OR
             (j.state='queued' AND e.state IN ('pending','claimed')))) AS progressing,
        EXISTS(SELECT 1 FROM assets a WHERE a.shot_id=h.id AND a.kind='video'
            AND a.state IN ('candidate','selected') AND a.script_id=s.script_id
            AND coalesce(a.effective_version,a.segment_version)=s.version) AS available
        FROM shots h JOIN segments s ON s.id=h.segment_id ORDER BY s.position,h.position,h.id""").fetchall()
    waiting, missing = set(), set()
    for index, shot in enumerate(shots):
        edge = links.get(shot['engine_id'])
        if not edge:
            continue
        # Only a real adjacent, forward edge may wait. Malformed / cyclic links
        # must surface as diagnostics instead of making two queue items wait forever.
        if not index or edge.get('from') != shots[index-1]['engine_id']:
            missing.add(shot['id'])
        elif shots[index-1]['progressing']:
            waiting.add(shot['id'])
        elif not shots[index-1]['available']:
            missing.add(shot['id'])
    return waiting, missing


def _isolate_corrupt(store,db,project_id,event_id):
    db.execute("UPDATE events SET state='conflict',error='提交队列记录损坏，需核对原任务；不会自动提交',updated=? WHERE id=?",(now(),event_id))
    if finish_single(store,db,'unknown','提交队列记录损坏，需核对原任务，禁止重发'):return
    project=db.execute('SELECT * FROM project').fetchone();prefix='video-dispatch-'
    job_id=event_id[len(prefix):] if event_id.startswith(prefix) else ''
    job=db.execute("SELECT segment_id FROM jobs WHERE id=? AND kind IN ('video','video_retake')",(job_id,)).fetchone()
    diagnostic='video-dispatch-corrupt-check-'+job_id if job else ''
    if (job and not project['legacy'] and project['state']!='讨论' and project['script_id']
            and not db.execute('SELECT 1 FROM events WHERE id=?',(diagnostic,)).fetchone()):
        try:fingerprint=store.production_fingerprint(db)
        except (ValueError,TypeError,KeyError,AttributeError):fingerprint='unavailable'
        store.event(db,'local_continuation',{'project_id':project_id,'script_id':project['script_id'],
                    'fingerprint':fingerprint,'attempt':1,'reason':'视频提交队列损坏',
                    'dispatch_event_id':event_id,'failed_job_id':job_id,'segment_ids':[job['segment_id']]},'pending',diagnostic)
    store.touch(db)


def enqueue(store,project_id,job_id,*,match_note=None):
    path=store.path_for(project_id);event_id='video-dispatch-'+job_id
    with store.connect(path,True) as db:
        if not store.owns_run(db):raise Conflict('单次项目仅允许对应的单项目服务安排付费任务')
        project=db.execute('SELECT * FROM project').fetchone()
        job=db.execute("SELECT * FROM jobs WHERE id=? AND kind IN ('video','video_retake')",(job_id,)).fetchone()
        if not job:raise ValueError('视频任务不存在')
        event=db.execute('SELECT state,payload FROM events WHERE id=?',(event_id,)).fetchone()
        if event and event['state']!='conflict':
            try:
                payload=json.loads(event['payload'])
                if not isinstance(payload,dict) or payload.get('job_id')!=job_id:raise ValueError('invalid dispatch')
            except (ValueError,TypeError):
                _isolate_corrupt(store,db,project_id,event_id)
                return {'id':event_id,'state':'conflict','job_state':job['state']}
        if event and event['state'] in ('pending','claimed','completed','unknown','conflict'):
            return {'id':event_id,'state':event['state'],'job_state':job['state']}
        if project['paused'] or project['legacy'] or project['state']=='讨论':raise Conflict('项目已暂停或剧本尚在讨论')
        if job['state']!='queued':raise Conflict('视频任务不在可提交状态')
        require_active(db,job['segment_id'])
        if match_note is not None:
            from .action_match import refresh
            refresh(store,db,path,project,job,match_note)
        if event:
            db.execute("UPDATE events SET state='pending',error='',updated=? WHERE id=?",(now(),event_id))
        else:
            store.event(db,'video_dispatch',{'job_id':job_id},'pending',event_id)
        store.touch(db)
        return {'id':event_id,'state':'pending','job_state':'queued'}


def _reject_unconfirmed(store,db,project_id,job):
    """Never leave an obsolete, provably unsubmitted reservation blocking a new user action."""
    from .retake import verify
    if job['kind']=='video' and job['automatic']:
        return False
    try:
        verify(db,job,fresh=False)
        return False
    except (ValueError,TypeError,KeyError) as exc:
        reason=str(exc) if isinstance(exc,Conflict) else '无法核对重试授权，请刷新后重新确认'
    if (job['engine_take'] or job['remote_id'] or job['acceptance']=='accepted'
            or db.execute('''SELECT 1 FROM events WHERE id=? OR
                       (kind='video_submitting' AND state!='superseded' AND json_valid(payload) AND json_extract(payload,'$.job_id')=?)''',
                       ('video-authorization-'+job['id'],job['id'])).fetchone()):
        db.execute("UPDATE events SET state='unknown',error=?,updated=? WHERE id=?",
                   ('任务已有提交记录，禁止重复提交',now(),'video-dispatch-'+job['id']))
        store.touch(db)
    else:
        store._settle_unaccepted(db,project_id,job,reason+'；未提交')
    return True


def claim(store,project_id):
    path=store.path_for(project_id)
    from .settings import pending_video
    from .synchronize import sync_video
    with store.connect(path) as db:
        pending = pending_video(db)
    if pending and not sync_video(store,project_id):
        return None
    with store.connect(path,True) as db:
        if not store.owns_run(db) or pending_video(db):return None
        project=db.execute('SELECT * FROM project').fetchone()
        if project['paused'] or project['legacy'] or project['state']=='讨论':return None
        # The engine's one-use payment permit has a single local writer. Once
        # submitted, generation and polling continue independently of this claim.
        if db.execute("SELECT 1 FROM events WHERE kind='video_dispatch' AND state='claimed' LIMIT 1").fetchone():return None
        rows=db.execute("SELECT id,payload FROM events WHERE kind='video_dispatch' AND state='pending' ORDER BY rowid").fetchall()
        if not rows or not capacity(db,project):return None
        waiting, missing = _dependencies(db, path, project)
        selected = None
        from .chapters import prioritize_dispatch
        for row in prioritize_dispatch(db,rows):
            try:
                payload=json.loads(row['payload']);job_id=payload['job_id']
                if not isinstance(job_id,str) or row['id']!='video-dispatch-'+job_id:raise ValueError('invalid dispatch')
            except (ValueError,TypeError,KeyError):
                _isolate_corrupt(store,db,project_id,row['id']);continue
            job=db.execute("SELECT * FROM jobs WHERE id=? AND kind IN ('video','video_retake')",(job_id,)).fetchone()
            if not job or job['state']!='queued':
                state='unknown' if job and job['state'] in ('submitting','unknown') else 'completed'
                db.execute('UPDATE events SET state=?,updated=? WHERE id=?',(state,now(),row['id']));store.touch(db)
                continue
            if paused(db,job['segment_id']):continue
            if _reject_unconfirmed(store,db,project_id,job):continue
            if job['kind']=='video' and job['shot_id'] in waiting:
                continue
            work = {'event_id':row['id'],'job_id':job_id}
            if job['kind']=='video' and job['shot_id'] in missing:
                # Check a stalled dependency for repair only after all ready
                # shots. Never drop its explicit submit request without a reason.
                if selected is None:
                    selected = dict(work, check_match=True)
                continue
            selected = work
            break
        if selected:
            db.execute("UPDATE events SET state='claimed',updated=? WHERE id=?",(now(),selected['event_id']))
            store.touch(db)
        return selected


def finish(store,project_id,event_id,job_id):
    with store.connect(store.path_for(project_id),True) as db:
        job=db.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone()
        state=('unknown' if not job or job['state'] in ('submitting','unknown') else
               'failed' if job['state']=='queued' else 'completed')
        detail='提交前检查未完成，视频未发送；请核对任务提示' if state=='failed' else ''
        changed=db.execute("""UPDATE events SET state=?,error=?,updated=? WHERE id=? AND kind='video_dispatch'
            AND (state='claimed' OR (state='unknown' AND ?='completed'))""",(state,detail,now(),event_id,state)).rowcount
        if not changed:return
        if state in ('failed','unknown'):
            reason=detail or '视频提交回执待核实，禁止重发'
            if job and state=='failed':
                try:reason=json.loads(job['detail']).get('blocked_reason') or reason
                except (ValueError,TypeError,AttributeError):pass
                from .single_run import policy
                if policy(db):
                    store._settle_unaccepted(db,project_id,job,reason)
                    return
            if finish_single(store,db,state,reason,job_id):
                return
        if state=='failed' and job:
            project=db.execute('SELECT * FROM project').fetchone();base='video-dispatch-repair-'+job_id
            segment=db.execute('SELECT script_id,version FROM segments WHERE id=?',(job['segment_id'],)).fetchone()
            if (not project['legacy'] and project['state']!='讨论' and project['script_id'] and segment
                    and (segment['script_id'],segment['version'])==(job['script_id'],job['segment_version'])):
                for attempt,diagnostic in enumerate((base,base+'-2'),1):
                    previous=db.execute('SELECT state FROM events WHERE id=?',(diagnostic,)).fetchone()
                    if previous and previous['state']=='pending':break
                    if previous:continue
                    store.event(db,'local_continuation',{'project_id':project_id,'script_id':project['script_id'],
                                'fingerprint':store.production_fingerprint(db),'attempt':attempt,'reason':'视频提交前检查未通过',
                                'failed_job_id':job_id,'segment_ids':[job['segment_id']]},'pending',diagnostic)
                    break
                else:
                    alert='video-dispatch-repeated-'+job_id
                    if not db.execute('SELECT 1 FROM events WHERE id=?',(alert,)).fetchone():
                        store.event(db,'coordination_required',{'project_id':project_id,'script_id':project['script_id'],
                                    'job_id':job_id,'reason':'视频提交前检查多次未通过，需核对；未重复发送视频'},'pending',alert)
        elif job and job['state'] in ('submitted','running','completed'):
            # Already-sent notifications cannot be recalled; only cancel
            # pending diagnostics when this same job has a positive receipt.
            ids=('video-dispatch-repair-'+job_id,'video-dispatch-repair-'+job_id+'-2',
                 'video-dispatch-repeated-'+job_id,'video-dispatch-launch-check-'+job_id)
            db.execute("UPDATE events SET state='superseded',error='原视频任务已有明确回执',updated=? WHERE id IN (?,?,?,?) AND state='pending'",(now(),*ids))
        store.touch(db)


def _defer(store,project_id,event_id):
    with store.connect(store.path_for(project_id),True) as db:
        db.execute("UPDATE events SET state='pending',updated=? WHERE id=? AND state='claimed'",(now(),event_id))
        store.touch(db)


def _launch_unknown(store,project_id,event_id):
    """A launcher can fail after accepting work; never queue it again blindly."""
    with store.connect(store.path_for(project_id),True) as db:
        changed=db.execute("UPDATE events SET state='unknown',error='后台启动结果待核实，不会自动重复启动',updated=? WHERE id=? AND state='claimed'",(now(),event_id)).rowcount
        if changed:
            row=db.execute('SELECT payload FROM events WHERE id=?',(event_id,)).fetchone()
            job_id=json.loads(row['payload'])['job_id']
            if finish_single(store,db,'unknown','后台启动待核实，禁止重发',job_id):return
            job=db.execute('SELECT * FROM jobs WHERE id=?',(job_id,)).fetchone()
            project=db.execute('SELECT * FROM project').fetchone()
            segment=db.execute('SELECT script_id,version FROM segments WHERE id=?',(job['segment_id'],)).fetchone() if job else None
            diagnostic='video-dispatch-launch-check-'+job_id
            if (job and segment and not project['legacy'] and project['state']!='讨论' and project['script_id']
                    and (segment['script_id'],segment['version'])==(job['script_id'],job['segment_version'])
                    and not db.execute('SELECT 1 FROM events WHERE id=?',(diagnostic,)).fetchone()):
                store.event(db,'local_continuation',{'project_id':project_id,'script_id':project['script_id'],
                            'fingerprint':store.production_fingerprint(db),'attempt':1,'reason':'视频提交启动待核实',
                            'failed_job_id':job_id,'segment_ids':[job['segment_id']]},'pending',diagnostic)
            store.touch(db)


def _run(store,project_id,work):
    from .executor import submit
    if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1' or os.environ.get('VIDEO_FLOW_SIMULATION')=='1':
        _defer(store,project_id,work['event_id'])
        return
    match_problem = ''
    try:
        if work.get('check_match'):
            from .action_match import check
            path = store.path_for(project_id)
            with store.connect(path) as db:
                db.execute('BEGIN')
                project = db.execute('SELECT * FROM project').fetchone()
                job = db.execute('SELECT segment_id,shot_id FROM jobs WHERE id=?', (work['job_id'],)).fetchone()
                require_active(db,job['segment_id'])
                try:
                    check(db,path,project,job['shot_id'],job_id=work['job_id'])
                except Conflict as exc:
                    match_problem = str(exc)
                    raise
        submit(store,project_id,work['job_id'])
    except (SegmentPaused, VideoSettingsPending):
        # A pause or settings write raced the claim. No submission has begun.
        _defer(store,project_id,work['event_id'])
        return
    except Exception:
        # submit itself distinguishes a known preflight failure from an
        # uncertain provider request; never expose arbitrary exception text.
        try:
            project=store.get(project_id)
            job=next((j for j in project['jobs'] if j['id']==work['job_id']),None)
            if job and job['state']=='queued' and (project.get('paused') or os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1'):
                _defer(store,project_id,work['event_id']);return
            try:known=json.loads(job.get('detail') or '{}').get('blocked_reason') if job else None
            except (ValueError,TypeError,AttributeError):known=None
            if match_problem or not known:
                store.note_queued_video_block(project_id,work['job_id'],match_problem or '提交前检查未完成，请核对项目和任务状态')
        except (OSError,ValueError,sqlite3.Error):pass
    finish(store,project_id,work['event_id'],work['job_id'])


def monitor(store,stop,interval=2):
    from .compatibility import status
    active={};cursor=0;pool=ThreadPoolExecutor(max_workers=4,thread_name_prefix='video-submit')
    try:
        while not stop.wait(interval):
            for pid,(future,work) in list(active.items()):
                if future.done():
                    try:future.result()
                    except Exception:
                        # A worker can fail outside its normal cleanup. Finish
                        # from the persisted job state; never replay a request
                        # that may already have reached the provider.
                        try:
                            store.mark_submitting_unknown(pid,work['job_id'])
                            finish(store,pid,work['event_id'],work['job_id'])
                        except (OSError,ValueError,sqlite3.Error):pass
                    del active[pid]
            if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1' or os.environ.get('VIDEO_FLOW_SIMULATION')=='1' or not status()['compatible']:continue
            try:projects=store.list()
            except (OSError,ValueError,sqlite3.Error):continue
            if projects:
                cursor%=len(projects);ordered=projects[cursor:]+projects[:cursor]
                cursor=(cursor+4)%len(projects)
            else:ordered=[]
            for project in ordered:
                if len(active)>=4:break
                pid=project['id']
                if project.get('legacy') or pid in active:continue
                try:
                    work=claim(store,pid)
                    if work:
                        try:active[pid]=(pool.submit(_run,store,pid,work),work)
                        except RuntimeError:_launch_unknown(store,pid,work['event_id'])
                except (OSError,ValueError,sqlite3.Error):continue
    finally:pool.shutdown(wait=False)


def recover(store):
    """Requeue only work that never crossed the durable submission claim."""
    for project in store.list():
        if project.get('legacy'):continue
        try:
            with store.connect(store.path_for(project['id']),True) as db:
                from .single_run import finish_interrupted
                if not store.owns_run(db):continue
                finish_interrupted(store,db,project['id'])
                old=db.execute("SELECT * FROM jobs WHERE state='queued' AND (kind='video_retake' OR (kind='video' AND automatic=0))").fetchall()
                for job in old:
                    _reject_unconfirmed(store,db,project['id'],job)
                rows=db.execute("SELECT id,payload FROM events WHERE kind='video_dispatch' AND state='claimed'").fetchall()
                for row in rows:
                    try:
                        payload=json.loads(row['payload']);job_id=payload['job_id']
                        if not isinstance(job_id,str) or row['id']!='video-dispatch-'+job_id:raise ValueError('invalid dispatch')
                    except (ValueError,TypeError,KeyError):
                        _isolate_corrupt(store,db,project['id'],row['id']);continue
                    job=db.execute("SELECT state FROM jobs WHERE id=? AND kind IN ('video','video_retake')",(job_id,)).fetchone()
                    state=('pending' if job and job['state']=='queued' else
                           'unknown' if not job or job['state'] in ('submitting','unknown') else 'completed')
                    db.execute('UPDATE events SET state=?,updated=? WHERE id=?',(state,now(),row['id']));store.touch(db)
        except (OSError,ValueError,sqlite3.Error):
            logging.warning('视频提交队列恢复失败，保留原记录；项目 %s',project['id'])
