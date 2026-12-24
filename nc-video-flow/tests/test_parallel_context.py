"""Temporary SQLite + engine documents only. No worker, subprocess or paid provider."""
import json
import tempfile
import unittest
from unittest.mock import patch

from video_flow import action_match, api_timing, paper_cut, parallel_context, parallel_review, production_plan, production_script
from video_flow.av_media import digest, sha
from video_flow.store import Store, Conflict


class ParallelContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.pid = self.store.create('雨夜', None, '9:16', 0, api_seconds=10)['id']
        self.path = self.store.path_for(self.pid)
        self.root = self.path / 'production'
        text = '甲推门。\n\n乙放下雨伞。\n\n甲递给乙一条毛巾。'
        script, self.marker = production_script.compile_script(text, 'v1')
        with self.store.connect(self.path, True) as db:
            db.execute("INSERT INTO scripts(id,content,state,created) VALUES('v1',?,'confirmed','now')", (text,))
            db.execute("UPDATE project SET script_id='v1',state='制作中'")
        paper = dict(script_sha256=self.marker['sha256'], review=dict(performance='先开门再递毛巾', pace='听到雨声才切'),
                     segments=[dict(title=b, first=b, last=b, shots=[dict(action=b, cut='伞尖向下', seconds=4)])
                               for b in self.marker['required_beats']])
        self.ids = [s['id'] for s in paper_cut.apply(self.store, self.pid, 'v1', paper)['segments']]
        self.a, self.b, self.c = self.ids
        (self.root/'assets').mkdir(parents=True)
        (self.root/'script.md').write_text(script)
        self.save('.flow-script', self.marker)
        person = dict(id='C01', name='甲', voice='低沉', description='深色外套', reference='assets/actor.png')
        self.config = dict(api_seconds=10, target_seconds=12, ratio='9:16', style='夜雨，暖色侧光',
                           characters=[person, dict(id='C02', name='乙', voice='清亮', description='画外')])
        self.save('project', self.config)
        self.creative = dict(script_sha256=self.marker['sha256'], story=dict(premise='雨中送伞'),
                             beats=[dict(id=b, scene='客厅') for b in self.marker['required_beats']],
                             characters=[dict(id=c['id'],voice=c['voice']) for c in self.config['characters']])
        self.save('creative', self.creative)
        self.save('workflow', {'plan': None})
        actor = self.root / person['reference']
        actor.write_bytes(b'approved reference')
        selected = dict(id='a1', status='approved', file=person['reference'], sha256=sha(actor))
        self.art = dict(items=[dict(id='C01', kind='character', selected='a1', candidates=[selected])])
        self.save('assets', self.art)
        self.shots = [dict(id='S'+str(i), end_state='伞尖向下', start_state='伸手握伞',
                           characters=['C01'], seconds=10, edit={'in':1, 'out':5}, beat_refs=[b])
                      for i, b in enumerate(self.marker['required_beats'], 1)]
        self.save('shots', dict(shots=self.shots))
        with self.store.connect(self.path, True) as db:
            for target in ('creative.json', 'assets.json'):
                self.store.event(db, 'creative_write', dict(target=target, script_id='v1',
                                 after_sha256=sha(self.root/target)), 'completed')
            asset_path = str(actor.relative_to(self.path))
            db.execute("""INSERT INTO assets(id,kind,path,script_id,state,created)
                          VALUES('asset','reference',?,'v1','candidate','now')""", (asset_path,))
            self.store.event(db, 'art_reference', dict(script_id='v1', engine_asset_id='C01',
                             asset_record_id='asset', asset_path=asset_path, candidate_id='a1',
                             asset_sha256=selected['sha256']), 'completed')
            for sid, shot in zip(self.ids, self.shots):
                db.execute("INSERT INTO shots(id,segment_id,engine_id,position,title) VALUES(?,?,?,1,'门')",
                           (shot['id'], sid, shot['id']))

    def save(self, name, obj):
        if name == 'shots':
            obj = {'script_sha256':self.marker['sha256'], 'required_beats':self.marker['required_beats'], **obj}
        (self.root/(name + '.json')).write_text(json.dumps(obj, ensure_ascii=False))

    def read(self, func, *args):
        with self.store.connect(self.path) as db:
            p = db.execute('SELECT * FROM project').fetchone()
            return func(db, self.path, p, *args)

    def summary(self):
        return self.read(parallel_review.summary)

    def record(self, edge, note='甲出画右手握伞，下一镜仍握在右手，伞尖和雨声连续'):
        data = {k: edge[k] for k in ('left', 'right', 'fingerprint')}
        return parallel_review.record(self.store, self.pid, dict(data, note=note))

    def test_shared_basis_excludes_independent_changes(self):
        self.assertEqual(self.read(parallel_context.readiness), (True, ''))
        ctx = self.read(parallel_context.context, self.b)
        self.assertEqual(ctx['local']['source'], '乙放下雨伞。')
        self.assertEqual(ctx['shared']['voice_only'], ['C02'])
        self.assertEqual(ctx['active_positions'], [1,2,3])
        self.assertEqual([e['from_shot'] for e in ctx['boundaries']], ['S1','S2'])
        self.shots[2]['end_state'] = '关门'
        self.save('shots', dict(shots=self.shots))
        self.art['items'].append(dict(id='F_S2', kind='frame'))
        self.save('assets', self.art)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET stage='首帧',version=version+1,paused=1 WHERE position=3")
            db.execute("UPDATE project SET video_model='other',segment_concurrency=2")
        other = self.read(parallel_context.context, self.a)
        self.assertEqual(ctx['basis'], other['basis'])
        self.assertEqual(other['paused_positions'], [3])
        self.save('project', dict(self.config, style='改为正午顶光'))
        self.assertNotEqual(ctx['basis'], self.read(parallel_context.basis))

    def test_missing_or_modified_shared_inputs_fail_closed(self):
        original = (self.root/'assets/actor.png').read_bytes()
        (self.root/'assets/actor.png').write_bytes(b'unreviewed')
        self.assertIn('参考图', self.read(parallel_context.readiness)[1])
        (self.root/'assets/actor.png').write_bytes(original)
        self.save('creative', dict(self.creative, beats=[]))
        self.assertIn('创作交接', self.read(parallel_context.readiness)[1])
        self.save('creative', self.creative)
        self.save('assets', dict(items=self.art['items'] + [dict(id='P01',kind='prop')]))
        self.assertIn('P01', self.read(parallel_context.readiness)[1])
        self.save('assets', self.art)
        with self.store.connect(self.path,True) as db:
            db.execute("DELETE FROM events WHERE kind='paper_cut'")
        self.assertIn('预剪', self.read(parallel_context.readiness)[1])

    def test_blank_board_must_have_the_complete_script_metadata(self):
        with self.store.connect(self.path,True) as db:
            db.execute('DELETE FROM shots')
        for fields in ({'required_beats': ['B001']}, {'script_sha256': 'stale'}):
            self.save('shots', dict(shots=[], **fields))
            self.assertIn('--metadata', self.read(parallel_context.readiness)[1])
        self.save('shots', dict(shots=[]))
        self.assertEqual(self.read(parallel_context.readiness), (True, ''))
        self.assertEqual([e['state'] for e in self.summary()['edges']], ['waiting','waiting'])

    def test_waiting_blocks_active_payment_but_no_dependency_across_pause(self):
        with self.store.connect(self.path,True) as db:
            db.execute('DELETE FROM shots WHERE segment_id=?',(self.b,))
        self.save('shots',dict(shots=[self.shots[0], self.shots[2]]))
        self.assertTrue(self.read(parallel_context.readiness)[0])
        self.assertEqual([e['state'] for e in self.summary()['edges']], ['waiting', 'waiting'])
        ctx = self.read(parallel_context.context, self.b)
        self.assertEqual(ctx['boundaries'][0]['outgoing']['end_state'], '伞尖向下')
        self.assertEqual(ctx['boundaries'][1]['incoming']['start_state'], '伸手握伞')
        with self.assertRaisesRegex(Conflict, '等待'):
            self.read(parallel_review.require, self.a)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET paused=1 WHERE position=2")
        self.assertEqual([e['state'] for e in self.summary()['edges']], ['paused', 'paused'])
        self.assertNotIn('outgoing', self.summary()['edges'][0])
        self.read(parallel_review.require, self.a)
        self.read(parallel_review.require, self.c)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET paused=0,status='blocked' WHERE position=2")
        self.assertEqual([e['state'] for e in self.summary()['edges']], ['waiting', 'waiting'])
        with self.assertRaisesRegex(Conflict, '等待'):
            self.read(parallel_review.require, self.a, 'S1')

    def split_middle(self):
        self.shots[1:2] = [dict(self.shots[1], id=sid) for sid in ('S2','S2mid','S2end')]
        self.save('shots', dict(shots=self.shots))
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE shots SET id='key-in' WHERE engine_id='S2'")
            for key, pos, eid in [('key-mid',2,'S2mid'),('key-end',3,'S2end')]:
                db.execute("INSERT INTO shots(id,segment_id,engine_id,position,title) VALUES(?,?,?,?,'伞')",
                           (key,self.b,eid,pos))

    def test_shot_scope_has_only_its_own_design_edges_even_when_neighbor_blocked(self):
        self.split_middle()
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET status='blocked' WHERE position IN (1,3)")
        left, right = self.summary()['edges']
        self.assertEqual([left['state'],right['state']], ['pending','pending'])
        self.read(parallel_review.require, self.b, 'key-mid')
        for key in ('key-in','key-end'):
            with self.assertRaisesRegex(Conflict,'拍前'):
                self.read(parallel_review.require, self.b, key)
        for key in ('S2','S1',''):
            with self.assertRaisesRegex(Conflict,'不属于指定段落'):
                self.read(parallel_review.require, self.b, key)
        self.record(right)
        self.read(parallel_review.require, self.b, 'key-end')
        with self.assertRaisesRegex(Conflict,'拍前'):
            self.read(parallel_review.require, self.b, 'key-in')
        with self.assertRaisesRegex(Conflict,'拍前'):
            self.read(parallel_review.require, self.b)
        self.record(left)
        self.shots[-1]['start_state'] = '伞换手'
        self.save('shots', dict(shots=self.shots))
        self.read(parallel_review.require, self.b, 'key-in')
        with self.assertRaisesRegex(Conflict,'拍前'):
            self.read(parallel_review.require, self.b, 'key-end')

    def action_plan(self):
        plan = dict(handoffs=[{'from':a['id'],'to':b['id'],'type':'continuous','action_props':'接动作，握伞'}
                              for a,b in zip(self.shots,self.shots[1:])])
        self.save('workflow', dict(plan=plan))
        with self.store.connect(self.path,True) as db:
            self.store.event(db, 'production_plan', dict(script_id='v1',plan_sha256=digest(plan)), 'completed')

    def test_design_before_any_footage_never_claims_action_matches(self):
        self.split_middle()
        self.action_plan()
        for edge in self.summary()['edges']:
            signed = self.record(edge)
            self.assertEqual(signed['review_scope'],'design')
            self.assertEqual(signed['action_match']['state'],'waiting')
        status = self.summary()
        self.assertTrue(status['ready'] and status['design_ready'])
        self.assertEqual(status['review_scope'], 'design')
        self.assertEqual([m['to_shot'] for m in status['action_matches']], ['S2','S2mid','S2end','S3'])
        self.assertTrue(all(m['state']=='waiting' for m in status['action_matches']))
        self.assertEqual([m['from_segment'] for m in status['action_matches']], [self.a,self.b,self.b,self.b])
        self.read(parallel_review.require,self.a,'S1')
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET paused=1 WHERE position=1")
        self.assertEqual(self.summary()['edges'][0]['state'],'paused')
        self.assertEqual(self.summary()['edges'][0]['action_match']['state'],'waiting')
        with self.store.connect(self.path) as db:
            p = db.execute('SELECT * FROM project').fetchone()
            action_match.check(db,self.path,p,'S1',request={})
            with self.assertRaisesRegex(Conflict,'等待前镜'):
                action_match.check(db,self.path,p,'key-in',request={})

    def test_only_receiving_shots_with_real_dependencies_wait(self):
        plan = dict(handoffs=[
            {'from':'S1','to':'S2','type':'location_change','action_props':'接動作，扣住傘柄'},
            {'from':'S2','to':'S3','type':'continuous','action_props':'獨立起勢，窗外雨聲'}])
        self.save('workflow', dict(plan=plan))
        with self.store.connect(self.path,True) as db:
            self.store.event(db,'production_plan',dict(script_id='v1',plan_sha256=digest(plan)),'completed')
        status = self.summary()
        self.assertEqual([m['to_shot'] for m in status['action_matches']], ['S2'])
        self.assertIsNone(status['edges'][1]['action_match'])
        self.record(status['edges'][1])
        self.read(parallel_review.require, self.c, 'S3')
        with self.store.connect(self.path) as db:
            action_match.check(db, self.path, db.execute('SELECT * FROM project').fetchone(), 'S3', request={})

    def test_action_receipt_tracks_real_video_independently_of_design(self):
        self.shots[1]['first_frame'] = 'assets/frame.png'
        (self.root/'assets/frame.png').write_bytes(b'inert first frame')
        self.save('shots', dict(shots=self.shots))
        self.action_plan()
        for edge in self.summary()['edges']:
            self.record(edge)
        movie = self.root/'a.mp4'
        movie.write_bytes(b'inert original')
        self.save('tasks', dict(takes=[dict(id='take-a',shot_id='S1',file='a.mp4',
                                          status='downloaded',sha256=sha(movie))]))
        with self.store.connect(self.path,True) as db:
            db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,
                        engine_take,created,updated) VALUES('prior',?,'S1','video','completed','v1',1,
                        'take-a','now','now')""", (self.a,))
            db.execute("""INSERT INTO assets(id,segment_id,shot_id,kind,state,script_id,segment_version,path,created)
                        VALUES('asset-a',?,'S1','video','candidate','v1',1,'production/a.mp4','now')""",(self.a,))
            self.store.event(db,'video_download_verified',dict(job_id='prior',shot_id='S1',asset_id='asset-a',
                engine_take='take-a',sha256=sha(movie),shot_key='S1',segment_id=self.a,segment_version=1,
                script_id='v1',path='production/a.mp4'),'recorded','video-download-prior')
        self.assertEqual([m['state'] for m in self.summary()['action_matches']],['pending','waiting'])
        with self.store.connect(self.path,True) as db:
            key,_,_ = action_match._pair(db,self.path,self.root,action_match.dependencies(self.root)['S2'],'S2')
            db.execute("""INSERT INTO jobs(id,segment_id,shot_id,kind,state,script_id,segment_version,created,updated)
                          VALUES('next',?,'S2','video','queued','v1',1,'now','now')""",(self.b,))
            self.store.event(db,'action_match',dict(job_id='next',pair=key))
        self.assertEqual(self.summary()['edges'][0]['action_match']['state'],'recorded')
        movie.write_bytes(b'changed original')
        status = self.summary()
        self.assertTrue(status['design_ready'])
        self.assertEqual(status['edges'][0]['action_match']['state'],'stale')

    def test_only_relevant_cut_changes_require_fresh_review(self):
        a, b = self.summary()['edges']
        with self.assertRaisesRegex(ValueError, '核对依据'):
            self.record(a, '通过')
        with self.assertRaisesRegex(Conflict, '相邻'):
            self.record(dict(a,right=self.c))
        first = self.record(a)
        self.assertEqual(first['event_id'], self.record(a)['event_id'])
        self.read(parallel_review.require, self.a)
        with self.assertRaisesRegex(Conflict, '总控'):
            self.read(parallel_review.require, self.b)
        self.record(b)
        with self.store.connect(self.path,True) as db:
            db.execute("UPDATE segments SET stage='视频',version=version+1")
        self.shots[0]['selected_take'] = 'take-1'
        self.save('shots', dict(shots=self.shots))
        self.assertTrue(self.summary()['ready'])
        self.shots[0]['first_frame'] = 'assets/frame.png'
        frame = self.root/'assets/frame.png'
        frame.write_bytes(b'frame')
        self.save('shots', dict(shots=self.shots))
        a2, b2 = self.summary()['edges']
        self.assertEqual((a2['state'], b2['state']), ('pending','reviewed'))
        with self.assertRaisesRegex(Conflict, '已变化'):
            self.record(a)
        self.record(a2)
        frame.write_bytes(b'new frame')
        self.assertFalse(self.summary()['ready'])
        self.record(self.summary()['edges'][0])
        self.shots[2]['start_state'] = '换手'
        self.save('shots', dict(shots=self.shots))
        self.assertEqual([e['state'] for e in self.summary()['edges']], ['reviewed','pending'])

    def test_real_handoffs_replace_early_paper_evidence(self):
        for edge in self.summary()['edges']:
            self.record(edge)
        plan = dict(handoffs=[{'from':a['id'], 'to':b['id'], 'match':'雨声'}
                              for a,b in zip(self.shots, self.shots[1:])])
        self.save('workflow',dict(plan=plan))
        self.assertIsNone(self.summary()['edges'][0]['fingerprint'])
        with self.store.connect(self.path,True) as db:
            self.store.event(db, 'production_plan', dict(script_id='v1', plan_sha256=digest(plan)), 'completed')
        for edge in self.summary()['edges']:
            self.assertEqual(edge['state'], 'pending')
            self.record(edge)
        self.assertTrue(self.summary()['ready'])
        plan['handoffs'][1]['match'] = '换成风声'
        self.save('workflow', dict(plan=plan))
        with self.store.connect(self.path, True) as db:
            self.store.event(db, 'production_plan', dict(script_id='v1', plan_sha256=digest(plan)), 'completed')
        self.assertEqual([e['state'] for e in self.summary()['edges']], ['reviewed', 'pending'])

    def test_selected_candidate_changes_before_binding_are_not_silent(self):
        self.shots[0]['art_refs'] = ['F_S1']
        self.save('shots', dict(shots=self.shots))
        image = self.root/'assets/frame.png'
        image.write_bytes(b'first frame')
        frame = dict(kind='frame', id='F_S1', selected='a1', candidates=[
            dict(id=aid, status='approved', file='assets/frame.png', sha256=sha(image)) for aid in ('a1','a2')])
        self.art['items'].append(frame)
        self.save('assets', self.art)
        self.record(self.summary()['edges'][0])
        frame['selected'] = 'a2'
        self.save('assets', self.art)
        self.assertEqual(self.summary()['edges'][0]['state'], 'pending')
        image.write_bytes(b'changed without matching receipt')
        self.assertIsNone(self.summary()['edges'][0]['fingerprint'])

    def test_parallel_plan_requires_references_for_visible_roles(self):
        with self.store.connect(self.path,True) as db:
            self.store.event(db, 'parallel_batch', dict(script_id='v1'))
        self.shots[0]['characters'] = ['C02']
        self.save('shots', dict(shots=self.shots))
        with self.assertRaisesRegex(Conflict, 'C02'):
            self.read(self.coverage, False)

    def test_held_paper_only_actor_requires_reference_on_resume(self):
        self.shots[2]['characters'] = ['C02']
        self.save('shots', dict(shots=self.shots))
        with self.store.connect(self.path,True) as db:
            self.store.event(db,'parallel_batch',dict(script_id='v1'))
            db.execute('UPDATE segments SET paused=1 WHERE position=3')
        self.assertEqual(self.read(parallel_context.readiness),(True,''))
        self.read(self.coverage,False)
        with self.store.connect(self.path,True) as db:
            db.execute('UPDATE segments SET paused=0 WHERE position=3')
        self.assertIn('C02',self.read(parallel_context.readiness)[1])
        with self.assertRaisesRegex(Conflict,'C02'):
            self.read(self.coverage,False)

    def coverage(self, db, path, p, preflight):
        scopes = production_script.manifest(db, p, self.marker)
        board = json.loads((self.root/'shots.json').read_text())
        return production_plan.validate_coverage(db, path, p, self.config, scopes, board, preflight=preflight)

    def test_partial_plan_preserves_all_review_gates_and_final_assembly(self):
        with self.store.connect(self.path,True) as db:
            db.execute('DELETE FROM shots WHERE segment_id=?',(self.c,))
            db.execute('UPDATE segments SET paused=1 WHERE position=3')
        self.save('shots',dict(shots=self.shots[:2]))
        with self.assertRaisesRegex(ValueError, '全部镜头'):
            self.read(self.coverage, False)
        with self.store.connect(self.path,True) as db:
            self.store.event(db, 'parallel_batch', dict(script_id='v1'))
        partial = self.read(self.coverage, False)
        self.assertEqual(partial['deferred'], [self.c])
        with self.assertRaisesRegex(Conflict, '未登记'):
            self.read(self.coverage, True)
        plan = dict(brief={'promise':'雨中送伞'}, handoffs=[{'from':'S1','to':'S2','match':'伞'}])
        self.save('workflow',dict(plan=plan))
        with patch('video_flow.production_plan.subprocess.Popen') as popen:
            worker = popen.return_value
            worker.communicate.return_value = ('ok','')
            worker.returncode = 0
            result = production_plan.apply(self.store, self.pid, 'v1', plan, sha(self.root/'shots.json'), 'plan1')
        self.assertEqual(result['state'],'completed')
        self.assertEqual(self.read(self.coverage, True), partial)
        with self.store.connect(self.path) as db:
            p = db.execute('SELECT * FROM project').fetchone()
            with self.assertRaisesRegex(ValueError, '全部镜头'):
                api_timing.validate_board(db, p, self.config, None, dict(shots=self.shots[:2]))
        self.save('shots',dict(shots=[self.shots[0], dict(self.shots[1], beat_refs=['B003'])]))
        with self.assertRaisesRegex(ValueError, '节拍'):
            self.read(self.coverage, True)
        self.save('shots',dict(shots=self.shots[:2]))
        with self.store.connect(self.path,True) as db:
            db.execute('UPDATE segments SET paused=0 WHERE position=3')
        with self.assertRaisesRegex(ValueError, '活动段'):
            self.read(self.coverage, True)
        with self.store.connect(self.path,True) as db:
            db.execute("INSERT INTO shots(id,segment_id,engine_id,position,title) VALUES('S3',?,'S3',1,'门')",(self.c,))
        self.save('shots',dict(shots=self.shots))
        with self.assertRaisesRegex(ValueError, '重新统一计划'):
            self.read(self.coverage, True)

    def test_no_synthetic_handoff_over_missing_middle_segment(self):
        with self.store.connect(self.path,True) as db:
            self.store.event(db, 'parallel_batch', dict(script_id='v1'))
            db.execute('DELETE FROM shots WHERE segment_id=?',(self.b,))
            db.execute("UPDATE segments SET status='blocked' WHERE position=2")
        self.save('shots',dict(shots=[self.shots[0], self.shots[2]]))
        with self.assertRaisesRegex(ValueError, '跨过缺镜段'):
            self.read(self.coverage, False)
