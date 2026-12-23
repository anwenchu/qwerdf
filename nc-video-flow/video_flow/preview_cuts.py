"""Read the actual preview manifest for quick manual cut inspection."""
import json
from pathlib import Path


def cuts(store,project_id,asset_id):
    project=store.get(project_id)
    asset=next((x for x in project['assets'] if x['id']==asset_id and x['kind']=='preview'),None)
    if not asset:raise FileNotFoundError('预览不存在')
    root=Path(project['path']).resolve()
    video=(root/asset['path']).resolve()
    if not video.is_relative_to(root) or not video.is_file():raise FileNotFoundError('预览文件不存在')
    manifest=video.with_suffix('.json').resolve()
    if not manifest.is_relative_to(root) or not manifest.is_file():raise FileNotFoundError('预览剪辑清单不存在')
    from .delivery import verify_binding
    from .av_review import timeline
    from .av_media import sha
    verify_binding(asset, video)
    try:
        if manifest.stat().st_size>2*1024*1024:raise ValueError()
        data=json.loads(manifest.read_text(encoding='utf-8'));clips=data['clips']
        if data.get('preview') is not True or not isinstance(clips,list) or not 1<=len(clips)<=500:raise ValueError()
        if data.get('manifest_version') == 2:
            expected = asset.get('delivery', {}).get('output_sha256') or sha(video)
            if data.get('output_sha256') != expected:
                raise ValueError()
        parsed = timeline(clips, manifest=data)
        result = [{'from_shot':left['shot'], 'to_shot':right['shot'],
                   'time':round(right['start'],3), 'seek':round(max(left['start'],right['start']-1),3),
                   'source_out':left['source_out'], 'source_in':right['source_in'],
                   'from_take':left['take'], 'to_take':right['take'],
                   'placeholder':left['placeholder'] or right['placeholder']}
                  for left,right in zip(parsed,parsed[1:])]
        mode=data.get('cut_mode','rough')
        if mode=='source_decisions' and not all(
                isinstance(row.get('decision'),dict) and row['decision'].get('reason')
                and row['decision'].get('keep') and row.get('take') and not row.get('placeholder')
                and not row.get('padding') for row in clips):
            raise ValueError('原片选剪记录不完整')
        return {'cuts':result, 'cut_mode':mode,
                'note':('按原片决定试剪' if mode=='source_decisions' else '粗剪或历史预览')+
                    '。时间来自本次清单，仍需实看动作、回听对白与切点。'}
    except (OSError,ValueError,KeyError,TypeError,OverflowError) as exc:
        raise ValueError('预览剪辑清单无效，无法定位切镜') from exc
