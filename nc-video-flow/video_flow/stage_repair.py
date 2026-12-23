"""Narrow production-worker repair. User-confirmed rollback remains a separate action."""
import json
import os
import re
from pathlib import Path

from . import board_read, frame_candidates, run_control
from .engine import engine_lock, project_engine_dir
from .single_run import policy
from .store import Conflict, STAGES


def _manifest(path, job_id):
    """Use supervisor receipts, never a worker's assertion that it saw an image."""
    from .visual_attachments import manifest_digest
    if not re.fullmatch(r'j[0-9a-f]{32}', job_id):
        raise ValueError('无效任务')
    def read(suffix):
        f=path/'drafts'/f'codex-{job_id}.{suffix}.json'
        if f.is_symlink():raise ValueError('无效凭据路径')
        data=json.loads(f.read_bytes())
        if data['job_id']!=job_id:raise ValueError('任务不符')
        return data
    manifest=read('spec')['visual_attachment_manifest']
    digest=read('attachments')['manifest_sha256']
    if manifest_digest(manifest)!=digest:raise ValueError('附图摘要不符')
    return manifest,digest


def _alternatives(db, project, segment, bound, sha):
    from .art_plan import _historical_candidate
    path=Path(project['path'])
    root=project_engine_dir(project)
    plan=json.loads(db.execute("SELECT payload FROM events WHERE kind='art_plan' AND state='recorded' AND id=?",
                               (bound['plan_id'],)).fetchone()[0])
    if (plan['shot_id'],plan['segment_id'],plan['script_id'],plan['version'])!=(
            bound['shot_id'],segment['id'],segment['script_id'],segment['version']):return []
    asset_id=plan['engine_asset_id']
    listed,_=frame_candidates.list_candidates(db,project)
    found=[];seen={sha}
    for c in listed:
        if c['engine_asset_id']!=asset_id or c['sha256'] in seen or not c['file_present']:continue
        try:
            old=_historical_candidate(db,root,dict(plan,source_candidate_id=c['candidate_id']),plan['plan'],bound['plan_id'])
            rel=str((root/old['file']).relative_to(path.resolve()))
            if old['sha256']!=c['sha256']:continue
        except (Conflict,ValueError):continue
        found.append(dict(engine_asset_id=asset_id,plan_id=c['plan_id'],candidate_id=c['candidate_id'],
                          sha256=c['sha256'],image_path=rel))
        seen.add(c['sha256'])
        if len(found)==7:break
    return found


