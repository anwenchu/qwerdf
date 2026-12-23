"""Pure checks of local audiovisual evidence. No media or service required."""
import unittest
from copy import deepcopy

from video_flow.av_evidence import apply_evidence


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        line={'speaker':'C1','text':'雨停了。','delivery':'on_screen','start':8.4,'end':9.6}
        self.clip={'shot':'S1','start':8,'end':10,'source_in':3,'placeholder':False,
                   'signature':'clip-A','dialogue':[line],'issues':[]}
        self.next={'shot':'S2','start':10,'end':12,'source_in':0,'placeholder':False,
                   'signature':'clip-B','dialogue':[],'issues':[]}
        self.cut={'from_shot':'S1','to_shot':'S2','time':10,'seek':9,'end':11,
                  'placeholder':False,'signature':'cut-AB','issues':[]}
        self.report={'clips':[self.clip,self.next],'cuts':[self.cut],'other':{'value':[1]}}
        self.read={'shot':'S1','signature':'clip-A','audio':[0,2],'sound':'雨声逐渐淡出，女声清楚',
                   'frames':[[0,'低头看杯'],[.5,'抬眼张嘴'],[1,'抬杯说话'],[1.5,'杯抵胸前'],[1.96,'闭嘴转头']],
                   'lines':[{'speaker':'C1','heard':'雨停了！','start':.42,'end':1.58,
                             'delivery':'on_screen','mouth':'说到停时下颌打开','reaction':'杯子抬到胸前停住'}],
                   'rhythm':'说完后留了半拍看窗外','issues':[]}
        self.join={'from_shot':'S1','to_shot':'S2','signature':'cut-AB','audio':[-1,1],
                   'frames':[[-1,'抬杯说话'],[-.5,'杯抵胸前'],[-.04,'转头向右'],[.04,'向右转头'],
                             [.5,'看向门口'],[.96,'视线落到来人身上']],
                   'motion':'转头动作由左向右延续','props':'杯子始终在右手胸前','eyeline':'视线先向画右再落在门口',
                   'space_time':'同个店面，门口光线与方向相符','sound_bridge':'雨声从切前延续至切后',
                   'rhythm':'转头动作中间切换到侧面机位','issues':[]}
        self.evidence={'clips':[self.read,{**deepcopy(self.read),'shot':'S2','signature':'clip-B','lines':[]}],
                       'cuts':[self.join]}

    def result(self):
        return apply_evidence(self.report,self.evidence)

    def test_complete_report_is_independent_and_repeatable(self):
        before=deepcopy((self.report,self.evidence))
        out=self.result()
        self.assertEqual((self.report,self.evidence),before)
        self.assertTrue(all(item['status']=='inspected' for item in out['clips']+out['cuts']))
        self.assertEqual(self.result(),apply_evidence(out,self.evidence))
        out['other']['value'].append(2)
        self.assertEqual(self.report['other']['value'],[1])

    def test_signed_issues_only_and_absolute_placement_after_reedit(self):
        self.read.clear()
        self.read.update(shot='S1',signature='clip-A',issues=[{'level':'blocker','message':'台词漏字','time':.5}])
        self.join['issues']=[{'level':'warning','message':'切前爆音','time':-.32}]
        for delta in (0,6.25):
            report=deepcopy(self.report)
            for clip in report['clips']:
                for key in ('start','end'):clip[key]+=delta
                for line in clip['dialogue']:
                    for key in ('start','end'):line[key]+=delta
            for key in ('time','seek','end'):report['cuts'][0][key]+=delta
            out=apply_evidence(report,self.evidence)
            self.assertEqual(out['clips'][0]['status'],'failed')
            self.assertEqual(out['clips'][0]['issues'][0]['time'],8.5+delta)
            self.assertEqual(out['cuts'][0]['status'],'inspected')
            self.assertAlmostEqual(out['cuts'][0]['issues'][0]['time'],9.68+delta)

    def test_changed_signature_invalidates_only_local_matches(self):
        self.read['issues']=[{'message':'旧版黑帧','level':'blocker','time':1}]
        self.clip['signature']='clip-new'
        self.cut['signature']='cut-new'
        out=self.result()
        self.assertEqual([item['status'] for item in out['clips']+out['cuts']],['uninspected','inspected','uninspected'])
        self.assertNotIn('旧版黑帧',str(out))
        self.assertEqual(out['clips'][0]['issues'][0]['code'],'evidence_stale')

    def test_id_and_signature_both_required_and_ambiguous_reports_do_not_merge(self):
        self.read['shot']='S2'
        self.join.update(from_shot='S2',to_shot='S1')
        self.assertEqual(self.result()['clips'][0]['status'],'uninspected')
        self.assertEqual(self.result()['cuts'][0]['status'],'uninspected')
        self.evidence['clips'].append(deepcopy(self.evidence['clips'][1]))
        self.assertEqual(self.result()['clips'][1]['status'],'partial')

    def test_claims_and_placeholders_cannot_establish_inspection(self):
        self.evidence['clips']=[{'shot':'S1','signature':'clip-A','pass':True,'status':'inspected',
                                 'sound':'通过','rhythm':'已核实','observations':'声画无异常'}]
        self.cut['placeholder']=True
        out=self.result()
        self.assertTrue(all(item['status']=='uninspected' for item in out['clips']+out['cuts']))
        self.assertEqual(apply_evidence(self.report,None)['clips'][0]['status'],'uninspected')

    def test_subset_is_partial_and_existing_blocker_cannot_be_overridden(self):
        self.read['audio']=[0,1.95]
        self.next['issues']=[{'code':'corrupt','level':'blocker','time':10,'message':'视频损坏'}]
        self.join['audio']=[0,1]
        out=self.result()
        self.assertEqual([item['status'] for item in out['clips']+out['cuts']],['partial','failed','partial'])
        self.assertEqual(out['clips'][1]['issues'],self.next['issues'])

    def test_sparse_repeated_out_of_bounds_or_missing_cut_side_frames(self):
        for rows in ([[0,'抬眼看窗'],[.5,'向左转头'],[1.95,'看向门口']],
                     [[i*.5,'整段通过'] for i in range(5)],
                     [[0,'睁开眼睛'],[0,'重复样本'],[1.95,'闭上眼睛']],
                     [[0,'睁开眼睛'],[float('nan'),'非法时码']]):
            self.read['frames']=rows
            with self.subTest(rows=rows):
                self.assertEqual(self.result()['clips'][0]['status'],'partial')
        self.join['frames']=[[-1,'手持杯子'],[-.5,'手抬高了'],[-.25,'杯到胸前'],[.25,'开始放低'],[.5,'手放下了'],[1,'放在桌上']]
        self.assertEqual(self.result()['cuts'][0]['status'],'partial')

    def test_short_dialogue_needs_visible_mouth_samples_and_reaction(self):
        line=self.read['lines'][0]
        line['end']=.8
        self.assertEqual(self.result()['clips'][0]['status'],'partial')
        line['end']=1.58
        del line['mouth']
        self.assertEqual(self.result()['clips'][0]['status'],'partial')
        self.clip['dialogue'][0]['delivery']=line['delivery']='offscreen_in_scene'
        self.assertEqual(self.result()['clips'][0]['status'],'inspected')
        del line['reaction']
        self.assertEqual(self.result()['clips'][0]['status'],'partial')

    def test_changed_words_speaker_or_delivery_have_precise_findings(self):
        line=self.read['lines'][0]
        for field,new,code in [('heard','雨没停','dialogue'),('speaker','C2','speaker'),('delivery','offscreen_in_scene','delivery')]:
            old=line[field]
            line[field]=new
            clip=self.result()['clips'][0]
            self.assertEqual(clip['status'],'failed')
            self.assertEqual(clip['issues'][0]['code'],'evidence_'+code)
            self.assertAlmostEqual(clip['issues'][0]['time'],8.42)
            line[field]=old
        self.clip['dialogue'][0]['text']='£1.50'
        line['heard']='£150'
        self.assertEqual(self.result()['clips'][0]['status'],'failed')

    def test_each_required_cut_observation_is_checked(self):
        for key in ('motion','props','eyeline','space_time','rhythm','sound_bridge'):
            original=self.join[key]
            self.join[key]='正常'
            with self.subTest(key=key):
                self.assertEqual(self.result()['cuts'][0]['status'],'partial')
            self.join[key]=original

    def test_uncertainty_and_generic_caption_are_not_evidence_of_a_mismatch_or_match(self):
        self.read['lines'][0].update(heard='[inaudible]',speaker='不确定')
        self.join['motion']='动作正常'
        out=self.result()
        self.assertEqual(out['clips'][0]['status'],'partial')
        self.assertEqual(out['cuts'][0]['status'],'partial')

    def test_bad_input_cannot_create_an_inspection_or_hide_reported_failure(self):
        for invalid in (None,{},[True,2],[0,10**500],[0,float('nan')],[0,float('inf')]):
            self.read['audio']=invalid
            self.assertEqual(self.result()['clips'][0]['status'],'partial')
        self.read['issues']=[{'level':'blocker','message':'说错台词','time':100}]
        out=self.result()
        self.assertEqual(out['clips'][0]['status'],'failed')
        self.assertEqual(out['clips'][0]['issues'][0]['time'],8)
        self.assertIn('未定位具体时码',out['clips'][0]['issues'][0]['message'])


if __name__=='__main__':
    unittest.main()
