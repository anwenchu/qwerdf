"""Distinguish the intended local service from an unrelated or test instance."""
import errno
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from .service_identity import HEALTH_VERSION


def check(url, expected_root):
    try:
        with urllib.request.urlopen(url,timeout=2) as response:
            if response.status!=200:return 1
            data=json.load(response)
        return 0 if (data.get('service') == 'video-flow' and data.get('version') == HEALTH_VERSION
                     and data.get('scope') == 'workspace' and data.get('only_project') is None
                     and data.get('simulation') is False
                     and data.get('project_root') == str(Path(expected_root).expanduser().resolve())) else 1
    except urllib.error.URLError as exc:
        return 2 if getattr(exc.reason,'errno',None)==errno.ECONNREFUSED else 1
    except (OSError,ValueError,TypeError,AttributeError):
        return 1


if __name__=='__main__':
    expected=os.environ.get('VIDEO_FLOW_PROJECTS',str(Path.home() / 'Downloads/a-short-ai'))
    sys.exit(check('http://127.0.0.1:8765/api/health',expected))
