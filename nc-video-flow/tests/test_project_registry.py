"""A copied project is a conflict, never a second execution target."""
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from video_flow.store import Store, Conflict, DB_NAME
from video_flow.single_run import ScopedStore


class ProjectRegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = Store(self.root)
        p = self.store.create('original', 5, '9:16', 0)
        self.pid, self.path = p['id'], Path(p['path'])

    def test_duplicate_quarantines_both_and_leaves_other_projects_operational(self):
        other = self.store.create('independent', 5, '9:16', 0)
        runner = ScopedStore(self.root, self.pid)
        backup = shutil.copytree(self.path, self.root/'backup')
        for s in (self.store, runner):
            with self.assertRaisesRegex(Conflict, '项目 ID 重复'):
                s.path_for(self.pid)
            with self.assertRaises(Conflict):
                s.save_draft(self.pid, '不应写入')
            conflicts = [p for p in s.catalog() if p.get('identity_conflict')]
            self.assertEqual({p['path'] for p in conflicts}, {str(backup), str(self.path)})
            self.assertNotIn(self.pid, [p['id'] for p in s.list()])
        with self.assertRaises(Conflict):
            ScopedStore(self.root, self.pid)
        self.assertEqual(self.store.list()[0]['id'], other['id'])
        backup.rename(self.root/'independent'/'archived')
        self.assertEqual(self.store.path_for(self.pid), self.path)
        self.assertEqual(runner.path_for(self.pid), self.path)

    def test_scoped_server_does_not_follow_a_moved_or_replaced_project(self):
        runner = ScopedStore(self.root, self.pid)
        self.path.rename(self.root/'moved')
        with self.assertRaises(Conflict):
            runner.path_for(self.pid)
        self.assertFalse(runner.list())
        self.assertEqual(self.store.path_for(self.pid), self.root/'moved')

    def test_no_schema_migration_for_repeated_reads_but_detect_external_change(self):
        self.store.get(self.pid)
        calls = []
        real = sqlite3.connect
        def traced(*args, **kwargs):
            db = real(*args, **kwargs)
            db.set_trace_callback(calls.append)
            return db
        with patch.object(sqlite3, 'connect', side_effect=traced):
            self.store.progress(self.pid)
            self.store.list()
        self.assertFalse(any('table_info' in sql or 'CREATE UNIQUE INDEX' in sql for sql in calls))
        with real(self.path/DB_NAME) as db:
            db.execute('ALTER TABLE segments DROP COLUMN video_issue')
        with self.store.connect(self.path) as db:
            self.assertIn('video_issue', {r[1] for r in db.execute('pragma table_info(segments)')})

    def test_cleanly_closed_wal_is_visible_and_can_be_quarantined(self):
        db = sqlite3.connect(self.path/DB_NAME)
        try:
            self.assertEqual(db.execute('PRAGMA journal_mode=WAL').fetchone()[0], 'wal')
            db.execute("UPDATE project SET name='wal test'")
            db.commit()
            self.assertEqual(db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0],0)
        finally:
            db.close()
        dest = self.root/'restored'/'project'
        dest.mkdir(parents=True)
        shutil.copyfile(self.path/DB_NAME,dest/DB_NAME)
        runner = Store(dest.parent)
        self.assertEqual(runner.path_for(self.pid), dest)
        self.assertEqual(runner.get(self.pid)['name'], 'wal test')
        shutil.copytree(dest, dest.parent/'copy')
        with self.assertRaises(Conflict):
            runner.path_for(self.pid)

    def test_alias_database_is_never_followed(self):
        new = self.root/'link'; new.mkdir()
        (new/DB_NAME).symlink_to(self.path/DB_NAME)
        self.assertEqual([row['path'] for row in self.store.list()], [str(self.path)])
