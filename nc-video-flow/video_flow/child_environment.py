"""Only explicit non-secret settings reach local tools or Codex."""
import os

_SYSTEM = ('PATH','HOME','USER','LOGNAME','SHELL','LANG','LC_ALL','LC_CTYPE','TZ',
           'TMPDIR','TMP','TEMP','SYSTEMROOT','SSL_CERT_FILE','SSL_CERT_DIR')
_MEDIA = ('FFMPEG_BIN','FFPROBE_BIN','VIDEO_FLOW_ENGINE','VIDEO_FLOW_ENABLE_AUTOMATION','VIDEO_FLOW_SIMULATION')
_WORKER = ('CODEX_HOME','VIDEO_FLOW_PROJECT_ID','VIDEO_FLOW_PROJECT_PATH','VIDEO_FLOW_PORT','VIDEO_FLOW_INSTANCE','VIDEO_FLOW_JOB_ID')


def environment(*, codex=False):
    allowed = _SYSTEM + _MEDIA + (_WORKER if codex else ())
    env = {k:os.environ[k] for k in allowed if k in os.environ}
    env['PYTHONDONTWRITEBYTECODE']='1'
    env['PYTHONNOUSERSITE']='1'
    if not codex:env['VIDEO_FLOW_MANAGED_ENGINE']='1'
    return env
