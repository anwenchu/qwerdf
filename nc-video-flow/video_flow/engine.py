"""Initialize the existing engine under a managed project, without making API calls."""
from __future__ import annotations
import json
import contextlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = Path(os.environ.get('VIDEO_FLOW_ENGINE', str(Path.home() / 'Downloads/github/AutoDrama-Lite')))


def python_binary():
    bundled = ENGINE / '.venv/bin/python'
    return str(bundled) if bundled.is_file() else sys.executable


def project_engine_dir(project):
    """Locate the engine without moving historical projects or following an escape."""
    root = Path(project['path']).resolve()
    relative = Path(project.get('engine_dir') or 'production')
    if relative.is_absolute() or '..' in relative.parts or relative not in (Path('.'), Path('production')):
        raise ValueError('项目引擎目录无效')
    target = root / relative
    if target.is_symlink() or not target.resolve().is_relative_to(root):
        raise ValueError('项目引擎目录不能指向项目外部')
    return target


def write_atomic(path, text):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix='.flow-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)


@contextlib.contextmanager
def engine_lock(root):
    path = root / '.operation.lock'
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        # A crashed writer leaves the exclusive-create file behind. Do not
        # remove it here: another process may be replacing or recovering it.
        # Report a confirmed absent PID separately from an ordinary busy lock.
        try:
            with path.open('r',encoding='ascii') as source:owner=source.read(33).strip()
            if owner.isdecimal() and 0<int(owner)<=2**31-1:
                try:os.kill(int(owner),0)
                except ProcessLookupError:
                    raise ValueError('短剧引擎操作锁的进程无法找到，需核对中断写入和锁文件') from exc
                except PermissionError:pass
        except (OSError,UnicodeError):
            pass
        raise ValueError('短剧引擎正在执行操作，稍后重试') from exc
    try:
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        yield
    finally:
        path.unlink(missing_ok=True)


def run_engine(script, *args):
    runner = ENGINE / 'skills/nc-drama/scripts' / script
    if not runner.is_file():
        raise ValueError('短剧引擎不可用：缺少 ' + script)
    env = environment(provider=False)
    # Do not load the workspace's .env while initializing a project.
    project_arg = Path(args[1] if script == 'check.py' and args and args[0] == 'init' else args[0])
    safe_cwd = project_arg if project_arg.is_dir() else project_arg.parent
    result = subprocess.run([python_binary(), str(runner), *(str(x) for x in args)], capture_output=True, text=True, env=env, timeout=30, cwd=safe_cwd)
    if result.returncode:
        # Scripts do not print key values; avoid echoing arbitrary stderr to the dashboard.
        raise ValueError(f'短剧引擎 {script} 初始化失败，请检查本地环境')


def sync_duration(root, total, seconds, mode='fixed'):
    """Caller holds the engine lock. Keep authoring settings intact."""
    cfg = root / 'project.json'
    if cfg.is_symlink():
        raise ValueError('引擎配置不能是符号链接')
    data = json.loads(cfg.read_text(encoding='utf-8'))
    fields = dict(target_seconds=total, api_seconds=seconds, max_shot_seconds=seconds)
    if mode == 'dynamic' or 'duration_mode' in data:
        fields['duration_mode'] = mode
    if any(data.get(k) != v for k,v in fields.items()):
        data.update(fields)
        write_atomic(cfg, json.dumps(data, ensure_ascii=False, indent=2) + '\n')


