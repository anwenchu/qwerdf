"""Repair a single unshot frame without rewinding a segment or invalidating sibling takes."""
import json
from pathlib import Path

from . import action_match, parallel_review, visual_attachments
from .av_media import digest, read_json, sha
from .engine import project_engine_dir
from .single_run import policy
from .store import Conflict, now


MAX_ROUNDS=3


def _patches(db, segment, states):
    if not segment or segment['stage']!='视频':
        return []
    rows=db.execute("""SELECT e.payload,e.state FROM events e JOIN project p WHERE e.kind='frame_patch'
        AND json_valid(e.payload) AND json_extract(e.payload,'$.segment_id')=?
        AND json_extract(e.payload,'$.version')=? AND json_extract(e.payload,'$.segment_script_id')=?
        AND json_extract(e.payload,'$.script_id')=p.script_id ORDER BY e.rowid""",
        (segment['id'],segment['version'],segment['script_id']))
    return [json.loads(r['payload']) for r in rows if r['state'] in states]


def active(db,segment_id):
    segment=db.execute('SELECT * FROM segments WHERE id=?',(segment_id,)).fetchone()
    items=_patches(db,segment,('pending',))
    return items[0] if len(items)==1 else None


def review_versions(db,segment):
    return {info['shot_id'] for info in _patches(db,segment,('pending','completed','failed'))}


def require_clear(db,sid):
    seg=db.execute('SELECT * FROM segments WHERE id=?',(sid,)).fetchone()
    if _patches(db,seg,('pending','failed')):
        raise Conflict('本段有未完成的定向首帧修复，禁止提交视频或推进')


def observation_allowed(db,info):
    patch=active(db,info.get('segment_id'))
    return bool(patch and _belongs(db,patch,info))


def _belongs(db,patch,info):
    """A version stays put across rounds. Only this plan's imported image can be observed."""
    candidate=info.get('candidate') or info
    if (not isinstance(candidate,dict) or info.get('frame_patch_id',patch['id'])!=patch['id']
            or (info.get('segment_id'),info.get('shot_id'),info.get('version'),info.get('script_id'))!=
               (patch['segment_id'],patch['shot_id'],patch['version'],patch['segment_script_id'])
            or candidate.get('engine_asset_id')!=patch['engine_asset_id']
            or not all(isinstance(candidate.get(k),str) and candidate[k] for k in ('plan_id','candidate_id'))):
        return False
    return bool(db.execute("""SELECT 1 FROM events plan JOIN events imp
        ON json_extract(imp.payload,'$.request.plan_id')=plan.id
        WHERE plan.kind='art_plan' AND plan.state='recorded' AND plan.id=?
          AND json_extract(plan.payload,'$.frame_patch_id')=?
          AND imp.kind='art_import' AND imp.state='completed'
          AND json_extract(imp.payload,'$.frame_patch_id')=? AND json_extract(imp.payload,'$.candidate.id')=?""",
        (candidate['plan_id'],patch['id'],patch['id'],candidate['candidate_id'])).fetchone())


def require_feedback_resolved(patch,decisions):
    """Only a new visual comparison can clear an earlier candidate's pending checks."""
    pending={(r['observation_id'],r['check']) for item in patch.get('feedback',[])
             for r in item['resolutions'] if r['status']=='pending'}
    resolved={(r['observation_id'],r['check']) for r in decisions or () if r['status']=='resolved'}
    if pending-resolved:
        raise Conflict('须用新图逐项复核前轮待核问题并登记 resolved：'+
                       '、'.join(f'{oid}/{name}' for oid,name in sorted(pending-resolved)))


def require_comparisons(patch,manifest):
    expected=[patch['image_sha256']]
    if patch.get('source'):expected.append(patch['tail_sha256'])
    if patch.get('neighbour'):expected.append(patch['neighbour']['sha256'])
    if patch.get('feedback'):expected.append(patch['feedback'][-1]['sha256'])
    if [item['sha256'] for item in manifest if item.get('frame_patch_id')==patch['id']]!=expected:
        raise Conflict('逐镜复审未附原图、接点及本轮所需的前轮候选')


