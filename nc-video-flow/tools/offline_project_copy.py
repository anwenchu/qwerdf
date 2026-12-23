"""Take a read-only, verified local backup for offline migrations. Never opens a live SQLite connection."""
from pathlib import Path
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile

DB = '.video-flow.sqlite3'
ROOT = Path(__file__).resolve().parents[1]


def stamp(files):
    result = []
    for f in files:
        if f.is_symlink():
            raise ValueError('不能备份符号链接')
        try:
            s = f.stat()
            result.append([s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns])
        except FileNotFoundError:
            result.append(None)
    return result


def copy_database(folder, target):
    sources = [folder / (DB + suffix) for suffix in ('', '-wal', '-journal')]
    before = stamp(sources)
    if before[-1] and before[-1][2]:
        raise ValueError('发现未清理的回滚日志，等待原项目稳定')
    with tempfile.TemporaryDirectory(dir=target) as tmp:
        for file, state in zip(sources, before):
            if state and state[2]:
                dest = Path(tmp) / file.name
                shutil.copyfile(file, dest)
        if stamp(sources) != before:
            raise ValueError('备份期间数据库有写入，未接受副本')
        output = target / DB
        with sqlite3.connect(Path(tmp) / DB) as reader, sqlite3.connect(output) as writer:
            reader.backup(writer)
            if writer.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('数据库完整性检查未通过')
            identity = writer.execute('SELECT id FROM project').fetchone()[0]
        reader.close()
        writer.close()
        output.chmod(0o600)
        return {'id':identity, 'sha256':hashlib.sha256(output.read_bytes()).hexdigest(), 'source_stat':before}


def backup(source, output):
    source, output = source.resolve(), output.resolve()
    if output.is_relative_to(source) or not output.is_relative_to(ROOT/'work'):
        raise ValueError('备份仅可位于工作台独立的 work 目录')
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    manifest = {}
    for folder in sorted(source.iterdir()):
        if folder.is_symlink() or not (folder/DB).is_file():
            continue
        sub = output / folder.name
        sub.mkdir(mode=0o700)
        manifest[folder.name] = copy_database(folder, sub)
    (output/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
    return len(manifest)


if __name__ == '__main__':
    os.umask(0o077)
    print(backup(Path(sys.argv[1]), Path(sys.argv[2])), 'local DB copies verified')
