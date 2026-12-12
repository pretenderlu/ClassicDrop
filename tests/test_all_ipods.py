"""End-to-end tests for every non-iOS iPod tier: unsigned classics/video/mini/nano 1-2G,
compressed+SQLite nano 5G (HASH72) and nano 6-7G (HASHAB), and iPod shuffle 1-4G (iTunesSD v1/v2)."""

import plistlib
import struct
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "vendor")]

from test_classicdrop import FIXTURES, GUID
from test_formats_playlists import write_wave
from test_native_covers import ART_DB, covered_m4a
from iPodDB.iTunesDB.cdb import is_iTunesCDB
from iPodDB.iTunesDB.writer.signature import verify_hash58, verify_hash72, verify_hashab
from iPodDB.library import Hash72Material, Playlist, WriteChecksum, WriteTarget, create_empty_library, playlist_entries
from library import CDB, DB, MUSIC, SD, SQLITE_DIR, SQLITE_NAMES, STAGE, Device
from native_covers import NANO_7, cover_formats, device_covers, load_cover
import shuffle_db
import system
from theme import SHAPES, player_image
from transfer import export_tracks, recover_interrupted, transfer

MAT72 = Hash72Material(None, bytes(range(12)), bytes(range(16)))


def make_unsigned_device(root, model=None):
    (root / DB).parent.mkdir(parents=True)
    (root / MUSIC / "F00").mkdir(parents=True)
    if model:
        info = root / "iPod_Control/Device/SysInfo"
        info.parent.mkdir(parents=True)
        info.write_text(f"ModelNumStr: {model}\n", encoding="utf8")
    target = WriteTarget(checksum=WriteChecksum.NONE, database_version=0x30)
    prepared = create_empty_library("经典 iPod", target, supports_podcasts=True).prepared
    (root / DB).write_bytes(prepared.itunes)
    return Device.open(root)


def make_cdb_device(root, model, checksum):
    (root / CDB).parent.mkdir(parents=True)
    (root / MUSIC / "F00").mkdir(parents=True)
    info = root / "iPod_Control/Device/SysInfoExtended"
    info.parent.mkdir(parents=True)
    info.write_bytes(plistlib.dumps({"FireWireGUID": int.from_bytes(GUID, "big"), "ModelNumStr": model}))
    target = WriteTarget(
        checksum=checksum,
        firewire_guid=GUID,
        database_version=0x30,
        compressed_database=True,
        sqlite_database=True,
        sqlite_checksum=checksum,
        hash72_material=MAT72 if checksum is WriteChecksum.HASH72 else None,
    )
    prepared = create_empty_library(f"测试 {model}", target, supports_podcasts=True).prepared
    (root / CDB).write_bytes(prepared.itunes)
    itlp = root / SQLITE_DIR
    itlp.mkdir(parents=True)
    for name, data in prepared.sqlite.artifacts():
        (itlp / name).write_bytes(data)
    return Device.open(root)


def make_shuffle_device(root, version, *, with_db=True):
    (root / DB).parent.mkdir(parents=True)
    (root / MUSIC / "F00").mkdir(parents=True)
    target = WriteTarget(checksum=WriteChecksum.NONE, database_version=0x30)
    prepared = create_empty_library("我的 Shuffle", target, supports_podcasts=False).prepared
    if with_db:
        (root / DB).write_bytes(prepared.itunes)
    (root / SD).write_bytes(shuffle_db.build_itunessd(prepared.snapshot, version))
    return Device.open(root)


