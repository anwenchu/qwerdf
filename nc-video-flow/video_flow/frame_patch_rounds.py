"""One successor for a rejected, unbound still. The caller owns the write transaction."""
import json

from . import frame_patch, frame_resolutions, run_control, visual_attachments
from .av_media import read_json, sha
from .engine import project_engine_dir
from .store import Conflict, now
from .visual_observation import observation_inputs_current


def _event(db,kind,state,key):
    row=db.execute('SELECT payload FROM events WHERE id=? AND kind=? AND state=?',(key,kind,state)).fetchone()
    if not row:raise Conflict('缺少本轮有效凭据 '+kind)
    return json.loads(row[0])


def _rejection(db,path,p,seg,patch,job_id):
    """Use the attested reviewer, not a generation worker's report or a text-only failure."""
    from .scheduler import _origin
    job=db.execute("SELECT * FROM jobs WHERE id=? AND kind='codex' AND state='failed' AND script_id=?",
                   (job_id,p['script_id'])).fetchone()
    origin=_origin(db,job) if job else {}
    if (origin.get('action')!='frame_patch' or origin.get('frame_patch_id')!=patch['id']
            or origin.get('shot_id')!=patch['shot_id'] or len(origin.get('observation_ids',[]))!=1):
        raise Conflict('需要本轮单镜附图复审任务')
    oid=origin['observation_ids'][0]
    result=_event(db,'codex_result','blocked','result-'+job_id)
    launch=_event(db,'codex_launch','recorded','launch-'+job_id)
    receipt=_event(db,'codex_exit','recorded','exit-'+job_id)
    if (any(r['job_id']!=job_id or r['script_id']!=p['script_id'] for r in (result,launch,receipt))
            or receipt['exit_code']!=0 or result['run_id']!=run_control.run_id(db,p['script_id'])
            or result['segment_id']!=seg['id'] or result['segment_version']!=seg['version']
            or result['stage']!='首帧' or result['outcome']!='blocked'):
        raise Conflict('复审退出状态或版本不匹配')
    review=db.execute("""SELECT rowid AS seq,* FROM reviews WHERE segment_id=? AND shot_id=? AND stage='首帧'
        AND segment_version=? AND script_id=? ORDER BY rowid DESC LIMIT 1""",
        (seg['id'],patch['shot_id'],seg['version'],seg['script_id'])).fetchone()
    if (not review or review['verdict']!='fail' or review['id'] not in result['evidence_ids']
            or review['seq']<=launch['evidence_start']['reviews'] or len(review['evidence'].strip())<12):
        raise Conflict('仅已附图且明确逐镜不通过的复审可申请下一轮')
    link=db.execute("""SELECT a.payload FROM events a JOIN events b
        ON json_extract(a.payload,'$.review_id')=json_extract(b.payload,'$.review_id')
        WHERE a.kind='review_visual_evidence' AND b.kind='frame_patch_review'
        AND a.state='recorded' AND b.state='recorded' AND b.rowid>a.rowid
        AND json_extract(a.payload,'$.review_id')=? AND json_extract(a.payload,'$.observation_id')=?
        AND json_extract(a.payload,'$.job_id')=? AND json_extract(b.payload,'$.job_id')=?
        AND json_extract(b.payload,'$.patch_id')=? AND json_extract(b.payload,'$.shot_id')=?""",
        (review['id'],oid,job_id,job_id,patch['id'],patch['shot_id'])).fetchone()
    if not link:raise Conflict('本轮逐镜复审未关联本次附图')
    link=json.loads(link[0])
    obs=_event(db,'visual_observation','completed',oid)
    root=project_engine_dir(dict(p,path=str(path)))
    if (not frame_patch._belongs(db,patch,obs) or link['image_sha256']!=obs['sha256']
            or not observation_inputs_current(path,root,obs)):
        raise Conflict('候选、参考或分镜已变化，不能沿用本轮意见')
    manifest,signature=visual_attachments.launched_manifest(path,job_id)
    if signature!=link['manifest_sha256'] or not visual_attachments.matches_observation(manifest,oid,obs):
        raise Conflict('本轮附图清单与复审不一致')
    frame_patch.require_comparisons(patch,manifest)
    decisions=link.get('visual_resolutions') or []
    issues=frame_resolutions.findings(db,seg,seg['version'],patch['shot_id'],decisions=decisions)
    problem=frame_resolutions.resolution_problem(issues,obs['sha256'],decisions,'fail')
    covered={(r['observation_id'],r['check']) for r in decisions}
    if problem or any(k not in covered for k,(image,_) in issues.items() if image==obs['sha256']):
        raise Conflict(problem or '本轮复审须逐项记录当前候选的关键异常')
    candidate=obs['candidate']
    asset,=[item for item in read_json(root/'assets.json')['items'] if item['id']==patch['engine_asset_id']]
    image,=[i for i in asset['candidates'] if i['id']==candidate['candidate_id']]
    if (image['status']!='downloaded' or asset.get('selected')==image['id']
            or image['flow_plan_id']!=candidate['plan_id'] or image['sha256']!=obs['sha256']
            or (root/image['file']).resolve()!=(path/obs['image_path']).resolve()
            or sha(path/obs['image_path'])!=obs['sha256']
            or obs['sha256'] in [patch['image_sha256']]+[r['sha256'] for r in patch.get('feedback',[])]):
        raise Conflict('候选已选择、发生变化或与历史图片重复')
    return dict(patch_id=patch['id'],job_id=job_id,review_id=review['id'],observation_id=oid,
                evidence=review['evidence'],resolutions=decisions,sha256=obs['sha256'],
                image_path=obs['image_path'],candidate_id=image['id'],plan_id=candidate['plan_id'])


