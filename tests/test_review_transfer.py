"""Regression tests for replacement handoffs, committed batch errors and lyrics recovery."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from test_classicdrop import FIXTURES, mock_device
from library import Device
from lyrics import write_embedded_lyrics
from music_import import scan_inputs
import transfer as tr


class PowerCut(BaseException):
    """Leave the exact on-device state at an interrupted step, without running exception rollback."""


class ReviewTransferTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name).resolve()
        self.root = self.site / "ipod"
        self.backups = self.site / "backups"
        self.journal = self.root / tr.REPLACE_JOURNAL
        self.lyrics = self.root / tr.LYRICS_STAGE
        dev = mock_device(self.root, model="MC293")
        tr.transfer(dev, [FIXTURES / "tone.mp3"], self.backups, new_playlist_name="常听")
        dev = Device.open(self.root)
        self.old = dev.library.snapshot.tracks[0]
        self.original = self.root / self.old.metadata.location
        tr.transfer(dev, (), self.backups, ratings={self.old.track_id: 100})
        self.dev = Device.open(self.root)
        songs, errors = scan_inputs([FIXTURES / "tone.mp3", FIXTURES / "aac.m4a"], {}, lambda _: None, lambda: False)
        self.assertFalse(errors)
        self.song, self.other = songs

    def send(self, *, two=False):
        reviewed = {self.song.key: self.song}
        if two:
            reviewed[self.other.key] = self.other
        return tr.transfer_with_duplicates(
            self.dev, reviewed, self.backups, decisions={self.song.key: "replace"},
            match_existing={self.song.key: self.old.track_id},
        )

    def interrupted(self):
        with patch.object(tr, "_settle_replace_journal", side_effect=OSError("disconnect")):
            with self.assertRaises(tr.PartialTransfer):
                self.send()
        self.assertTrue(self.journal.is_file())
        return Device.open(self.root)

    def assert_resumed(self):
        tr.recover_interrupted(Device.open(self.root), self.backups)
        snap = Device.open(self.root).library.snapshot
        self.assertEqual(len(snap.tracks), 1)
        self.assertNotEqual(snap.tracks[0].track_id, self.old.track_id)
        self.assertEqual(snap.tracks[0].rating, 100)
        self.assertEqual(snap.playlists[0].track_ids, (snap.tracks[0].track_id,))
        self.assertFalse(self.original.exists())
        self.assertFalse(tr.has_pending_recovery(self.root))

    def test_reopen_failure_after_only_batch_keeps_intent(self):
        with patch.object(Device, "open", side_effect=OSError("disconnect")):
            with self.assertRaises(tr.PartialTransfer) as raised:
                self.send()
        self.assertEqual((raised.exception.done_parts, raised.exception.parts), (1, 1))
        self.assertEqual(raised.exception.done_keys, (self.song.key,))
        self.assertEqual(json.loads(self.journal.read_text())["version"], 2)
        self.assert_resumed()

    def test_reopen_failure_between_batches_reports_first_commit(self):
        with patch.object(tr, "send_batches", return_value=((0,), (1,))), \
                patch.object(Device, "open", side_effect=OSError("disconnect")):
            with self.assertRaises(tr.PartialTransfer) as raised:
                self.send(two=True)
        self.assertEqual((raised.exception.done_parts, raised.exception.parts), (1, 2))
        self.assertEqual(raised.exception.done_keys, (self.song.key,))
        self.assertTrue(raised.exception.backup.exists())
        self.assert_resumed()

    def test_next_batch_without_replacements_updates_expected_database(self):
        with patch.object(tr, "send_batches", return_value=((0,), (1,))):
            self.assertEqual(self.send(two=True)[:3], (1, 0, 1))
        self.assertFalse(tr.has_pending_recovery(self.root))
        self.assertEqual(len(Device.open(self.root).library.snapshot.tracks), 2)

    def test_failed_handoff_is_retriable_from_music_stage(self):
        with patch.object(tr, "_write_replace_journal", side_effect=OSError("rename interrupted")):
            with self.assertRaises(tr.PartialTransfer) as raised:
                self.send()
        self.assertEqual(raised.exception.done_keys, (self.song.key,))
        self.assertFalse(self.journal.exists())
        self.assertIn("replacement", json.loads((self.root / tr.STAGE / "plan.json").read_text()))
        self.journal.with_suffix(".json.tmp").write_bytes(b"unfinished")
        self.assert_resumed()

    def test_power_cut_after_migration_swap_before_journal_advances(self):
        real = tr._write_replace_journal

        def stop_after_migration(device, payload):
            if payload["migrated"]:
                raise PowerCut()
            return real(device, payload)

        with patch.object(tr, "_write_replace_journal", side_effect=stop_after_migration):
            with self.assertRaises(PowerCut):
                self.send()
        self.assertFalse(json.loads(self.journal.read_text())["migrated"])
        self.assert_resumed()

    def test_cut_before_swap_rolls_back_without_publishing_intent(self):
        original = tr.os.replace

        def before_db(src, dest):
            if Path(src).name == "new.db":
                raise PowerCut()
            return original(src, dest)

        with patch.object(tr.os, "replace", side_effect=before_db):
            with self.assertRaises(PowerCut):
                self.send()
        tr.recover_interrupted(Device.open(self.root), self.backups)
        self.assertEqual(Device.open(self.root).version, self.dev.version)
        self.assertTrue(self.original.exists())
        self.assertFalse(tr.has_pending_recovery(self.root))

    def test_pending_replacement_blocks_unrelated_music_and_lyrics_writes(self):
        dev = self.interrupted()
        with self.assertRaises(ValueError):
            tr.transfer(dev, [], self.backups, remove_ids=[dev.library.snapshot.tracks[-1].track_id])
        with self.assertRaises(ValueError):
            tr.update_device_lyrics(dev, {self.old.track_id: "changed"}, self.backups)
        self.assertEqual(Device.open(self.root).version, dev.version)
        self.assert_resumed()

    def test_external_id_reuse_does_not_inherit_stars_or_delete_the_original(self):
        dev = self.interrupted()
        replacement_id = dev.library.snapshot.tracks[-1].track_id
        # Simulate a second library manager that does not know about the ClassicDrop journal.
        detached = self.site / "saved.json"
        self.journal.rename(detached)
        tr.transfer(dev, [], self.backups, remove_ids=[replacement_id])
        tr.transfer(Device.open(self.root), [FIXTURES / "aac.m4a"], self.backups)
        detached.rename(self.journal)
        dev = Device.open(self.root)
        self.assertEqual(dev.library.snapshot.tracks[-1].track_id, replacement_id)
        with self.assertRaises(ValueError):
            tr.recover_interrupted(dev, self.backups)
        self.assertEqual(Device.open(self.root).version, dev.version)
        self.assertTrue(self.original.exists())
        self.assertTrue(self.journal.is_file())

    def test_same_size_media_change_without_database_change_halts_recovery(self):
        dev = self.interrupted()
        live = self.root / dev.library.snapshot.tracks[-1].metadata.location
        audio = live.read_bytes()
        live.write_bytes(audio[:-1] + bytes([audio[-1] ^ 1]))
        with self.assertRaises(ValueError):
            tr.recover_interrupted(dev, self.backups)
        self.assertTrue(self.original.exists())
        self.assertEqual(Device.open(self.root).version, dev.version)
        live.write_bytes(audio)
        self.assert_resumed()

    def test_legacy_ids_alone_never_authorize_removal(self):
        dev = self.interrupted()
        data = json.loads(self.journal.read_text())
        legacy = json.dumps(dict(version=1, pairs=data["pairs"], migrated=True))
        self.journal.write_text(legacy)
        # Recovery sets it aside with the PC backup instead of finishing it: nothing is deleted or migrated.
        self.assertIn("旧版本", tr.recover_interrupted(dev, self.backups))
        self.assertFalse(self.journal.exists())
        saved, = self.backups.rglob("ClassicDrop.replace-v1-*.json")
        self.assertEqual(saved.read_text(), legacy)
        self.assertTrue(self.original.exists())
        self.assertEqual(Device.open(self.root).version, dev.version)

    def test_duplicate_replace_target_rejected_before_commit(self):
        songs = {s.key: s for s in (self.song, self.other)}
        with self.assertRaises(ValueError):
            tr.transfer_with_duplicates(self.dev, songs, self.backups,
                                        decisions={key: "replace" for key in songs},
                                        match_existing={key: self.old.track_id for key in songs})
        self.assertEqual(Device.open(self.root).version, self.dev.version)
        self.assertFalse(tr.has_pending_recovery(self.root))

    def test_external_lyrics_edit_preserved_on_rollback(self):
        def before_commit(message):
            if "提交曲库" in str(message):
                raise PowerCut()

        original = self.original.read_bytes()
        with self.assertRaises(PowerCut):
            tr.update_device_lyrics(self.dev, {self.old.track_id: "first edit"}, self.backups, report=before_commit)
        expected = self.original.read_bytes()
        write_embedded_lyrics(self.original, "independent edit")
        independent = self.original.read_bytes()
        with self.assertRaises(ValueError):
            tr.recover_interrupted(self.dev, self.backups)
        self.assertEqual(self.original.read_bytes(), independent)
        self.assertEqual((self.lyrics / "old-1.mp3").read_bytes(), original)
        self.original.write_bytes(expected)
        tr.recover_interrupted(self.dev, self.backups)
        self.assertEqual(self.original.read_bytes(), original)
        self.assertFalse(self.lyrics.exists())

    def test_missing_audio_after_lyrics_commit_preserves_last_good_copy(self):
        real = tr.write_file

        def stop_after_swap(path, data):
            if path.name == "committed.ok":
                raise PowerCut()
            return real(path, data)

        original = self.original.read_bytes()
        with patch.object(tr, "write_file", side_effect=stop_after_swap):
            with self.assertRaises(PowerCut):
                tr.update_device_lyrics(self.dev, {self.old.track_id: "first edit"}, self.backups)
        dev = Device.open(self.root)
        self.assertNotEqual(dev.version, self.dev.version)
        offline = self.site / "missing.mp3"
        self.original.rename(offline)
        with self.assertRaises(ValueError):
            tr.recover_interrupted(dev, self.backups)
        self.assertEqual((self.lyrics / "old-1.mp3").read_bytes(), original)
        offline.rename(self.original)
        tr.recover_interrupted(dev, self.backups)
        self.assertFalse(self.lyrics.exists())