class Tier1UnsignedModelsTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name).resolve()
        self.backups = self.site / "backups"

    def test_ipod_video_5_5g_writes_unsigned_db_and_two_covers_without_guid(self):
        root = self.site / "video55"
        dev = make_unsigned_device(root, "MA444")
        self.assertTrue(dev.writable)
        self.assertIsNone(dev.guid)
        self.assertEqual((dev.profile.family, dev.profile.generation, dev.supports_alac, dev.supports_covers),
                         ("iPod", "5.5th Gen", True, True))
        song = covered_m4a(self.site / "红.m4a")
        added, skipped, backup = transfer(dev, [song, FIXTURES / "lossless.m4a"], self.backups, new_playlist_name="复古")
        self.assertEqual((added, skipped), (2, 0))
        self.assertTrue(backup.is_file())
        reloaded = Device.open(root)
        self.assertTrue(reloaded.writable)
        self.assertEqual(len(reloaded.library.snapshot.tracks), 2)
        self.assertEqual([p.name for p in reloaded.library.snapshot.playlists], ["复古"])
        # Video 5/5.5G keeps 1028 (100x100) and 1029 (200x200).
        shards = sorted(p.name.split("_")[0] for p in (root / ART_DB).parent.glob("*.ithmb"))
        self.assertEqual(shards, ["F1028", "F1029"])
        small, large = device_covers(reloaded)
        self.assertEqual({i.size for i in small.values()}, {(200, 200)})
        self.assertEqual(large, {})
        # Deletion and export also work cleanly without a FireWire GUID.
        out = self.site / "exp"
        out.mkdir()
        self.assertEqual(export_tracks(reloaded, reloaded.library.snapshot.tracks, out), 2)
        transfer(reloaded, [], self.backups, remove_ids=[reloaded.library.snapshot.tracks[0].track_id])
        self.assertEqual(len(Device.open(root).library.snapshot.tracks), 1)

    def test_ipod_4g_photo_uses_140px_1016_without_conflicting_with_nano_7g(self):
        root = self.site / "photo4g"
        dev = make_unsigned_device(root, "M9585")
        transfer(dev, [covered_m4a(self.site / "蓝.m4a", "blue")], self.backups)
        reloaded = Device.open(root)
        small, large = device_covers(reloaded)
        self.assertEqual({i.size for i in small.values()}, {(140, 140)})
        self.assertEqual(large, {})

    def test_ipod_nano_1g_writes_two_covers_and_mini_1g_blocks_alac_and_skips_covers(self):
        nano_root = self.site / "nano1"
        nano = make_unsigned_device(nano_root, "MA004")
        transfer(nano, [covered_m4a(self.site / "红.m4a")], self.backups)
        shards = sorted(p.name.split("_")[0] for p in (nano_root / ART_DB).parent.glob("*.ithmb"))
        self.assertEqual(shards, ["F1027", "F1031"])

        mini1_root = self.site / "mini1"
        mini1 = make_unsigned_device(mini1_root, "M9160")
        self.assertEqual((mini1.writable, mini1.supports_alac, mini1.supports_covers), (True, False, False))
        # High-res / ALAC source on mini 1G is automatically converted to AAC-LC and writes no ArtworkDB.
        wav = self.site / "hires.wav"
        write_wave(wav, rate=96000, width=3)
        transfer(mini1, [covered_m4a(self.site / "带图.m4a"), FIXTURES / "lossless.m4a", wav], self.backups)
        reloaded = Device.open(mini1_root)
        self.assertFalse((mini1_root / ART_DB).exists())
        self.assertEqual([t.metadata.file_format for t in reloaded.library.snapshot.tracks],
                         ["AAC audio file", "AAC audio file", "AAC audio file"])

        mini2_root = self.site / "mini2"
        mini2 = make_unsigned_device(mini2_root, "M9800")
        self.assertEqual((mini2.writable, mini2.supports_alac, mini2.supports_covers), (True, True, False))
        transfer(mini2, [FIXTURES / "lossless.m4a"], self.backups)
        self.assertEqual(Device.open(mini2_root).library.snapshot.tracks[0].metadata.file_format,
                         "Apple Lossless audio file")


