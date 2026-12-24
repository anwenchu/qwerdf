"""Read only the shared creative guidance intended for a workbench prompt."""
from . import engine


_ROLES = {
    'producer': 'nc-drama',
    'writer': 'nc-drama-script',
    'director': 'nc-drama-director',
    'art': 'nc-drama-art',
    'post': 'nc-drama-post',
    'review': 'nc-drama-review',
}


def brief(role, fallback=''):
    folder = _ROLES.get(role)
    if not folder:
        return fallback
    try:
        skill = (engine.ENGINE / 'skills' / folder / 'SKILL.md').read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        return fallback
    _, start, body = skill.partition(f'<!-- studio:{role} -->')
    advice, end, _ = body.partition(f'<!-- /studio:{role} -->')
    return (advice.strip() or fallback) if start and end else fallback
