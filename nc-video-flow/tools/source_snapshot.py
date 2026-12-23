"""Create paired, source-only snapshots of the local workbench and its linked engine."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
ENGINE = (ROOT / 'skills/nc-drama').resolve().parents[1]
SOURCES = {'workbench': (ROOT, ['video_flow', 'tests', 'tools']),
           'engine': (ENGINE, ['skills', 'docs', 'tests'])}
EXTENSIONS = {'.py', '.swift', '.sh', '.css', '.html', '.js', '.md', '.toml', '.yaml'}
EXAMPLES = {'.gitignore', '.env.example', 'requirements.txt', 'start.command',
            'provider.example.json', 'art.example.json', 'stage_result.schema.json', 'visual_result.schema.json',
            'engine_capabilities.json'}

def files(base, directories):
    for parent in [''] + directories:
        for item in sorted((base / parent).glob('**/*' if parent else '*')):
            if not item.is_file() or item.is_symlink() or item.resolve() != item:
                continue
            parts = item.relative_to(base).parts
            if any(p.startswith('.') or p in {'__pycache__', 'node_modules', 'projects', 'work'} for p in parts[:-1]):
                continue
            if item.name in EXAMPLES or (item.suffix in EXTENSIONS and not item.name.startswith('.')):
                yield item

def snapshot(label):
    if not label.replace('-', '').isalnum():
        raise ValueError('Use a unique alphanumeric or hyphenated snapshot name')
    dest = ROOT / 'work/refactor-05' / label
    dest.mkdir(parents=True, exist_ok=False)
    manifest = {'roots': {}, 'sha256': {}}
    with ZipFile(dest / 'sources.zip', 'x', compression=ZIP_DEFLATED) as archive:
        for name, (base, dirs) in SOURCES.items():
            rev = subprocess.run(['git', 'rev-parse', '--verify', 'HEAD'], cwd=base, capture_output=True, text=True)
            manifest['roots'][name] = {'path': str(base), 'head': rev.stdout.strip() or None}
            for path in files(base, dirs):
                key = f'{name}/{path.relative_to(base)}'
                data = path.read_bytes()
                manifest['sha256'][key] = hashlib.sha256(data).hexdigest()
                archive.write(path, key)
    with ZipFile(dest / 'sources.zip') as archive:
        if {k: hashlib.sha256(archive.read(k)).hexdigest() for k in archive.namelist()} != manifest['sha256']:
            raise RuntimeError('Snapshot verification failed')
    (dest / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')
    (dest / 'README.md').write_text('先解压 sources.zip 到空目录，按 manifest.json 的 sha256 校验。对照 roots 分别比较 workbench 和 engine，逐文件恢复所需源码并保留启动脚本执行权限。不要覆盖项目、密钥或整个仓库。未跟踪文件以压缩包为准。\n')
    print(dest, len(manifest['sha256']), manifest['roots'])

if __name__ == '__main__':
    snapshot(sys.argv[1])