class Tier2CompressedSQLiteTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name).resolve()
        self.backups = self.site / "backups"

    def test_nano_5g_hash72_cdb_sqlite_covers_and_interrupted_rollback(self):
        root = self.site / "nano5"
        dev = make_cdb_device(root, "MC027", WriteChecksum.HASH72)
        self.assertEqual((dev.writable, dev.is_cdb, dev.uses_sqlite, dev.checksum),
                         (True, True, True, WriteChecksum.HASH72))
        self.assertIsNotNone(dev.hash72_material)

        song = covered_m4a(self.site / "红.m4a")
        before_cdb = (root / CDB).read_bytes()
        before_sqlite = {name: (root / SQLITE_DIR / name).read_bytes() for name in SQLITE_NAMES}

        # Simulate a crash right before committing iTunesCDB; recover must restore SQLite & covers.
        def abort(msg):
            if msg == "提交曲库…":
                raise SystemExit()

        with self.assertRaises(SystemExit):
            transfer(dev, [song], self.backups, report=abort)
        self.assertEqual((root / CDB).read_bytes(), before_cdb)
        recover_interrupted(dev, self.backups)
        self.assertFalse((root / STAGE).exists())
        self.assertEqual({name: (root / SQLITE_DIR / name).read_bytes() for name in SQLITE_NAMES}, before_sqlite)
        self.assertFalse((root / ART_DB).exists())

        # Now commit cleanly.
        added, skipped, backup = transfer(dev, [song, FIXTURES / "tone.mp3"], self.backups, new_playlist_name="五代歌单")
        self.assertEqual((added, skipped, backup.name), (2, 0, "iTunesCDB"))
        reloaded = Device.open(root)
        self.assertTrue(is_iTunesCDB(reloaded.original))
        self.assertTrue(verify_hash58(reloaded.original, GUID))
        self.assertTrue(verify_hash72(reloaded.original, MAT72.iv, MAT72.random_part, hashing_scheme=1))
        self.assertEqual(len(reloaded.library.snapshot.tracks), 2)
        self.assertEqual([p.name for p in reloaded.library.snapshot.playlists], ["五代歌单"])
        for name in SQLITE_NAMES:
            self.assertTrue((root / SQLITE_DIR / name).is_file(), name)
        self.assertNotEqual((root / SQLITE_DIR / "Library.itdb").read_bytes(), before_sqlite["Library.itdb"])
        shards = sorted(p.name.split("_")[0] for p in (root / ART_DB).parent.glob("*.ithmb"))
        self.assertEqual(shards, ["F1056", "F1073", "F1074", "F1078"])

        # Reload via lightweight dev.reload() and delete one song.
        transfer(reloaded, [], self.backups, remove_ids=[reloaded.library.snapshot.tracks[0].track_id])
        after_del = reloaded.reload()
        self.assertEqual(len(after_del.library.snapshot.tracks), 1)
        self.assertTrue(verify_hash72(after_del.original, MAT72.iv, MAT72.random_part, hashing_scheme=1))

    def test_nano_6g_and_7g_hashab_cdb_sqlite_and_57px_1016_cover(self):
        for model, expected_shards in (("MC525", ["F1073", "F1074", "F1085", "F1089"]),
                                       ("MD475", ["F1010", "F1013", "F1015", "F1016"])):
            with self.subTest(model=model):
                root = self.site / model
                dev = make_cdb_device(root, model, WriteChecksum.HASHAB)
                self.assertEqual((dev.writable, dev.is_cdb, dev.uses_sqlite, dev.checksum),
                                 (True, True, True, WriteChecksum.HASHAB))
                added, _, _ = transfer(dev, [covered_m4a(self.site / f"{model}.m4a", "blue")], self.backups)
                self.assertEqual(added, 1)
                reloaded = Device.open(root)
                self.assertTrue(verify_hashab(reloaded.original, GUID))
                shards = sorted(p.name.split("_")[0] for p in (root / ART_DB).parent.glob("*.ithmb"))
                self.assertEqual(shards, expected_shards)
                small, large = device_covers(reloaded)
                self.assertEqual({i.size for i in small.values()}, {(240, 240)})
                self.assertEqual(large, {})
                if model == "MD475":
                    # Confirm Nano 7G's format 1016 is 57x57 (not 4G Photo's 140x140).
                    lib = reloaded.library.with_artwork((root / ART_DB).read_bytes())
                    fmt1016 = next(f for f in cover_formats(NANO_7) if f.format_id == 1016)
                    read = lib.artwork_read(reloaded.library.snapshot.tracks[0].artwork_id, (fmt1016,), 57)
                    self.assertEqual(load_cover(root, read).size, (57, 57))


