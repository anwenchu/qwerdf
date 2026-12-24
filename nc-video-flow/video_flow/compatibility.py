"""Local workbench/engine compatibility. Inspection never imports engine code."""
import json
import os
from pathlib import Path

WORKBENCH_PROTOCOL = 4
OPTIONAL = {'scene_craft_v1', 'music_cues_v1', 'sound_bridges_v1', 'shot_design_v1', 'dialogue_edit_v1', 'source_cut_v2', 'scene_direction_v1', 'studio_direction_v1'}
REQUIRED = {'auto_flow', 'preview_job_id', 'cut_manifest_v2', 'explicit_takes', 'trimmed_placeholders', 'verified_delivery',
            'isolated_permit_v1', 'confirmed_retake_v1', 'pair_timeline_review_v1', 'lean_production_v1',
            'creative_rehearsal_v2', 'source_cut_v1', 'film_review_v1', 'dynamic_duration_v1', 'seedance_v1'}
ENTRYPOINTS = ('auto_flow.py', 'edit.py', 'workflow.py', 'video.py', 'seedance.py', 'review.py', 'audience.py', 'rehearsal.py', 'source_cut.py', 'film_story.py')


def status(engine=None):
    from .engine import ENGINE
    location = Path(engine or os.environ.get('VIDEO_FLOW_ENGINE') or ENGINE) / 'skills/nc-drama'
    result = {'workbench_protocol': WORKBENCH_PROTOCOL, 'engine_protocol': None,
              'compatible': False, 'features': [], 'reason': ''}
    try:
        raw = json.loads((location / 'engine_capabilities.json').read_text(encoding='utf-8'))
        version, features = raw['protocol'], raw['features']
        if type(version) is not int or not isinstance(features, list) or not all(isinstance(f, str) for f in features):
            raise ValueError
        result.update(engine_protocol=version, features=sorted(set(features) & (REQUIRED | OPTIONAL)))
        missing = sorted(REQUIRED.difference(features))
        missing.extend(name for name in ENTRYPOINTS if not (location / 'scripts' / name).is_file())
        if {'music_cues_v1','sound_bridges_v1'}.intersection(features) and not (location / 'scripts/music.py').is_file():
            missing.append('music.py')
        if version != WORKBENCH_PROTOCOL:
            problem = f'引擎协议 v{version} 与工作台要求的 v{WORKBENCH_PROTOCOL} 不一致'
        elif missing:
            problem = '引擎缺少 ' + '、'.join(missing)
        else:
            return dict(result, compatible=True)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        problem = '未找到有效的 AutoDrama-Lite 引擎能力声明'
    result['reason'] = problem + '。可以查看已有项目和核对旧任务。请同步引擎后再开始新制作。'
    return result


def require_compatible():
    info = status()
    if not info['compatible']:
        from .store import Conflict
        raise Conflict(info['reason'])
