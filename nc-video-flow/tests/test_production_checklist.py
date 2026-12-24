"""Use the real CLI parser but never start a worker, a service, or an engine."""
import argparse
from contextlib import redirect_stdout
from io import StringIO
import re
import unittest
from unittest.mock import patch

from video_flow import cli, production_prompt, worker


class ChecklistTests(unittest.TestCase):
    def setUp(self):
        self.project = dict(id='p', path='/local/test', segments=[])
        self.job = dict(id='job', script_id='current')
        self.segment = dict(id='s' + '1'*32, version=7, script_id='prior', stage='分镜', position=1)

    def build(self):
        return production_prompt.build(self.project, self.job, '/local/production', '/local/engine')

    def parse(self, line):
        """Stop immediately after parsing, before reading files or contacting the service."""
        argv = ['cli', '--port', '18765', '--project-dir', '/local/test'] + line.split()
        parse = argparse.ArgumentParser.parse_args
        captured = []

        class Parsed(Exception):
            pass

        def capture(parser):
            captured.append(parse(parser))
            raise Parsed()

        with patch('sys.argv', argv), patch.object(argparse.ArgumentParser, 'parse_args', capture), self.assertRaises(Parsed):
            cli.main()
        return captured[0]

    def test_commands_in_checklists_bind_current_script_and_retained_segment(self):
        initial = self.build()
        self.project['segments'] = [self.segment]
        director = self.build()
        commands = {}
        for template in re.findall(r'`([^`\n]+)`', initial + '\n' + director):
            if not re.match(r'^(production-script|segment|segment-script|shots|storyboard|production-plan|engine-review|review|advance|<命令>) p ',template):
                continue
            for command in (['creative', 'creative-settings'] if template.startswith('<命令>') else ['']):
                example = template.replace('<命令>', command).replace('<结论>', 'uninspected')
                example = example.replace('<段落剧本ID>', 'prior').replace('<段落版本>', '7')
                with self.subTest(example=example):
                    args = self.parse(re.sub('<[^>]*>', '1', example))
                    commands[args.command] = args
                    if args.command in ('shots','storyboard','review','advance'):
                        self.assertEqual((args.segment,args.version), (self.segment['id'],7))
                    if args.command in ('review','advance'):
                        self.assertEqual(args.job_id,'job')
                    if args.command != 'advance':
                        scoped = args.command in ('segment-script','shots','storyboard','review')
                        self.assertEqual(args.script_id, 'prior' if scoped else 'current')
        self.assertEqual(set(commands), {'production-script','segment','segment-script','creative','creative-settings',
                                        'shots','storyboard','production-plan','engine-review','review','advance'})
        self.assertEqual(commands['advance'].stage, '首帧')
        self.assertIn('segment_scripts.get(', director)
        self.assertLess(director.index('production-plan p '), director.index('engine-review p '))
        self.assertLess(initial.index('一次核对'),initial.index('`<命令>'))
        self.assertIn('beat_part',director)
        self.assertIn('at/until',director)
        self.assertIn('handoffs',director)
        self.assertIn('关键选择或新信息', initial)
        self.assertIn('audit-prompts',director)
        self.assertIn('shots[].prompt',director)
        self.assertIn('持物手',director)
        self.assertIn('只复核有改动的接点',director)
        for text in (initial, director):
            self.assertNotIn('两轮',text)
            for rule in ('本轮操作清单','暂停','source_conflict','不得把文本通过冒充素材通过','禁止自动重拍','必须等待用户二次确认'):
                self.assertIn(rule,text)
            self.assertNotIn('art-ref-plan',text)

    def test_impact_keeps_comparison_and_no_new_approval(self):
        self.project.update(segments=[self.segment],script_impact_pending=True)
        text=self.build()
        self.assertIn('script-impact p', text)
        self.assertIn('impact_fingerprint', text)
        self.assertIn('不重复创建段落', text)

    def test_per_clip_rules_survive_resume_and_direction(self):
        self.project.update(api_seconds=8, duration=0)
        initial = self.build()
        self.project.update(segments=[self.segment], duration=8, shots=[])
        resumed = self.build()
        self.assertIn('不重复建段', resumed)
        self.assertIn('--replace-version', resumed)
        self.assertIn('先做全片纸面分镜', initial)
        self.assertIn('paper-cut p', initial)
        self.assertNotIn('`segment p', initial)
        self.project['shots'] = [dict(id='h')]
        director = self.build()
        for text in (initial, resumed, director):
            self.assertIn('每次 API 生成 8 秒', text)
            self.assertNotIn('一段一镜一条视频', text)
            self.assertIn('任意原片都可选剪', text)
            self.assertIn('弹幕', text)
            self.assertIn('--api-seconds 8', text)
            self.assertNotIn('仅末条',text)
            self.assertNotIn('按目标时长试演', text)
        command = re.search(r'`(shots p [^`]+)`',director).group(1)
        args = self.parse(re.sub('<[^>]*>', '1', command))
        self.assertEqual((args.segment,args.version,args.script_id), (self.segment['id'],7,'prior'))
        self.assertIn('剪入时长之和', director)
        self.assertIn('全片目标时长', production_prompt.guide('p','剧本'))

    def test_offline_guide_for_per_clip_projects(self):
        for stage in production_prompt.STAGES:
            out = StringIO()
            with patch('sys.argv',['cli','guide','p','--stage',stage,'--api-seconds','10']), redirect_stdout(out):
                cli.main()
            self.assertIn('每次 API 生成 10 秒', out.getvalue())
            self.assertNotIn('仅末条',out.getvalue())

    def test_worker_reports_new_operation_without_dumping_arguments(self):
        cmd = 'cd app && python3 -m video_flow.cli --project-dir "/private/fixture x" shots p '+self.segment['id']+' private.json'
        text = worker.command_progress(cmd, [self.segment])
        self.assertIn('批量登记本段镜头（段落 01）',text)
        self.assertNotIn('private',text)
        event = dict(command=cmd.replace('python3 -m','python3 -B -m'), exit_code=0)
        self.assertEqual(worker._command_result(event,[self.segment]), '上一步已执行 · 批量登记本段镜头（段落 01）')
        failed = worker._command_result(dict(event,exit_code=2),[self.segment])
        self.assertIn('批量登记本段镜头（段落 01）失败',failed)
        self.assertNotIn('private', failed)