def _inputs(db,path,sid,shot_id,version,script_id):
    p=db.execute('SELECT * FROM project').fetchone()
    seg=db.execute('SELECT * FROM segments WHERE id=?',(sid,)).fetchone()
    shot=db.execute('SELECT engine_id FROM shots WHERE id=? AND segment_id=?',(shot_id,sid)).fetchone()
    if (not seg or not shot or not shot[0] or p['paused'] or p['legacy'] or p['state']=='讨论' or policy(db)
            or seg['paused'] or (seg['stage'],seg['version'],seg['script_id'])!=('视频',version,script_id)):
        raise Conflict('首帧修复对象、项目状态或版本已变化')
    if db.execute("""SELECT 1 FROM jobs WHERE kind IN ('video','video_retake') AND
           (shot_id=? OR (segment_id=? AND state IN ('queued','submitting','submitted','running','unknown')))
           UNION ALL SELECT 1 FROM assets WHERE kind='video' AND shot_id=?""",(shot_id,sid,shot_id)).fetchone():
        raise Conflict('本镜有视频历史或本段存在未决视频，不能替换首帧')
    root=project_engine_dir(dict(p,path=str(path)))
    eid=shot[0]
    try:
        board=read_json(root/'shots.json')['shots']
        item,=[x for x in board if x['id']==eid]
        plan=read_json(root/'workflow.json')
        if plan.get('hold'):raise Conflict('引擎已暂停')
        if item.get('selected_take') or any(t['shot_id']==eid for t in read_json(root/'tasks.json')['takes']):
            raise Conflict('引擎已有本镜视频记录，不允许修复首帧')
        frames=read_json(root/'assets.json')['items']
        frame,=[f for f in frames if f['kind']=='frame' and f['id'] in item['art_refs']]
        aid=frame['id']
        if any(aid in x.get('art_refs',[]) for x in board if x['id']!=eid) or any(
                aid in f.get('references',[]) for f in frames):
            raise Conflict('目标首帧存在共享引用，不可单镜修改')
        image=action_match._media(root,item['first_frame'],25)
        direction={k:v for k,v in item.items() if k not in ('first_frame','frame_history','selected_take')}
        basis=digest([direction,plan.get('plan'),{k:v for k,v in frame.items() if k not in ('candidates','selected')}])
        return p,seg,root,dict(engine_shot=eid,engine_asset_id=aid,basis=basis,
                              image_sha256=sha(image),image_path=str(image.relative_to(path)))
    except Conflict:raise
    except (ValueError,KeyError,OSError,TypeError,AttributeError,RuntimeError) as exc:
        raise Conflict('分镜、首帧独占关系或视频历史不可核实') from exc


def _action(db,path,root,info):
    edge=action_match.dependencies(root).get(info['engine_shot'])
    if not edge:return None
    return action_match._pair(db,Path(path),root,edge,info['shot_id'])


def _source(key):
    return {k:key[k] for k in ('previous','video_sha256','out','job','asset','take')}


def _design(db,path,p,info):
    for e in parallel_review.summary(db,path,p,info['segment_id'])['edges']:
        if e['state']!='pending' or not e.get('fingerprint'):continue
        if info['engine_shot'] not in (e['from_shot'],e['to_shot']):continue
        sides=[e['outgoing'],e['incoming']]
        if not all(x.get('frame_sha256') for x in sides):continue
        yield e,sides


def _neighbour(root,path,side):
    original,=[s for s in read_json(root/'shots.json')['shots'] if s['id']==side['id']]
    file=action_match._media(root,side['first_frame'],25)
    if sha(file)!=side['frame_sha256']:raise ValueError('相邻首帧已变化')
    return dict(id=side['id'],basis=digest(original),sha256=side['frame_sha256'],
                image_path=str(file.relative_to(path)))


