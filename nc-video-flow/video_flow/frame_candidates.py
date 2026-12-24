"""Read-only listing of frame candidates tied to recorded generation plans."""
import hashlib
import json
import re
import stat
from pathlib import Path

from .engine import project_engine_dir


def list_candidates(db,project,scope='frame'):
    """Return untrusted engine data only when associated with a recorded plan."""
    root=project_engine_dir(project)
    try:
        source=root/'assets.json'
        if source.is_symlink():raise ValueError('素材库不能是软链接')
        raw=source.read_bytes();library=json.loads(raw)
        if not isinstance(library,dict) or not isinstance(library.get('items'),list):raise ValueError()
        signature=hashlib.sha256(raw).hexdigest()
    except FileNotFoundError:return [],'missing'
    except (OSError,ValueError,TypeError,RecursionError):return [],'unavailable'
    plans={}
    plan_kind='art_plan' if scope=='frame' else 'art_ref_plan'
    for row in db.execute("SELECT id,payload FROM events WHERE kind=? AND state='recorded'",(plan_kind,)):
        try:
            data=json.loads(row['payload'])
            if isinstance(data,dict) and not data.get('reuse'):plans[row['id']]=data
        except (ValueError,TypeError):continue
    results=[]
    for item in library['items']:
        if not isinstance(item,dict) or (item.get('kind')!='frame' if scope=='frame' else item.get('kind') not in ('character','portrait','location','prop')):continue
        for candidate in item.get('candidates',[]) if isinstance(item.get('candidates'),list) else []:
            if not isinstance(candidate,dict):continue
            plan_id=candidate.get('flow_plan_id')
            if not isinstance(plan_id,str):continue
            plan=plans.get(plan_id);cid=candidate.get('id');sha=candidate.get('sha256')
            if (not plan or not isinstance(plan.get('plan'),dict) or plan.get('engine_asset_id')!=item.get('id') or
                not isinstance(plan['plan'].get('fingerprint'),str) or not plan['plan']['fingerprint'] or
                candidate.get('fingerprint')!=plan.get('plan',{}).get('fingerprint') or
                candidate.get('status') not in ('downloaded','approved') or
                not isinstance(cid,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',cid) or
                not isinstance(sha,str) or not re.fullmatch(r'[0-9a-f]{64}',sha)):continue
            try:
                value=candidate.get('file')
                if not isinstance(value,str) or not value:raise ValueError()
                target=(root/value).resolve()
                if not target.is_relative_to(root.resolve()):raise ValueError()
                present=stat.S_ISREG(target.stat().st_mode)
            except (FileNotFoundError,ValueError):present=False
            except (OSError,RuntimeError,TypeError):present=None
            results.append({'plan_id':plan_id,'candidate_id':cid,'engine_asset_id':item['id'],
                'segment_id':plan.get('segment_id'),'shot_id':plan.get('shot_id'),
                'version':plan.get('version'),'script_id':plan.get('script_id'),
                **({'frame_patch_id':plan['frame_patch_id'],'frame_patch_round':plan['plan'].get('frame_patch_round',1)}
                   if plan.get('frame_patch_id') else {}),
                'status':candidate['status'],'sha256':sha,'file_present':present,'kind':item['kind']})
    signature=hashlib.sha256((signature+json.dumps([(x['plan_id'],x['candidate_id'],x['file_present']) for x in results],ensure_ascii=False)).encode()).hexdigest()
    return results,signature


def image_bytes(store,project_id,plan_id,candidate_id,scope='frame'):
    from .visual_observation import _image_bytes
    from .store import Conflict
    project=store.get(project_id);root=project_engine_dir(project);path=Path(project['path'])
    allowed=next((c for c in project.get('frame_candidates' if scope=='frame' else 'reference_candidates',[]) if c['plan_id']==plan_id and c['candidate_id']==candidate_id),None)
    if not allowed:
        raise FileNotFoundError('首帧候选不存在')
    try:
        library=json.loads((root/'assets.json').read_text(encoding='utf-8'))
        matches=[c for i in library['items'] if isinstance(i,dict) and i.get('kind')==allowed['kind'] and i.get('id')==allowed['engine_asset_id']
                 for c in i.get('candidates',[]) if isinstance(c,dict) and c.get('id')==candidate_id and c.get('flow_plan_id')==plan_id]
        if len(matches)!=1:raise ValueError()
        c=matches[0];target=(root/c['file']).resolve()
        if not target.is_relative_to(root.resolve()):raise ValueError()
        image,content=_image_bytes(path,str(target.relative_to(path.resolve())))
        if c.get('sha256')!=allowed['sha256'] or hashlib.sha256(content).hexdigest()!=allowed['sha256']:raise Conflict('候选图片已变化，请核对')
        return image,content
    except (OSError,ValueError,TypeError,KeyError,RecursionError) as exc:
        raise FileNotFoundError('候选图片不可读取或已变化') from exc
