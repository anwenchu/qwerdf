"""Download an already-created remote video without holding the engine lock."""
import copy
import os
import re
import shutil
import sys
import tempfile
import urllib.request
from pathlib import Path

from .poll_remote import _check_expected, _lock, read, save, urlcheck
from common import file_hash, probe


def download(root,shot_id,take_id,expected=None):
    root=Path(root).resolve();path=root/'tasks.json'
    if not re.fullmatch(r'T[0-9]+',take_id):raise ValueError('视频任务编号无效')
    with _lock(root):
        tasks=read(path);matches=[t for t in tasks['takes'] if t.get('id')==take_id and t.get('shot_id')==shot_id]
        if len(matches)!=1 or matches[0].get('status')!='remote_succeeded':raise ValueError('视频任务已变化')
        _check_expected(tasks['takes'],matches[0],expected)
        original=copy.deepcopy(matches[0]);url=urlcheck(original['url'])
        videos=root/'videos'
        if videos.is_symlink() or not videos.resolve().is_relative_to(root):raise ValueError('视频目录无效')
        videos.mkdir(exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='.'+take_id+'-',suffix='.part',dir=videos);tmp=Path(name)
    try:
        with os.fdopen(fd,'wb') as out,urllib.request.urlopen(url,timeout=60) as response:shutil.copyfileobj(response,out)
        meta=probe(tmp);digest=file_hash(tmp);dest=videos/(take_id+'.mp4')
        with _lock(root):
            tasks=read(path);matches=[t for t in tasks['takes'] if t.get('id')==take_id and t.get('shot_id')==shot_id]
            if len(matches)!=1 or matches[0]!=original:raise ValueError('下载期间任务已变化')
            _check_expected(tasks['takes'],matches[0],expected)
            if videos.is_symlink() or not videos.resolve().is_relative_to(root):raise ValueError('视频目录已变化')
            try:os.link(tmp,dest)
            except FileExistsError:
                if dest.is_symlink() or file_hash(dest)!=digest:raise ValueError('已有视频文件不匹配，保留原文件')
            matches[0].update(status='downloaded',file=str(dest.relative_to(root)),media=meta,sha256=digest)
            save(path,tasks)
    finally:tmp.unlink(missing_ok=True)


if __name__=='__main__':
    try:download(*sys.argv[1:])
    except Exception as exc:raise SystemExit('视频下载未完成（'+type(exc).__name__+'）；保留原任务')
