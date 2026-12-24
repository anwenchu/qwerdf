"""Real file identities and manifests, synthetic counters. No media, models, or network."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_flow import av_review as av
from video_flow.scoped_preflight import check_segment
from video_flow.store import Conflict


def codes(item):
    return [x['code'] for x in item['issues']]


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()/'engine'
        self.root.mkdir()
        (self.root/'outputs').mkdir()
        self.video=self.root/'outputs/preview-test.mp4'
        self.video.write_bytes(b'inert test data')
        self.rows=[]
        self.shots=[]
        self.takes=[]
        for i,shot in enumerate(['A','B','C','D']):
            f=self.root/(shot+'.txt')
            f.write_text('placeholder '+shot)
            self.takes.append(dict(id='take-'+shot,shot_id=shot,file=f.name,sha256=av.sha(f)))
            self.rows.append({'shot':shot,'duration':1,'in':1,'take':'take-'+shot})
            self.shots.append(dict(id=shot,action='拿起钥匙',seconds=1,timeline=dict(start=i,end=i+1),dialogue=[
                dict(speaker='女儿',text='是',at=1.2,until=1.8,delivery='on_screen')]))
        self.handoffs=[dict(**{'from':a,'to':b},action_props='握着钥匙',sound_bridge='门响拖尾') for a,b in zip('ABC','BCD')]
        self.workflow=dict(plan=dict(handoffs=self.handoffs))
        self.write()
        self.packets=[dict(video=25,audio=45,sha256='packet-'+x) for x in 'ABCD']
        self.motion=[dict(samples=8,fps=8,largest_change=1,time=i+.5) for i in range(4)]
        self.audio=[dict(status='measured',issues=[],head_dbfs=-20,tail_dbfs=-30) for _ in range(4)]
        for stub in (patch.object(av,'CACHE',self.root.parent/'local-cache'),
                     patch.object(av,'packet_hashes',side_effect=lambda *_:deepcopy(self.packets)),
                     patch.object(av,'motion_samples',side_effect=lambda *_:deepcopy(self.motion)),
                     patch.object(av,'analyze_audio',side_effect=lambda *_:deepcopy(self.audio))):
            stub.start()
            self.addCleanup(stub.stop)

    def write(self):
        for f,obj in [(self.video.with_suffix('.json'),dict(preview=True,clips=self.rows)),
                      (self.root/'shots.json',dict(shots=self.shots)),(self.root/'tasks.json',dict(takes=self.takes)),
                      (self.root/'workflow.json',self.workflow)]:
            f.write_text(json.dumps(obj))

    def review(self,**kwargs):
        return av.review_existing(self.root,self.video,**kwargs)

    def test_native_edit_positions_and_unknown_lines(self):
        self.rows[0]['duration']=.5
        self.shots[0]['dialogue'].append({'text':'未计时'})
        self.write()
        r=self.review()
        a,b=r['clips'][:2]
        self.assertEqual((b['start'],b['source_in'],b['source_out']),(.5,1,2))
        self.assertEqual([(l['start'],l['end'],l['timing_source']) for l in a['dialogue']],
                         [(.2,.5,'planned'),(None,None,'unknown')])
        self.assertEqual((r['cuts'][0]['seek'],r['cuts'][0]['end']),(0,1.5))
        self.assertTrue(all(c['status']=='uninspected' for c in r['cuts']+r['clips']))
        self.assertFalse(r['automatic_approval'])
        self.assertFalse(av.CACHE.exists())

    def test_invalid_or_ambiguous_rows(self):
        for rows in [[],self.rows*2,[dict(shot='x',duration=True)],[dict(shot='x',duration=float('nan'))],
                     [dict(shot='x',duration=1,**{'in':-1})],[dict(shot='x',duration=1,placeholder=1)]]:
            with self.assertRaises(ValueError):av.timeline(rows)
        self.shots.append(self.shots[0])
        self.write()
        with self.assertRaises(ValueError):self.review()

    def test_unverified_tracks_placeholders_and_interior_change(self):
        self.rows[0]['placeholder']=True
        self.write()
        self.packets[1]['video']=0
        self.packets[2]['audio']=0
        self.motion[3].update(largest_change=15.73,time=3.25)
        self.audio[3]['issues']=[dict(code='cut_level_jump',level='warning',time=3,message='声音变化')]
        r=self.review()
        self.assertFalse(any(c['verifiable'] for c in r['cuts']))
        self.assertIn('placeholder_cut',codes(r['cuts'][0]))
        self.assertIn('no_video',codes(r['clips'][1]))
        self.assertIn('internal_jump',codes(r['clips'][3]))
        self.assertIn('cut_level_jump',codes(r['cuts'][2]))
        self.assertNotIn('cut_level_jump',codes(r['clips'][3]))

    def test_evidence_follows_only_unchanged_media_and_neighbours(self):
        r=self.review()
        def note(item,keys):
            return dict({k:item[k] for k in keys},signature=item['signature'],
                        issues=[dict(level='blocker',time=.1,message='手放下了两次')])
        ev=dict(clips=[note(c,['shot']) for c in r['clips']],
                cuts=[note(c,['from_shot','to_shot']) for c in r['cuts']])
        self.assertEqual(self.review(evidence=ev,save=True)['summary']['failed'],7)
        self.rows[1]['duration']=.75
        self.packets[1]['sha256']='replaced'
        self.shots[2]['timeline'].update(start=1.75,end=2.75)
        self.write()
        changed=self.review()
        self.assertEqual([c['status'] for c in changed['clips']],['failed','uninspected','failed','failed'])
        self.assertEqual([c['status'] for c in changed['cuts']],['uninspected','uninspected','failed'])
        self.assertIn('evidence_stale',codes(changed['cuts'][0]))
        self.assertEqual(next(i['time'] for i in changed['clips'][2]['issues'] if i['code']=='evidence_finding'),1.85)
        with self.assertRaisesRegex(ValueError,'已改变'):self.review(evidence=ev,save=True)
        with self.assertRaisesRegex(ValueError,'重复'):self.review(evidence={'clips':ev['clips'][:1]*2})
        with self.assertRaisesRegex(ValueError,'之外'):self.review(evidence={'cuts':[dict(from_shot='B',to_shot='X')]})

    def test_altered_source_and_handoff_do_not_invalidate_distant_cut(self):
        before=self.review()
        (self.root/'A.txt').write_text('changed')
        self.handoffs[1]['sound_bridge']='改成钟声'
        self.write()
        after=self.review()
        self.assertIn('source_unverified',codes(after['clips'][0]))
        self.assertEqual([c['signature']==d['signature'] for c,d in zip(before['cuts'],after['cuts'])],[False,False,True])
        link=self.root/'alias.mp4'
        link.symlink_to(self.video)
        with self.assertRaises(ValueError):av.build_report(self.root,link)

    def test_pilot_requires_unique_verified_take_range(self):
        movie=self.video.with_name('pilot.mp4')
        movie.write_bytes(b'inert pilot')
        def pilot():return av.build_report(self.root,movie)
        with self.assertRaisesRegex(ValueError,'唯一'):pilot()
        self.workflow['cuts']=[dict(kind='pilot',file='outputs/pilot.mp4',sha256=av.sha(movie),
                                    shots=['B','C'],takes=['take-B','take-C'])]
        self.write()
        self.assertEqual([c['shot'] for c in pilot()['clips']],['B','C'])
        other=self.video.with_name('preview-b.json')
        other.write_text(self.video.with_suffix('.json').read_text())
        with self.assertRaisesRegex(ValueError,'唯一'):pilot()
        movie.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'唯一'):pilot()

    def test_local_probe_cache_and_wrong_movie(self):
        probe=dict(locale='zh-CN',speech=dict(state='measured',words=[dict(word='是',start=.3,end=.7,confidence=.9)]),
                   faces=dict(state='unavailable'))
        with patch.object(av,'local_probe',return_value=probe) as run:
            self.review(locale='zh-CN')
            self.assertEqual(self.review()['clips'][0]['transcript'],'是')
            run.assert_called_once()
        with patch.object(av,'local_probe',return_value={'locale':'zh-CN','speech':{},'faces':{}}):
            self.review(locale='zh-CN')
        self.assertEqual(self.review()['clips'][0]['transcript'],'是')
        self.video.write_bytes(b'changed')
        self.assertNotIn('transcript',self.review()['clips'][0])
        with self.assertRaisesRegex(ValueError,'摘要'):av.build_report(self.root,self.video,measurements=probe)

    def test_segment_preflight_preserves_complete_native_lines(self):
        scope={'required_beats':['B001'],'start':2,'end':3}
        shot=dict(id='S1',beat_refs=['B001'],seconds=2,edit={'in':1,'out':2})
        for a,b in [(0,1),(2,2.2)]:
            with self.assertRaisesRegex(Conflict,'计划对白完全'):
                check_segment([dict(shot,dialogue=[dict(at=a,until=b)])],scope)
        check_segment([dict(shot,dialogue=[dict(at=0,until=.8)])],scope,native=False)
        for a,b in [(.91,1.5),(1.4,2.1)]:
            with self.assertRaisesRegex(Conflict,'截断了原声对白'):
                check_segment([dict(shot,dialogue=[dict(at=a,until=b),{'text':'未计时'}])],scope)
        check_segment([dict(shot,dialogue=[dict(at=1,until=2),{'text':'未计时'}])],scope)

    def test_trial_is_bound_to_the_cut_and_cannot_silently_skip_a_line(self):
        before=self.review()
        def trial(**kwargs):
            return av.trial_plan(self.root,before,dict(video_sha256=av.sha(self.video),**kwargs))
        with self.assertRaisesRegex(ValueError,'摘要'):av.trial_plan(self.root,before,{'video_sha256':'stale'})
        with self.assertRaisesRegex(ValueError,'对白'):trial(decisions=[dict(start=.1,end=.4)])
        with self.assertRaisesRegex(ValueError,'取景'):trial(reframes=[dict(start=0,end=1,x=.55,y=.1,size=.6)])
        before['clips'][0]['speech_segments']=[dict(start=.06,end=.19)]
        with self.assertRaisesRegex(ValueError,'语音'):trial(decisions=[dict(start=.05,end=.12)])
        self.assertIn('decisions',trial(decisions=[dict(start=.85,end=.99)]))
        self.assertNotIn('decisions',before)

    def test_trial_only_compares_an_existing_verified_take_of_the_same_shot(self):
        other=self.root/'other.mp4'
        other.write_text('inert candidate')
        self.takes.append(dict(id='other',shot_id='B',file='other.mp4',sha256=av.sha(other)))
        self.write()
        report=self.review()
        def compare(shot):
            return av.trial_plan(self.root,report,dict(video_sha256=av.sha(self.video),
                alternatives=[dict(shot=shot,take='other',start=0,end=.75)]))
        self.assertEqual(compare('B')['alternatives'][0]['path'],str(other))
        with self.assertRaisesRegex(ValueError,'当前镜头'):compare('A')
        other.write_text('changed')
        with self.assertRaisesRegex(ValueError,'不符'):compare('B')