class Tier3ShuffleTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name).resolve()
        self.backups = self.site / "backups"

    def test_shuffle_2g_writes_itunessd_v1_converts_alac_and_rolls_back(self):
        root = self.site / "shuffle2"
        with patch.object(system, "volume_ids", return_value=(r"USB\VID_05AC&PID_1301\SHUF2",)):
            dev = make_shuffle_device(root, version=1)
        self.assertEqual((dev.writable, dev.shuffle_version, dev.supports_alac, dev.supports_covers),
                         (True, 1, False, False))
        before_sd = (root / SD).read_bytes()

        # Interrupted write rolls back iTunesSD cleanly.
        def abort(msg):
            if msg == "提交曲库…":
                raise SystemExit()
        with self.assertRaises(SystemExit):
            transfer(dev, [FIXTURES / "tone.mp3"], self.backups, report=abort)
        recover_interrupted(dev, self.backups)
        self.assertEqual((root / SD).read_bytes(), before_sd)

        # Clean write: ALAC is converted to AAC-LC, MP3 stays MP3, iTunesSD v1 matches 18 + 558*2 bytes.
        transfer(dev, [FIXTURES / "tone.mp3", FIXTURES / "lossless.m4a"], self.backups)
        sd_bytes = (root / SD).read_bytes()
        self.assertEqual(len(sd_bytes), 18 + 558 * 2)
        self.assertEqual(shuffle_db.sd_version_from_bytes(sd_bytes), 1)
        reloaded = Device.open(root)
        self.assertEqual([t.metadata.file_format for t in reloaded.library.snapshot.tracks],
                         ["MPEG audio file", "AAC audio file"])
        self.assertEqual(list(shuffle_db.parse_itunessd(sd_bytes)),
                         [t.metadata.location for t in reloaded.library.snapshot.tracks])
        self.assertFalse((root / ART_DB).exists())

    def test_shuffle_4g_writes_bdhs_v2_with_alac_playlists_and_sd_only_recovery(self):
        root = self.site / "shuffle4"
        with patch.object(system, "volume_ids", return_value=(r"USB\VID_05AC&PID_1303\SHUF4",)):
            dev = make_shuffle_device(root, version=2)
        self.assertEqual((dev.writable, dev.shuffle_version, dev.supports_alac, dev.profile.generation),
                         (True, 2, True, "4th Gen"))
        transfer(dev, [FIXTURES / "tone.mp3", FIXTURES / "lossless.m4a"], self.backups, new_playlist_name="跑步")
        sd_bytes = (root / SD).read_bytes()
        self.assertEqual(sd_bytes[:4], b"bdhs")
        # Header reports 2 tracks and 2 playlists (Master + 跑步).
        track_cnt, pl_cnt = struct.unpack_from("<II", sd_bytes, 12)
        self.assertEqual((track_cnt, pl_cnt), (2, 2))
        reloaded = Device.open(root)
        self.assertEqual([t.metadata.file_format for t in reloaded.library.snapshot.tracks],
                         ["MPEG audio file", "Apple Lossless audio file"])
        self.assertEqual(list(shuffle_db.parse_itunessd(sd_bytes)),
                         [t.metadata.location for t in reloaded.library.snapshot.tracks])

        # Delete iTunesDB so only iTunesSD remains: opening synthesizes the library and still allows adding songs.
        (root / DB).unlink()
        with patch.object(system, "volume_ids", return_value=(r"USB\VID_05AC&PID_1303\SHUF4",)):
            sd_only = Device.open(root)
        self.assertTrue(sd_only.writable and sd_only.synthesized_db)
        self.assertEqual(len(sd_only.library.snapshot.tracks), 2)
        transfer(sd_only, [FIXTURES / "aac.m4a"], self.backups)
        self.assertTrue((root / DB).is_file())
        self.assertEqual(len(shuffle_db.parse_itunessd((root / SD).read_bytes())), 3)

    def _sd_only_with_two_tracks(self, name):
        root = self.site / name
        dev = make_shuffle_device(root, version=2)
        transfer(dev, [FIXTURES / "tone.mp3", FIXTURES / "lossless.m4a"], self.backups)
        full = Device.open(root).library.snapshot
        (root / DB).unlink()
        return root, full

    def test_sd_only_reuses_playlist_ids_and_preserves_membership_order(self):
        root, full = self._sd_only_with_two_tracks("shuffle-order")
        first, second = (t.track_id for t in full.tracks)
        ids = ((1 << 64) - 33, 41)
        playlists = (
            Playlist(ids[0], "Not stored as text on the device", entries=playlist_entries((second, first, second))),
            Playlist(ids[1], "Empty"),
        )
        (root / SD).write_bytes(shuffle_db.build_itunessd(replace(full, playlists=playlists), 2))
        initial = Device.open(root)
        self.assertTrue(initial.writable)
        recovered = initial.library.snapshot
        self.assertEqual(tuple(p.playlist_id for p in recovered.playlists), ids)
        self.assertEqual(tuple(p.name for p in recovered.playlists), ("恢复的歌单 1", "恢复的歌单 2"))
        self.assertEqual(recovered.playlists[0].track_ids,
                         tuple(recovered.tracks[i].track_id for i in (1, 0, 1)))
        self.assertFalse(recovered.playlists[1].entries)

        transfer(initial, [FIXTURES / "aac.m4a"], self.backups)
        after = (root / SD).read_bytes()
        self.assertEqual(len(shuffle_db.parse_itunessd(after)), 3)
        self.assertEqual(shuffle_db.parse_itunessd_playlists(after, 3),
                         (shuffle_db.ShufflePlaylist(ids[0], (1, 0, 1)), shuffle_db.ShufflePlaylist(ids[1], ())))

    def test_sd_only_missing_indexed_media_remains_read_only(self):
        root, full = self._sd_only_with_two_tracks("shuffle-incomplete-media")
        (root / full.tracks[0].metadata.location).unlink()
        before = (root / SD).read_bytes()
        dev = Device.open(root)
        self.assertEqual(dev.readonly_reason, "shuffle_incomplete")
        self.assertEqual(len(dev.library.snapshot.tracks), 1)
        with self.assertRaisesRegex(ValueError, "只读"):
            transfer(dev, [FIXTURES / "aac.m4a"], self.backups)
        self.assertFalse((root / DB).exists())
        self.assertEqual((root / SD).read_bytes(), before)

    def test_sd_only_unreadable_playlist_membership_remains_read_only(self):
        root, full = self._sd_only_with_two_tracks("shuffle-incomplete-playlist")
        playlist = Playlist(11, "Playlist", entries=playlist_entries((full.tracks[0].track_id,)))
        sd = bytearray(shuffle_db.build_itunessd(replace(full, playlists=(playlist,)), 2))
        table, = struct.unpack_from("<I", sd, 40)
        row, = struct.unpack_from("<I", sd, table + 24)
        struct.pack_into("<I", sd, row + 44, len(full.tracks))
        (root / SD).write_bytes(sd)

        dev = Device.open(root)
        self.assertEqual(dev.readonly_reason, "shuffle_incomplete")
        self.assertEqual(len(dev.library.snapshot.tracks), 2)
        with self.assertRaisesRegex(ValueError, "只读"):
            transfer(dev, [FIXTURES / "aac.m4a"], self.backups)
        self.assertFalse((root / DB).exists())
        self.assertEqual((root / SD).read_bytes(), sd)

    def test_sd_only_write_refuses_changed_sd_or_new_database(self):
        root, _ = self._sd_only_with_two_tracks("shuffle-stale")
        sd_path = root / SD
        changed = bytearray(sd_path.read_bytes())
        stale_sd = Device.open(root)
        changed[28] ^= 1  # a valid, different shuffle volume setting
        sd_path.write_bytes(changed)

        with self.assertRaisesRegex(ValueError, "曲库已改变"):
            transfer(stale_sd, [], self.backups, ratings={stale_sd.library.snapshot.tracks[0].track_id: 60})
        self.assertFalse((root / DB).exists())
        self.assertEqual(sd_path.read_bytes(), changed)

        stale_db, fresh = Device.open(root), Device.open(root)
        transfer(fresh, [FIXTURES / "aac.m4a"], self.backups)
        before_db, before_sd = (root / DB).read_bytes(), sd_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "曲库已改变"):
            transfer(stale_db, [], self.backups, ratings={stale_db.library.snapshot.tracks[0].track_id: 60})
        self.assertEqual(((root / DB).read_bytes(), sd_path.read_bytes()), (before_db, before_sd))
        self.assertEqual(len(Device.open(root).library.snapshot.tracks), 3)

    def test_models_tested_on_real_hardware_are_proven(self):
        for model, proven in (("MC293", True), ("MA444", True), ("MA002", False), ("MB754", False)):
            root = self.site / f"proven-{model}"
            dev = make_unsigned_device(root, model)
            self.assertEqual(dev.profile.proven, proven, model)  # classic, video 5.5, video 5, nano 4

    def test_shuffle_4g_is_proven_and_keeps_covers_in_the_files_it_cannot_show(self):
        import shutil
        from mutagen.id3 import ID3
        from music_import import scan_inputs
        root = self.site / "shuffle4-covers"
        with patch.object(system, "volume_ids", return_value=(r"USB\VID_05AC&PID_1303\SHUF4",)):
            dev = make_shuffle_device(root, version=2)
        self.assertEqual((dev.profile.proven, dev.supports_covers), (True, False))
        album = self.site / "album"
        album.mkdir()
        song = album / "01.mp3"
        shutil.copy(FIXTURES / "tone.mp3", song)
        from PIL import Image
        Image.new("RGB", (300, 300), "teal").save(album / "cover.jpg")  # a folder cover, not yet in the file
        songs, errors = scan_inputs([song], {}, lambda _: None, lambda: False)
        self.assertEqual((errors, songs[0].cover is not None, songs[0].original_cover), ([], True, None))
        with patch.object(system, "volume_ids", return_value=(r"USB\VID_05AC&PID_1303\SHUF4",)):
            transfer(dev, [song], self.backups, reviewed={song: songs[0]})
        sent = next((root / MUSIC).rglob("*.mp3"))
        self.assertEqual(len(ID3(sent).getall("APIC")), 1)  # for when the songs are exported elsewhere
        self.assertFalse((root / ART_DB).exists())  # the shuffle itself gets no thumbnails
        with patch.object(system, "volume_ids", return_value=(r"USB\VID_05AC&PID_1302\SHUF3",)):
            self.assertFalse(Device.open(root).profile.proven)  # 3rd gen: not confirmed yet

    def test_shuffle_with_only_itunessd_settles_an_interrupted_batch(self):
        root = self.site / "shuffle-sd"

        def opened():
            with patch.object(system, "volume_ids", return_value=(r"USB\VID_05AC&PID_1303\SHUF4",)):
                return Device.open(root)

        with patch.object(system, "volume_ids", return_value=(r"USB\VID_05AC&PID_1303\SHUF4",)):
            transfer(make_shuffle_device(root, version=2), [FIXTURES / "tone.mp3"], self.backups)
        (root / DB).unlink()  # only iTunesSD is left
        dev = opened()
        self.assertTrue(dev.synthesized_db)
        kept = root / dev.library.snapshot.tracks[0].metadata.location
        before_sd = (root / SD).read_bytes()

        def abort(msg):
            if msg == "提交曲库…":
                raise SystemExit()

        def interrupt_adding_a_song():
            device = opened()
            with self.assertRaises(SystemExit):
                transfer(device, [FIXTURES / "aac.m4a"], self.backups, report=abort)
            self.assertNotEqual((root / SD).read_bytes(), before_sd)  # the new iTunesSD is already in place
            return device

        def assert_settled():
            self.assertFalse((root / STAGE).exists())
            self.assertEqual((root / SD).read_bytes(), before_sd)
            self.assertTrue(kept.is_file())
            self.assertEqual(list((root / MUSIC).rglob("*.m4a")), [])

        # Settled with the device as it was read before the batch. The lock holds iTunesSD here, and Windows
        # would not let the rollback replace it.
        recover_interrupted(interrupt_adding_a_song(), self.backups)
        assert_settled()

        # After reconnecting, the device is read from the iTunesSD the batch published, so it lists the song
        # that is about to be rolled back. Writing on top of that is refused; settling still takes one step.
        interrupt_adding_a_song()
        reopened = opened()
        self.assertEqual(len(reopened.library.snapshot.tracks), 2)
        with self.assertRaisesRegex(ValueError, "恢复中断操作"):
            transfer(reopened, [FIXTURES / "lossless.m4a"], self.backups)
        recover_interrupted(reopened, self.backups)
        assert_settled()

        fresh = opened()
        self.assertEqual(len(fresh.library.snapshot.tracks), 1)
        transfer(fresh, [FIXTURES / "aac.m4a"], self.backups)
        self.assertEqual(len(shuffle_db.parse_itunessd((root / SD).read_bytes())), 2)

    def test_shuffle_3g_and_unidentified_v2_support_alac(self):
        root = self.site / "shuffle3"
        with patch.object(system, "volume_ids", return_value=(r"USB\VID_05AC&PID_1302\SHUF3",)):
            dev = make_shuffle_device(root, version=2)
        self.assertEqual((dev.writable, dev.shuffle_version, dev.supports_alac, dev.profile.generation, dev.profile.shape),
                         (True, 2, True, "3rd Gen", "shuffle3"))
        transfer(dev, [FIXTURES / "lossless.m4a"], self.backups)
        reloaded = Device.open(root)
        self.assertEqual([t.metadata.file_format for t in reloaded.library.snapshot.tracks],
                         ["Apple Lossless audio file"])
        # Even without a USB PID, a bdhs v2 iTunesSD identifies 3G/4G (ALAC-capable), while v1 is 1G/2G (no ALAC).
        with patch.object(system, "volume_ids", return_value=()):
            v2_no_usb = Device.open(root)
            v1_root = self.site / "shuffle_v1_no_usb"
            v1_no_usb = make_shuffle_device(v1_root, version=1)
        self.assertTrue(v2_no_usb.supports_alac)
        self.assertFalse(v1_no_usb.supports_alac)

    def test_all_device_shapes_and_finishes_render(self):
        for shape in SHAPES:
            for finish in (None, "Silver", "White", "Graphite", "Space Gray", "Slate", "Gold", "U2", "Blue"):
                img = player_image(56, finish, shape)
                self.assertEqual(img.height, 56)
                self.assertGreater(img.width, 10)


if __name__ == "__main__":
    unittest.main()
