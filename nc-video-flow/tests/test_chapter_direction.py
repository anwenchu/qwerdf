"""Offline chapter direction, including a real supervisor with a local stdin reader."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from video_flow import chapter_direction as direction, supervisor


def chapters(n):
    return [dict(chapter=i, chapter_title=f'标题{i}', text=f'原文{i}') for i in range(1, n+1)]


def reply(number, *, extra=(), **changes):
    data = dict(shots=f'镜头{number}', performance='抬眼', entry='右手握扇', exit='右手收扇', edit='扇声跨切')
    data.update(changes)
    events = [*extra, dict(type='item.completed', item=dict(type='agent_message', text=json.dumps(data))),
              dict(type='turn.completed')]
    return subprocess.CompletedProcess([], 0, '\n'.join(map(json.dumps, events)))


class ChapterDirectionTests(unittest.TestCase):
    def setUp(self):
        for p in (
            patch.dict(os.environ, {'VIDEO_FLOW_SIMULATION':'0', 'VIDEO_FLOW_PROJECT_PATH':'private-dir',
                                    'XAI_API_KEY':'secret-key-123'}),
            patch.object(direction.codex_runtime, 'settings',
                         return_value=dict(requested_model='fixture', requested_effort='high')),
            patch.object(subprocess, 'run', side_effect=AssertionError('offline only')),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_three_parallel_isolated_readers_and_original_order(self):
        barrier = threading.Barrier(3, timeout=5)
        called, updates = {}, []

        def fake(command, **kwargs):
            root = Path(kwargs['cwd'])
            self.assertEqual(command[:2], ['codex-fixture', 'exec'])
            for option in ('features.shell_tool=false', '--ephemeral', '--no-subagents',
                           'permissions.video-flow.network.enabled=false', 'image_generation'):
                self.assertIn(option, command)
            self.assertNotIn('--image', command)
            self.assertNotIn('write', str(command))
            self.assertNotIn('private-dir', str((command, kwargs)))
            self.assertNotIn('secret-key-123', str((command, kwargs)))
            self.assertEqual([f.name for f in root.iterdir()], ['response.json'])
            self.assertLessEqual(kwargs['timeout'], 90)
            data = json.loads(kwargs['input'].splitlines()[-1])
            number = data['chapter']
            called[number] = data, root, threading.get_ident()
            barrier.wait()
            return reply(number)

        report = direction.advise('codex-fixture', chapters(6), shared='阿禾，白衣', transport=fake,
                                  progress=updates.append)
        self.assertEqual(len({call[2] for call in called.values()}), 3)
        self.assertEqual(len({call[1] for call in called.values()}), 6)
        self.assertTrue(all(not root.exists() for _, root, _ in called.values()))
        self.assertEqual({call[0]['shared'] for call in called.values()}, {'阿禾，白衣'})
        self.assertEqual(called[2][0]['previous'], '原文1')
        self.assertEqual(called[2][0]['following'], '原文3')
        self.assertIsNone(called[1][0]['previous'])
        self.assertIsNone(called[6][0]['following'])
        rows = json.loads(report.splitlines()[-1])
        self.assertEqual([r['advice']['shots'] for r in rows], [f'镜头{i}' for i in range(1, 7)])
        self.assertEqual(len(updates), 7)
        self.assertIn('6/6', updates[-1])

    def test_bad_turns_and_timeout_only_defer_their_own_chapters(self):
        calls = []

        def fake(command, **kwargs):
            n = json.loads(kwargs['input'].splitlines()[-1])['chapter']
            calls.append(n)
            if n == 1:
                raise subprocess.TimeoutExpired(command, 90)
            if n == 2:
                return reply(n, extra=[dict(type='item.started', item=dict(type='command_execution'))])
            if n == 3:
                return reply(n, approved=True)
            if n == 4:
                return reply(n, performance='台词'*200)
            return reply(n, exit='secret-key-123')

        report = direction.advise('fixture', chapters(5), transport=fake)
        self.assertCountEqual(calls, [1, 2, 3, 4, 5])
        self.assertIn('1/5', report)
        self.assertIn('由你直接接管', report)
        self.assertNotIn('secret-key-123', report)
        self.assertEqual([row['advice'] is None for row in json.loads(report.splitlines()[-1])],
                         [True, True, True, True, False])

    def test_single_simulation_and_expired_deadline_never_start_readers(self):
        self.assertEqual(direction.advise('fixture', chapters(1)), '')
        with patch.dict(os.environ, {'VIDEO_FLOW_SIMULATION':'1'}):
            self.assertEqual(direction.advise('fixture', chapters(3)), '')
        with patch.object(direction, 'monotonic', side_effect=[0, 100, 100, 100]):
            self.assertIn('0/3', direction.advise('fixture', chapters(3)))

    def test_long_script_keeps_next_boundary_but_caps_reader_count(self):
        calls = {}

        def fake(command, **kwargs):
            data = json.loads(kwargs['input'].splitlines()[-1])
            calls[data['chapter']] = data['following']
            return reply(data['chapter'])

        report = direction.advise('fixture', chapters(15), transport=fake)
        self.assertEqual(len(calls), 12)
        self.assertEqual(calls[12], '原文13')
        self.assertIn('其余 3 章由主 Codex 直接接管', report)

    def test_supervisor_reports_progress_and_sends_one_merged_prompt(self):
        from video_flow.chapters import prepare
        from video_flow.task_context import Task
        source = '全片设定\n第一章 风起\n原文1\n第二章 风停\n原文2'
        project = dict(name='纸扇', aspect='9:16', duration=60, script_id='v1',
                       scripts=[dict(id='v1', content=source)], segments=[])
        task = Task(prompt='原任务')
        prepare(task, project, dict(script_id='v1', request_key='handoff:confirmed'))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'codex-fixture.spec.json'
            program = ('import sys; s=sys.stdin.read(); assert "原任务" in s; '
                       'assert "镜头1" in s and "镜头2" in s; print("{}")')
            spec = dict(job_id='fixture', prompt=task.prompt, cwd=tmp, chapters=task.chapters,
                        chapter_shared=task.chapter_shared, command=[sys.executable, '-c', program])
            path.write_text(json.dumps(spec))

            def fake(command, **kwargs):
                for marker in ('全片设定', '纸扇', '9:16', '风起', '风停'):
                    self.assertIn(marker, kwargs['input'])
                return reply(json.loads(kwargs['input'].splitlines()[-1])['chapter'])

            with patch.object(sys, 'argv', ['supervisor', 'fixture', str(path)]), \
                    patch.object(supervisor, 'redaction_environment', return_value={}), \
                    patch.object(subprocess, 'run', side_effect=fake) as runner:
                supervisor.main()
            self.assertEqual(runner.call_count, 2)
            self.assertEqual(json.loads((Path(tmp)/'codex-fixture.result.json').read_text())['exit_code'], 0)
            log = (Path(tmp)/'codex-fixture.jsonl').read_text()
            self.assertIn('章节分镜 2/2', log)
            self.assertNotIn('原文1', log)
            self.assertNotIn('全片设定', log)
