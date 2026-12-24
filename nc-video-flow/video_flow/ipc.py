"""Local file queue for sandboxed Codex clients that cannot open localhost sockets."""
from __future__ import annotations
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

_JOB_QUEUE = re.compile(r'\.video-flow-ipc-(j[0-9a-f]{32})')


def job_queue(root, job_id):
    name = '.video-flow-ipc-' + str(job_id)
    if not _JOB_QUEUE.fullmatch(name):
        raise ValueError('无效的段落任务编号')
    return root / name


def _write_atomic(path, value):
    fd, temporary = tempfile.mkstemp(prefix='.write-', dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)


def client(project_path, project_id, path, body=None, timeout=30, *, port=None, instance_id=None):
    root = Path(project_path).expanduser().resolve()
    if not root.is_dir() or not re.fullmatch(r'p[0-9a-f]{32}', str(project_id)):
        raise ValueError('本地项目目录或项目 ID 无效')
    prefix='/projects/'+project_id
    if path != prefix and not path.startswith(prefix+'/'):
        raise ValueError('请求与本地项目不一致')
    job_id = os.environ.get('VIDEO_FLOW_JOB_ID')
    if job_id and not instance_id:
        raise ValueError('段落任务缺少服务实例，未提交请求')
    user_queue = False
    if not instance_id:
        from .service_identity import active_identity
        active = active_identity(root)
        if active:
            if active.get('only_project') not in (None, project_id) or port not in (None, active.get('port')):
                raise ValueError('当前项目和端口不在服务执行范围内，未提交请求')
            instance_id, port = active['instance_id'], active['port']
            user_queue = True
    if instance_id and not re.fullmatch(r'[0-9a-f]{32}', instance_id):
        raise ValueError('服务实例编号无效')
    if job_id:
        queue = job_queue(root, job_id)
    else:
        queue=root/('.video-flow-user-ipc' if user_queue else '.video-flow-ipc')
        queue.mkdir(mode=0o700,exist_ok=True)
    if queue.is_symlink() or not queue.is_dir() or queue.resolve() != queue:
        raise ValueError('本地交接目录无效')
    # Pre-instance services only claim plain UUID names. A targeted request
    # must remain invisible to those services even if they share the directory.
    target = instance_id or ('p'+str(port) if port is not None else '')
    request_id=(target+'.' if target else '')+uuid.uuid4().hex
    request=queue/(request_id+'.request');response=queue/(request_id+'.response')
    _write_atomic(request,{'project_id':project_id,'path':path,'body':body,'expires':time.time()+timeout,
                           'port':port,'instance_id':instance_id})
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        if response.is_file():
            try:
                result=json.loads(response.read_text(encoding='utf-8'))
            finally:
                response.unlink(missing_ok=True)
            if result.get('status',500)>=400:
                raise ValueError(result.get('error','本地服务请求失败'))
            return result.get('body')
        time.sleep(.15)
    # If still unclaimed, deleting our request proves it was not executed.
    try:
        request.unlink()
    except FileNotFoundError:
        raise TimeoutError('本地请求结果未知；请先核对项目状态，不要重复提交')
    raise TimeoutError('本地服务没有响应，请先启动看板')


def _production_write_allowed(route):
    """Managed file queues are writable by the worker, never a user approval channel."""
    if route in {'revise', 'script-impact', 'creative', 'engine-review', 'production-plan',
                 'production-script', 'paper-cut', 'boundary-review', 'creative-settings', 'art-definitions', 'art-ref-plan',
                 'art-ref-accept', 'art-ref-select', 'art-import', 'visual-reference', 'segments',
                 'timeline', 'timeline-sync', 'jobs', 'assets'}:
        return True
    return bool(re.fullmatch(
        r'(?:segments/[^/]+/(?:shots|shots-batch|shot-order|storyboard-snapshot|storyboard|art-bind|art-select|'
        r'visual-observation|art-plan|script|review|advance|repair-stage)|jobs/[^/]+(?:/(?:submit|render))?|'
        r'events/e[0-9a-f]{32}/resume-retry|assets/[^/]+/restore)', route))


