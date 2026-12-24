"""Independent preflight for a single workbench-managed segment.

Called only by the engine after it consumes a coordinator-issued permit.
Standalone engine projects continue using the engine's normal preflight.
"""
import sqlite3
from pathlib import Path

from .engine import project_engine_dir
from .production_script import check_frozen_plan, manifest, verify
from .scoped_preflight import validate as validate_scope
from .segment_control import require_active
from .store import Store


def validate(root,project,data,job_id,engine_shot):
    root=Path(root).resolve();local=root/'.video-flow.sqlite3';parent=root.parent/'.video-flow.sqlite3'
    db_path=local if local.is_file() else parent
    if not db_path.is_file() or (db_path==parent and root.name!='production'):
        raise ValueError('缺少受管项目状态，不能进行分段预审')
    with sqlite3.connect(db_path.resolve().as_uri()+'?mode=ro',uri=True) as db:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN')
        job=db.execute("SELECT * FROM jobs WHERE id=? AND kind IN ('video','video_retake')",(job_id,)).fetchone()
        flow=db.execute('SELECT * FROM project').fetchone()
        segment=db.execute('SELECT * FROM segments WHERE id=?',(job['segment_id'],)).fetchone() if job else None
        shot=db.execute('SELECT * FROM shots WHERE id=?',(job['shot_id'],)).fetchone() if job else None
        if (not job or job['state']!='submitting' or not flow or flow['paused'] or flow['state']=='讨论' or not segment or
            segment['stage']!='视频' or segment['version']!=job['segment_version'] or segment['script_id']!=job['script_id'] or
            not shot or shot['segment_id']!=segment['id'] or shot['engine_id']!=engine_shot):
            raise ValueError('视频任务或段落版本已变化')
        require_active(db,segment['id'])
        from .parallel import require_payment
        require_payment(db,db_path.parent,flow,segment['id'],shot['id'])
        if job['kind']=='video':
            from . import action_match
            action_match.check(db,db_path.parent,flow,shot['id'],job_id=job_id)
        if project_engine_dir({**dict(flow),'path':str(db_path.parent)})!=root:raise ValueError('引擎项目不匹配')
        pending=db.execute("SELECT 1 FROM events WHERE kind IN ('script_impact_pending','script_sync_pending','video_settings_sync_pending') AND state='pending' LIMIT 1").fetchone()
        if pending or Store.segment_needs_timeline_sync(db,segment['id']) or Store.pending_storyboard_write(db):
            raise ValueError('工作流存在待核对的写入或同步')
        for name in ('storyboard_review_problem','completed_frame_review_problem'):
            if name=='storyboard_review_problem':problem=Store.storyboard_review_problem(db,db_path.parent,flow,segment)
            else:problem=Store.completed_frame_review_problem(db,db_path.parent,flow,segment,segment['version']-1)
            if problem:raise ValueError(problem)
        Store.require_automatic_storyboard_inputs(db,db_path.parent,flow,segment)
        Store.require_downstream_shot_reviews(db,db_path.parent,flow,segment)
        ids=[r['engine_id'] for r in db.execute('SELECT engine_id FROM shots WHERE segment_id=? ORDER BY position,id',(segment['id'],))]
        from review import stage_status
        if stage_status(root,project,data,'script')!='pass':raise ValueError('当前正式剧本的引擎审查缺失或过期')
        _,mapping=verify(db,root,flow['script_id'])
        scopes=manifest(db,flow,mapping)
        check_frozen_plan(db,mapping,scopes)
        if flow['api_seconds']:
            from .production_plan import validate_coverage
            validate_coverage(db,db_path.parent,flow,project,scopes,data,preflight=True)
        if mapping.get('chapters'):
            from art import approved_asset, item_for
            from .av_media import read_json
            from .chapters import shared_cast, require_cast_refs
            plan = read_json(root/'workflow.json').get('plan') or {}
            required = shared_cast(db,scopes,project,data,plan)[engine_shot]
            if required:
                source = next(s for s in data['shots'] if s['id']==engine_shot)
                items = [item_for(root,aid) for aid in source.get('art_refs',[])]
                frames = [item for item in items if item.get('kind')=='frame']
                if len(frames)!=1:
                    raise ValueError('跨章角色需要唯一已接纳的本镜首帧')
                require_cast_refs(required,frames[0].get('references',[]),engine_shot)
                actors = {c['id']:c for c in project['characters']}
                for cid in required:
                    if actors[cid].get('reference')!=approved_asset(root,project,cid)['file']:
                        raise ValueError(f'{cid} 跨章主参考与已选人物图不一致')
        scope=next(s for s in scopes if s['id']==segment['id'])
        ordered=[r['engine_id'] for r in db.execute('SELECT shots.engine_id FROM shots JOIN segments ON '
            'shots.segment_id=segments.id ORDER BY segments.position,shots.position,shots.id')]
        actual=[s.get('id') for s in data['shots']]
        present=set(actual)
        if actual!=[sid for sid in ordered if sid in present]:
            raise ValueError('引擎镜头片序与全片分段清单不一致')
        validate_scope(root,project,data,ids,scope)