def design_receiver(db,root,edge,*,in_repair=False):
    """A joint design review can diagnose the unmade receiver before either take exists."""
    ids=(edge['from_shot'],edge['to_shot'])
    rows=db.execute("""SELECT h.id,h.engine_id,s.id AS segment,s.version,s.script_id
        FROM shots h JOIN segments s ON h.segment_id=s.id WHERE h.engine_id IN (?,?)
        AND s.stage='视频' AND s.paused=0 AND (s.status!='blocked' OR s.id=?)
        ORDER BY s.position,h.position""",ids+(edge['right'] if in_repair else None,)).fetchall()
    if (tuple(r['engine_id'] for r in rows)!=ids or
            tuple(r['segment'] for r in rows)!=(edge['left'],edge['right'])):return
    keys=tuple(r['id'] for r in rows)
    if db.execute("""SELECT 1 FROM jobs WHERE kind IN ('video','video_retake') AND shot_id IN (?,?)
            UNION ALL SELECT 1 FROM assets WHERE kind='video' AND shot_id IN (?,?)""",keys+keys).fetchone():return
    if any(t['shot_id'] in ids for t in read_json(root/'tasks.json')['takes']):return
    if any(s.get('selected_take') for s in read_json(root/'shots.json')['shots'] if s['id'] in ids):return
    return dict(rows[1],previous=dict(rows[0]))


def require_target(db,path,segment_id,shot_id,version,script_id):
    patch=active(db,segment_id)
    if not patch or patch['shot_id']!=shot_id:
        raise Conflict('没有对应当前镜头的首帧修复任务')
    return _require_inputs(db,path,patch,segment_id,shot_id,version,script_id)


def _require_inputs(db,path,patch,segment_id,shot_id,version,script_id):
    p,seg,root,inputs=_inputs(db,path,segment_id,shot_id,version,script_id)
    if any(patch[k]!=inputs[k] for k in ('basis','engine_shot','engine_asset_id')):
        raise Conflict('首帧修复对应的分镜、定义或接切已变化')
    if patch['image_sha256']!=inputs['image_sha256']:
        bound=db.execute("""SELECT payload FROM events WHERE kind='art_bind' AND state='completed'
            AND json_extract(payload,'$.frame_patch_id')=?""",(patch['id'],)).fetchone()
        if not bound or json.loads(bound[0])['asset_sha256']!=inputs['image_sha256']:
            raise Conflict('当前首帧不是本次修复的绑定结果')
    if patch.get('source'):
        try:
            pair=_action(db,path,root,patch)
            if not pair or _source(pair[0])!=patch['source']:raise ValueError()
        except (OSError,ValueError,KeyError,TypeError,RuntimeError) as exc:
            raise Conflict('前镜原片或剪出点变化，修复需重新核对') from exc
    if patch.get('neighbour'):
        other=patch['neighbour']
        if patch.get('design_receiver'):
            edge=dict(from_shot=other['id'],to_shot=patch['engine_shot'],
                      left=patch['design_receiver']['previous']['segment'],right=segment_id)
            if design_receiver(db,root,edge,in_repair=True)!=patch['design_receiver']:
                raise Conflict('双镜设计核对后前镜状态或视频历史已变化')
        matches=[s for s in read_json(root/'shots.json')['shots'] if s['id']==other['id']]
        if len(matches)!=1 or digest(matches[0])!=other['basis'] or sha(action_match._media(
                root,matches[0]['first_frame'],25))!=other['sha256']:
            raise Conflict('相邻镜的设计或首帧变化，修复需重新核对')
    return patch


