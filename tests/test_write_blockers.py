"""States that used to block every write: a blank shuffle, an iTunesSD with parts we can't keep, an old replace journal."""

import json
import struct
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_all_ipods import FIXTURES, make_shuffle_device, system
from test_classicdrop import mock_device
from library import DB, MUSIC, SD, Device, readonly_message, shuffle_issue_lines
import shuffle_db
import transfer as tr
from transfer import recover_interrupted, transfer

SHUFFLE_2 = (r"USB\VID_05AC&PID_1301\SHUF2",)
SHUFFLE_4 = (r"USB\VID_05AC&PID_1303\SHUF4",)


class ShuffleWriteBlockerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.site = Path(temp.name).resolve()
        self.backups = self.site / "backups"

    def open(self, root, hardware=SHUFFLE_2):
        with patch.object(system, "volume_ids", return_value=hardware):
            return Device.open(root)

    def send(self, device, files, hardware=SHUFFLE_2, **kwargs):
        with patch.object(system, "volume_ids", return_value=hardware):
            return transfer(device, files, self.backups, **kwargs)

    def test_blank_shuffle_without_or_with_an_empty_itunessd_is_writable(self):
        for name, sd in (("none", None), ("empty", b"")):
            with self.subTest(name):
                root = self.site / name
                (root / DB).parent.mkdir(parents=True)
                (root / MUSIC / "F00").mkdir(parents=True)
                if sd is not None:
                    (root / SD).write_bytes(sd)
                dev = self.open(root)
                self.assertTrue(dev.writable, readonly_message(dev))
                self.assertEqual(dev.shuffle_issues, ())
                self.send(dev, [FIXTURES / "tone.mp3"])
                self.assertEqual(len(shuffle_db.parse_itunessd((root / SD).read_bytes())), 1)
                (root / DB).unlink()  # a write also leaves an iTunesDB; without it the iTunesSD is read back
                again = self.open(root)
                self.assertTrue(again.writable)
                self.assertEqual(len(again.library.snapshot.tracks), 1)

    def test_missing_song_needs_consent_then_the_rewrite_keeps_what_was_read(self):
        root = self.site / "missing"
        with patch.object(system, "volume_ids", return_value=SHUFFLE_2):
            dev = make_shuffle_device(root, version=1, with_db=False)
        self.assertTrue(dev.writable, readonly_message(dev))
        self.send(dev, [FIXTURES / "tone.mp3", FIXTURES / "aac.m4a"])
        (root / DB).unlink()  # back to an iTunesSD-only shuffle
        before_sd = (root / SD).read_bytes()
        gone = shuffle_db.parse_itunessd(before_sd)[0]
        (root / gone).unlink()

        dev = self.open(root)
        self.assertFalse(dev.writable)
        self.assertEqual(dev.shuffle_issues, (("missing", gone),))
        self.assertTrue(dev.shuffle_rebuildable)
        self.assertIn("按可读内容重建", readonly_message(dev))
        self.assertIn(gone, shuffle_issue_lines(dev)[0])
        with self.assertRaisesRegex(ValueError, "只读"):
            self.send(dev, [FIXTURES / "tone.mp3"])

        self.send(dev.accept_shuffle_rebuild(), [FIXTURES / "lossless.m4a"])
        paths = shuffle_db.parse_itunessd((root / SD).read_bytes())
        self.assertEqual(len(paths), 2)
        self.assertNotIn(gone, paths)
        (root / DB).unlink()
        self.assertTrue(self.open(root).writable)
        saved = [p.read_bytes() for p in self.backups.rglob("*") if p.is_file() and p.read_bytes() == before_sd]
        self.assertTrue(saved)  # the old iTunesSD is kept with the PC backup

    def test_podcast_playlist_is_named_and_ordinary_playlists_survive_the_rebuild(self):
        root = self.site / "special"
        with patch.object(system, "volume_ids", return_value=SHUFFLE_4):
            dev = make_shuffle_device(root, version=2, with_db=False)
        self.send(dev, [FIXTURES / "tone.mp3"], SHUFFLE_4, new_playlist_name="跑步")
        self.send(self.open(root, SHUFFLE_4), [FIXTURES / "aac.m4a"], SHUFFLE_4, new_playlist_name="通勤")
        (root / DB).unlink()  # back to an iTunesSD-only shuffle
        data = bytearray((root / SD).read_bytes())
        offset, = struct.unpack_from("<I", data, 40)
        last, = struct.unpack_from("<I", data, offset + 20 + 4 * 2)
        struct.pack_into("<I", data, last + 24, 3)  # the second playlist becomes a podcast playlist
        (root / SD).write_bytes(bytes(data))
        with self.assertRaises(ValueError):
            shuffle_db.parse_itunessd_playlists(bytes(data), 2)

        dev = self.open(root, SHUFFLE_4)
        self.assertFalse(dev.writable)
        self.assertEqual(dev.shuffle_issues, (("special_playlists", 1),))
        self.assertEqual(len(dev.library.snapshot.playlists), 1)
        self.send(dev.accept_shuffle_rebuild(), [], SHUFFLE_4, remove_ids=[dev.library.snapshot.tracks[1].track_id])
        (root / DB).unlink()
        after = self.open(root, SHUFFLE_4)
        self.assertTrue(after.writable)
        self.assertEqual((len(after.library.snapshot.tracks), len(after.library.snapshot.playlists)), (1, 1))

    def test_unrecognised_itunessd_stays_read_only_and_a_write_mid_swap_is_not_blank(self):
        root = self.site / "garbage"
        (root / DB).parent.mkdir(parents=True)
        (root / SD).write_bytes(b"not an iTunesSD at all")
        dev = self.open(root)
        self.assertFalse(dev.writable)
        self.assertFalse(dev.shuffle_rebuildable)
        with self.assertRaises(ValueError):
            dev.accept_shuffle_rebuild()

        (root / SD).unlink()
        (root / tr.STAGE).mkdir(parents=True)
        self.assertFalse(self.open(root).writable)  # iTunesSD gone with a write in progress: recovery, not blank


