"""One local service owns a projects directory, including scoped production."""
import fcntl
import http.client
import json
import os
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path

LOCK_NAME = '.video-flow-service.lock'
HEALTH_VERSION = 6
DEFAULT_PORT = 8765


def single_run_status(db):
    """Project policy survives switching the service back to workspace mode."""
    from .single_run import policy, RESERVATION
    config = policy(db)
    if not config:
        return None
    reservation = db.execute("SELECT payload FROM events WHERE id=? AND kind='single_run_reservation'",
                             (RESERVATION,)).fetchone()
    terminal = db.execute("SELECT payload FROM events WHERE id='single-run-terminal' AND kind='run_outcome'").fetchone()
    info = {'run_id': config['run_id'], 'limit': config['limit'], 'max_submissions': config['max_submissions'],
            'used_submissions': int(reservation is not None), 'reserved': '0', 'payable': '0', 'terminal': None}
    if reservation:
        # A rejected request can settle to zero without restoring the submission.
        # Keep the original quote, and never infer a release from a missing job.
        info['payable'] = None
        try:
            data = json.loads(reservation['payload'])
            info['reserved'] = data['pricing']['amount']
            info['job_id'] = data['job_id']
            if isinstance(info['job_id'], str):
                job = db.execute("SELECT cost FROM jobs WHERE id=? AND kind='video'", (info['job_id'],)).fetchone()
                if job:
                    info['payable'] = job['cost']
        except (ValueError, KeyError, TypeError):
            info['reserved'] = None
    if terminal:
        from .worker import redact, redaction_environment
        try:
            data = json.loads(terminal['payload'])
            info['terminal'] = {'outcome': data['outcome'], 'reason': redact(data['reason'], redaction_environment())}
        except (ValueError, KeyError, TypeError):
            info['terminal'] = {'outcome': 'unknown', 'reason': '停止记录不完整，需核对'}
    return info


def public_scope(store):
    only = getattr(store, 'only_project', None)
    return {'scope': 'single_run' if only else 'workspace', 'only_project': only,
            'simulation': os.environ.get('VIDEO_FLOW_SIMULATION') == '1'}


def _check_standard_port(root, port):
    """Pre-lock releases can still own the standard port during an upgrade."""
    if port == DEFAULT_PORT:
        return
    conn = http.client.HTTPConnection('127.0.0.1', DEFAULT_PORT, timeout=2)
    try:
        conn.request('GET', '/api/health')
        response = conn.getresponse()
        if response.status != 200:
            return
        data = json.loads(response.read(8192))
        if isinstance(data, dict) and data.get('service') == 'video-flow' and (
                not data.get('project_root') or Path(data['project_root']).resolve() == root):
            raise RuntimeError('同一项目目录已有服务在 8765 端口运行，请先安全停止旧服务')
    except ConnectionRefusedError:
        return
    except (OSError, ValueError, TypeError, http.client.HTTPException) as exc:
        raise RuntimeError('无法确认 8765 端口上的旧服务是否仍在使用项目目录，未启动') from exc
    finally:
        conn.close()


@contextmanager
def own_root(root, port, only_project=None):
    root = Path(root).expanduser().resolve()
    root.mkdir(exist_ok=True, parents=True)
    fd = os.open(root / LOCK_NAME, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    # Keep the inode in place on exit. The OS releases the lock even after a crash.
    with os.fdopen(fd, 'r+', encoding='utf-8') as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RuntimeError('服务锁文件无效')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('该项目目录已有运行中的服务，不能重复启动或恢复任务') from exc
        _check_standard_port(root, port)
        identity = {'instance_id': uuid.uuid4().hex, 'port': port, 'pid': os.getpid(),
                    'scope': 'single_run' if only_project else 'workspace',
                    'only_project': only_project}
        file.seek(0)
        file.truncate()
        json.dump(identity, file)
        file.flush()
        yield identity


def active_identity(project_path):
    """Find the IPC destination for a manual CLI invocation without a worker env."""
    try:
        fd = os.open(Path(project_path).parent / LOCK_NAME, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None  # Standalone test servers do not use the managed entry point.
    with os.fdopen(fd, 'r', encoding='utf-8') as file:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            identity = json.loads(file.read(4096))
            if not isinstance(identity, dict) or not identity.get('instance_id'):
                raise ValueError('本地服务实例信息无效')
            return identity
        raise ValueError('项目服务未运行，未提交本地请求')
