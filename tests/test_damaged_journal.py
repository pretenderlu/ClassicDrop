"""Issues #9 and #10: a plan.json damaged on the iPod's disk blocked every write, including 恢复中断操作."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_classicdrop import FIXTURES, mock_device
from library import MUSIC, Device
import transfer as tr
from transfer import recover_interrupted, transfer


def abort_at_commit(message):
    if message == "提交曲库…":
        raise SystemExit("unplugged before the library swap")


class DamagedJournalTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        site = Path(temp.name).resolve()
        self.root, self.backups = site / "IPC3", site / "backups"
        mock_device(self.root)
        self.journal = self.root / tr.STAGE / "plan.json"

    def damage(self, keep_through):
        """Keep the journal up to the end of the key named keep_through, then bytes that are not UTF-8."""
        data = self.journal.read_bytes()
        cut = data.index(keep_through.encode()) + len(keep_through) + 2
        self.journal.write_bytes(data[:cut] + bytes([0xCA, 0x80, 0xFF]) * 40)
        return self.journal.read_bytes()

    def music_files(self):
        return sorted(p.relative_to(self.root).as_posix() for p in (self.root / MUSIC).rglob("*") if p.is_file())

    def settle(self, damaged):
        dev = Device.open(self.root)
        with self.assertRaisesRegex(ValueError, "已损坏.*恢复中断操作"):
            transfer(dev, [FIXTURES / "lossless.m4a"], self.backups)  # a plain write stops with a clear message
        note = recover_interrupted(dev, self.backups)
        self.assertIn("已损坏", note)
        self.assertFalse((self.root / tr.STAGE).exists())
        saved, = self.backups.rglob("plan-damaged-*.json")
        self.assertEqual(saved.read_bytes(), damaged)
        return Device.open(self.root)

    def test_committed_batch_whose_cleanup_was_cut_off(self):
        real = tr.recover

        def stop_after_commit(device, backups=None, **kwargs):
            if kwargs.get("known_plan") is not None:
                raise SystemExit("unplugged after the library swap")
            return real(device, backups, **kwargs)

        with patch.object(tr, "recover", side_effect=stop_after_commit), self.assertRaises(SystemExit):
            transfer(Device.open(self.root), [FIXTURES / "tone.mp3", FIXTURES / "aac.m4a"], self.backups)
        damaged = self.damage('"files"')
        dev = self.settle(damaged)
        self.assertEqual(len(dev.library.snapshot.tracks), 2)
        self.assertEqual(len(self.music_files()), 2)
        transfer(dev, [FIXTURES / "lossless.m4a"], self.backups)  # writes work again
        self.assertEqual(len(Device.open(self.root).library.snapshot.tracks), 3)

    def test_uncommitted_batch_removes_its_new_files(self):
        with self.assertRaises(SystemExit):
            transfer(Device.open(self.root), [FIXTURES / "tone.mp3", FIXTURES / "aac.m4a"], self.backups,
                     report=abort_at_commit)
        self.assertEqual(len(self.music_files()), 2)  # published, but the library was not swapped
        dev = self.settle(self.damage('"files"'))
        self.assertEqual(dev.library.snapshot.tracks, ())
        self.assertEqual(self.music_files(), [])

    def test_uncommitted_deletion_puts_the_song_back(self):
        transfer(Device.open(self.root), [FIXTURES / "tone.mp3", FIXTURES / "aac.m4a"], self.backups)
        dev = Device.open(self.root)
        before = self.music_files()
        with self.assertRaises(SystemExit):
            transfer(dev, [], self.backups, remove_ids=[dev.library.snapshot.tracks[0].track_id], report=abort_at_commit)
        self.assertEqual(len(self.music_files()), 1)  # the removed song waits in the stage
        dev = self.settle(self.damage('"receipt"'))  # the receipt digest is gone: found in the PC backup
        self.assertEqual(len(dev.library.snapshot.tracks), 2)
        self.assertEqual(self.music_files(), before)

    def set_aside(self):
        """recover_interrupted on a journal it can't place: the stage goes to the PC, the library stays as it is."""
        dev = Device.open(self.root)
        before = dev.version
        note = recover_interrupted(dev, self.backups)
        self.assertIn("对不上", note)
        self.assertFalse((self.root / tr.STAGE).exists())
        saved = list(self.backups.rglob("damaged-stage/plan.json-*"))
        self.assertEqual(len(saved), 1)
        dev = Device.open(self.root)
        self.assertEqual(dev.version, before)
        return dev, saved[0]

    def test_unrecognisable_journal_of_a_send_is_set_aside(self):
        with self.assertRaises(SystemExit):
            transfer(Device.open(self.root), [FIXTURES / "tone.mp3"], self.backups, report=abort_at_commit)
        self.journal.write_bytes(b"\xca\x80" * 3000)
        dev, saved = self.set_aside()
        self.assertEqual(saved.read_bytes(), b"\xca\x80" * 3000)
        self.assertEqual(dev.library.snapshot.tracks, ())
        self.assertEqual(len(self.music_files()), 1)  # the uncommitted song's file is left, not guessed at
        transfer(dev, [FIXTURES / "aac.m4a"], self.backups)  # writes work again
        self.assertEqual(len(Device.open(self.root).library.snapshot.tracks), 1)

    def test_journal_naming_another_library_is_set_aside(self):
        # Issue #11: the hashes the journal still shows match neither library, e.g. its first bytes are an
        # older journal's, or another program changed the library since.
        transfer(Device.open(self.root), [FIXTURES / "tone.mp3"], self.backups)
        with self.assertRaises(SystemExit):
            transfer(Device.open(self.root), [FIXTURES / "aac.m4a"], self.backups, report=abort_at_commit)
        data = self.journal.read_bytes()
        start = data.index(b'"before": "') + 11
        other = data[:start] + b"0" * 64 + b'", "after": "' + b"1" * 64 + b'"'
        self.journal.write_bytes(other + bytes([0xCA, 0x80, 0xFF]) * 40)
        dev, _ = self.set_aside()
        self.assertEqual(len(dev.library.snapshot.tracks), 1)

    def test_unplaceable_journal_of_a_deletion_keeps_the_songs_it_set_aside(self):
        transfer(Device.open(self.root), [FIXTURES / "tone.mp3", FIXTURES / "aac.m4a"], self.backups)
        dev = Device.open(self.root)
        with self.assertRaises(SystemExit):
            transfer(dev, [], self.backups, remove_ids=[dev.library.snapshot.tracks[0].track_id], report=abort_at_commit)
        slots = sorted((self.root / tr.STAGE / "removed").iterdir())
        self.journal.write_bytes(b"\xca\x80" * 3000)
        with self.assertRaisesRegex(ValueError, "无法自动处理"):
            recover_interrupted(Device.open(self.root), self.backups)
        self.assertEqual(sorted((self.root / tr.STAGE / "removed").iterdir()), slots)
        self.assertEqual(self.journal.read_bytes(), b"\xca\x80" * 3000)

    def test_journal_damaged_right_after_writing_is_settled_from_memory(self):
        real, calls = tr._read_journal, []

        def damaged_once(journal):
            if not calls:
                calls.append(journal)
                raise tr._DamagedJournal(b"\xca")
            return real(journal)

        with patch.object(tr, "_read_journal", side_effect=damaged_once):
            transfer(Device.open(self.root), [FIXTURES / "tone.mp3"], self.backups)
        self.assertTrue(calls)
        self.assertFalse((self.root / tr.STAGE).exists())
        self.assertEqual(len(Device.open(self.root).library.snapshot.tracks), 1)


if __name__ == "__main__":
    unittest.main()
