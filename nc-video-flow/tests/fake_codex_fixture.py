"""A fake CLI process that uses the production staging and final-message contract."""
from pathlib import Path
from textwrap import dedent


def install_fake(path: Path, body: str):
    path.write_text(r'''#!/usr/bin/env python3
import base64, json, os, pathlib, re, sys, time, urllib.request
from pathlib import Path

prompt = sys.stdin.read()
run_id, job_id, script_id = re.findall(r'run_id=([\w.-]+)，job_id=([\w.-]+)，script_id=([\w.-]+)',prompt)[-1]
project = Path(os.environ['VIDEO_FLOW_PROJECT_PATH']).resolve()
stage = Path.cwd()
output = Path(sys.argv[sys.argv.index('--output-last-message')+1])
assert stage == project / 'drafts' / ('work-'+job_id)
assert Path(sys.argv[sys.argv.index('-C')+1]) == stage
assert output == stage.parent / ('codex-'+job_id+'.final.json')
assert '--output-schema' in sys.argv

def reference():
    file=stage/'reference.png'
    file.write_bytes(base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='))
    return str(file.relative_to(project))

def done(evidence, label, reason):
    output.write_text(json.dumps({'run_id':run_id,'job_id':job_id,'script_id':script_id,
        'segment_id':None,'segment_version':None,'stage':label,'outcome':'done',
        'evidence_ids':[evidence],'reason':reason},ensure_ascii=False),encoding='utf-8')
''' + dedent(body),encoding='utf-8')
    path.chmod(0o755)
