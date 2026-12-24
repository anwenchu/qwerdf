"""Run the paper, art, storyboard and music handoffs in disposable projects."""
import json
import unittest

import test_api_seconds
import test_context_write
import test_scene_director
from video_flow import art_definitions, art_plan, paper_cut, scene_direction, work_context


class Studio(unittest.TestCase):
    def test_paper_cast_by_view_then_automatic_framing(self):
        f=test_api_seconds.ApiSecondsTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        pid,v,root,plan=f.project(dynamic=True)
        group=plan['segments'][0]
        setup=dict(location='L01',framing='贴近柜台，眼高近景',cast={'C01':'face','C02':'body'})
        for s in group['shots']:
            s.update(setup=setup,visual='右眼露在书沿上',camera='先等一拍再横移')
        group['shots'][0]['setup']=dict(setup,space='右侧钟表，靠窗留出过道')
        sid=paper_cut.apply(f.store,pid,v,plan)['segments'][0]['id']
        f.handoff(pid,v)
        cfg=root/'project.json'
        config=json.loads(cfg.read_text())
        config['characters']=[dict(id='C0'+str(i),description='自然发际线') for i in range(1,4)]
        cfg.write_text(json.dumps(config))
        context=work_context.read(f.store,pid,sid)
        row=context['take_list'][sid][0]
        self.assertEqual(row['setup']['framing'],setup['framing'])
        definitions=context['reference_plan']['definitions']
        self.assertEqual([a['id'] for a in definitions],['C01','C01_FACE','C02','L01'])
        self.assertEqual(definitions[-1]['prompt'],'右侧钟表，靠窗留出过道')
        self.assertEqual(definitions[1]['references'],['C01'])
        self.assertEqual(definitions[1]['kind'],'portrait')
        art_definitions.apply(f.store,pid,v,test_scene_director.sha(root/'assets.json'),definitions,'按机位定妆','studio')
        self.assertEqual(art_plan._plan(root,'C01','reference')['ratio'],'2:3')
        changes=dict(S=dict(execution=dict(cues=[]),cinema=dict(focus='右眼')))
        shot=scene_direction.apply_direction(root,[dict(id='S')],changes,dict(S=row))['S']
        self.assertEqual(shot['characters'],['C01','C02'])
        self.assertIn('贴近柜台',shot['frame_prompt'])
        self.assertNotIn('横移',shot['frame_prompt'])
        self.assertIn('横移',shot['prompt'])
        (root/'shots.json').write_text(json.dumps(dict(shots=[dict(shot,id='S')])))
        frame=dict(kind='frame',id='F_S',prompt='@director',references=[])
        result=scene_direction.resolve_frames(root,[frame])[0]
        self.assertEqual(result['references'],['L01','C01','C02'])
        self.assertEqual(result['prompt'],shot['frame_prompt'])

    def test_fixed_shots_keep_manual_edits_and_share_paper_setup(self):
        f=test_api_seconds.ApiSecondsTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        pid,v,root,plan=f.project()
        for s in plan['segments'][0]['shots']:
            s.update(setup=dict(framing='从门孔俯看，广角',cast={}), visual='走廊尽头无人',camera='固定')
        sid=paper_cut.apply(f.store,pid,v,plan)['segments'][0]['id']
        f.handoff(pid,v)
        f.store.add_shots(pid,sid,dict(version=1,script_id=v,shots=[
            dict(position=i,title=k,engine_id=k) for i,k in enumerate(['A','B'],1)]))
        board=root/'shots.json'
        changes={k:dict(seconds=10,beat_refs=['B00'+str(i)],execution=dict(cues=[]),edit={'in':1,'out':end})
                 for i,(k,end) in enumerate([('A',5.5),('B',3)],1)}
        from video_flow import storyboard_write
        storyboard_write.apply(f.store,pid,sid,1,v,test_scene_director.sha(board),changes,'固定时长','fixed')
        a,b=json.loads(board.read_text())['shots']
        self.assertIn('从门孔俯看',b['frame_prompt'])
        self.assertEqual(a['edit'],changes['A']['edit'])

    def test_face_fallback_no_offscreen_or_wrong_identity(self):
        setup=dict(location='L',cast={'A':'face'})
        library=[dict(id=i,kind='character') for i in ['A','B']]
        library.extend([dict(id='L',kind='location'),dict(id='P',kind='prop')])
        face=dict(id='A_FACE',kind='portrait',references=['A'],selected='ok',candidates=[dict(id='ok',status='approved')])
        library.append(face)
        shot=dict(setup=setup,characters=['A'])
        def refs():
            return scene_direction.frame_references(shot,['A','B','P'],library)
        self.assertEqual(refs(),['L','A_FACE','P'])
        face['references']=['B']
        self.assertEqual(refs(),['L','A','P'])
        shot['characters']=[]
        self.assertEqual(refs(),['L','P'])

    def test_accepted_closeup_does_not_replace_main_identity(self):
        import test_art_reference
        from video_flow import art_reference
        f=test_art_reference.ReferenceTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        file=f.root/'assets.json'
        frame=dict(id='F_S',kind='frame',references=['C001_FACE'],prompt='贴近眼睛')
        portrait=dict(id='C001_FACE',kind='portrait',references=['C001'],prompt='近脸')
        args=(f.store,f.pid,f.script)
        art_definitions.apply(*args,f.hash(file),[portrait,frame],'同一演员近脸','define')
        for aid in ('C001','C001_FACE'):
            plan=art_reference.create_plan(*args,aid,'plan'+aid)
            self.assertEqual(plan['ratio'],'2:3')
            f.run_art('import',f.root,aid,f.source,'--fingerprint',plan['fingerprint'],'--flow-plan-id',plan['id'])
            row=next(i for i in json.loads(file.read_text())['items'] if i['id']==aid)
            cid=row['candidates'][0]['id']
            art_reference.select_candidate(*args,aid,plan['id'],cid,f.hash(file),'仅测试流程','pick'+aid)
            art_reference.accept(*args,aid,plan['id'],f.hash(f.config),'accept'+aid)
            if aid=='C001':
                main=f.config.read_bytes()
        self.assertEqual(main,f.config.read_bytes())
        final=art_plan._plan(f.root,'F_S')
        self.assertEqual(final['references'][0]['candidate_id'],cid)
        self.assertIn('图1 C001_FACE 艾米的近脸',final['prompt'])

    def test_director_music_expands_locally_and_keeps_review(self):
        f=test_context_write.ContextWriteTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        changes=f.music_case()
        original=changes['bgm']['cues']
        cue=dict(at=1,duration=1)
        board=f.root/'shots.json'
        board.write_text(json.dumps(dict(shots=[dict(id='A',seconds=5,sound=dict(music_cue=cue))])))
        changes['bgm']['cues']='@director'
        first=f.context(changes=changes)
        self.assertEqual(first,f.context(changes=changes))
        self.assertEqual(json.loads(f.config.read_text())['bgm']['cues'],original)
        self.assertEqual(changes['bgm']['cues'],'@director')
        f.check_music()


if __name__ == '__main__':
    unittest.main()
