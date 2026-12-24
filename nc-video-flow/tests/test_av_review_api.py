"""Read-only integration with a temporary dashboard. Never invoke media or model tools."""
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from video_flow import av_review
from video_flow.server import Server
from video_flow.store import Store


def fixture():
    clips = av_review.timeline([{'shot':'S001','duration':3,'take':'T01'},
                                {'shot':'S002','duration':3,'take':'T02'}])
    for clip in clips:
        clip.update(signature=clip['shot'], dialogue=[], verifiable=False)
    clips[0].update(transcript='测试识别线索', mouth_note='口部运动需回看',
                    dialogue=[dict(speaker='甲', text='这次，钥匙给你。', delivery='on_screen',
                                   start=.5, end=2.5, timing_source='planned')])
    cut = dict(from_shot='S001',to_shot='S002',time=3,seek=2,end=4,placeholder=False,
               handoff={'action_props':'钥匙在左手'},verifiable=False,signature='transition',
               issues=[dict(code='continuity',level='warning',message='换手动作需要复核',time=3)])
    return av_review._finish(dict(schema=1,title='测试',source='preview',duration=6,
        video_sha256='fixture',clips=clips,cuts=[cut],automatic_approval=False,
        note='切点来自剪辑清单。对白按分镜计划定位。'),{})


class ReviewRouteTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root=Path(temp.name).resolve()
        for module in ('worker','engine','settings','handoff'):
            override=patch('video_flow.'+module+'.ROOT',root)
            override.start()
            self.addCleanup(override.stop)
        for override in (patch.dict(os.environ,{'VIDEO_FLOW_SIMULATION':'1','VIDEO_FLOW_ENABLE_AUTOMATION':'0'}),
                         patch('video_flow.handoff.settings',return_value=(None,None)),
                         patch.object(av_review,'CACHE',root/'review-cache')):
            override.start()
            self.addCleanup(override.stop)
        self.store=Store(root)
        project=self.store.create('临时审片联动',6,'9:16',0)
        self.pid=project['id']
        script=self.store.save_draft(self.pid,'测试用对白')
        self.store.confirm_script(self.pid,script,'confirm')
        self.project=Path(project['path']).resolve()
        self.movie=self.project/'outputs'/'preview-fixture.mp4'
        self.movie.touch()  # Deliberately empty. Only the report builder is mocked.
        asset=self.store.add_asset(self.pid,dict(kind='preview',path='outputs/'+self.movie.name,script_id=script))
        self.endpoint=f'/api/projects/{self.pid}/assets/{asset}/av-review'
        self.version=self.store.get(self.pid)['version']
        self.report=fixture()
        stub=patch.object(av_review,'build_report',return_value=self.report)
        self.builder=stub.start()
        self.addCleanup(stub.stop)
        with_server=Server(('127.0.0.1',0),self.store)
        self.addCleanup(with_server.server_close)
        self.base='http://127.0.0.1:'+str(with_server.server_port)
        thread=threading.Thread(target=with_server.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(thread.join,2)
        self.addCleanup(with_server.shutdown)

    def verify_isolation(self):
        self.builder.assert_called_once_with(self.project/'production',self.movie,locale=None)
        current=self.store.get(self.pid)
        self.assertEqual(current['version'],self.version)
        self.assertEqual(current['jobs'],[])
        self.assertEqual(self.movie.stat().st_size,0)
        self.assertFalse(av_review.CACHE.exists())

    def test_report_via_loopback_get_is_read_only_and_asset_bound(self):
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(self.base+self.endpoint,timeout=3) as response:
            self.assertEqual(response.status,200)
            self.assertEqual(json.load(response),self.report)
        with self.assertRaises(urllib.error.HTTPError) as exc:
            opener.open(self.base+f'/api/projects/{self.pid}/assets/missing/av-review',timeout=3)
        self.assertEqual(exc.exception.code,404)
        self.verify_isolation()

    @unittest.skipUnless(os.environ.get('VIDEO_FLOW_TEST_CHROME') and shutil.which('node'),
                         'Set VIDEO_FLOW_TEST_CHROME and provide Node/Playwright for the isolated browser test')
    def test_dashboard_gets_current_cut_and_dialogue_once(self):
        script=r"""
const {chromium}=require('playwright'),assert=require('assert');
(async()=>{
 const [base,endpoint,chrome]=process.argv.slice(1);
 const browser=await chromium.launch({executablePath:chrome,headless:true,
  args:['--disable-background-networking','--disable-component-update','--disable-sync']});
 try{
  const page=await browser.newPage();page.setDefaultTimeout(3500);
  const errors=[],seen=[];page.on('pageerror',err=>errors.push(err.message));
  await page.route('**/*',r=>{
    const req=r.request(),path=new URL(req.url());
    if(path.origin!==base||req.method()!=='GET'){errors.push('unexpected request');return r.abort()}
    if(path.pathname===endpoint)seen.push(req.url());
    return r.continue();
  });
  await page.goto(base);await page.locator('[data-id]').first().click();
  await page.locator('.project-options > summary').click();
  await page.locator('.project-options [data-edit-concurrency]').click();
  assert.equal(await page.locator('#segment-concurrency').inputValue(),'3');
  await page.locator('[data-cancel]').last().click();
  await page.locator('nav [data-tab="review"]').click();
  await page.locator('#av-review').waitFor();
  assert.equal(seen.length,0);
  const response=page.waitForResponse(r=>r.url()===base+endpoint);
  await page.locator('#av-review>summary').click();
  assert.equal((await response).status(),200);
  await page.getByText('换手动作需要复核',{exact:false}).waitFor();
  assert.equal(await page.locator('[data-av-start="2"][data-av-end="4"]').count(),1);
  await page.getByRole('button',{name:'镜头与对白'}).click();
  await page.getByText('这次，钥匙给你。',{exact:true}).waitFor();
  const clues=await page.locator('.av-clues').innerText();
  assert(clues.includes('测试识别线索')&&clues.includes('口部运动需回看'));
  assert.equal(await page.locator('[data-av-start="0.5"][data-av-end="2.5"]').count(),1);
  assert.equal(await page.locator('#project-preview video').count(),1);
  await page.locator('#av-review>summary').click();await page.locator('#av-review>summary').click();
  assert.deepEqual(seen,[base+endpoint]);assert.deepEqual(errors,[]);
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
"""
        result=subprocess.run([shutil.which('node'),'-e',script,self.base,self.endpoint,
                               os.environ['VIDEO_FLOW_TEST_CHROME']],timeout=20,capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.verify_isolation()


if __name__=='__main__':
    unittest.main()