def _process(root, project_id, work, port, instance_id=None):
    job = _JOB_QUEUE.fullmatch(work.parent.name)
    if job and (work.parent.parent != root or work.parent.is_symlink()):
        # Even the error response would be a write into an untrusted directory.
        return
    response=work.with_suffix('.response')
    try:
        if work.is_symlink() or work.stat().st_size>1_048_576:
            raise ValueError('本地请求格式无效')
        request=json.loads(work.read_text(encoding='utf-8'))
        if not isinstance(request,dict):raise ValueError('请求格式无效')
        path=request.get('path',''); prefix='/projects/'+project_id
        if request.get('project_id')!=project_id or not isinstance(path,str) or not (path==prefix or path.startswith(prefix+'/')) or not re.fullmatch(r'/[A-Za-z0-9_/-]+',path):
            raise ValueError('请求项目不匹配')
        if (request.get('instance_id') != instance_id or
                (request.get('port') != port and (instance_id or request.get('port') is not None))):
            raise PermissionError('服务实例或端口已变化，未执行请求')
        if float(request.get('expires',0)) < time.time():
            raise ValueError('本地请求已过期，未执行')
        body=request.get('body')
        # Only the supervisor-owned directory is trusted. Request JSON cannot
        # elevate a worker to a user; this sibling is denied by launch_paths.
        user_queue = work.parent == root/'.video-flow-user-ipc' and not work.parent.is_symlink()
        if job and not instance_id:
            raise PermissionError('段落任务缺少服务实例')
        if instance_id and not user_queue and body is not None and not _production_write_allowed(path[len(prefix)+1:]):
            raise PermissionError('此操作需由用户在本机直接执行，生产助手无权操作')
        data=None if body is None else json.dumps(body,ensure_ascii=False).encode('utf-8')
        req=urllib.request.Request(f'http://127.0.0.1:{port}/api'+path, data=data, headers={'Content-Type':'application/json'})
        if instance_id:req.add_header('X-Video-Flow-Instance',instance_id)
        if user_queue:req.add_header('X-Video-Flow-User-Ipc','1')
        if job:req.add_header('X-Video-Flow-Job',job[1])
        try:
            with urllib.request.urlopen(req,timeout=180 if path.endswith('/av-review') else 90 if path.endswith(('/submit','/retry','/resume-retry','/retake','/retry-plan','/retake-plan')) else 45 if path.endswith(('/engine-review','/production-plan','/art-import')) else 20 if path.endswith('/model-availability') else 15) as result:
                payload={'status':result.status,'body':json.load(result)}
        except urllib.error.HTTPError as exc:
            try: message=json.load(exc).get('error','本地服务拒绝请求')
            except (OSError,ValueError): message='本地服务拒绝请求'
            payload={'status':exc.code,'error':message}
        except (OSError,TimeoutError,ValueError):
            payload={'status':409,'error':'本地请求结果未知；请先核对项目状态，不要重复提交'}
    except PermissionError as exc:
        payload={'status':403,'error':str(exc)}
    except (OSError,ValueError,TypeError,KeyError):
        payload={'status':400,'error':'本地交接请求无效，未执行'}
    try:
        _write_atomic(response,payload)
    finally:
        work.unlink(missing_ok=True)


def _queues(store, pattern='*.request'):
    # Empty inboxes are the common case. Only resolve identities when a request actually exists.
    roots = [store.only_path] if getattr(store,'only_project',None) else store.root.iterdir()
    verified = None
    for root in roots:
        if root.is_symlink() or not root.is_dir():continue
        queues = [root/'.video-flow-ipc', root/'.video-flow-user-ipc']
        queues.extend(q for q in root.glob('.video-flow-ipc-j*') if _JOB_QUEUE.fullmatch(q.name))
        for queue in queues:
            try:
                if queue.is_symlink() or not queue.is_dir() or next(queue.glob(pattern),None) is None:continue
            except OSError:
                continue
            if verified is None:
                verified = {Path(p['path']):p for p in store.list()}
            if root in verified and not root.is_symlink() and not queue.is_symlink():
                yield verified[root], queue


def recover(store):
    # A service crash may have happened after an operation's side effect. Never replay blindly.
    for _, queue in _queues(store,'*.work'):
        for work in queue.glob('*.work'):
            try:
                _write_atomic(work.with_suffix('.response'),{'status':409,'error':'服务重启，请核对上次操作结果，不能盲目重试'})
                work.unlink(missing_ok=True)
            except OSError: pass


def monitor(store, port, stop, recover_on_start=True):
    if recover_on_start:
        recover(store)
    instance_id=getattr(store,'service_identity',{}).get('instance_id')
    while not stop.wait(.5):
        try:
            for project, queue in _queues(store):
                root = queue.parent
                for request in queue.glob('*.request'):
                    match = re.fullmatch(r'(?:(p\d{1,5}|[0-9a-f]{32})\.)?[0-9a-f]{32}\.request', request.name)
                    if request.is_symlink() or not match: continue
                    if not instance_id and match[1] not in (None, 'p'+str(port)): continue
                    work=request.with_suffix('.work')
                    try: os.rename(request,work)
                    except OSError: continue
                    threading.Thread(target=_process,args=(root,project['id'],work,port,instance_id),daemon=True,name='flow-ipc').start()
        except (OSError,ValueError):
            continue