def _verify_finding(db,path,p,seg,root,info,recover):
    from .scheduler import _origin
    job=db.execute("SELECT * FROM jobs WHERE id=? AND kind='codex'",(info['source_job_id'],)).fetchone()
    if not job or job['script_id']!=p['script_id'] or job['state']!=('failed' if recover else 'running'):
        raise Conflict('须由当前同版视频审查任务提出修复')
    origin=_origin(db,job)
    callback=origin.get('action')=='video_result'
    if (origin.get('action') not in (None,'continue_ready','video_result') or origin.get('reuse_only') or origin.get('review_stop')
            or (job['request_key'] or '').startswith('local:parallel-')):
        raise Conflict('本轮无权申请首帧修复')
    launch=db.execute("SELECT payload FROM events WHERE id=? AND kind='codex_launch' AND state='recorded'",
                      ('launch-'+job['id'],)).fetchone()
    baseline=json.loads(launch[0]).get('evidence_start',{}).get('reviews') if launch else None
    review=db.execute("""SELECT rowid AS seq,* FROM reviews WHERE segment_id=? AND shot_id=? AND script_id=?
             AND segment_version=? AND stage='视频' ORDER BY rowid DESC LIMIT 1""",
             (seg['id'],info['shot_id'],seg['script_id'],seg['version'])).fetchone()
    if (type(baseline)!=int or not review or review['seq']<=baseline or review['id']!=info['review_id']
            or review['verdict'] not in ('fail','uninspected') or len(review['evidence'].strip())<12):
        raise Conflict('须提供本轮当前后镜的逐镜问题审查，不能凭原因文字回退')
    if recover:
        row=db.execute("SELECT payload FROM events WHERE kind='codex_result' AND state='blocked' AND id=?",
                       ('result-'+job['id'],)).fetchone()
        result=json.loads(row[0]) if row else {}
        if (seg['status']!='blocked' or result.get('reason')!=seg['issue'] or result.get('segment_id')!=seg['id']
                or result.get('segment_version')!=seg['version'] or review['id'] not in result.get('evidence_ids',[])):
            raise Conflict('旧阻断已变化，不能接管')
    info['finding']=review['evidence'][:1800]
    try:
        manifest,signature=visual_attachments.launched_manifest(path,job['id'])
        info['manifest_sha256']=signature
        outside=origin.get('segment_ids') and seg['id'] not in origin['segment_ids']
        for boundary,sides in _design(db,path,p,info):
            shown=[m for m in manifest if m.get('design')==boundary['fingerprint']]
            if [m['sha256'] for m in shown]!=[s['frame_sha256'] for s in sides]:continue
            # Only the named incoming shot in an authenticated two-frame comparison.
            # Its predecessor cannot be paid for while that design is unresolved.
            if boundary['to_shot']==info['engine_shot'] and shown[1].get('design_receiver'):
                receiver=design_receiver(db,root,boundary)
                if (receiver and receiver==shown[1]['design_receiver'] and receiver['id']==info['shot_id']
                        and (not outside or (origin.get('action')=='continue_ready'
                             and boundary['left'] in origin['segment_ids']
                             and origin['segment_versions'].get(boundary['left'])==receiver['previous']['version']))):
                    info['design_receiver']=receiver
            if outside and not info.get('design_receiver'):continue
            other=next(s for s in sides if s['id']!=info['engine_shot'])
            info['neighbour']=_neighbour(root,path,other)
            break
        if outside and not info.get('design_receiver'):raise ValueError()
        edge=action_match.dependencies(root).get(info['engine_shot'])
        if edge:
            if info.get('design_receiver'):
                if info['neighbour']['id']!=edge['from']:raise ValueError()
            else:
                key,_,_=_action(db,path,root,info)
                shown=[m for m in manifest if m.get('match')==digest(key)]
                if [i.get('role') for i in shown]!=['out','first'] or shown[1]['sha256']!=info['image_sha256']:
                    raise ValueError()
                info.update(source=_source(key),tail_sha256=shown[0]['sha256'])
        if not info.get('source') and not info.get('neighbour'):raise ValueError()
        if callback:
            source=info.get('source') or {}
            if not source or source['job']!=origin['video_job_id']:raise ValueError()
            sample=db.execute("""SELECT r.id,r.verdict FROM reviews r JOIN events e
                ON r.id=json_extract(e.payload,'$.review_id')
                WHERE e.kind='review_video_samples' AND e.state='recorded' AND r.stage='视频'
                AND r.shot_id=? AND r.rowid>? AND r.rowid<? AND json_extract(e.payload,'$.job_id')=?
                AND json_extract(e.payload,'$.video_job_id')=? AND json_extract(e.payload,'$.video_sha256')=?
                AND json_extract(e.payload,'$.manifest_sha256')=? ORDER BY r.rowid DESC LIMIT 1""",
                (source['previous']['id'],baseline,review['seq'],job['id'],source['job'],source['video_sha256'],signature)).fetchone()
            if not sample or sample['verdict']!='uninspected' or (recover and sample['id'] not in result['evidence_ids']):
                raise ValueError()
            info['video_sample_review_id']=sample['id']
        # A source comparison already establishes the defect. Supply the outgoing
        # design too, so a fix at the entrance does not break the following cut.
        if info.get('source') and not info.get('neighbour'):
            for boundary,sides in _design(db,path,p,info):
                if boundary['from_shot']!=info['engine_shot']:continue
                info['neighbour']=_neighbour(root,path,sides[1])
                break
    except (ValueError,OSError,TypeError,StopIteration,KeyError,RuntimeError) as exc:
        raise Conflict('须有本轮同版前镜原片与目标首帧对照，或相邻设计双图启动凭据') from exc