def advance(store,db,path,p,patch_id,job_id,*,recover=False):
    """Accept an existing failed first round only for an explicitly requested migration."""
    state='failed' if recover else 'pending'
    patch=_event(db,'frame_patch',state,patch_id)
    sid=patch['segment_id']
    seg=db.execute('SELECT * FROM segments WHERE id=?',(sid,)).fetchone()
    history=patch.get('feedback',[])
    n=patch.get('round',1)
    root=patch.get('root_id',patch_id)
    if (type(n)!=int or n!=len(history)+1 or not 1<=n<frame_patch.MAX_ROUNDS
            or (recover and n!=1) or patch_id!=(root if n==1 else f'{root}-r{n}')):
        raise Conflict('本镜已达到修复上限或轮次凭据不一致')
    if (not seg or patch['id']!=patch_id or patch['script_id']!=p['script_id'] or patch['project_id']!=p['id']
            or seg['status']!='blocked' or run_control.terminal(db) or store.pending_storyboard_write(db)
            or store.segment_needs_timeline_sync(db,sid)
            or db.execute("""SELECT 1 FROM events WHERE state='pending'
                AND kind IN ('script_impact_pending','script_sync_pending','rollback_requested')""").fetchone()):
        raise Conflict('项目、脚本、段落状态或创作写入已变化')
    if (frame_patch._patches(db,seg,('failed','pending'))!=[patch]
            or db.execute("""SELECT 1 FROM events WHERE kind IN ('art_frame_select','art_bind')
                    AND json_extract(payload,'$.frame_patch_id')=?""",(patch_id,)).fetchone()):
        raise Conflict('本段有其他阻断，或该候选已有选图、绑定记录')
    frame_patch._require_inputs(db,path,patch,sid,patch['shot_id'],patch['version'],patch['segment_script_id'])
    feedback=_rejection(db,path,p,seg,patch,job_id)
    key=f'{root}-r{n+1}'
    if db.execute("SELECT 1 FROM events WHERE id IN (?,?)",(key,key+'-start')).fetchone():
        raise Conflict('下一轮已存在，不重复排队')
    if recover:
        alert,=db.execute("""SELECT id FROM events WHERE kind='coordination_required' AND state='pending'
            AND json_extract(payload,'$.frame_patch_id')=? AND json_extract(payload,'$.reason')=?""",
            (patch_id,seg['issue'])).fetchall()
        db.execute("UPDATE events SET state='superseded',updated=? WHERE id=?",(now(),alert['id']))
    db.execute("UPDATE events SET state='iterated',updated=? WHERE id=? AND state=?",(now(),patch_id,state))
    successor=dict(patch,id=key,round=n+1,root_id=root,feedback=history+[feedback])
    frame_patch._start_round(store,db,successor)
    return successor
