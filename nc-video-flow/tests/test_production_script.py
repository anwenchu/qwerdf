"""Offline author text → production script → real engine. No media or vendor calls."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow import context_write, creative_write, storyboard_write
from video_flow.engine import ENGINE, prepare, python_binary
from video_flow.production_script import compile_script, describe, restore_source, verify
from video_flow.scoped_preflight import check_segment, validate
from video_flow.store import Conflict, Store


def sha(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


class ProductionScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.project = self.store.create('离线制作稿',10,'9:16',1)
        self.pid = self.project['id']
        self.path = Path(self.project['path'])
        self.scripts = ENGINE/'skills/nc-drama/scripts'
        sys.path.insert(0,str(self.scripts))
        self.addCleanup(sys.path.remove,str(self.scripts))

    def confirm(self, source):
        self.source = source
        self.version = self.store.save_draft(self.pid,source)
        self.store.confirm_script(self.pid,self.version,'confirm')
        self.root = prepare(self.store.get(self.pid))
        return describe(self.store,self.pid,self.version)

    def segment(self, position, start, end, excerpt, offset=None, shared=None):
        sid=self.store.add_segment(self.pid,{'position':position,'title':'第'+str(position)+'段','start':start,'end':end})
        if excerpt:
            self.store.set_segment_script(self.pid,sid,excerpt,1,self.version,offset,shared)
        return sid

    def test_read_returns_verified_source_and_ranges_without_loading_the_board(self):
        source='门口☕️，店员：“再见。”\r\n\r\n客人：“再见。”'
        self.version=self.store.save_draft(self.pid,source)
        self.store.confirm_script(self.pid,self.version,'confirm')
        root=self.path/'production'
        root.mkdir()
        text,marker=compile_script(source,self.version)
        (root/'script.md').write_bytes(text.encode())
        (root/'.flow-script.json').write_text(json.dumps(marker))
        with patch.object(self.store,'get',side_effect=AssertionError('must not load full status')):
            result=describe(self.store,self.pid,self.version)
        self.assertEqual(result['source'],source)
        self.assertEqual(result['source_sha256'],hashlib.sha256(source.encode()).hexdigest())
        self.assertEqual(result['sha256'],sha(root/'script.md'))
        self.assertTrue(result['manifest_error'])
        for i,beat in enumerate(result['beats']):
            excerpt=result['source'][beat['start']:beat['end']].strip()
            self.segment(i+1,i*5,i*5+5,excerpt,beat['start'])
        plan=describe(self.store,self.pid,self.version)
        self.assertEqual(plan['manifest_error'],'')
        self.assertEqual([plan['source'][s['source_start']:s['source_end']] for s in plan['manifest']],
                         source.split('\r\n\r\n'))
        with self.assertRaises(Conflict):
            describe(self.store,self.pid,'other-version')
        (root/'script.md').write_text('与确认稿不同')
        with self.assertRaises(Conflict):
            describe(self.store,self.pid,self.version)

    def test_unnumbered_dialogue_reaches_real_ten_second_engine_checks(self):
        from quality import prompt_block
        text = '雨夜，店员把最后一杯咖啡推给门外的客人。\n店员：“拿着吧，算我的。”'
        mapping = self.confirm(text)
        self.assertEqual(mapping['required_beats'],['B001'])
        self.assertNotEqual(mapping['source_sha256'],mapping['sha256'])
        self.assertEqual(restore_source((self.root/'script.md').read_text(),mapping),text)
        self.assertEqual(self.store.get(self.pid)['scripts'][0]['content'],text)
        self.assertEqual(prepare(self.store.get(self.pid)),self.root)
        self.assertEqual(mapping,describe(self.store,self.pid,self.version))
        cast=[{'id':'C001','name':'店员','voice':'轻声短句'}]
        context_write.apply(self.store,self.pid,self.version,sha(self.root/'project.json'),
                            {'characters':cast,'style':'雨夜咖啡馆写实风格'},'隔离人物设置','cast')
        project=json.loads((self.root/'project.json').read_text())
        character={**cast[0],'want':'留住客人','fear':'客人挨冻','contradiction':'自己也没钱',
                   'relationship':'街坊','speech_pattern':'短句'}
        story={'audience':'短剧观众','language':'普通话','viewing_promise':'最后一杯给谁',
               'expectation':'要打烊了，客人白来一趟','effect':'暖心，没钱也能喝到热咖啡',
               'arc':dict(hook='B001',turn='B001',payoff='B001'),'premise':'深夜关店',
               'opening_hook':'只剩一杯','escalation':'客人没钱','climax':'店员送出','payoff':'客人接过','emotional_arc':'犹豫到释然'}
        beat={'id':'B001','scene':'咖啡馆','objective':'送咖啡','opposition':'打烊了','action':'推杯',
              'turn':'店员自己付钱','consequence':'客人伸手接过'}
        creative={'version':1,'script_sha256':mapping['sha256'],'story':story,'characters':[character],'beats':[beat]}
        creative_write.apply(self.store,self.pid,self.version,'missing',creative,'核对角色与转折','creative')
        sid=self.segment(1,0,10,text,0)
        self.store.add_shot(self.pid,sid,{'position':1,'engine_id':'S001','title':'递出咖啡'})
        shot={'seconds':10,'edit':{'in':0,'out':10},'beat_refs':['B001'],'purpose':'揭示善意','visual':'雨夜店门',
              'action':'递出咖啡','camera':'中近景','start_state':'杯在柜台','end_state':'交给客人','characters':['C001'],
              'dialogue':[{'speaker':'C001','text':'拿着吧，算我的。','delivery':'on_screen','at':2,'until':5,
                           'addressee':'门外客人','intent':'安慰','delivery_notes':'温柔','listener_reaction':'接过杯子'}],
              'performance':[{'character':'C001','intent':'请客','subtext':'我也曾挨饿','emotion_from':'犹豫',
                              'emotion_to':'释然','trigger':'看到客人发抖','behavior':'把咖啡推向客人'}],
              'cinema':{'scene':'雨夜门口','dramatic_change':'递出最后一杯','staging':'柜台内外','focus':'柜台',
                        'reveal':dict(hook='咖啡',turn='推向客人',payoff='算我的'),'camera_motivation':'看清递杯',
                        'cut_motivation':'接过后结束','reaction_time':'停顿一秒','screen_treatment':'无屏幕'},
              'sound':{'ambience':'雨声','foreground':'人声','music':'无','silence':'开场停顿','bridge':'雨声延续'},
              'execution':{'risk':'low','strategy':'固定机位','fallback':'缩短递杯动作','capability_evidence':'单机位单人台词',
                           'cues':[{'at':0.5,'until':2,'cue':'把咖啡推向客人'}]}}
        shot['prompt']='店员在柜台把咖啡推向客人，轻声说“拿着吧，算我的。”\n'+prompt_block(project,shot)
        storyboard_write.apply(self.store,self.pid,sid,1,self.version,sha(self.root/'shots.json'),
                               {'S001':shot},'一镜完整递杯','board',
                               metadata={'required_beats':['B001'],'script_sha256':mapping['sha256']})
        for script,args in [('quality.py',['--stage','script']),('quality.py',['--stage','director']),('check.py',[])]:
            result=subprocess.run([python_binary(),'-B',str(self.scripts/script),'validate',str(self.root),*args],
                                  cwd=self.root,capture_output=True,text=True,timeout=15,
                                  env={k:v for k,v in os.environ.items() if not any(w in k for w in ('KEY','TOKEN','WEBHOOK'))})
            self.assertEqual(result.returncode,0,result.stderr)
        with self.store.connect(self.path) as db:
            self.store.require_automatic_storyboard_inputs(db,self.path,db.execute('SELECT * FROM project').fetchone(),
                                                          db.execute('SELECT * FROM segments').fetchone())
        plan=describe(self.store,self.pid,self.version)
        validate(self.root,project,json.loads((self.root/'shots.json').read_text()),['S001'],plan['manifest'][0])
        self.assertEqual(json.loads((self.root/'tasks.json').read_text())['takes'],[])
        self.assertFalse(self.store.get(self.pid)['assets'])

    def test_cut_inside_chinese_line_preserves_emoji_and_text(self):
        text='雨夜☕️，店员关门。来客敲窗。'
        self.confirm(text)
        start=text.index('来客')
        mapping=describe(self.store,self.pid,self.version,[0,start],'cut')
        self.assertEqual(mapping['required_beats'],['B001','B002'])
        self.assertEqual(restore_source((self.root/'script.md').read_text(),mapping),text)
        prepare(self.store.get(self.pid))
        self.assertEqual(mapping,describe(self.store,self.pid,self.version,[0,start],'cut'))
        with self.assertRaises(Conflict):describe(self.store,self.pid,self.version,[0,start-1],'cut')
        with self.assertRaises(Conflict):describe(self.store,self.pid,self.version,[0,start-1],'cut2')
        self.segment(1,0,5,text[:start],0)
        self.segment(2,5,10,text[start:],start)
        plan=describe(self.store,self.pid,self.version)
        self.assertEqual([s['required_beats'] for s in plan['manifest']],[['B001'],['B002']])
        self.assertEqual(plan['manifest'][0]['next'],plan['manifest'][1]['id'])
        self.assertEqual(plan['manifest'][1]['previous'],plan['manifest'][0]['id'])
        for refs in (['B001','B001'],['B002','B001']):
            for idx,scope in enumerate(plan['manifest']):
                if refs[idx]!=scope['required_beats'][0]:
                    with self.assertRaisesRegex(Conflict,'漏拍'):
                        check_segment([{'seconds':5,'beat_refs':[refs[idx]]}],scope)
        with self.assertRaisesRegex(Conflict,'时间窗'):
            check_segment([{'seconds':1,'beat_refs':['B001']}],plan['manifest'][0])

    def test_ranges_do_not_accept_overlaps_holes_or_ambiguous_occurrences(self):
        self.confirm('相同。\n\n相同。')
        first=self.segment(1,0,5,None)
        with self.assertRaisesRegex(ValueError,'多次'):
            self.store.set_segment_script(self.pid,first,'相同。',1,self.version)
        self.store.set_segment_script(self.pid,first,'相同。',1,self.version,0)
        second=self.segment(2,5,10,'相同。',0)
        self.assertIn('重复',describe(self.store,self.pid,self.version)['manifest_error'])
        self.store.set_segment_script(self.pid,second,'相同。',1,self.version,5)
        self.assertEqual(describe(self.store,self.pid,self.version)['manifest_error'],'')
        self.store.set_segment_script(self.pid,second,'相同',1,self.version,5)
        self.assertIn('未完整覆盖',describe(self.store,self.pid,self.version)['manifest_error'])

    def test_shared_beat_requires_explicit_flag_and_complete_part_numbers(self):
        self.confirm('B001 店员推杯。客人接过。')
        self.segment(1,0,4,'B001 店员推杯。')
        second=self.segment(2,4,10,'客人接过。')
        self.assertIn('跨段',describe(self.store,self.pid,self.version)['manifest_error'])
        self.store.set_segment_script(self.pid,second,'客人接过。',1,self.version,shared_beat='B001')
        plan=describe(self.store,self.pid,self.version)
        self.assertEqual(len(plan['manifest']),2)
        for i,scope in enumerate(plan['manifest'],1):
            shot={'seconds':scope['end']-scope['start'],'beat_refs':['B001']}
            with self.assertRaisesRegex(Conflict,'beat_part'):check_segment([shot],scope)
            check_segment([{**shot,'beat_part':{'index':i,'count':2}}],scope)
        scope={'start':0,'end':10,'required_beats':['B001']}
        check_segment([{'seconds':5,'beat_refs':['B001'],'beat_part':{'index':i,'count':2}} for i in (1,2)],scope)

    def test_changed_map_fails_closed_and_interrupted_pair_recovers(self):
        self.confirm('店员关门。')
        marker=self.root/'.flow-script.json'
        original=json.loads(marker.read_text())
        wrong={**original,'source_sha256':'0'*64}
        marker.write_text(json.dumps(wrong))
        with self.store.connect(self.path) as db, self.assertRaisesRegex(Conflict,'位置映射'):
            verify(db,self.root,self.version)
        marker.write_text(json.dumps(original))
        new=self.store.save_draft(self.pid,'店员打开门。')
        self.store.confirm_script(self.pid,new,'next')
        from video_flow.engine import write_atomic
        def interrupt(file,text):
            if file==marker:raise OSError('中断')
            write_atomic(file,text)
        with patch('video_flow.engine.write_atomic',side_effect=interrupt), self.assertRaises(OSError):
            prepare(self.store.get(self.pid))
        prepare(self.store.get(self.pid))
        self.assertFalse((self.root/'.flow-script.pending.json').exists())
        self.assertEqual(describe(self.store,self.pid,new)['source_sha256'],hashlib.sha256('店员打开门。'.encode()).hexdigest())

    def test_existing_markers_and_invalid_partitions(self):
        raw='片名\r\nB008 甲\r\nB051 乙\r\n'
        text,mapping=compile_script(raw,'v')
        self.assertEqual(text,raw)
        self.assertEqual(mapping['required_beats'],['B008','B051'])
        self.assertEqual(restore_source(text,mapping),raw)
        for starts in ([1],[0,0],[0,True],[0,3],[0,-1],[]):
            with self.assertRaises(ValueError):compile_script('咖啡。','v',starts)


if __name__=='__main__':
    unittest.main()