class LegacyReplaceJournalTests(unittest.TestCase):
    def test_old_journal_blocks_writes_until_recovery_sets_it_aside(self):
        with TemporaryDirectory() as temp:
            site = Path(temp).resolve()
            root, backups = site / "IPC3", site / "backups"
            dev = mock_device(root)
            transfer(dev, [FIXTURES / "tone.mp3", FIXTURES / "aac.m4a"], backups)
            dev = Device.open(root)
            old, new = (t.track_id for t in dev.library.snapshot.tracks)
            raw = json.dumps({"version": 1, "pairs": [[old, new]], "stats": {str(new): [60, 3]},
                              "target_playlist_id": None, "migrated": False}).encode("utf8")
            (root / tr.REPLACE_JOURNAL).write_bytes(raw)

            with self.assertRaisesRegex(ValueError, "恢复中断操作"):
                transfer(dev, [FIXTURES / "lossless.m4a"], backups)
            with self.assertRaisesRegex(ValueError, "恢复中断操作"):  # nowhere to keep it: left for a run with backups
                recover_interrupted(dev, None)
            self.assertTrue((root / tr.REPLACE_JOURNAL).is_file())

            note = recover_interrupted(dev, backups)
            self.assertIn("旧版本", note)
            self.assertFalse((root / tr.REPLACE_JOURNAL).exists())
            saved, = backups.rglob("ClassicDrop.replace-v1-*.json")
            self.assertEqual(saved.read_bytes(), raw)
            dev = Device.open(root)
            self.assertEqual(len(dev.library.snapshot.tracks), 2)  # both versions kept, nothing deleted
            transfer(dev, [FIXTURES / "lossless.m4a"], backups)
            self.assertEqual(len(Device.open(root).library.snapshot.tracks), 3)


if __name__ == "__main__":
    unittest.main()
