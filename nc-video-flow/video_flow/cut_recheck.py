"""Resolve questions about one published cut without approving or rendering anything."""
import hashlib
import json

from . import av_review, single_run
from .av_evidence import _observation
from .av_media import digest
from .store import Conflict, Store


def _validate(form, record):
    if not isinstance(record,dict) or set(record)!=set(form) or any(
            record[k]!=v for k,v in form.items() if k!='observations'):
        raise Conflict('预览、视听证据或疑点已变化，请重新读取本版复核表')
    observations=record['observations']
    if not isinstance(observations,dict) or observations.keys()!=form['observations'].keys():
        raise ValueError('请逐项复核本版疑点与原剪依据，不能遗漏或代填其他版本')
    for key,question in form['observations'].items():
        row=observations[key]
        if (not isinstance(row,dict) or set(row)!=set(question) or row['label']!=question['label']
                or type(row['at']) not in (int,float) or not 0<=row['at']<form['duration']
                or question['at'] is not None and row['at']!=question['at']
                or not _observation(row['evidence']) or len(row['evidence'])>800):
            raise ValueError(f"{question['label']} 需填写本版时码与具体实见实听依据，保留首看原时码")


def current(db,manifest,av,questions,viewer):
    """Project only a complete, explicit response to exactly the outstanding questions."""
    duration=manifest.get('timeline_duration')
    if (not questions or not av or av.get('asset_id')!=manifest['asset_id']
            or not av.get('evidence_revision') or av.get('failed')!=0
            or av.get('unverified')!=0 or av.get('video_sha256')!=manifest['output_sha256']
            or (av.get('shots'),av.get('cuts'))!=(len(manifest['clips']),len(manifest['clips'])-1)
            or type(duration) not in (float,int) or not 0<duration<=7200
            or manifest.get('cut_mode') not in ('rough','source_decisions')
            or single_run.policy(db)
            or hashlib.sha256(Store.timeline_snapshot(db).encode()).hexdigest()!=manifest.get('timeline_sha256')):
        return None
    form={k:manifest[k] for k in ('script_id','asset_id','output_sha256','manifest_sha256')}
    form.update(duration=duration,shots=len(manifest['clips']))
    revision=digest([form,manifest['timeline_sha256'],av['evidence_revision'],viewer,questions])
    form.update(action='retain_cut',revision=revision,observations=questions)
    saved=db.execute("SELECT payload FROM events WHERE id=? AND kind='cut_recheck' AND state='recorded'",
                     ('retain-cut-'+revision,)).fetchone()
    if not saved:
        return dict(retained=False,form=form)
    try:
        record=json.loads(saved[0])
        _validate(form,record)
    except (ValueError,TypeError,RecursionError):
        return None
    return dict(retained=True,form=record)


def retain(store,pid,asset_id,record):
    """User-only action. Re-read the film outside the write lock and fence both ends."""
    from .board_read import catalog_release
    path=store.path_for(pid)

    def check(db):
        project=db.execute('SELECT * FROM project').fetchone()
        review=catalog_release(db,path,dict(project))
        state=(review or {}).get('cut_check')
        if (project['legacy'] or store.pending_storyboard_write(db) or not state
                or review['asset_id']!=asset_id or review['failed']):
            raise Conflict('请核对当前预览、逐镜与剪点视听证据以及未解决的失败项')
        if state['retained'] and state['form']!=record:
            raise Conflict('本版已登记不同的实片复核依据')
        return state

    with store.connect(path) as db:
        state=check(db)
    _validate(state['form'],record)
    result=dict(asset_id=asset_id,retained=True,note='已登记本版实片复核并保留原剪，未重新导出或签发验收通过')
    if state['retained']:
        return result
    report=av_review.for_asset(store,pid,asset_id)
    if (report['video_sha256']!=record['output_sha256'] or report['summary']['failed']
            or report['summary']['unverified'] or abs(report['duration']-record['duration'])>1e-6
            or (len(report['clips']),len(report['cuts']))!=(record['shots'],record['shots']-1)
            or any(item['status']!='inspected' or not item['verifiable']
                   for item in report['clips']+report['cuts'])):
        raise Conflict('当前实片证据不全或仍有阻断，无法保留原剪')
    with store.connect(path,True) as db:
        latest=check(db)
        if latest['form']['revision']!=record['revision']:
            raise Conflict('复核期间本版预览或依据已变化，未登记')
        if not latest['retained']:
            store.event(db,'cut_recheck',record,'recorded','retain-cut-'+record['revision'])
            store.touch(db)
    return result
