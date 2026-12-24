"""Local model suggestions. Only model identifiers and effort names leave the cache."""
from functools import lru_cache
import json
import os
from pathlib import Path

from .codex_runtime import MODEL, validate_model, _EFFORTS
from .settings import public_values


def default_model():
    return validate_model(public_values(('VIDEO_FLOW_CODEX_MODEL',)).get('VIDEO_FLOW_CODEX_MODEL', MODEL))


def override(value):
    if isinstance(value, str):
        value = value.strip()
    return None if value is None or value == '' else validate_model(value)


@lru_cache(maxsize=2)
def _read(path, mtime, size):
    if size > 8_000_000:
        return {}
    data = json.loads(path.read_text(encoding='utf-8'))
    result = {}
    if not isinstance(data, dict) or not isinstance(data.get('models'), list):
        return result
    for item in data['models']:
        if not isinstance(item, dict) or item.get('visibility') != 'list':
            continue
        try:
            slug = validate_model(item.get('slug'))
        except ValueError:
            continue
        levels = item.get('supported_reasoning_levels')
        efforts = tuple(level['effort'] for level in (levels if isinstance(levels, list) else [])
                             if isinstance(level, dict) and isinstance(level.get('effort'), str))
        tiers = item.get('service_tiers')
        ids = {t['id'] for t in (tiers if isinstance(tiers,list) else [])
               if isinstance(t,dict) and isinstance(t.get('id'),str)}
        extra = item.get('additional_speed_tiers')
        if isinstance(extra,list):
            ids.update(t for t in extra if isinstance(t,str))
        speeds = ['standard']
        if ids.intersection(('priority','fast')):
            speeds.append('fast')
        if 'ultrafast' in ids:
            speeds.append('ultrafast')
        result[slug] = (efforts, tuple(speeds))
    return result


def _models():
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    path = home / 'models_cache.json'
    try:
        info = path.stat()
        if path.is_file() and not path.is_symlink():
            return _read(path, info.st_mtime_ns, info.st_size)
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def supported_efforts(model):
    return _models().get(model, ((),()))[0]


def capabilities(model):
    levels,speeds = _models().get(model, ((), ('standard',)))
    return {'efforts':[v for v in _EFFORTS if v in levels or (not levels and v!='persistent')],
            'speeds':list(speeds)}


def validate_options(model, effort, speed):
    caps = capabilities(model or default_model())
    if effort not in (None, '') and effort not in caps['efforts']:
        raise ValueError('所选 GPT 模型不支持此推理强度')
    if speed not in caps['speeds']:
        raise ValueError('所选 GPT 模型不支持此速度')
    return effort or None, speed


def public_options():
    data = options()
    defaults = public_values(('VIDEO_FLOW_CODEX_EFFORT','VIDEO_FLOW_CODEX_VISION_EFFORT'))
    return dict(data, codex_capabilities={m:capabilities(m) for m in data['codex_models']},
                default_codex_effort=defaults.get('VIDEO_FLOW_CODEX_EFFORT','ultra'),
                default_codex_vision_effort=defaults.get('VIDEO_FLOW_CODEX_VISION_EFFORT','high'))


def options():
    default = default_model()
    return {'default_codex_model': default, 'codex_models': list(dict.fromkeys([default, *_models()]))}
