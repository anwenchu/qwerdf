"""Isolated regression excluding tests which create or render video files."""
import inspect,os,sys,unittest
from pathlib import Path
root=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(root),str(root/'tests')]
def offline(event,args):
    if event=='socket.connect' and isinstance(args[1],tuple) and args[1][0] not in ('::1','127.0.0.1','localhost'):
        raise RuntimeError('non-local connection prohibited')
    if event=='subprocess.Popen':
        command=[str(v) for v in args[1]]
        cmd={Path(v).name for v in command}
        if cmd & {'curl','wget','codex','edit.py'} or ('ffmpeg' in cmd and command[-1].endswith(('.mp4','.mkv','.mov','.webm'))):
            raise RuntimeError('media creation or external program prohibited')
sys.addaudithook(offline)
def flattened(s):
    if isinstance(s,unittest.TestSuite):
        for t in s:yield from flattened(t)
    else:yield s
selected=[];deferred=[]
for t in flattened(unittest.defaultTestLoader.discover(str(root/'tests'),pattern='test_*.py')):
    module=t.__class__.__module__
    name=t._testMethodName
    if (module in ('test_video_frames','test_single_run_production')
        or (module=='test_video_e2e' and name in ('test_real_engine_local_provider_and_duplicate_fence','test_seedance_switch_before_poll'))
        or (module=='test_preview_selection' and 'render_preview(' in inspect.getsource(getattr(t,name)))
        or name in {'test_confirm_claim_fake_codex_segment_and_real_local_preview',
                    'test_real_local_preview_creates_visible_asset_and_notification_without_generation'}):
        deferred.append(t.id());continue
    selected.append(t)
out=root/'work/refactor-10'
out.mkdir(parents=True,exist_ok=True)
(out/'deferred.txt').write_text('\n'.join(deferred)+'\n')
print('Excluding',len(deferred),'video encoding cases, selected',len(selected),flush=True)
r=unittest.TextTestRunner(verbosity=1).run(unittest.TestSuite(selected))
print('skipped',[(str(t),why) for t,why in r.skipped])
sys.exit(not r.wasSuccessful())
