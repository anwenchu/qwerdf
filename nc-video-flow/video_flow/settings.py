"""Public video settings only; never expose or load secrets here."""
import os
from pathlib import Path
from .pricing import RATES

ROOT=Path(__file__).resolve().parent.parent
NAMES=('VIDEO_FLOW_DEFAULT_VIDEO_MODEL','VIDEO_FLOW_DEFAULT_VIDEO_RESOLUTION')


def validate(model,resolution):
    if model not in RATES or resolution not in RATES[model]:
        raise ValueError('视频模型或分辨率不在已支持的配置中')
    return str(model),str(resolution)


def public_values(names):
    values={}
    path=ROOT/'.env'
    if path.is_file() and not path.is_symlink():
        for line in path.read_text(encoding='utf-8').splitlines():
            name,sep,value=line.strip().partition('=')
            if sep and name.strip() in names and value.strip():
                values[name.strip()]=value.strip().strip('"\'')
    for name in names:
        if os.environ.get(name):values[name]=os.environ[name]
    return values


def defaults():
    values=public_values(NAMES)
    return validate(values.get(NAMES[0],'grok-imagine-video-1.5-lite'),values.get(NAMES[1],'720p'))


def effective(project, root):
    """Old projects retain the provider settings they already used."""
    import json
    from .engine import project_engine_dir
    model=project.get('video_model');resolution=project.get('video_resolution')
    provider=project_engine_dir({**project,'path':str(root)})/'provider.json'
    if (not model or not resolution) and provider.is_file() and not provider.is_symlink():
        config=json.loads(provider.read_text(encoding='utf-8'))
        model=model or config.get('model');resolution=resolution or config.get('resolution')
    if not model or not resolution:
        default_model,default_resolution=defaults()
        model=model or default_model;resolution=resolution or default_resolution
    return str(model),str(resolution)