def _cut_inputs(db,path,sid,version):
    """One failed bound frame, every other frame reviewed, and a genuine alternative."""
    from .visual_attachments import matches_observation
    from .visual_observation import observation_inputs_current
    p=dict(db.execute('SELECT * FROM project').fetchone(),path=str(path))
    if (p['paused'] or p['legacy'] or p['state']=='讨论' or policy(db) or run_control.terminal(db)
            or os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1'):return
    seg=db.execute("SELECT * FROM segments WHERE id=? AND version=? AND stage='首帧' AND status='blocked'",(sid,version)).fetchone()
    if not seg:return
    if db.execute("""SELECT 1 FROM jobs WHERE state='unknown' OR
          (kind IN ('video','video_retake') AND state IN ('queued','submitting','submitted','running')) OR
          (segment_id=? AND ((kind IN ('video','video_retake') AND state!='cancelled')
           OR (kind='art' AND state IN ('queued','running'))))
          UNION ALL SELECT 1 FROM assets WHERE segment_id=? AND kind='video'""",(sid,sid)).fetchone():return
    if db.execute("""SELECT 1 FROM events WHERE json_valid(payload) AND ((kind='visual_request' AND state IN ('running','unknown')
           AND json_extract(payload,'$.request.segment_id')=?)
        OR (kind='local_continuation' AND state='pending' AND json_type(payload,'$.observation_ids')='array'
           AND ? IN (SELECT value FROM json_each(events.payload,'$.segment_ids'))))""",(sid,sid)).fetchone():return
    root=project_engine_dir(p)
    if (root/'workflow.json').exists() and json.loads((root/'workflow.json').read_bytes()).get('hold'):return
    shots=db.execute('SELECT * FROM shots WHERE segment_id=?',(sid,)).fetchall()
    segment=dict(seg)
    assets=[a for a in board_read.media_rows(db) if a['segment_id']==sid]
    board_read.annotate_media(db,path,p,[segment],assets,shots)
    media=segment['media']
    if media['reviewed_images']!=len(shots) or media['passed_images']!=len(shots)-1:return
    failed=db.execute("""SELECT r.id,r.shot_id,s.engine_id,e.payload FROM reviews r
        JOIN shots s ON s.id=r.shot_id JOIN events e ON e.kind='review_visual_evidence' AND e.state='recorded'
        AND json_valid(e.payload) AND json_extract(e.payload,'$.review_id')=r.id WHERE r.segment_id=? AND r.segment_version=?
        AND r.script_id=? AND r.stage='首帧' AND r.verdict='fail' AND r.rowid=(
          SELECT MAX(other.rowid) FROM reviews other WHERE other.shot_id=r.shot_id AND other.stage=r.stage
          AND other.segment_id=r.segment_id AND other.script_id=r.script_id AND other.segment_version=r.segment_version)
        """,(sid,version,seg['script_id'])).fetchone()
    if not failed:return
    link=json.loads(failed['payload'])
    if not db.execute("""SELECT 1 FROM events WHERE id=? AND kind='codex_result' AND state='blocked'
            AND json_valid(payload) AND json_extract(payload,'$.segment_id')=?
            AND json_extract(payload,'$.segment_version')=? AND json_extract(payload,'$.stage')='首帧'""",
            ('result-'+link['job_id'],sid,version)).fetchone():return
    row=db.execute("SELECT payload FROM events WHERE id=? AND kind='visual_observation' AND state='completed'",
                   (link['observation_id'],)).fetchone()
    if not row:return
    record=json.loads(row[0])
    bound,=(a for a in assets if a['kind']=='image' and a['shot_id']==failed['shot_id'] and a['usable'])
    if ((record['segment_id'],record['shot_id'],record['version'],record['script_id'])!=
            (sid,failed['shot_id'],version,seg['script_id']) or record.get('asset_id') not in (None,bound['id'])
            or record['image_path']!=bound['path'] or record['sha256']!=link['image_sha256']
            or not observation_inputs_current(path,root,record)):return
    manifest,digest=_manifest(path,link['job_id'])
    if digest!=link['manifest_sha256'] or not matches_observation(manifest,link['observation_id'],record):return
    candidates=_alternatives(db,p,seg,bound,record['sha256'])
    if candidates:
        return dict(project_id=p['id'],script_id=p['script_id'],segment_id=sid,segment_ids=[sid],version=version,
                    segment_script_id=seg['script_id'],shot_id=failed['shot_id'],engine_shot=failed['engine_id'],
                    review_id=failed['id'],observation_id=link['observation_id'],source_job_id=link['job_id'],
                    asset_id=bound['id'],image_path=record['image_path'],image_sha256=record['sha256'],candidates=candidates)


def cut_inputs(db,path,sid,version):
    try:return _cut_inputs(db,path,sid,version)
    except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError,IndexError):
        return None  # Missing or malformed input leaves the normal blocked workflow in control.


def current_cut_repair(db,path,details):
    if details.get('action')!='frame_cut_repair' or details.get('reuse_only'):return False
    current=cut_inputs(db,path,details.get('segment_id'),details.get('version'))
    return bool(current and all(details.get(k)==v for k,v in current.items()))


def _checked_cut(db,path,segment,target,job_id,details):
    if (target!='分镜' or segment['id']!=details.get('segment_id') or not current_cut_repair(db,path,details)):
        raise Conflict('首帧衔接修复的当前证据、候选或任务范围已变化')
    try:
        manifest,_=_manifest(path,job_id)
        shown=[(x.get('observation_id'),x['asset_id'],x['sha256']) for x in manifest]
        expected=[(details['observation_id'],details['asset_id'],details['image_sha256'])]
        expected.extend((None,x['candidate_id'],x['sha256']) for x in details['candidates'])
        if shown!=expected:raise ValueError()
    except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError) as exc:
        raise Conflict('须在本轮核对受阻首帧与历史候选的完整附图凭据') from exc
    return dict(review_id=details['review_id'],observation_id=details['observation_id'],candidates=details['candidates'])


def _blocker(store, db, path, project, segment, target):
    problem=store.storyboard_review_problem(db,path,project,segment)
    if target=='分镜':
        if problem:return problem
        if segment['stage']=='首帧':
            try:
                store.require_automatic_storyboard_inputs(db,path,project,segment)
                store.require_downstream_shot_reviews(db,path,project,segment)
            except Conflict as exc:
                return str(exc)
        return ''
    if problem:
        raise Conflict('应先核对分镜，不能直接退回首帧：'+problem)
    version=segment['version']-(STAGES.index(segment['stage'])-STAGES.index('首帧'))
    if os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')=='1' and os.environ.get('VIDEO_FLOW_SIMULATION')!='1':
        return store.completed_frame_review_problem(db,path,project,segment,version)
    return store.first_frame_problem(db,path,project,segment,allow_prior=True,review_version=version)


