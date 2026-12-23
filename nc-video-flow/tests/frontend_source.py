"""Load the same classic scripts, in the same order, as the actual dashboard."""
import re
from pathlib import Path


def dashboard_scripts(*, boot=False):
    static=Path(__file__).resolve().parents[1]/'video_flow/static'
    scripts=re.findall(r'<script defer src="/([a-z_]+\.js)"></script>',(static/'index.html').read_text(encoding='utf-8'))
    result=[]
    for name in scripts:
        source=(static/name).read_text(encoding='utf-8')
        if name=='app.js' and not boot:
            source=source.rstrip().removesuffix('startDashboard();')
        result.append((name,source))
    return result


def dashboard_source():
    return '\n'.join(source for _,source in dashboard_scripts())
