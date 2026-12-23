import json
import tempfile
import unittest
from pathlib import Path
from video_flow.store import Store, Conflict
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

    def test_change_waits_for_queue_then_syncs_without_changing_existing_tasks(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('配置变更',10,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm')
            seg=s.add_segment(pid,{'position':1,'title':'段','start':0,'end':5})
            one=s.add_shot(pid,seg,{'position':1,'title':'一','engine_id':'S001'})
            two=s.add_shot(pid,seg,{'position':2,'title':'二','engine_id':'S002'})
            to_video(s,pid,seg);prod=prepare(s.get(pid))
            first=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':one,'request_key':'first'})
            with self.assertRaises(Conflict):s.set_video_settings(pid,'grok-imagine-video-1.5-lite','480p')
            s.begin_video_submission(pid,first,require_storyboard=False);s.video_receipt(pid,first,'submitted','take','remote')
            s.set_video_settings(pid,'grok-imagine-video-1.5-lite','480p')
            second=s.start_job(pid,{'kind':'video','segment_id':seg,'shot_id':two,'request_key':'second'})
            with self.assertRaisesRegex(Conflict,'尚未同步'):s.begin_video_submission(pid,second,require_storyboard=False)
            sync_video(s,pid)
            provider=json.loads((prod/'provider.json').read_text())
            self.assertEqual(provider['resolution'],'480p')
            self.assertEqual(s.begin_video_submission(pid,second,require_storyboard=False)['engine_id'],'S002')
            self.assertEqual(next(j for j in s.get(pid)['jobs'] if j['id']==first)['state'],'submitted')

    def test_existing_project_uses_actual_provider_when_fields_absent(self):
        with tempfile.TemporaryDirectory() as root:
            s=Store(root);p=s.create('旧设置',10,'9:16',1);pid=p['id']
            v=s.save_draft(pid,'剧本');s.confirm_script(pid,v,'confirm');prod=prepare(s.get(pid))
            cfg=json.loads((prod/'provider.json').read_text());cfg['resolution']='480p';(prod/'provider.json').write_text(json.dumps(cfg))
            with s.connect(Path(p['path']),True) as db:db.execute('UPDATE project SET video_model=NULL,video_resolution=NULL')
            self.assertEqual(s.get(pid)['video_resolution'],'480p')
