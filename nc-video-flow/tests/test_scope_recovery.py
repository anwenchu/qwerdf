"""Real temporary SQLite projects. Never hand work to an actual agent."""
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from video_flow import project_registry, single_run
from video_flow.store import Store, Conflict, DB_NAME


class ScopeRecoveryTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        self.root = self.home/'projects'
        self.s = Store(self.root)
        original = self.s.create('甲', 5, '9:16', 0)
        self.pid, self.path = original['id'], Path(original['path'])
        text = self.s.save_draft(self.pid, '甲开门')
        self.s.confirm_script(self.pid, text, 'confirmed')

    def test_exclusive_writer_does_not_transfer_claim_to_copy(self):
        independent = self.s.create('乙',5,'9:16',0)
        backup = shutil.copytree(self.path,self.root/'backup')
        locked = sqlite3.connect(self.path/DB_NAME)
        try:
            locked.execute('pragma journal_mode=delete')
            locked.execute('BEGIN EXCLUSIVE')
            locked.execute("UPDATE project SET name='writing'")
            cold = Store(self.root)
            project_registry._identity.cache_clear()
            with self.assertRaises(Conflict):
                cold.claim_event(self.pid,'confirmed')
            self.assertEqual(cold.path_for(independent['id']), Path(independent['path']))
            self.assertFalse(any(p['id']==self.pid for p in cold.list()))
            locked_card=next(p for p in cold.catalog() if p['path']==str(self.path))
            self.assertTrue(locked_card['identity_conflict'])
            self.assertIn('暂不可读',locked_card['state'])
        finally:
            locked.rollback()
            locked.close()
        with sqlite3.connect(backup/DB_NAME) as db:
            self.assertEqual(db.execute("SELECT state FROM events WHERE id='confirmed'").fetchone()[0], 'pending')
        self.assertEqual(sum(bool(p.get('identity_conflict')) for p in cold.catalog()),2)

    def test_replace_same_path_or_restore_contents_keeps_run_protected(self):
        copy = shutil.copytree(self.path,self.home/'before')
        one = single_run.ScopedStore(self.root,self.pid)
        single_run.configure(one,self.pid,1)
        shutil.copyfile(copy/DB_NAME, self.path/DB_NAME)  # Same inode, lost run policy.
        with self.assertRaises(Conflict):
            one.claim_event(self.pid,'confirmed')
        self.assertFalse(Store(self.root).list())
        self.path.rename(self.home/'original')
        copy.rename(self.path)
        with self.assertRaises(Conflict):
            one.path_for(self.pid)
        self.assertFalse(one.list())
        with self.assertRaises(Conflict):
            single_run.ScopedStore(self.root,self.pid)

    def test_workspace_will_not_adopt_or_notify_a_scoped_run(self):
        one = single_run.ScopedStore(self.root,self.pid)
        single_run.configure(one,self.pid,1)
        workspace = Store(self.root)
        self.assertEqual(workspace.pending_handoffs(),[])
        self.assertFalse(workspace.begin_handoff_delivery(self.pid,'confirmed'))
        self.assertTrue(workspace.get(self.pid)['single_run'])
        with self.assertRaises(Conflict):
            workspace.claim_event(self.pid,'confirmed')
        self.assertTrue(one.claim_event(self.pid,'confirmed')['job_id'])

    def test_first_discovery_pins_legacy_policy_before_any_new_write(self):
        before=shutil.copyfile(self.path/DB_NAME,self.home/'before')
        single_run.configure(self.s,self.pid,1)
        legacy=shutil.copytree(self.path,self.home/'upgrade'/'old')
        workspace=Store(legacy.parent)
        self.assertEqual(len(workspace.catalog()),1)
        self.assertFalse(workspace.list())
        shutil.copyfile(before,legacy/DB_NAME)
        self.assertFalse(workspace.list())
        with self.assertRaises(Conflict):
            workspace.claim_event(self.pid,'confirmed')

    def test_older_same_run_cannot_restore_used_slot_in_place(self):
        one = single_run.ScopedStore(self.root,self.pid)
        single_run.configure(one,self.pid,1)
        before = shutil.copyfile(self.path/DB_NAME,self.home/'before')
        with one.connect(self.path,True) as db:
            one.event(db,'single_run_reservation',dict(job_id='spent',pricing={'amount':'0.11'}),'reserved',single_run.RESERVATION)
        shutil.copyfile(before,self.path/DB_NAME)
        with self.assertRaises(Conflict):
            one.claim_event(self.pid,'confirmed')