def apply(store, project_id, segment_id, data):
    keys={'job_id','project_script_id','script_id','version','stage','reason'}
    if (not isinstance(data,dict) or set(data)!=keys or type(data['version']) is not int or data['version']<1
            or not all(isinstance(data[k],str) and data[k].strip() for k in keys-{'version'})
            or data['stage'] not in ('分镜','首帧') or not 6<=len(data['reason'].strip())<=500):
        raise ValueError('修复仅可退回分镜或首帧，需任务、项目和段落剧本、版本与具体原因，不接受确认参数')
    target,version,job_id=data['stage'],data['version'],data['job_id']
    path=store.path_for(project_id)
    with store.connect(path) as db:
        root=project_engine_dir({**dict(db.execute('SELECT * FROM project').fetchone()),'path':str(path)})
    with engine_lock(root):
        state=store.get(project_id)
        if state.get('engine_hold') or state.get('source_conflict'):
            raise Conflict('引擎停止标记或迁移来源待核对，不能自动修复')
        with store.connect(path,True) as db:
            project=db.execute('SELECT * FROM project').fetchone()
            segment=db.execute('SELECT * FROM segments WHERE id=?',(segment_id,)).fetchone()
            if (os.environ.get('VIDEO_FLOW_ENABLE_AUTOMATION')!='1' or project['paused'] or project['legacy']
                    or project['state']=='讨论' or run_control.terminal(db)):
                raise Conflict('自动制作已关闭、暂停或结束，不能自动修复')
            if (not segment or segment['script_id']!=data['script_id'] or project['script_id']!=data['project_script_id']
                    or project_engine_dir({**dict(project),'path':str(path)})!=root):
                raise Conflict('项目、段落或剧本已变化，请重新核对')
            owner=db.execute("""SELECT e.payload,j.request_key FROM jobs j JOIN events e ON e.id='launch-'||j.id
                WHERE j.id=? AND j.kind='codex' AND j.state='running' AND j.script_id=?
                AND e.kind='codex_launch' AND e.state='recorded'""",(job_id,project['script_id'])).fetchone()
            launch=json.loads(owner['payload']) if owner else {}
            if (launch.get('job_id'),launch.get('script_id'),launch.get('run_id'))!=(
                    job_id,project['script_id'],run_control.run_id(db,project['script_id'])):
                raise Conflict('只允许当前项目运行中的 Codex 在本轮内修复')
            eid=f'stage-repair-{segment_id}-v{version}'
            if segment['version']!=version:
                old=db.execute("SELECT payload FROM events WHERE id=? AND kind='stage_repair'",(eid,)).fetchone()
                if old and segment['version']==version+1 and segment['stage']==target:
                    saved=json.loads(old['payload'])
                    if saved.get('request')==data:return saved
                raise Conflict('段落版本已变化，请核对原修复结果')
            if STAGES.index(target)>=STAGES.index(segment['stage']):
                raise Conflict('只能修复上游阶段')
            if (store.pending_storyboard_write(db) or store.segment_needs_timeline_sync(db,segment_id)
                    or db.execute("""SELECT 1 FROM events WHERE state='pending' AND
                       kind IN ('script_impact_pending','script_sync_pending')""").fetchone()):
                raise Conflict('创作写入或版本同步尚未完成，不能自动修复')
            if db.execute("""SELECT 1 FROM events WHERE kind='rollback_requested' AND state='pending'
                    AND json_extract(payload,'$.segment_id')=?""",(segment_id,)).fetchone():
                raise Conflict('本段已有用户回退请求，先处理用户意见')
            from .scheduler import _origin
            origin=_origin(db,owner)
            if origin.get('reuse_only'):raise Conflict('原图复审不允许回退分镜')
            if origin.get('action')=='frame_cut_repair':
                problem=_checked_cut(db,path,segment,target,job_id,origin)
            else:
                problem=_blocker(store,db,path,project,segment,target)
            if not problem:raise Conflict('未找到当前版本对应的实际阻断，不能自动回退')
            result=dict(id=eid,segment_id=segment_id,job_id=job_id,stage=target,version=version+1,
                        from_stage=segment['stage'],request=data,evidence=problem)
            store._rollback_tx(db,segment_id,target,version,data['reason'],False,repair=result)
            return result
