"""Local SQLite publications and inert bytes. No server, worker, model or media rendering."""
from copy import deepcopy
from io import StringIO
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_release_read
import test_screening
from video_flow import av_review, cli, cut_recheck, ipc, screening
from video_flow.server import Handler
from video_flow.store import Conflict


class CutRecheckTests(unittest.TestCase):
    def setUp(self):
        fixture=test_release_read.ReleaseReadTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.store,self.path,self.pid=fixture.store,fixture.path,fixture.pid
        self.side=self.path/'edit.json'
        self.side.write_text('{}')
        movie=self.path/'edit.ref'
        self.m=dict(fixture.manifest,film_review=1,cut_mode='rough',timeline_duration=5,
                    output_sha256=av_review.sha(movie),manifest_sha256=av_review.sha(self.side))
        expected='video-v1:'+hashlib.sha256(json.dumps([['a','source.ref','a'*64]]).encode()).hexdigest()
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE reviews SET verdict='pass',engine_hash=?",(expected,))
            self.m['timeline_sha256']=hashlib.sha256(self.store.timeline_snapshot(db).encode()).hexdigest()
            db.execute("UPDATE events SET payload=? WHERE id='manifest-edit'",(json.dumps(self.m),))
            impression=screening.validate(test_screening.report(),[0,1.25],5)
            self.store.event(db,'film_review',dict(self.m,report=impression,times=[0,1.25],duration=5),
                             'recorded','film-review-edit')
        self.finding('question','uninspected')
        self.summary=dict(fixture.av,video_sha256=self.m['output_sha256'],evidence_revision='e'*32)
        self.report=dict(video_sha256=self.m['output_sha256'],duration=5,summary=dict(failed=0,unverified=0),
                         clips=[dict(status='inspected',verifiable=True)],cuts=[])
        for name,value in [('saved_summary',self.summary),('review_existing',self.report)]:
            mock=patch.object(av_review,name,return_value=value)
            mock.start()
            self.addCleanup(mock.stop)

    def finding(self,rid,verdict):
        with self.store.connect(self.path,True) as db:
            db.execute("""INSERT INTO reviews(id,segment_id,stage,verdict,evidence,script_id,segment_version,created)
                VALUES(?,'s','剪辑',?,'转身动作','v',6,'now')""",(rid,verdict))
            self.store.event(db,'cut_finding',dict(preview_asset_id='edit',output_sha256=self.m['output_sha256'],
                            review_id=rid),'recorded','cut-finding-'+rid)

    def view(self):
        return self.store.progress(self.pid)['release_review']

    def evidence(self):
        form=deepcopy(self.view()['cut_check']['form'])
        notes=form['observations']
        notes['rough'].update(at=4.2,evidence='门响后留到他转身，最后一拍的脚步声完整。')
        notes['cut:question'].update(at=3.2,evidence='听到脚步后转身，视线从门把手移到来人脸上。')
        first=next(v for k,v in notes.items() if k.startswith('screening:'))
        first.update(evidence='他侧身后露出来人的脸，无声取样漏掉了这一步。')
        return form

    def retain(self,form):
        return cut_recheck.retain(self.store,self.pid,'edit',form)

    def test_cli_form_and_user_only_submission_without_server(self):
        argv=['cli','retain-cut',self.pid,'edit']
        with patch('sys.argv',argv),patch('sys.stdout',new_callable=StringIO) as out, \
                patch.object(cli,'call',return_value=self.store.progress(self.pid)) as read:
            cli.main()
            read.assert_called_once_with('/projects/'+self.pid+'/progress',port=unittest.mock.ANY)
            self.assertEqual(json.loads(out.getvalue()),self.view()['cut_check']['form'])
        submitted=self.path/'checked.json'
        submitted.write_text(json.dumps(self.evidence()))
        def route(path,body,port):
            self.assertEqual(path,f'/projects/{self.pid}/assets/edit/av-review')
            handler=SimpleNamespace(reply=lambda status,result:result)
            return Handler._segments(handler,self.store,['api',*path.strip('/').split('/')],body)
        with patch('sys.argv',argv+['--evidence',str(submitted)]),patch('sys.stdout',new_callable=StringIO) as out, \
                patch.object(cli,'call',side_effect=route):
            cli.main()
            self.assertTrue(json.loads(out.getvalue())['retained'])

    def test_retention_is_scoped_and_idempotent_never_a_pass_or_export(self):
        form=self.evidence()
        self.assertFalse(ipc._production_write_allowed('assets/edit/av-review'))
        self.assertEqual(self.view()['state'],'unverified')
        self.assertEqual(self.retain(form),self.retain(form))
        r=self.view()
        self.assertEqual((r['state'],r['pending'],r['cut_mode']),('awaiting_acceptance',[],'rough'))
        self.assertTrue(r['cut_check']['retained'])
        self.assertTrue(any(x['blocker'] for x in r['screening']['dimensions']))
        self.assertIn('保留原剪',(self.path/'项目状态.md').read_text())
        self.assertEqual(self.store.get(self.pid)['release_review'],r)
        self.assertEqual(self.store.catalog()[0]['release_review'],r)
        self.assertEqual(len(self.store.events(self.pid,'cut_recheck')),1)
        with self.store.connect(self.path) as db:
            self.assertFalse(db.execute('SELECT 1 FROM jobs').fetchall())
            self.assertEqual(db.execute("SELECT verdict FROM reviews WHERE stage='剪辑'").fetchone()[0],'uninspected')
            self.assertEqual(db.execute('SELECT stage FROM segments').fetchone()[0],'剪辑')
        self.summary['evidence_revision']='z'*32
        self.assertFalse(self.view()['cut_check']['retained'])
        with self.assertRaises(Conflict):self.retain(form)

    def test_prior_retention_never_masks_another_question_or_a_failure(self):
        original=self.evidence()
        self.retain(original)
        self.finding('new','uninspected')
        self.assertEqual(self.view()['state'],'unverified')
        with self.assertRaises(Conflict):self.retain(original)
        self.finding('bad','fail')
        self.finding('late','uninspected')
        self.assertEqual(self.view()['failed'],['第 1 段剪辑'])
        self.assertEqual(self.view()['state'],'failed')
        with self.assertRaises(Conflict):self.retain(original)

    def test_no_partial_or_fabricated_closure_and_no_approval_of_unreviewed_sources(self):
        form=self.evidence()
        bad=deepcopy(form)
        del bad['observations']['cut:question']
        with self.assertRaises(ValueError):self.retain(bad)
        for change in (dict(at=5),dict(at=True),dict(evidence='已通过')):
            bad=deepcopy(form)
            bad['observations']['rough'].update(change)
            with self.assertRaises(ValueError):self.retain(bad)
        for key in ('script_id','asset_id','manifest_sha256','output_sha256'):
            with self.assertRaises(Conflict):self.retain(dict(form,**{key:'old'}))
        self.assertFalse(self.store.events(self.pid,'cut_recheck'))
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE reviews SET verdict='uninspected' WHERE stage='视频'")
        self.retain(form)
        self.assertEqual(self.view()['pending'],['S001','第 1 段整段'])

    def test_live_media_digest_timeline_and_evidence_must_match(self):
        form=self.evidence()
        self.report['clips'][0]['status']='partial'
        with self.assertRaises(Conflict):self.retain(form)
        self.report['clips'][0]['status']='inspected'
        self.side.write_text('{"different":true}')
        with self.assertRaisesRegex(ValueError,'清单'):self.retain(form)
        self.side.write_text('{}')
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET version=version+1")
        self.assertNotIn('cut_check',self.view())
        with self.assertRaises(Conflict):self.retain(form)
        self.assertFalse(self.store.events(self.pid,'cut_recheck'))

    def test_finding_arriving_during_live_inspection_blocks_write(self):
        def race(*args):
            self.finding('bad','fail')
            return self.report
        form=self.evidence()
        with patch.object(av_review,'for_asset',side_effect=race), self.assertRaises(Conflict):
            self.retain(form)
        self.assertFalse(self.store.events(self.pid,'cut_recheck'))
