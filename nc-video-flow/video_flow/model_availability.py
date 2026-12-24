"""Check the configured account's models without generating media."""
from datetime import datetime,timezone
import json
import urllib.error
import urllib.request

from .engine import environment
from .settings import MODELS

URL='https://api.x.ai/v1/video-generation-models'


def check():
    key=environment(provider="grok").get('XAI_API_KEY')
    if not key:raise ValueError('尚未配置视频 API Key')
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs):return None
    request=urllib.request.Request(URL,headers={'Authorization':'Bearer '+key,'Accept':'application/json'})
    try:
        with urllib.request.build_opener(NoRedirect).open(request,timeout=15) as response:
            raw=response.read(2_000_001)
        if len(raw)>2_000_000:raise ValueError('模型列表过大')
        data=json.loads(raw)
        models=data.get('models',data.get('data')) if isinstance(data,dict) else None
        if not isinstance(models,list) or any(not isinstance(m,dict) for m in models):raise ValueError('模型列表格式无效')
        names=set()
        for item in models:
            if not isinstance(item.get('id'),str) or not item['id'].strip():
                raise ValueError('模型编号格式无效')
            names.add(item['id'])
            aliases=item.get('aliases',[])
            if not isinstance(aliases,list) or any(not isinstance(a,str) for a in aliases):raise ValueError('模型别名格式无效')
            names.update(aliases)
        return {'checked_at':datetime.now(timezone.utc).isoformat(),
                'models':{model:model in names for model in MODELS if MODELS[model][0]=='grok'}}
    except urllib.error.HTTPError as exc:
        raise ValueError('无法查询账号模型列表（HTTP '+str(exc.code)+'）') from None
    except (urllib.error.URLError,TimeoutError,OSError,UnicodeError,ValueError,TypeError):
        raise ValueError('无法读取或识别账号模型列表，请稍后重试') from None