def enqueue(store,db,patch,*,observation=None):
    sid=patch['segment_id']
    data=dict(action='frame_patch',frame_patch_id=patch['id'],project_id=patch['project_id'],
              script_id=patch['script_id'],segment_id=sid,segment_ids=[sid],
              segment_versions={sid:patch['version']},version=patch['version'],shot_id=patch['shot_id'],
              segment_script_id=patch['segment_script_id'],reason='定向修复首帧',attempt=1,
              frame_patch_round=patch.get('round',1))
    if observation:data.update(reason='首帧观察已完成',observation_ids=[observation])
    key=patch['id']+'-'+(observation or 'start')
    if not db.execute('SELECT 1 FROM events WHERE id=?',(key,)).fetchone():
        store.event(db,'local_continuation',data,'pending',key)


def request(store,db,path,segment,data,*,recover=False):
    sid=segment['id']
    if data['stage']!='首帧' or len(data['reason'].strip())<12:raise Conflict('请指定首帧及具体接切差异')
    p,seg,root,inputs=_inputs(db,path,sid,data['shot_id'],data['version'],data['script_id'])
    if p['script_id']!=data['project_script_id'] or store.pending_storyboard_write(db):
        raise Conflict('项目剧本已变化或仍有未决写入')
    eid='patch-'+digest([p['script_id'],sid,seg['version'],data['shot_id']])[:40]
    previous=db.execute("SELECT state,payload FROM events WHERE id=?",(eid,)).fetchone()
    if previous:
        if previous['state']=='pending' and json.loads(previous['payload'])['review_id']==data['review_id']:
            return {'id':eid,'state':'pending'}
        raise Conflict('本镜同版已有修复记录，不重复生成')
    require_clear(db,sid)
    if store.storyboard_review_problem(db,path,p,seg) or store.completed_frame_review_problem(db,path,p,seg,seg['version']-1):
        raise Conflict('现有分镜或首帧审查凭据无效，不能签发定向修复')
    info=dict(inputs,id=eid,root_id=eid,round=1,feedback=[],project_id=p['id'],script_id=p['script_id'],segment_id=sid,version=seg['version'],
              segment_script_id=seg['script_id'],shot_id=data['shot_id'],review_id=data['review_id'],
              source_job_id=data['job_id'],reason=data['reason'])
    _verify_finding(db,path,p,seg,root,info,recover)
    _start_round(store,db,info)
    return dict(id=eid,state='pending',shot_id=info['shot_id'],version=seg['version'])


def _start_round(store,db,info):
    store.event(db,'frame_patch',info,'pending',info['id'])
    reason=info['feedback'][-1]['evidence'] if info['feedback'] else info['reason']
    db.execute("UPDATE segments SET status='blocked',issue=? WHERE id=?",
               (f"正在定向修复 {info['engine_shot']} 首帧，第 {info['round']}/{MAX_ROUNDS} 轮，等待复审。"+reason[:420],
                info['segment_id']))
    enqueue(store,db,info)
    store.touch(db)


def validate_scope(db,path,details):
    patch=require_target(db,path,details['segment_id'],details['shot_id'],details['version'],details['segment_script_id'])
    if patch['id']!=details.get('frame_patch_id') or patch['script_id']!=details['script_id']:
        raise Conflict('首帧修复已失效')
    return patch


