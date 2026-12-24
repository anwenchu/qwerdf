"""Segment switches and selection edits use no providers, real projects or media encoders."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_flow import segment_control, segment_cut, take_choice
from video_flow.store import Store, Conflict


class SegmentControlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        project = self.store.create('选段', 9, '9:16', 0)
        self.pid = project['id']
        self.path = Path(project['path'])
        self.script = self.store.save_draft(self.pid, '起。转。合。')
        self.store.confirm_script(self.pid, self.script, 'confirmed')
        self.ids = [self.store.add_segment(self.pid, dict(position=i, title=str(i), start=3*i-3, end=3*i))
                    for i in (1, 2, 3)]

    def project(self):
        return self.store.get(self.pid)

    def change(self, sid, action):
        return segment_control.change(self.store, self.pid, sid, action, self.project()['version'])

    def test_pause_independent_of_global_state_and_content(self):
        self.store.set_paused(self.pid, True)
        initial = self.project()
        a, b, c = self.ids
        self.assertEqual(self.change(b, 'pause'), dict(paused=True, paused_count=1, total=3))
        held = self.project()
        self.assertTrue(held['paused'])
        self.assertEqual([s['paused'] for s in held['segments']], [0,1,0])
        for s, previous in zip(held['segments'], initial['segments']):
            for key in ('stage','status','script_id','version','issue','video_issue'):
                self.assertEqual(s[key], previous[key])
        self.change(b, 'pause')
        self.assertEqual(held['version'], self.project()['version'])
        with self.assertRaises(Conflict):
            segment_control.change(self.store, self.pid, a, 'pause', initial['version'])
        with self.assertRaises(Conflict):
            self.change('other', 'pause')
        self.assertFalse(self.change(b, 'resume')['paused'])
        self.assertTrue(self.project()['paused'])
        self.change(c, 'pause')
        self.store.set_paused(self.pid, False)
        self.assertEqual([s['paused'] for s in self.project()['segments']], [0,0,1])
        self.assertEqual(initial['jobs'], self.project()['jobs'])

    def test_all_paused_defers_claim_and_shared_planning(self):
        for sid in self.ids:
            self.change(sid, 'pause')
        self.assertIsNone(self.store.claim_waiting_handoff(self.pid))
        with self.assertRaises(segment_control.SegmentPaused):
            self.store.add_shot(self.pid,self.ids[0],dict(position=1,title='禁止',engine_id='A'))
        self.change(self.ids[-1],'resume')
        with self.store.connect(self.path) as db:
            segment_control.require_job(db, 'review', self.ids[0])
            with self.assertRaises(segment_control.SegmentPaused):
                segment_control.require_job(db, 'art', self.ids[0])
            with self.assertRaises(segment_control.SegmentPaused):
                segment_control.require_job(db, 'edit', None)
        self.assertTrue(self.store.claim_waiting_handoff(self.pid)['job_id'])

    def clips(self):
        root = self.path/'production'
        (root/'outputs').mkdir(parents=True, exist_ok=True)
        shots, takes = [], []
        for n, sid in enumerate(self.ids, 1):
            name, take, aid, jid = (prefix + str(n) for prefix in 'STAJ')
            shot = self.store.add_shot(self.pid,sid,dict(position=1,title=name,engine_id=name))
            movie = root/(take+'.mp4')
            movie.write_bytes(name.encode())
            digest = segment_cut.sha(movie)
            path = str(movie.relative_to(self.path))
            shots.append(dict(id=name))
            takes.append(dict(id=take, shot_id=name, file=movie.name, sha256=digest, status='downloaded'))
            proof = dict(job_id=jid, segment_id=sid, shot_key=shot, shot_id=name, script_id=self.script,
                         segment_version=1, asset_id=aid, engine_take=take, path=path, sha256=digest)
            with self.store.connect(self.path,True) as db:
                db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,
                              created,updated,engine_take) VALUES (?,?,?,'video','completed',?,1,'1','1',?)""",
                           (jid, sid, shot, self.script, take))
                db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,
                              state,created) VALUES (?,?,?,'video',?,?,1,'candidate','1')""",
                           (aid, sid, shot, path, self.script))
                self.store.event(db,'video_download_verified',proof,'recorded','video-download-'+jid)
        (root/'shots.json').write_text(json.dumps(dict(shots=shots)))
        (root/'tasks.json').write_text(json.dumps(dict(takes=takes)))

    def render(self, root, key, clips):
        path = segment_cut.output_path(root, key)
        content = ','.join(c['shot'] for c in clips).encode()
        path.write_bytes(content)
        path.with_suffix('.json').write_text('{}')
        self.manifest = dict(verified=True, timeline_duration=len(clips)*3,
                             output_sha256=hashlib.sha256(content).hexdigest(),
                             clips=[dict(c, padding=False, placeholder=False, risks=[]) for c in clips])

    def cut(self, ids, version=None):
        with patch.object(segment_cut,'_render',side_effect=self.render), \
                patch.object(segment_cut.delivery,'capture',side_effect=lambda *_: self.manifest):
            return segment_cut.create(self.store,self.pid,ids,version or self.project()['version'])

    def alternate(self):
        self.clips()
        shot = self.project()['shots'][0]['id']
        root = self.path/'production'
        movie = root/'alternate.mp4'
        movie.write_bytes(b'second take')
        tasks = root/'tasks.json'
        data = json.loads(tasks.read_text())
        digest = segment_cut.sha(movie)
        data['takes'].append(dict(id='T4',shot_id='S1',status='downloaded',file=movie.name,sha256=digest))
        tasks.write_text(json.dumps(data))
        path = str(movie.relative_to(self.path))
        with self.store.connect(self.path,True) as db:
            db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,
                created,updated,engine_take) VALUES('J4',?,?,'video_retake','completed',?,1,'2','2','T4')""",
                (self.ids[0],shot,self.script))
            db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,path,script_id,segment_version,
                state,created) VALUES('A4',?,?,'video',?,?,1,'candidate','2')""",
                (self.ids[0],shot,path,self.script))
            self.store.event(db,'video_download_verified',dict(job_id='J4',segment_id=self.ids[0],
                shot_key=shot,shot_id='S1',script_id=self.script,segment_version=1,asset_id='A4',
                engine_take='T4',path=path,sha256=digest),'recorded','video-download-J4')
        return shot

    def pick(self,shot,asset,previous=None,version=1):
        return take_choice.choose(self.store,self.pid,shot,dict(asset_id=asset,previous=previous,version=version))

    def test_manual_choice_persists_without_retake_or_approval_and_resets(self):
        shot = self.alternate()
        self.change(self.ids[0],'pause')
        before = self.project()
        self.assertFalse(before['segments'][0]['cut_ready'])
        self.pick(shot,'A1')
        p = self.project()
        self.assertEqual(p['shots'][0]['chosen_asset'],'A1')
        self.assertEqual(take_choice.preview_picks(p),{'S1':'T1'})
        self.assertTrue(p['segments'][0]['cut_ready'])
        self.assertTrue(p['segments'][0]['paused'])
        self.assertEqual(p['jobs'],before['jobs'])
        self.assertEqual(p['reviews'],before['reviews'])
        with self.store.connect(self.path) as db:
            self.assertEqual(segment_cut._snapshot(db,self.path,self.ids)[1][0]['take'],'T1')
        with self.assertRaises(Conflict):
            take_choice.preview_picks(p,[dict(shot='S1',take='T4')])
        self.assertFalse(self.pick(shot,'A1','A1')['changed'])
        self.pick(shot,'A4','A1')
        self.assertEqual(take_choice.preview_picks(self.project()),{'S1':'T4'})
        self.pick(shot,None,'A4')
        self.assertFalse(self.project()['segments'][0]['cut_ready'])
        self.assertEqual(len(self.store.events(self.pid,'take_choice')),3)

    def test_stale_tampered_or_cross_shot_selection_keeps_existing_choice(self):
        shot = self.alternate()
        self.pick(shot,'A1')
        for args in [('A4',None),('A4','A1',2),('A2','A1')]:
            with self.assertRaises(Conflict):
                self.pick(shot,*args)
        (self.path/'production'/'alternate.mp4').write_bytes(b'changed')
        with self.assertRaises(Conflict):
            self.pick(shot,'A4','A1')
        self.assertEqual(take_choice.preview_picks(self.project()),{'S1':'T1'})
        (self.path/'production'/'T1.mp4').unlink()
        p = self.project()
        self.assertFalse(p['segments'][0]['cut_ready'])
        with self.assertRaises(Conflict):
            take_choice.preview_picks(p)
        self.pick(shot,None,'A1')
        self.assertNotIn('chosen_asset',self.project()['shots'][0])

    def test_nonconsecutive_reversed_selection_uses_original_order_including_paused(self):
        self.clips()
        a, b, c = self.ids
        self.change(a,'pause')
        self.store.set_paused(self.pid, True)
        original = self.project()
        self.assertTrue(all(s['cut_ready'] for s in original['segments']))
        cut = self.cut([c,a])
        self.assertEqual(cut['segments'], [1,3])
        self.assertEqual(cut['duration'], 6)
        movie = segment_cut.movie(self.store, self.pid, cut['id'])
        self.assertEqual(movie.read_bytes(), b'S1,S3')
        after = self.project()
        self.assertEqual(after['segment_cut'], cut)
        for key in ('jobs','assets','paused','segments','shots','state'):
            self.assertEqual(after[key], original[key])
        self.assertEqual(self.cut([b])['segments'], [2])
        movie.write_bytes(b'changed')
        with self.assertRaises(Conflict):
            segment_cut.movie(self.store,self.pid,cut['id'])

    def test_stale_or_missing_sources_never_render(self):
        self.clips()
        a, b, c = self.ids
        v = self.project()['version']
        self.change(c,'pause')
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE assets SET state='historical' WHERE id='A2'")
            db.execute("DELETE FROM events WHERE id='video-download-J3'")
        with patch.object(segment_cut,'_render') as render:
            for ids, version in (([a], v), ([a,a], None), ([a,b], None), (['gone'], None), ([c], None)):
                with self.assertRaises(Conflict):
                    segment_cut.create(self.store,self.pid,ids,version or self.project()['version'])
            with self.assertRaises(ValueError):
                segment_cut.create(self.store,self.pid,[],self.project()['version'])
            render.assert_not_called()
        self.assertEqual([s['cut_ready'] for s in self.project()['segments']], [True, False, False])

    def test_changed_input_during_cut_keeps_previous_result(self):
        self.clips()
        previous = self.cut(self.ids)
        render = self.render
        def change_source(*args):
            render(*args)
            with self.store.connect(self.path,True) as db:
                db.execute("UPDATE assets SET state='historical' WHERE id='A3'")
        self.render = change_source
        with self.assertRaises(Conflict):
            self.cut(self.ids)
        self.assertFalse(list((self.path/'production/outputs').glob('preview-*')))
        self.assertEqual(self.project()['segment_cut'], previous)
        self.assertTrue(segment_cut.movie(self.store, self.pid, previous['id']).is_file())
