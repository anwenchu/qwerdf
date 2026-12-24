"""Text-only CLI contract, exercised with a temporary fake executable."""
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from video_flow import discussion_writer as writer, engine


class DiscussionWriterTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.exe = Path(folder.name) / 'fake-codex'
        self.trace = Path(folder.name) / 'cli.json'
        self.spec = dict(name='试演', duration=60, aspect='9:16', api_seconds=10, path='private-location')
        self.messages = [dict(role='user', content='把开头改得更有趣', id='private-id')]
        for setting in (patch.dict(os.environ, VIDEO_FLOW_CODEX=str(self.exe), VIDEO_FLOW_SIMULATION='0',
                                   VIDEO_FLOW_PROJECT_PATH='private-location', VIDEO_FLOW_PORT='8765',
                                   XAI_API_KEY='secret-sentinel', OPENAI_API_KEY='secret-sentinel'),
                        patch.object(writer.codex_runtime, 'settings',
                                     return_value=dict(requested_model='fake', requested_effort='high'))):
            setting.start()
            self.addCleanup(setting.stop)

    def fake(self, result, *, extra=None, wait=False):
        events = [dict(type='thread.started'), dict(type='turn.started')]
        if extra:
            events.append(dict(type='item.started', item={'type': extra}))
        events.append(dict(type='item.completed', item=dict(type='agent_message', text=json.dumps(result))))
        events.append(dict(type='turn.completed'))
        self.exe.write_text("""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
data = dict(command=sys.argv[1:], prompt=sys.stdin.read(), cwd=os.getcwd(),
            files=os.listdir(), schema=json.loads(Path('response.json').read_text()),
            unsafe=[k for k in os.environ if k.endswith('API_KEY') or k.startswith('VIDEO_FLOW_')])
Path(%r).write_text(json.dumps(data))
time.sleep(%s)
print(%r)
""" % (str(self.trace), 20 if wait else 0, '\n'.join(map(json.dumps, events))))
        self.exe.chmod(0o700)

    def test_existing_timeline_does_not_set_the_next_draft_length(self):
        prompt = writer._prompt(self.messages, '旧稿', self.spec)
        self.assertIn('每次 API 生成 10 秒', prompt)
        self.assertNotIn('"duration"', prompt)
        legacy = writer._prompt(self.messages, '旧稿', dict(self.spec, api_seconds=None))
        self.assertIn('"duration": 60', legacy)
        self.assertNotIn('每次 API', legacy)

    def test_current_writer_skill_is_inlined_without_exposing_the_engine(self):
        root = self.exe.parent / 'private-engine'
        skill = root / 'skills/nc-drama-script/SKILL.md'
        skill.parent.mkdir(parents=True)
        self.fake(dict(reply='收到。', draft=''))
        with patch.object(engine, 'ENGINE', root):
            for advice in ('试着把道歉说成借口。', '等她看向门口再问。'):
                skill.write_text('项目指令\n<!-- studio:writer -->\n' + advice +
                                 '\n<!-- /studio:writer -->\n制作命令', encoding='utf-8')
                writer.run_writer(self.messages, '旧稿', self.spec)
                trace = json.loads(self.trace.read_text())
                brief, data = trace['prompt'].rsplit('\n', 1)
                self.assertEqual(brief.count(advice), 1)
                for term in ('项目指令', '制作命令', 'studio:writer', 'private-engine', writer._FALLBACK):
                    self.assertNotIn(term, str(trace))
                self.assertIn('skip_host_skill_discovery', trace['command'])
                self.assertEqual(trace['files'], ['response.json'])
                self.assertIn('保真转写', brief)
                self.assertIn('禁止使用工具', brief)
                self.assertIn('第1章 章名', brief)
                self.assertEqual(json.loads(data)['draft'], '旧稿')

    def test_missing_old_or_incomplete_writer_skill_still_allows_discussion(self):
        root = self.exe.parent
        skill = root / 'skills/nc-drama-script/SKILL.md'
        skill.parent.mkdir(parents=True)
        with patch.object(engine, 'ENGINE', root):
            for content in (None, '旧引擎操作说明', '<!-- studio:writer -->旧引擎操作说明',
                            '<!-- studio:writer -->\n<!-- /studio:writer -->旧引擎操作说明'):
                if content is not None:
                    skill.write_text(content, encoding='utf-8')
                prompt = writer._prompt(self.messages, '旧稿', self.spec)
                self.assertIn(writer._FALLBACK, prompt)
                self.assertNotIn('旧引擎操作说明', prompt)

    def test_isolated_one_turn_returns_full_revision_with_no_production_access(self):
        answer = dict(reply='缩短开场。', draft='第1章 雨停\n\n她拿走了伞。')
        self.fake(answer)
        self.assertEqual(writer.run_writer(self.messages, '旧稿', self.spec), answer)
        trace = json.loads(self.trace.read_text())
        cmd = trace['command']
        self.assertEqual(cmd[0], 'exec')
        self.assertEqual(cmd[-2:], ['--json', '-'])
        self.assertEqual(trace['files'], ['response.json'])
        self.assertFalse(Path(trace['cwd']).exists())
        self.assertEqual(set(trace['schema']['required']), {'draft', 'reply'})
        self.assertFalse(trace['schema']['additionalProperties'])
        self.assertEqual(trace['unsafe'], [])
        self.assertNotIn('private-', str(trace))
        self.assertNotIn('把开头', str(cmd))
        self.assertIn('旧稿', trace['prompt'])
        self.assertIn('把开头', trace['prompt'])
        self.assertNotIn('--image', cmd)
        self.assertNotIn('--approve-for-me', cmd)
        self.assertEqual(cmd[cmd.index('--web-search')+1], 'disabled')
        for flag in ('--ephemeral', '--no-subagents', '--no-read-memories', '--ignore-rules',
                     '--ignore-user-config', 'features.shell_tool=false', 'approval_policy="never"',
                     'permissions.video-flow.network.enabled=false', 'project_doc_max_bytes=0'):
            self.assertIn(flag, cmd)
        filesystem = next(c for c in cmd if c.startswith('permissions.video-flow.filesystem='))
        self.assertEqual(filesystem, 'permissions.video-flow.filesystem={":minimal"="read",'+
                         json.dumps(trace['cwd'])+'="read"}')
        disabled = {cmd[i+1] for i, s in enumerate(cmd) if s == '--disable'}
        self.assertTrue({'image_generation', 'unified_exec', 'view_image', 'plugins', 'remote_plugin',
                         'browser_use', 'computer_use', 'apps', 'hooks', 'code_mode_host'} <= disabled)

    def test_keeps_whole_current_script_and_latest_message(self):
        draft = '甲' * 60_000
        history = [dict(role='user', content='旧' * 25_000), dict(role='assistant', content='截断的答复'),
                   dict(role='user', content='提问'), dict(role='assistant', content='建议'),
                   dict(role='user', content='新' * 30_000)]
        prompt = writer._prompt(history, draft, self.spec)
        self.assertNotIn('旧' * 25_000, prompt)
        self.assertNotIn('截断的答复', prompt)
        self.assertIn('提问', prompt)
        self.assertIn('建议', prompt)
        self.assertIn('新' * 30_000, prompt)
        self.assertIn(draft, prompt)
        self.fake(dict(reply='还有另一种写法。', draft='旧稿'))
        self.assertEqual(writer.run_writer(self.messages, '旧稿', self.spec)['draft'], '')

    def test_declines_invalid_tool_or_approval_output(self):
        for answer, tool in ((dict(reply='完成', draft='内容'), 'command_execution'),
                             (dict(reply='完成', draft='内容'), 'image_generation'),
                             (dict(reply='完成', draft='内容', confirm=True), None),
                             (dict(reply='', draft='内容'), None),
                             (dict(reply='完成', draft='过' * 60_001), None)):
            self.fake(answer, extra=tool)
            with self.assertRaises(ValueError):
                writer.run_writer(self.messages, '', self.spec)

    def test_startup_diagnostics_do_not_mask_tool_activity_or_real_turn_errors(self):
        def lines(*events):
            return '\n'.join(map(json.dumps,events))
        diagnostic=dict(type='item.completed',item=dict(type='error',message='CLI configuration'))
        start=dict(type='turn.started')
        good=dict(type='item.completed',item=dict(type='agent_message',text='{"reply":"ok","draft":""}'))
        end=dict(type='turn.completed')
        def decode(*items):
            stream=writer._turn_events(lines(*items))
            return writer.screening._answer(writer.subprocess.CompletedProcess([],0,stream))
        self.assertEqual(decode(diagnostic,start,good,end)['reply'],'ok')
        with self.assertRaises(ValueError):
            decode(start,diagnostic,good,end)
        with self.assertRaises(ValueError):
            decode(dict(type='item.started',item=dict(type='command_execution')),start,good,end)
        with self.assertRaises(ValueError):
            decode(diagnostic,good,end)

    def test_timeout_cancel_and_simulation_never_retry(self):
        self.fake(dict(reply='晚到', draft=''), wait=True)
        stopped = threading.Event()
        stopped.set()
        with self.assertRaisesRegex(ValueError, '停止'):
            writer.run_writer(self.messages, '', self.spec, cancel=stopped)
        with patch.dict(os.environ, VIDEO_FLOW_SIMULATION='1'), self.assertRaisesRegex(ValueError, '模拟'):
            writer.run_writer(self.messages, '', self.spec)
        with self.assertRaisesRegex(ValueError, '30000'):
            writer.run_writer([dict(role='user', content='长'*30_001)], '', self.spec)
        self.assertFalse(self.trace.exists())
        with self.assertRaisesRegex(ValueError, '停止'):
            writer.run_writer(self.messages, '', self.spec, cancel=self.trace.exists)
        self.assertTrue(self.trace.exists())
        with patch.object(writer, '_TIMEOUT', .05), self.assertRaisesRegex(ValueError, '超时'):
            writer.run_writer(self.messages, '', self.spec)
