"""Offline handoff of a silent WAV fixture through the existing creative-settings path."""
import hashlib
import json
import os
import unittest

import test_context_write as fixtures
from video_flow.store import Conflict


class ScoreImportTests(unittest.TestCase):
    tearDown = fixtures.ContextWriteTests.tearDown
    context = fixtures.ContextWriteTests.context

    def setUp(self):
        fixtures.ContextWriteTests.setUp(self)
        fixtures.ContextWriteTests.music_case(self)
        self.worker = 'j' + 'a' * 32
        self.source = self.path / 'drafts' / ('work-' + self.worker) / '配乐.wav'
        self.source.parent.mkdir(parents=True)
        (self.root / 'music.wav').rename(self.source)
        self.changes = {'bgm': {'file': str(self.source.relative_to(self.path)),
                                'gain': .1, 'cues': '@director'}}
        self.cue = dict(at=.2, duration=1)
        (self.root / 'shots.json').write_text(json.dumps(dict(shots=[
            dict(id='A', seconds=5, sound={'music_cue': self.cue})])))
        self.output = self.root/'audio'/('score-' + hashlib.sha256(self.source.read_bytes()).hexdigest() + '.wav')
        with self.store.connect(self.path, True) as db:
            db.execute("""INSERT INTO jobs(id,kind,state,script_id,created,updated,request_key)
                        VALUES(?,'codex','running',?,'t','t','local:score')""", (self.worker, self.script))

    def test_import_once_uses_director_entrances_and_keeps_source_independent(self):
        raw = self.source.read_bytes()
        result = self.context(changes=self.changes)
        self.assertEqual(self.output.read_bytes(), raw)
        expected = dict(file=str(self.output.relative_to(self.root)), gain=.1, cues=[dict(self.cue, shot='A')])
        self.assertEqual(json.loads(self.config.read_text())['bgm'], expected)
        same = self.context(changes=self.changes, expected=result['sha256'], request_key='reuse')
        self.assertEqual(result['sha256'], same['sha256'])
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])
        self.source.write_bytes(b'changed')
        self.assertEqual(self.output.read_bytes(), raw)
        self.assertEqual(self.context(changes=self.changes), result)
        current = self.store.get(self.pid)
        self.assertEqual(current['reviews'][0]['verdict'], 'pass')
        self.assertEqual(current['segments'][0]['version'], 1)
        self.assertEqual(current['assets'][0]['state'], 'historical')
        self.assertEqual([j['id'] for j in current['jobs']], [self.worker])

    def test_wrong_owner_and_paths_are_rejected(self):
        name = self.changes['bgm']['file']
        for path in (name.replace(self.worker, 'other'), name.replace('配乐', 'sub/配乐'),
                     name.replace('配乐', '../配乐'), str(self.source)):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.context(changes={'bgm': dict(self.changes['bgm'], file=path)})
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE jobs SET segment_id=(SELECT id FROM segments)")
        with self.assertRaises(Conflict):
            self.context(changes=self.changes)
        with self.store.connect(self.path, True) as db:
            db.execute("UPDATE jobs SET segment_id=NULL,state='completed'")
        with self.assertRaises(Conflict):
            self.context(changes=self.changes)
        self.assertFalse(self.output.exists())

    def test_draft_file_and_folder_links_are_rejected(self):
        other = self.path/'other.wav'
        self.source.rename(other)
        self.source.symlink_to(other)
        with self.assertRaises(ValueError):
            self.context(changes=self.changes)
        self.source.unlink()
        os.link(other, self.source)
        with self.assertRaises(ValueError):
            self.context(changes=self.changes)
        self.source.unlink()
        other.rename(self.source)
        moved = self.path/'moved'
        self.source.parent.rename(moved)
        self.source.parent.symlink_to(moved)
        with self.assertRaises(ValueError):
            self.context(changes=self.changes)
        self.assertFalse(self.output.exists())

    def test_never_replaces_existing_content_or_follows_destination_links(self):
        self.output.parent.mkdir(exist_ok=True)
        self.output.write_bytes(b'earlier')
        with self.assertRaises(Conflict):
            self.context(changes=self.changes)
        self.assertEqual(self.output.read_bytes(), b'earlier')
        self.output.unlink()
        self.output.symlink_to(self.source)
        with self.assertRaises(ValueError):
            self.context(changes=self.changes)
        elsewhere = self.path/'elsewhere'
        self.output.parent.rename(elsewhere)
        self.output.parent.symlink_to(elsewhere)
        with self.assertRaises(ValueError):
            self.context(changes=self.changes)
        self.assertEqual(hashlib.sha256(self.config.read_bytes()).hexdigest(), self.expected)

    def test_invalid_track_stale_version_and_overrun_never_publish(self):
        with self.assertRaises(Conflict):
            self.context(changes=self.changes, expected='0'*64)
        with self.assertRaises(ValueError):
            self.context(changes={'bgm': dict(self.changes['bgm'], cues=[dict(shot='A', at=1, duration=6)])})
        self.source.write_bytes(b'not audio')
        with self.assertRaises(ValueError):
            self.context(changes=self.changes)
        self.assertFalse(list(self.output.parent.glob('score-*')))
        self.assertEqual(hashlib.sha256(self.config.read_bytes()).hexdigest(), self.expected)
