"""Offline checks for the board-only, single-segment shot registration command."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from video_flow import cli, ipc
from video_flow.server import Handler
from video_flow.store import Conflict, Store


class BatchShotsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        project = self.store.create('批量登记', 10, '9:16', 0)
        self.pid, self.path = project['id'], Path(project['path'])
        self.script = self.store.save_draft(self.pid, '门开了。')
        self.store.confirm_script(self.pid, self.script, 'confirm')
        self.seg = self.store.add_segment(self.pid, dict(position=1, title='进门', start=0, end=5))
        self.first = dict(position=1, title='转动把手', engine_id='S001')
        self.second = dict(position=2, title='推门', engine_id='S002')
        self.data = dict(version=1, script_id=self.script, shots=[self.second, self.first])

    def register(self, **changes):
        return self.store.add_shots(self.pid, self.seg, {**self.data, **changes})

    def test_cli_worker_route_registers_sorted_ids_in_one_snapshot(self):
        source = self.path/'drafts'/'new-shots.json'
        source.write_text(json.dumps(self.data['shots']), encoding='utf-8')
        args = ['cli', 'shots', self.pid, self.seg, str(source), '--version', '1', '--script-id', self.script]

        def local_call(path, body, port):
            self.assertEqual(path, f'/projects/{self.pid}/segments/{self.seg}/shots-batch')
            self.assertTrue(ipc._production_write_allowed(f'segments/{self.seg}/shots-batch'))
            self.assertEqual(body, self.data)
            handler = object.__new__(Handler)
            handler.server = SimpleNamespace(store=self.store)
            handler.path, handler.command, handler.headers = '/api'+path, 'POST', {}
            handler.body = lambda: body
            handler.reply = lambda status, result: (status, result)
            status, result = handler.dispatch()
            self.assertEqual(status, 201)
            return result

        output = io.StringIO()
        with patch.object(self.store, 'refresh_snapshot', wraps=self.store.refresh_snapshot) as snapshot, \
                patch.object(cli, 'call', side_effect=local_call) as call, \
                patch('sys.argv', args), redirect_stdout(output):
            cli.main()
        call.assert_called_once()
        snapshot.assert_called_once_with(self.path)
        rows = json.loads(output.getvalue())['shots']
        state = self.store.get(self.pid)
        self.assertEqual([r['engine_id'] for r in rows], ['S001', 'S002'])
        self.assertEqual(rows, [{k: row[k] for k in ('id', 'engine_id', 'position')} for row in state['shots']])
        self.assertEqual(state['segments'][0]['stage'], '分镜')
        self.assertFalse(state['jobs'])
        self.assertFalse((self.path/'production'/'shots.json').exists())
        with self.assertRaises(Conflict):
            self.store.review(self.pid, self.seg, '分镜', 'pass', '尚无分镜', version=1,
                              script_id=self.script, require_engine=True)

    def test_duplicate_and_replay_cannot_change_existing_rows(self):
        other = self.store.add_segment(self.pid, dict(position=2, title='出门', start=5, end=10))
        self.store.add_shot(self.pid, other, dict(position=1, title='关门', engine_id='S003'))
        before = self.store.get(self.pid)
        for change in (dict(position=1), dict(engine_id='S001'), dict(engine_id='S003')):
            with self.subTest(change=change), self.assertRaises(Conflict):
                self.register(shots=[self.first, {**self.second, **change}])
        self.assertEqual(self.store.get(self.pid)['shots'], before['shots'])
        self.register()
        committed = self.store.get(self.pid)
        with self.assertRaises(Conflict):
            self.register(shots=[{**self.first, 'title':'不要覆盖'}, self.second])
        after = self.store.get(self.pid)
        self.assertEqual(after['shots'], committed['shots'])
        self.assertEqual(after['version'], committed['version'])

    def test_invalid_or_mixed_items_are_not_silently_dropped(self):
        for rows in ([], {}, [None], [self.first, {'title':'无镜号'}], [self.first, dict(self.second, title=' ')],
                     [dict(self.first, position=True)], [dict(self.first, id='h1')], [dict(self.first, script_id='wrong')],
                     [self.first, dict(self.second, engine_id='bad id')], [dict(self.first, action='不应写入动作')]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.register(shots=rows)
        self.assertFalse(self.store.get(self.pid)['shots'])

    def test_version_pause_and_pending_script_impact_guard_all_rows(self):
        for changes in (dict(version=True), dict(version=0), dict(script_id='wrong')):
            with self.subTest(changes=changes), self.assertRaises(Conflict):
                self.register(**changes)
        self.store.set_paused(self.pid, True)
        with self.assertRaisesRegex(Conflict, '暂停'):
            self.register()
        self.store.set_paused(self.pid, False)
        new = self.store.save_draft(self.pid, '门关了。')
        self.store.confirm_script(self.pid, new, 'confirmed-v2')
        with self.assertRaisesRegex(Conflict, '影响范围'):
            self.register()
        self.assertFalse(self.store.get(self.pid)['shots'])

    def test_new_ids_require_fresh_review_and_cannot_be_added_after_advance(self):
        self.store.add_shot(self.pid, self.seg, dict(position=3, title='收尾'))
        self.store.review(self.pid, self.seg, '分镜', 'pass', '原有镜头已核对', version=1, script_id=self.script)
        self.register()
        with self.assertRaises(Conflict):
            self.store.set_stage(self.pid, self.seg, '首帧', 1)
        self.store.review(self.pid, self.seg, '分镜', 'pass', '新镜头已核对', version=1, script_id=self.script)
        self.store.set_stage(self.pid, self.seg, '首帧', 1)
        with self.assertRaisesRegex(Conflict, '回退'):
            self.register(version=2, shots=[dict(position=4, title='新增', engine_id='S004')])
