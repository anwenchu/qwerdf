import json
import tempfile
import unittest
from pathlib import Path
from video_flow.store import Store, Conflict
from video_flow import video_dispatch
from video_flow.engine import prepare
from video_flow.synchronize import sync_video
from test_store import to_video


class VideoSettingsTests(unittest.TestCase):
    def test_managed_legacy_project_exposes_only_source_review_states(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('旧审查',10,'9:16',1);pid=p['id'];folder=Path(p['path'])
            (folder/'reviews.json').write_text(json.dumps({'stages':{'script':{'status':'fail','note':'仅本地详情'},
                                                                   'director':{'status':'fail'},'art':{'status':'pass'},
                                                                   'preflight':{'status':'fail'}}},ensure_ascii=False))
            with s.connect(folder,True) as db:db.execute("UPDATE project SET engine_dir='.'")
            review=s.get(pid)['source_review']
            self.assertEqual(review,{'script':'fail','director':'fail','art':'pass','preflight':'fail'})
            self.assertNotIn('仅本地详情',json.dumps(review,ensure_ascii=False))

    def test_new_project_settings_reach_engine(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('设置测试',10,'9:16',1,model='grok-imagine-video-1.5',resolution='480p')
            v=s.save_draft(p['id'],'测试剧本');s.confirm_script(p['id'],v,'confirm')
            prod=prepare(s.get(p['id']));provider=json.loads((prod/'provider.json').read_text())
            self.assertEqual((provider['model'],provider['resolution']),('grok-imagine-video-1.5','480p'))
            self.assertIn('480p',(Path(p['path'])/'项目状态.md').read_text())
            with self.assertRaises(ValueError):s.set_video_settings(p['id'],'unknown-model','480p')

    def test_queue_uses_latest_settings_and_active_submission_keeps_original_spec(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('配置变更',10,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            one=s.add_shot(pid,seg,{'position':1,'title':'一','engine_id':'S001'})
            two=s.add_shot(pid,seg,{'position':2,'title':'二','engine_id':'S002'})
            to_video(s,pid,seg);prod=prepare(s.get(pid))
            first=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':one,'request_key':'first'})
            video_dispatch.enqueue(s,pid,first)
            s.set_video_settings(pid,'grok-imagine-video-1.5','480p')
            self.assertEqual(video_dispatch.claim(s,pid)['job_id'],first)
            self.assertEqual(json.loads((prod/'provider.json').read_text())['model'],'grok-imagine-video-1.5')
            s.begin_video_submission(pid,first,require_storyboard=False)
            s.set_video_settings(pid,'grok-imagine-video-1.5-lite','1080p')
            s.set_video_settings(pid,'grok-imagine-video-1.5-lite','720p')
            self.assertFalse(sync_video(s,pid))
            self.assertEqual(s.get(pid)['video_resolution'],'720p')
            self.assertEqual(len(s.events(pid,'video_settings_next','pending')),1)
            with s.connect(Path(p['path'])) as db:
                self.assertEqual(tuple(db.execute('SELECT video_model,video_resolution FROM project').fetchone()),
                                 ('grok-imagine-video-1.5','480p'))
            self.assertEqual(json.loads((prod/'provider.json').read_text())['resolution'],'480p')
            s.video_receipt(pid,first,'submitted','take','remote')
            video_dispatch.finish(s,pid,'video-dispatch-'+first,first)
            second=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':two,'request_key':'second'})
            with self.assertRaisesRegex(Conflict,'尚未同步'):s.begin_video_submission(pid,second,require_storyboard=False)
            video_dispatch.enqueue(s,pid,second)
            self.assertEqual(video_dispatch.claim(s,pid)['job_id'],second)
            provider=json.loads((prod/'provider.json').read_text())
            self.assertEqual((provider['model'],provider['resolution']),('grok-imagine-video-1.5-lite','720p'))
            self.assertEqual(s.begin_video_submission(pid,second,require_storyboard=False)['engine_id'],'S002')
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==first)['state'],'submitted')

    def test_provider_isolation_and_native_first_frame(self):
        import os
        from unittest.mock import patch
        from video_flow import engine, payment, settings
        with patch.dict(os.environ,dict(XAI_API_KEY='test-x',ARK_API_KEY='test-a',VIDEO_FLOW_SIMULATION='0')):
            self.assertNotIn('ARK_API_KEY',engine.environment(provider='grok'))
            self.assertNotIn('XAI_API_KEY',engine.environment(provider='seedance'))
            self.assertTrue({'XAI_API_KEY','ARK_API_KEY'}.isdisjoint(engine.environment(provider=False)))
        model='doubao-seedance-2-0-260128'
        config=settings.provider_config(model,'720p')
        for change in (dict(api_key_env='XAI_API_KEY'),dict(submit_url='https://example.org'),
                       dict(model='grok-imagine-video-1.5'),dict(kind='grok')):
            with self.subTest(change=change),self.assertRaises(Conflict):
                payment.require_target(dict(config,**change))
        text=dict(type='text',text='test')
        frame=dict(type='image_url',role='first_frame',image_url={'url':'data:image/png;base64,example'})
        native=dict(model=model,duration=5,resolution='720p',ratio='9:16',content=[text,frame])
        spec=payment.request_spec(native)
        self.assertEqual(spec,dict(model=model,duration=5,resolution='720p',image_count=1))
        self.assertEqual(payment.request_spec(dict(native,content=[text]))['image_count'],0)
        for images in (0.5,1.5,True,2):
            with self.assertRaises(Conflict):
                payment.spec_values(dict(spec,image_count=images))
        for invalid in ([text,frame,frame],[text,dict(frame,role='last_frame')]):
            with self.assertRaises(Conflict):
                payment.request_spec(dict(native,content=invalid))
        self.assertEqual(payment.request_evidence(config,native,'a'*64)['aspect_ratio'],'9:16')

    def test_seedance_short_shot_waits_before_an_authorization(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root)
            pid=store.create('旧分镜',5,'9:16')['id']
            version=store.save_draft(pid,'原稿')
            store.confirm_script(pid,version,'confirm')
            seg=store.add_segment(pid,dict(position=1,title='段',start=0,end=5))
            shot=store.add_shot(pid,seg,dict(position=1,title='镜',engine_id='R030'))
            to_video(store,pid,seg)
            prod=prepare(store.get(pid))
            board=prod/'shots.json'
            content=json.dumps({'shots':[dict(id='R030',seconds=3)]})
            board.write_text(content)
            job=store.start_job(pid,dict(kind='video',segment_id=seg,shot_id=shot,request_key='first'))
            store.set_video_settings(pid,'doubao-seedance-2-0-260128','720p')
            self.assertTrue(sync_video(store,pid))
            with self.assertRaisesRegex(Conflict,'R030.*4 秒'):
                store.begin_video_submission(pid,job,require_storyboard=False)
            self.assertEqual(board.read_text(),content)
            self.assertFalse(store.events(pid,'video_authorization'))
            self.assertEqual(store.get(pid)['jobs'][0]['state'],'queued')
            store.set_video_settings(pid,'grok-imagine-video-1.5','720p')
            self.assertTrue(sync_video(store,pid))
            self.assertEqual(store.begin_video_submission(pid,job,require_storyboard=False)['id'],job)

    def test_first_prepare_rereads_model_after_an_edit_before_production_exists(self):
        with tempfile.TemporaryDirectory() as root:
            store=Store(root)
            pid=store.create('初始化',10,'9:16',0)['id']
            script=store.save_draft(pid,'剧本')
            store.confirm_script(pid,script,'confirm')
            old=store.get(pid)
            store.set_video_settings(pid,'grok-imagine-video-1.5','1080p')
            self.assertTrue(sync_video(store,pid))
            provider=json.loads((prepare(old)/'provider.json').read_text())
            self.assertEqual((provider['model'],provider['resolution']),('grok-imagine-video-1.5','1080p'))

    def test_existing_project_uses_actual_provider_when_fields_absent(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('旧设置',10,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm');prod=prepare(s.get(pid))
            cfg=json.loads((prod/'provider.json').read_text());cfg['resolution']='480p';(prod/'provider.json').write_text(json.dumps(cfg))
            with s.connect(Path(p['path']),True) as db:db.execute('UPDATE project SET video_model=NULL,video_resolution=NULL')
            self.assertEqual(s.get(pid)['video_resolution'],'480p')
