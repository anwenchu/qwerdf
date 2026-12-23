"""Local dispatch must survive upgrades with old webhook credentials and receipts."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from legacy_handoff import confirm_legacy
from video_flow import handoff
from video_flow.store import Store


class OptionalWebhookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.env = root / '.env'
        self.env.write_text(f'{handoff.URL}=https://example.test/hook\n{handoff.KEY}=test-only\n')
        for module in ('handoff', 'engine', 'settings', 'worker'):
            override = patch('video_flow.' + module + '.ROOT', root)
            override.start()
            self.addCleanup(override.stop)
        env = patch.dict(os.environ, {'VIDEO_FLOW_ENABLE_AUTOMATION':'1', 'VIDEO_FLOW_SIMULATION':'0'})
        env.start()
        self.addCleanup(env.stop)
        for name in (handoff.ENABLE, handoff.URL, handoff.KEY):
            os.environ.pop(name, None)
        self.store = Store(root / 'projects')
        self.pid = self.store.create('短片', 10, '9:16', 0)['id']
        self.script = self.store.save_draft(self.pid, '回头看。')

    def notice(self, kind='coordination_required'):
        with self.store.connect(self.store.path_for(self.pid), True) as db:
            return self.store.event(db, kind, {'project_id':self.pid, 'script_id':self.script}, 'pending')

    def test_old_keys_do_not_start_a_monitor_or_delay_local_work(self):
        s, pid = self.store, self.pid
        s.confirm_script(pid, self.script, 'confirmed')
        self.notice()
        stop = MagicMock()
        with patch.object(s, 'pending_handoffs') as pending, patch('urllib.request.build_opener') as send:
            handoff.run(s, stop)
        stop.wait.assert_not_called()
        pending.assert_not_called()
        send.assert_not_called()
        self.assertEqual(handoff.configuration_status(*handoff.settings()), 'disabled')
        self.assertEqual(s.claim_waiting_handoff(pid)['event_id'], 'confirmed')
        self.assertIsNone(s.claim_waiting_handoff(pid))

    def test_opt_in_and_off_override_are_explicit(self):
        self.env.write_text(self.env.read_text() + f'{handoff.ENABLE}=1\n')
        self.assertTrue(handoff.webhook_enabled())
        for value in ('0', '', 'true'):
            with patch.dict(os.environ, {handoff.ENABLE:value}):
                self.assertEqual(handoff.settings(), (None, None))
        self.env.write_text(f'{handoff.ENABLE}=1\n')
        self.assertEqual(handoff.configuration_status(*handoff.settings()), 'missing')
        self.env.write_bytes(b'\xff')
        self.assertFalse(handoff.webhook_enabled())

    def test_enabling_later_does_not_replay_old_notices_or_confirmations(self):
        s, pid = self.store, self.pid
        confirm_legacy(s, pid, self.script, 'old')
        older = [self.notice(kind) for kind in ('preview_ready', 'budget_blocked', 'coordination_required')]
        os.environ[handoff.ENABLE] = '1'
        new = self.notice()
        stop = MagicMock()
        stop.wait.side_effect = [False, False, True]
        with patch('urllib.request.build_opener') as opener, \
             patch('video_flow.compatibility.status', return_value={'compatible':True}):
            opener.return_value.open.return_value.__enter__.return_value.status = 202
            handoff.run(s, stop)
        opener.return_value.open.assert_called_once()
        sent = json.loads(opener.return_value.open.call_args.args[0].data)
        self.assertEqual(sent['event_id'], new)
        self.assertEqual(s.event_by_id(pid, new)['state'], 'accepted')
        for event_id in ['old', *older]:
            event = s.event_by_id(pid, event_id)
            self.assertEqual((event['state'], event['attempts']), ('pending', 0))
        self.assertIsNone(s.claim_waiting_handoff(pid))
        self.assertFalse(s.get(pid)['jobs'])

    def test_configured_notifications_cannot_claim_a_new_script(self):
        os.environ[handoff.ENABLE] = '1'
        s, pid = self.store, self.pid
        s.confirm_script(pid, self.script, 'confirmed')
        self.assertFalse(s.pending_handoffs())
        self.assertEqual(s.claim_waiting_handoff(pid)['event_id'], 'confirmed')
