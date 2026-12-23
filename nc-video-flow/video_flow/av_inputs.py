"""Read the paired engine's exact generation inputs once, never during board polling."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys


def current(root):
    from .engine import ENGINE, environment, python_binary
    scripts = ENGINE/'skills/nc-drama/scripts'
    if not (root/'project.json').is_file() or not (scripts/'common.py').is_file():
        return {}
    try:
        process = subprocess.run([python_binary(),'-I','-B',str(Path(__file__).resolve()),str(scripts),str(root)],
            cwd=scripts, env=environment(provider=False), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=40)
        data = json.loads(process.stdout) if not process.returncode else {}
        return data if isinstance(data,dict) else {}
    except (OSError,ValueError,subprocess.TimeoutExpired):
        return {}


def dependencies(root):
    """Stat dependency paths at save time; polling only stats the recorded paths."""
    from .av_media import read_json
    paths=set()
    def add(path):
        if isinstance(path,str) and path and not Path(path).is_absolute() and '..' not in Path(path).parts:
            paths.add(path)
    for shot in read_json(root/'shots.json', optional=True).get('shots',[]):
        add(shot.get('first_frame'))
        for ref in shot.get('references') or []:
            add(ref)
    for actor in read_json(root/'project.json', optional=True).get('characters',[]):
        add(actor.get('reference'))
    for asset in read_json(root/'assets.json', optional=True).get('items',[]):
        for image in asset.get('candidates') or []:
            if image.get('id')==asset.get('selected'):
                add(image.get('file'))
    return sorted(paths)


if __name__=='__main__':
    # Isolate the standalone engine's absolute imports from this long-lived service.
    sys.path.insert(0,sys.argv[1])
    from common import inputs, read
    root=Path(sys.argv[2])
    if any((root/f).is_symlink() for f in ('project.json','shots.json','assets.json')):
        raise SystemExit(1)
    project=read(root/'project.json')
    values={}
    for shot in read(root/'shots.json')['shots']:
        try:
            values[shot['id']]=inputs(root,project,shot)
        except (KeyError,TypeError,ValueError,OSError,AttributeError,StopIteration,RecursionError):
            continue
    print(json.dumps(values))
