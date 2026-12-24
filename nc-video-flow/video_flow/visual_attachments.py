"""Immutable image snapshots for a bounded Codex continuation."""
import hashlib
import os
import re
import shutil
import tempfile
import json
from pathlib import Path


def manifest_digest(manifest):
    return hashlib.sha256(json.dumps(manifest,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def launched_manifest(path, job_id):
    """Use supervisor receipts, never a worker's assertion that it saw an image."""
    if not re.fullmatch(r'j[0-9a-f]{32}', job_id):
        raise ValueError('无效任务')
    def read(suffix):
        f=path/'drafts'/f'codex-{job_id}.{suffix}.json'
        if f.is_symlink():raise ValueError('无效凭据路径')
        data=json.loads(f.read_bytes())
        if data['job_id']!=job_id:raise ValueError('任务不符')
        return data
    manifest=read('spec')['visual_attachment_manifest']
    digest=read('attachments')['manifest_sha256']
    if manifest_digest(manifest)!=digest:raise ValueError('附图摘要不符')
    return manifest,digest


def matches_observation(manifest, observation_id, record):
    """Reproduce the launcher's ordered (bytes, identity) pairs, including the primary image."""
    # Bound images have a board asset ID. Candidate-only observations do not.
    # A missing ID must never be a wildcard for an existing binding.
    expected = [(record['sha256'], record.get('asset_id'))]
    expected.extend((ref['sha256'], ref['asset_id']) for ref in record['references'])
    return [(entry['sha256'], entry.get('asset_id')) for entry in manifest
            if entry.get('observation_id') == observation_id] == expected


def cleanup(directory):
    if not directory:return
    path=Path(directory)
    try:
        if path.is_symlink() or path.parent.resolve()!=Path(tempfile.gettempdir()).resolve():return
        if not path.name.startswith('flow-attached-observation-'):return
        shutil.rmtree(path,ignore_errors=True)
    except (OSError,RuntimeError):pass


def _patch_review_group(manifest):
    """At most one observation, then the original, cut evidence and any previous attempt."""
    from .frame_patch import MAX_ROUNDS
    if len(manifest)>12:return False
    start=next((i for i,entry in enumerate(manifest) if entry.get('frame_patch_id')),None)
    if start is None or start>8:return False
    oid=manifest[0].get('observation_id') if start else None
    pid=manifest[start]['frame_patch_id']
    if not isinstance(pid,str) or (start and (not isinstance(oid,str) or not oid)):return False
    if any(entry.get('observation_id')!=oid or 'frame_patch_id' in entry for entry in manifest[:start]):
        return False
    comparisons=manifest[start:]
    roles=tuple(entry.get('frame_patch_role') for entry in comparisons)
    number=comparisons[0].get('frame_patch_round',1)
    if type(number) is not int or not 1<=number<=MAX_ROUNDS:return False
    if number>1:
        if roles[-1]!='previous':return False
        roles=roles[:-1]
    if roles not in (('original','tail'),('original','neighbour'),('original','tail','neighbour')):
        return False
    return all(entry.get('frame_patch_id')==pid and entry.get('for_observation')==oid
               and entry.get('frame_patch_round',1)==number
               and entry.get('observation_id') is None and entry.get('asset_id') is None
               for entry in comparisons)


def validate_launch(spec):
    """Fail before launching if attachment snapshots no longer match the manifest."""
    manifest=spec.get('visual_attachment_manifest') or []
    directories=spec.get('visual_attachment_dirs') or []
    command=spec.get('command') or []
    if not manifest:
        if spec.get('requires_review_images') or directories or '--image' in command:
            raise ValueError('附图清单缺失，不能启动审查')
        return
    if '--image' not in command or not all(isinstance(entry,dict) for entry in manifest):
        raise ValueError('附图清单无效')
    patch_group=any('frame_patch_round' in entry for entry in manifest)
    if (len(manifest)>8 or patch_group) and (spec.get('requires_review_images') is not True or not _patch_review_group(manifest)):
        raise ValueError('附图清单无效')
    index=command.index('--image')
    if command[index+1:-1]!=[entry.get('path') for entry in manifest] or command[-1]!='-':
        raise ValueError('附图与启动命令不一致')
    allowed=set()
    for item in directories:
        directory=Path(item)
        if (directory.is_symlink() or directory.parent.resolve()!=Path(tempfile.gettempdir()).resolve() or
            not directory.name.startswith('flow-attached-observation-')):raise ValueError('附图目录无效')
        allowed.add(directory.resolve())
    for entry in manifest:
        path=Path(entry['path'])
        if path.is_symlink() or path.parent.resolve() not in allowed:raise ValueError('附图路径无效')
        if not isinstance(entry.get('sha256'),str):raise ValueError('附图摘要缺失')
        try:
            if path.stat().st_size>25*1024*1024:raise ValueError('附图过大')
            with path.open('rb') as file:data=file.read(25*1024*1024+1)
            if len(data)>25*1024*1024:raise ValueError('附图过大')
            digest=hashlib.sha256(data).hexdigest()
        except OSError as exc:raise ValueError('附图不可读取') from exc
        if digest!=entry['sha256']:raise ValueError('附图已变化，不能启动审查')


def snapshot(project_dir, engine_dir, record):
    from .visual_observation import observation_inputs_current
    if not observation_inputs_current(project_dir,engine_dir,record):
        raise ValueError('观察输入已变化')
    references=record.get('references')
    if not isinstance(references,list) or len(references)>7:raise ValueError('参考图无效')
    return snapshot_inputs(project_dir,[record]+references,
                           lambda: observation_inputs_current(project_dir,engine_dir,record))


def snapshot_inputs(project_dir,items,current):
    """Capture only the supplied, content-addressed inputs and recheck scope before use."""
    from .visual_observation import _image_bytes
    if not 1<=len(items)<=8:raise ValueError('附图数量无效')
    captured=[]
    for item in items:
        image,data=_image_bytes(project_dir,item['image_path'])
        if hashlib.sha256(data).hexdigest()!=item.get('sha256'):raise ValueError('图片已变化')
        captured.append((image.suffix.lower(),data))
    directory=Path(tempfile.mkdtemp(prefix='flow-attached-observation-'))
    try:
        paths=[]
        for index,(suffix,data) in enumerate(captured):
            path=directory/(str(index)+suffix)
            fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
            with os.fdopen(fd,'wb') as file:file.write(data)
            paths.append(str(path))
        if not current():raise ValueError('观察输入已变化')
        return str(directory),paths
    except BaseException:
        shutil.rmtree(directory,ignore_errors=True)
        raise