def failure(store,db,patch,reason):
    """Do not retry a technical failure, unverified rejection or exhausted repair."""
    n=patch.get('round',1)
    status='已达上限，需人工核对' if n>=MAX_ROUNDS else '需核对'
    reason=(f"定向首帧修复待核对 {patch['engine_shot']}。第 {n}/{MAX_ROUNDS} 轮{status}。"+str(reason))[:500]
    if not db.execute("""UPDATE events SET state='failed',error=?,updated=? WHERE id=?
                      AND kind='frame_patch' AND state='pending'""",(reason,now(),patch['id'])).rowcount:return
    db.execute("""UPDATE segments SET status='blocked',issue=? WHERE id=? AND version=?
               AND stage='视频' AND script_id=?""",(reason,patch['segment_id'],patch['version'],patch['segment_script_id']))
    store.event(db,'coordination_required',dict(project_id=patch['project_id'],script_id=patch['script_id'],
                segment_id=patch['segment_id'],frame_patch_id=patch['id'],reason=reason),'pending')


def _verify_completion(store,db,path,p,patch,job):
    sid=patch['segment_id']
    seg=db.execute('SELECT * FROM segments WHERE id=?',(sid,)).fetchone()
    if store.pending_storyboard_write(db):raise Conflict('仍有分镜或首帧写入待核对')
    rows=db.execute("""SELECT r.id,r.verdict,r.shot_id,r.rowid AS seq,e.payload FROM events e
        JOIN reviews r ON r.id=json_extract(e.payload,'$.review_id')
        WHERE e.kind='frame_patch_review' AND e.state='recorded' AND json_extract(e.payload,'$.patch_id')=?
        AND r.stage='首帧' AND r.segment_version=? AND r.segment_id=? AND r.script_id=? ORDER BY r.rowid""",
        (patch['id'],seg['version'],sid,seg['script_id']))
    reviews={r['shot_id']:r for r in rows}
    single=reviews.get(patch['shot_id'])
    overall=reviews.get(None)
    if not single or not overall or single['verdict']!='pass' or overall['verdict']!='pass' or single['seq']>=overall['seq']:
        raise Conflict('缺少本次修复的新图逐镜及整段复审通过记录')
    link=json.loads(single['payload'])
    manifest,_=visual_attachments.launched_manifest(path,link['job_id'])
    require_comparisons(patch,manifest)
    if patch.get('feedback'):
        record=db.execute("""SELECT payload FROM events WHERE kind='review_visual_evidence' AND state='recorded'
            AND json_extract(payload,'$.review_id')=? AND json_extract(payload,'$.job_id')=?""",
            (single['id'],link['job_id'])).fetchone()
        if not record:raise Conflict('复审缺少本轮附图凭据')
        require_feedback_resolved(patch,json.loads(record[0]).get('visual_resolutions'))
    bind=db.execute("""SELECT payload FROM events WHERE kind='art_bind' AND state='completed'
                       AND json_extract(payload,'$.frame_patch_id')=?""",(patch['id'],)).fetchall()
    if len(bind)!=1 or json.loads(bind[0][0])['asset_sha256']==patch['image_sha256']:
        raise Conflict('须提交本次针对差异修复并绑定的新图')
    problem=store.completed_frame_review_problem(db,path,p,seg,seg['version']-1)
    if problem:raise Conflict(problem)
    art=db.execute("""SELECT id FROM events WHERE kind='engine_review' AND state='completed'
        AND json_extract(payload,'$.stage')='art' AND json_extract(payload,'$.segment_id')=?
        AND json_extract(payload,'$.version')=? AND json_extract(payload,'$.segment_script_id')=?
        AND json_extract(payload,'$.script_id')=? AND rowid>(SELECT MAX(rowid) FROM events
          WHERE kind='frame_patch_review' AND json_extract(payload,'$.patch_id')=?) ORDER BY rowid DESC LIMIT 1""",
        (sid,patch['version'],seg['script_id'],p['script_id'],patch['id'])).fetchone()
    if not art:raise Conflict('修复后需要重新完成本段引擎美术审查')
    return dict(shot_review_id=single['id'],segment_review_id=overall['id'],engine_review_id=art[0],
                asset_id=json.loads(bind[0][0])['asset_record_id'],job_id=job['id'])


