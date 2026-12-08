"""A power cut inside the final swap of a library file must not strand the device.

FAT has no atomic rename-over-existing: the driver drops the target's directory entry first. Stopping there
leaves the device without the file that was being replaced, while the new one is still staged and the old
one is in the PC backup. These tests put a mock device into exactly that state.
"""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from test_all_ipods import make_cdb_device, make_shuffle_device
from test_classicdrop import FIXTURES, GUID, mock_device
from test_reliability import _make_window, _settle

import app
from iPodDB.iTunesDB.writer.signature import verify_hash58, verify_hashab
from iPodDB.library import WriteChecksum
from library import CDB, DB, MUSIC, SQLITE_DIR, SQLITE_NAMES, Device
from lyrics import read_embedded_lyrics
import native_photos
import system
import transfer as tr


def cut_power_in_swap(testcase, live, action):
    """Run action with an os.replace that drops live's directory entry and then loses power."""
    real_replace = os.replace

    def torn(src, dst):
        if Path(dst) == live:
            os.unlink(dst)
            raise SystemExit("power lost inside the swap")
        return real_replace(src, dst)

    with patch.object(os, "replace", side_effect=torn), testcase.assertRaises(SystemExit):
        action()
    testcase.assertFalse(live.exists())


def abort_before_commit(message):
    if message == "提交曲库…":
        raise SystemExit()


class InterruptedLibrarySwapTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name).resolve()
        self.root = self.site / "ipod"
        self.backups = self.site / "backups"
        tr.transfer(mock_device(self.root, model="MC293"), [FIXTURES / "tone.mp3"], self.backups)
        self.device = Device.open(self.root)
        self.before = (self.root / DB).read_bytes()
        self.stage = self.root / tr.STAGE

    def add_song_and_lose_power(self):
        cut_power_in_swap(self, self.root / DB,
                          lambda: tr.transfer(self.device, [FIXTURES / "aac.m4a"], self.backups))

    def test_staged_library_is_installed_when_the_rest_of_the_batch_is_in_place(self):
        self.add_song_and_lose_power()
        self.assertEqual(sorted(p.name for p in self.stage.iterdir()), ["new.db", "plan.json"])
        with self.assertRaisesRegex(ValueError, "未找到原厂曲库"):
            Device.open(self.root)  # this is what used to strand the device

        self.assertEqual(tr.repair_missing_database(self.root, self.backups), "forward")
        dev = Device.open(self.root)
        self.assertEqual(len(dev.library.snapshot.tracks), 2)
        self.assertTrue(verify_hash58(dev.original, GUID))
        tr.recover_interrupted(dev, self.backups)
        self.assertFalse(self.stage.exists())
        self.assertIsNone(tr.repair_missing_database(self.root, self.backups))

        after = Device.open(self.root)
        for track in after.library.snapshot.tracks:
            self.assertTrue((self.root / track.metadata.location).is_file())
        self.assertEqual(tr.transfer(after, [FIXTURES / "aac.m4a"], self.backups)[:2], (0, 1))

    def test_backup_is_written_back_when_the_staged_library_is_damaged(self):
        self.add_song_and_lose_power()
        (self.stage / "new.db").write_bytes(b"damaged")

        self.assertEqual(tr.repair_missing_database(self.root, self.backups), "back")
        self.assertEqual((self.root / DB).read_bytes(), self.before)
        self.assertFalse((self.root / (DB + tr.RESTORE_SUFFIX)).exists())
        dev = Device.open(self.root)
        tr.recover_interrupted(dev, self.backups)  # the usual recovery now rolls the batch back
        self.assertFalse(self.stage.exists())
        self.assertEqual(len(Device.open(self.root).library.snapshot.tracks), 1)
        self.assertEqual(list((self.root / MUSIC).rglob("*.m4a")), [])

    def test_staged_library_is_not_installed_when_a_file_of_the_batch_is_missing(self):
        self.add_song_and_lose_power()
        plan = json.loads((self.stage / "plan.json").read_text(encoding="utf8"))
        (self.root / plan["files"][0][0]).unlink()  # then the library did not go missing in the swap

        self.assertEqual(tr.repair_missing_database(self.root, self.backups), "back")
        dev = Device.open(self.root)
        self.assertEqual(len(dev.library.snapshot.tracks), 1)
        tr.recover_interrupted(dev, self.backups)
        self.assertFalse(self.stage.exists())

    def test_without_staged_library_or_backup_the_error_explains_and_nothing_is_touched(self):
        self.add_song_and_lose_power()
        (self.stage / "new.db").unlink()

        with self.assertRaisesRegex(ValueError, "接回当时操作的电脑"):
            tr.repair_missing_database(self.root, self.site / "another-pc")
        self.assertTrue((self.stage / "plan.json").is_file())
        self.assertFalse((self.root / DB).exists())
        self.assertEqual(tr.repair_missing_database(self.root, self.backups), "back")  # back on the first PC
        self.assertEqual((self.root / DB).read_bytes(), self.before)

    def test_intact_devices_and_batches_interrupted_before_the_swap_are_left_alone(self):
        self.assertFalse(tr.library_swap_pending(self.root))
        self.assertIsNone(tr.repair_missing_database(self.root, self.backups))

        with self.assertRaises(SystemExit):
            tr.transfer(self.device, [FIXTURES / "aac.m4a"], self.backups, report=abort_before_commit)
        self.assertTrue((self.stage / "new.db").is_file())
        self.assertIsNone(tr.repair_missing_database(self.root, self.backups))
        self.assertEqual((self.root / DB).read_bytes(), self.before)
        tr.recover_interrupted(self.device, self.backups)
        self.assertFalse(self.stage.exists())

    def test_deletion_cut_off_inside_the_swap_is_finished_or_undone(self):
        track = self.device.library.snapshot.tracks[0]
        audio = self.root / track.metadata.location
        content = audio.read_bytes()

        def delete_and_lose_power():
            cut_power_in_swap(self, self.root / DB, lambda: tr.transfer(
                Device.open(self.root), (), self.backups, remove_ids=[track.track_id]))
            self.assertFalse(audio.exists())  # set aside until the batch is settled

        # Damaged staged library: the backup comes back and the song returns to its place.
        delete_and_lose_power()
        (self.stage / "new.db").write_bytes(b"damaged")
        self.assertEqual(tr.repair_missing_database(self.root, self.backups), "back")
        tr.recover_interrupted(Device.open(self.root), self.backups)
        self.assertFalse(self.stage.exists())
        self.assertEqual(audio.read_bytes(), content)
        self.assertEqual(len(Device.open(self.root).library.snapshot.tracks), 1)

        # Intact staged library: the deletion completes.
        delete_and_lose_power()
        self.assertEqual(tr.repair_missing_database(self.root, self.backups), "forward")
        dev = Device.open(self.root)
        self.assertEqual(dev.library.snapshot.tracks, ())
        tr.recover_interrupted(dev, self.backups)
        self.assertFalse(self.stage.exists())
        self.assertFalse(audio.exists())

    def test_shuffle_that_only_had_itunessd_has_no_library_to_put_back(self):
        root = self.site / "shuffle"
        with patch.object(system, "volume_ids", return_value=(r"USB\VID_05AC&PID_1303\SHUF4",)):
            dev = make_shuffle_device(root, version=2, with_db=False)
        self.assertTrue(dev.synthesized_db)
        with self.assertRaises(SystemExit):
            tr.transfer(dev, [FIXTURES / "tone.mp3"], self.backups, report=abort_before_commit)
        self.assertTrue(tr.library_swap_pending(root))

        self.assertIsNone(tr.repair_missing_database(root, self.backups))
        self.assertFalse((root / DB).exists())
        self.assertTrue((root / tr.STAGE / "new.db").is_file())

    def test_lyrics_update_cut_off_inside_the_swap_is_finished(self):
        track = self.device.library.snapshot.tracks[0]
        cut_power_in_swap(self, self.root / DB, lambda: tr.update_device_lyrics(
            self.device, {track.track_id: "第一句\n第二句"}, self.backups))
        stage = self.root / tr.LYRICS_STAGE
        self.assertTrue((stage / "new.db").is_file())

        self.assertEqual(tr.repair_missing_database(self.root, self.backups), "forward")
        tr.recover_interrupted(Device.open(self.root), self.backups)
        self.assertFalse(stage.exists())
        saved = Device.open(self.root).library.snapshot.tracks[0]
        self.assertTrue(saved.metadata.has_lyrics)
        self.assertEqual(read_embedded_lyrics(self.root / saved.metadata.location), "第一句\n第二句")

    def test_compressed_library_cut_off_inside_the_swap_is_finished(self):
        root = self.site / "nano6"
        dev = make_cdb_device(root, "MC525", WriteChecksum.HASHAB)
        cut_power_in_swap(self, root / CDB, lambda: tr.transfer(dev, [FIXTURES / "tone.mp3"], self.backups))

        self.assertEqual(tr.repair_missing_database(root, self.backups), "forward")
        dev = Device.open(root)
        self.assertEqual(len(dev.library.snapshot.tracks), 1)
        self.assertTrue(verify_hashab(dev.original, GUID))
        tr.recover_interrupted(dev, self.backups)
        self.assertFalse((root / tr.STAGE).exists())

    def test_companion_database_cut_off_inside_its_swap_is_restored_on_rollback(self):
        root = self.site / "nano5"
        dev = make_cdb_device(root, "MC027", WriteChecksum.HASH72)
        before = {name: (root / SQLITE_DIR / name).read_bytes() for name in SQLITE_NAMES}
        with self.assertRaises(SystemExit):
            tr.transfer(dev, [FIXTURES / "tone.mp3"], self.backups, report=abort_before_commit)
        (root / SQLITE_DIR / "Library.itdb").unlink()  # its old entry went, the new one never arrived

        tr.recover_interrupted(dev, self.backups)
        self.assertFalse((root / tr.STAGE).exists())
        self.assertEqual({name: (root / SQLITE_DIR / name).read_bytes() for name in SQLITE_NAMES}, before)

    def test_photo_database_cut_off_inside_its_swap_is_finished_or_undone(self):
        pictures = []
        for index, colour in enumerate(((200, 60, 50), (40, 180, 120), (60, 80, 200))):
            pictures.append(self.site / f"p{index}.jpg")
            Image.new("RGB", (600, 400), colour).save(pictures[-1], format="JPEG")
        native_photos.add_photos(self.device, pictures[:1], self.backups)
        photo_db = self.root / native_photos.PHOTO_DB
        stage = self.root / native_photos.PHOTO_STAGE

        def photos():
            return native_photos.load_photo_library(self.device)[1].photos

        # The database is the last file of a batch, so the staged copy completes it.
        cut_power_in_swap(self, photo_db,
                          lambda: native_photos.add_photos(self.device, pictures[1:2], self.backups))
        self.assertTrue((stage / "photo.part").is_file())
        tr.recover_interrupted(self.device, self.backups)
        self.assertFalse(stage.exists())
        self.assertEqual(len(photos()), 2)

        # Without the staged copy the PC backup undoes the batch.
        originals = set((self.root / native_photos.PHOTO_ORIGINALS).glob("*.jpg"))
        cut_power_in_swap(self, photo_db,
                          lambda: native_photos.add_photos(self.device, pictures[2:], self.backups))
        (stage / "photo.part").unlink()
        tr.recover_interrupted(self.device, self.backups)
        self.assertFalse(stage.exists())
        self.assertEqual(len(photos()), 2)
        self.assertEqual(set((self.root / native_photos.PHOTO_ORIGINALS).glob("*.jpg")), originals)

    def test_app_still_finds_the_ipod_and_repairs_it_on_load(self):
        self.add_song_and_lose_power()
        self.assertTrue(app._has_library(self.root))
        with patch.object(system, "volumes", return_value=[self.root, self.site]):
            self.assertEqual(app.discover(), [self.root])

        window = _make_window(self)
        ui = app.App(window)
        with patch.object(app, "BACKUPS", self.backups):
            ui.load(self.root)
            _settle(self, window, ui)
        self.assertEqual(len(ui.device.library.snapshot.tracks), 2)
        self.assertIn("已把校验过的新曲库放回原位", ui.status.get())
        self.assertIn("恢复中断操作", ui.status.get())


if __name__ == "__main__":
    unittest.main()
