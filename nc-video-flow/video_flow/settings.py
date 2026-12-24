"""Public project settings only; never expose or load secrets here."""
import json
import os
from pathlib import Path

ROOT=Path(__file__).resolve().parent.parent
NAMES=('VIDEO_FLOW_DEFAULT_VIDEO_MODEL','VIDEO_FLOW_DEFAULT_VIDEO_RESOLUTION')

# Only these official targets can receive credentials. The model is the saved
# project choice, while each accepted take retains its own provider snapshot.
_ARK='https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks'
TARGETS={
    'grok':dict(kind='grok',submit_url='https://api.x.ai/v1/videos/generations',
                poll_url='https://api.x.ai/v1/videos/{task_id}',api_key_env='XAI_API_KEY'),
    'seedance':dict(kind='seedance',submit_url=_ARK,poll_url=_ARK+'/{task_id}',api_key_env='ARK_API_KEY'),
}
_RESPONSE={
    'grok':dict(task_id_path='request_id',video_url_path='video.url',
                success_values=['done'],failure_values=['failed','expired']),
    'seedance':dict(task_id_path='id',video_url_path='content.video_url',
                    success_values=['succeeded'],failure_values=['failed','expired','cancelled']),
}
RESOLUTIONS=('480p','720p','1080p')
MODELS={
    'grok-imagine-video-1.5-lite':('grok',1,RESOLUTIONS),
    'grok-imagine-video-1.5':('grok',1,RESOLUTIONS),
    'doubao-seedance-2-0-260128':('seedance',4,RESOLUTIONS),
    'doubao-seedance-2-0-fast-260128':('seedance',4,RESOLUTIONS[:2]),
}


def validate(model,resolution):
    if (not isinstance(model, str) or not isinstance(resolution, str)
            or model not in MODELS or resolution not in MODELS[model][2]):
        raise ValueError('视频模型或分辨率不在已支持的配置中')
    return str(model),str(resolution)


def provider_config(model,resolution):
    validate(model,resolution)
    kind=MODELS[model][0]
    return dict(TARGETS[kind],**_RESPONSE[kind],status_path='status',image_provider='builtin',
                model=model,resolution=resolution)


def minimum_seconds(project):
    return max(3, MODELS.get(project['video_model'] if 'video_model' in project.keys() else None, (None, 3))[1])


def key_name(model):
    return TARGETS[MODELS[model][0]]['api_key_env']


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


def apply_next_video(db, project):
    """Project a saved choice without changing the spec of a submission in progress."""
    row = db.execute("""SELECT payload FROM events WHERE kind='video_settings_next'
                        AND state='pending' ORDER BY rowid DESC LIMIT 1""").fetchone()
    if row:
        data = json.loads(row['payload'])
        project['video_model'], project['video_resolution'] = validate(data['model'], data['resolution'])


def submitting(db):
    return db.execute("""SELECT 1 FROM jobs WHERE kind IN ('video','video_retake')
                         AND state='submitting' LIMIT 1""").fetchone() is not None


def pending_video(db):
    return db.execute("""SELECT id,kind,payload FROM events WHERE state='pending'
                         AND kind IN ('video_settings_next','video_settings_sync_pending')
                         ORDER BY rowid DESC LIMIT 1""").fetchone()