def video_findings(db,segment):
    """A failed take stays failed. Its review cannot block comparing the next unshot frame."""
    resolved={row.get('review_id') for row in _patches(db,segment,('completed',))}
    latest={row['shot_id']:row for row in db.execute("""SELECT id,shot_id,verdict,evidence FROM reviews
        WHERE segment_id=? AND segment_version=? AND script_id=? AND stage='视频' ORDER BY rowid""",
        (segment['id'],segment['version'],segment['script_id']))}
    issues=[r for r in latest.values() if r['id'] not in resolved and r['verdict'] in ('fail','uninspected')]
    failed=[r for r in issues if r['verdict']=='fail']
    # Only service-attested footage is an edit finding. Segment failures,
    # design problems and reviews with no matching download still stop work.
    def sampled(row):
        return row['shot_id'] and db.execute("""SELECT 1 FROM events e
            JOIN jobs j ON j.id=json_extract(e.payload,'$.video_job_id')
            WHERE e.kind='review_video_samples' AND e.state='recorded'
              AND json_extract(e.payload,'$.review_id')=? AND j.shot_id=? AND j.segment_id=?
              AND j.segment_version=? AND j.script_id=? AND j.kind IN ('video','video_retake')
              AND j.state='completed' AND j.engine_take=json_extract(e.payload,'$.video_take_id')""",
            (row['id'],row['shot_id'],segment['id'],segment['version'],segment['script_id'])).fetchone()
    status='blocked' if any(not sampled(r) for r in failed) else '待检查' if issues else 'pending'
    message='；'.join(dict.fromkeys(r['evidence'] or '审查尚未完成' for r in sorted(issues,key=lambda r:r['verdict']!='fail')))
    return status,message


def _restore_video_findings(db,patch):
    """Retire only the precise still findings. Keep actual take and other shot issues visible."""
    segment=db.execute('SELECT * FROM segments WHERE id=?',(patch['segment_id'],)).fetchone()
    status,message=video_findings(db,segment)
    db.execute("""UPDATE segments SET status=?,issue=? WHERE id=? AND version=? AND stage='视频'""",
               (status,message,patch['segment_id'],patch['version']))


def on_exit(store,db,path,p,job,previous,decision,state,detail):
    """Fence repair callbacks from generic production and wake ordinary checks only after all gates."""
    from . import scheduler
    if previous.get('action')!='frame_patch':
        return bool(db.execute("""SELECT 1 FROM events WHERE kind='frame_patch'
            AND json_extract(payload,'$.source_job_id')=?""",(job['id'],)).fetchone())
    patch=active(db,previous['segment_id'])
    if not patch or previous.get('frame_patch_id')!=patch['id']:return True
    try:
        validate_scope(db,path,previous)
        if state=='completed' and decision and decision['outcome']=='waiting_visual_review':
            for eid in decision['evidence_ids']:
                row=db.execute("SELECT payload FROM events WHERE id=? AND kind IN ('visual_request','visual_observation')",(eid,)).fetchone()
                if not row:raise Conflict('缺少本镜观察凭据')
                item=json.loads(row[0])
                if not observation_allowed(db,item.get('request',item)) or item.get('request',item).get('shot_id')!=patch['shot_id']:
                    raise Conflict('观察请求不属于本次修复')
            return True
        if (state=='failed' and decision and decision['outcome']=='blocked' and previous.get('observation_ids')
                and patch.get('round',1)<MAX_ROUNDS):
            from .frame_patch_rounds import advance
            advance(store,db,path,p,patch['id'],job['id'])
            return True
        if not decision or decision['outcome']!='done' or state!='completed':
            raise Conflict((decision or {}).get('reason') or detail or '未收到复审结果')
        proof=_verify_completion(store,db,path,p,patch,job)
    except (OSError,ValueError,KeyError,TypeError,IndexError,RuntimeError) as exc:
        failure(store,db,patch,str(exc))
    else:
        db.execute("UPDATE events SET state='completed',payload=?,updated=? WHERE id=? AND state='pending'",
                   (json.dumps(dict(patch,completion=proof),ensure_ascii=False),now(),patch['id']))
        _restore_video_findings(db,patch)
        store.event(db,'frame_patch_completed',dict(proof,frame_patch_id=patch['id'],segment_id=patch['segment_id'],
                    shot_id=patch['shot_id'],script_id=p['script_id']))
    scheduler._queue_ready(store,db,p,job,{'outcome':'done'},previous)
    return True