def prepare(project):
    if project.get('legacy'):
        raise ValueError('旧项目尚未完成迁移核对')
    root = Path(project['path']).resolve()
    target = project_engine_dir(project)
    created = not target.exists()
    if target.exists():
        if target.is_symlink() or not (target / 'project.json').is_file():
            raise ValueError('项目中的 production 目录不完整，需检查后恢复')
    else:
        run_engine('check.py', 'init', target)
        cfgpath = target / 'project.json'
        data = json.loads(cfgpath.read_text(encoding='utf-8'))
        dimensions = {'9:16': (720, 1280), '16:9': (1280, 720), '1:1': (720, 720)}
        data.update(title=project['name'], target_seconds=project['duration'], ratio=project['aspect'])
        if project.get('api_seconds'):
            data.update(api_seconds=project['api_seconds'], max_shot_seconds=project['api_seconds'])
            if project.get('duration_mode') == 'dynamic':
                data['duration_mode'] = 'dynamic'
        data['width'], data['height'] = dimensions[project['aspect']]
        write_atomic(cfgpath, json.dumps(data, ensure_ascii=False, indent=2) + '\n')
        provider=target/'provider.json'
        # The project may have been edited since the worker took its snapshot,
        # including while there was no provider file yet to synchronize.
        from contextlib import closing
        from .store import DB_NAME
        import sqlite3
        with engine_lock(target), closing(sqlite3.connect((root / DB_NAME).as_uri()+'?mode=ro', uri=True)) as db:
            model, resolution = db.execute('SELECT video_model,video_resolution FROM project WHERE id=?',
                                           (project['id'],)).fetchone()
            from .settings import provider_config
            config=provider_config(model or project['video_model'],resolution or project['video_resolution'])
            write_atomic(provider,json.dumps(config,ensure_ascii=False,indent=2)+'\n')
        run_engine('auto_flow.py', target, '--evidence',
                   '用户已在看板确认剧本，重拍仍需用户按镜头逐次确认。项目 ID ' + project['id'])
    with engine_lock(target):
        p = json.loads((target / 'project.json').read_text(encoding='utf-8'))
        if not (p.get('auto_flow', {}).get('version') == 1 and p['auto_flow'].get('authorized') is True):
            raise ValueError('短剧引擎自动模式尚未配置，不能开始制作')
        if project.get('api_seconds'):
            # Reconcile interrupted timeline writes using the latest committed total.
            import sqlite3
            from .store import DB_NAME
            from contextlib import closing
            with closing(sqlite3.connect((root / DB_NAME).as_uri()+'?mode=ro', uri=True)) as db:
                current = db.execute('SELECT duration,api_seconds,duration_mode FROM project WHERE id=?',
                                     (project['id'],)).fetchone()
            sync_duration(target, *current)
        from .production_script import compile_script, digest
        marker = target / '.flow-script.json'
        journal = target / '.flow-script.pending.json'
        if marker.is_symlink() or journal.is_symlink() or (target/'script.md').is_symlink():
            raise ValueError('剧本及同步记录不能是符号链接')
        saved = {}
        existing_content = (target / 'script.md').read_bytes().decode('utf-8')
        current_hash = digest(existing_content)
        if journal.exists():
            # Recover either side of an interrupted pair of atomic replacements.
            pending = json.loads(journal.read_text(encoding='utf-8'))
            if current_hash == pending['after']['sha256']:
                write_atomic(marker, json.dumps(pending['after']))
            elif current_hash != pending['before_sha256']:
                raise ValueError('制作稿写入中断且文件已变化，需核对')
            elif not marker.exists() and pending.get('initial'):
                created = True
            journal.unlink()
        if not created:
            if not marker.is_file():
                raise ValueError('引擎剧本缺少同步记录，不能覆盖现有内容')
            saved = json.loads(marker.read_text(encoding='utf-8'))
            if current_hash != saved.get('sha256'):
                raise ValueError('引擎剧本已有未同步修改，不能覆盖，请先核对版本')
        imported = target == root and saved.get('migration_project_id') == project['id']
        script = next((s for s in project['scripts'] if s['id'] == project['script_id'] and
                       (s['state'] == 'confirmed' or (imported and s['state'] == 'imported'))), None)
        if not script:
            raise ValueError('找不到已确认或已迁移的来源剧本')
        content, mapping = compile_script(script['content'], script['id'], project.get('production_script_starts'),
                                          preserve=imported and script['state']=='imported',
                                          chaptered=saved.get('script_id')!=script['id'] or 'chapters' in saved)
        if existing_content == content and all(saved.get(k) == v for k,v in mapping.items()):
            return target
        saved.pop('chapters',None)
        saved.update(mapping)
        write_atomic(journal, json.dumps({'before_sha256':current_hash, 'after':saved, 'initial':created}))
        if existing_content != content:
            write_atomic(target / 'script.md', content)
        write_atomic(marker, json.dumps(saved))
        journal.unlink()
    return target


def sync_video_settings(project):
    from .settings import validate
    if project.get('legacy'):
        raise ValueError('旧项目尚未完成接入核对')
    model,resolution=validate(project['video_model'],project['video_resolution'])
    target=project_engine_dir(project)
    if not target.exists():return  # prepare() applies these settings when creating the engine.
    provider=target/'provider.json'
    if provider.is_symlink() or not provider.is_file() or not provider.resolve().is_relative_to(target.resolve()):
        raise ValueError('视频供应商配置文件不可用')
    with engine_lock(target):
        config=json.loads(provider.read_text(encoding='utf-8'))
        from .settings import provider_config, TARGETS
        if config.get('kind') not in TARGETS:raise ValueError('不能自动覆盖未知视频供应商的配置')
        updated=provider_config(model,resolution)
        workflow=target/'workflow.json'
        if workflow.is_symlink():
            raise ValueError('制作计划文件不能是符号链接')
        if not workflow.exists():
            write_atomic(provider,json.dumps(updated,ensure_ascii=False,indent=2)+'\n')
            return
        # The plan binds the original provider. Have the engine check that binding
        # and update it under this same lock without rebuilding any shots or reviews.
        code=('import sys,json;from pathlib import Path;from workflow import switch_provider;'
              'switch_provider(Path(sys.argv[1]), json.load(sys.stdin))')
        result=subprocess.run([python_binary(),'-B','-c',code,str(target)],cwd=ENGINE/'skills/nc-drama/scripts',
                              input=json.dumps(updated),env=environment(provider=False),timeout=20,
                              text=True,capture_output=True)
        if result.returncode:
            raise ValueError('视频设置未同步，请核对原制作计划与引擎版本')


def environment(*, provider=True):
    """Only the explicit provider boundary needs a video key."""
    from .child_environment import environment as local_environment
    env = local_environment()
    env['PYTHONPATH'] = str(ROOT)
    # Desktop-launched workers need not inherit a shell PATH. The bundled
    # engine supplies these tools, so point engine scripts at them explicitly
    # while preserving any user-provided override.
    for name in ('ffmpeg','ffprobe'):
        binary=ENGINE/'.venv'/'bin'/name
        if not env.get(name.upper()+'_BIN') and binary.is_file() and os.access(binary,os.X_OK):
            env[name.upper()+'_BIN']=str(binary)
    if not provider or env.get('VIDEO_FLOW_SIMULATION') == '1':
        return env
    from .settings import TARGETS
    allowed={t['api_key_env'] for kind,t in TARGETS.items() if provider is True or kind==provider}
    for name in allowed:
        if os.environ.get(name):env[name]=os.environ[name]
    path = ROOT / '.env'
    if path.is_file():
        for line in path.read_text(encoding='utf-8').splitlines():
            name, sep, value = line.strip().partition('=')
            if sep and name.strip() in allowed and not env.get(name.strip()):
                env[name.strip()] = value.strip().strip('"\'')
    return env
