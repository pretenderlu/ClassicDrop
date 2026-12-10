import logging
import os
from dataclasses import replace
from pathlib import Path
import plistlib
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "vendor")]
os.environ.setdefault("CLASSICDROP_LANGUAGE", "zh")  # the tests read the Chinese interface
from mutagen.easyid3 import EasyID3
from iPodDB.library import IPodLibrary, WriteTarget, WriteChecksum, create_empty_library
from iPodDB.iTunesDB.writer.signature import sign_hash58, sign_hash72, verify_hash58, verify_hash72
from library import DB, MUSIC, Device, fingerprint, playlist_edit
from transfer import STAGE, device_lock, export_tracks, recover_interrupted, transfer

logging.disable(logging.WARNING)
GUID = bytes.fromhex("0011223344556677")
FIXTURES = ROOT / "tests" / "fixtures"


def mock_device(root, model=None):
    """An empty signed library. model is the catalog number the device reports, such as MB754 for a nano."""
    (root / DB).parent.mkdir(parents=True)
    (root / MUSIC / "F00").mkdir(parents=True)
    info = root / "iPod_Control/Device/SysInfoExtended"
    info.parent.mkdir()
    info.write_bytes(plistlib.dumps({"FireWireGUID": int.from_bytes(GUID, "big"), **({"ModelNumStr": model} if model else {})}))
    target = WriteTarget(checksum=WriteChecksum.HASH58, firewire_guid=GUID, database_version=0x30)
    prepared = create_empty_library("测试 iPod", target, supports_podcasts=True).prepared
    (root / DB).write_bytes(prepared.itunes)
    return Device.open(root)


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.site = Path(self.temp.name)
        self.root = self.site / "ipod"
        self.backups = self.site / "backups"
        self.device = mock_device(self.root)
        self.audio = FIXTURES / "tone.mp3"

    def send(self, files, **kw):
        return transfer(self.device, files, self.backups, **kw)

    def refresh(self):
        self.device = Device.open(self.root)
        return self.device.library.snapshot

    def test_three_formats_backup_export_and_repeat(self):
        original = self.device.original
        files = [self.audio, FIXTURES / "aac.m4a", FIXTURES / "lossless.m4a"]
        added, skipped, backup = self.send(files + [self.audio])
        self.assertEqual((added, skipped), (3, 1))
        self.assertEqual(backup.read_bytes(), original)
        snapshot = self.refresh()
        self.assertEqual([t.artist for t in snapshot.tracks], ["测试歌手"] * 3)
        for f, t in zip(files, snapshot.tracks, strict=True):
            self.assertEqual(fingerprint(f), fingerprint(self.root / t.metadata.location))
        self.assertTrue(verify_hash58(self.device.original, GUID))
        self.assertEqual(self.send(files), (0, 3, None))
        self.assertEqual((self.root / DB).read_bytes(), self.device.original)
        out = self.site / "export"
        out.mkdir()
        self.assertEqual(export_tracks(self.device, snapshot.tracks, out), 3)
        self.assertEqual(export_tracks(self.device, snapshot.tracks, out), 0)
        self.assertEqual({fingerprint(p) for p in out.iterdir()}, {fingerprint(p) for p in files})

    def test_saving_names_each_step_of_building_the_library(self):
        # A 10,000-song library takes about 45 s to rebuild; one unchanging line gave no sign of progress.
        import library
        seen = []
        self.send([self.audio], report=seen.append)
        steps = [m for m in seen if m.startswith("生成曲库 · ")]
        self.assertIn("生成曲库 · 生成新曲库…", steps)
        self.assertEqual(steps[-1], "生成曲库 · 重新读取并核对新曲库…")
        self.refresh()
        seen.clear()
        with patch.object(library, "LARGE_LIBRARY", 1):
            self.send([FIXTURES / "aac.m4a"], report=seen.append)
        self.assertIn("生成曲库 · 重新读取并核对新曲库…（曲库共 2 首，这一步可能要几十秒）", seen)

    def test_manage_playlist_and_tags(self):
        self.send([self.audio, FIXTURES / "aac.m4a"])
        snapshot = self.refresh()
        first, second = (t.track_id for t in snapshot.tracks)
        self.send([], desired=playlist_edit(snapshot, [first], name="通勤"))
        snapshot = self.refresh()
        playlist_id = snapshot.playlists[0].playlist_id
        self.assertEqual(snapshot.playlists[0].track_ids, (first,))
        self.send([], desired=playlist_edit(snapshot, [first, second], playlist_id=playlist_id))
        snapshot = self.refresh()
        self.assertEqual(snapshot.playlists[0].track_ids, (first, second))
        self.send([], desired=playlist_edit(snapshot, [first], playlist_id=playlist_id, remove=True))
        snapshot = self.refresh()
        self.assertEqual(snapshot.playlists[0].track_ids, (second,))
        old = snapshot.tracks[0]
        changed = replace(old, title="新标题", artist="新歌手", album="新专辑")
        self.send([], desired=replace(snapshot, tracks=(changed, snapshot.tracks[1])))
        after = self.refresh()
        self.assertEqual((after.tracks[0].title, after.tracks[0].artist, after.tracks[0].album),
                         ("新标题", "新歌手", "新专辑"))
        self.assertEqual(after.playlists[0].track_ids, (second,))
        self.assertEqual(fingerprint(self.root / old.metadata.location), fingerprint(self.audio))

    def test_55_track_batch_with_existing_library_and_play_counts(self):
        self.send([self.audio])
        before = self.refresh()
        self.send([], desired=playlist_edit(before, [before.tracks[0].track_id], name="原歌单"))
        before = self.refresh()
        counts = self.root / "iPod_Control/iTunes/Play Counts"
        counts.write_bytes(b"mhdp" + (16).to_bytes(4, "little") + (16).to_bytes(4, "little")
                           + (1).to_bytes(4, "little") + bytes(16))
        files = []
        for n in range(55):
            p = self.site / f"{n:02}.mp3"
            shutil.copyfile(self.audio, p)
            tags = EasyID3(p)
            tags["title"] = f"新歌 {n}"
            tags.save(p)
            files.append(p)
        self.assertEqual(self.send(files)[:2], (55, 0))
        after = self.refresh()
        self.assertEqual(len(after.tracks), 56)
        self.assertEqual(after.tracks[0].ipod.db_track_id, before.tracks[0].ipod.db_track_id)
        self.assertEqual(after.playlists, before.playlists)
        self.assertEqual(counts.stat().st_size, 32)
        self.assertEqual(self.send(files)[:2], (0, 55))

    def test_contention_invalid_audio_and_read_only(self):
        original = self.device.original
        with device_lock(self.device), self.assertRaises(OSError):
            self.send([self.audio])
        fake = self.site / "not_music.mp3"
        fake.write_bytes(b"fake")
        with self.assertRaises(ValueError):
            self.send([self.audio, fake])
        (self.root / "iPod_Control/Device/SysInfoExtended").unlink()
        ro = Device.open(self.root)
        self.assertIsNone(ro.guid)
        self.assertEqual(ro.readonly_reason, "not_volume")
        with self.assertRaisesRegex(ValueError, "16 位十六进制"):
            Device.open(self.root, "not-a-guid")
        with self.assertRaisesRegex(ValueError, "校验不匹配"):
            Device.open(self.root, "deadbeefdeadbeef")
        self.assertEqual(Device.open(self.root, GUID.hex()).guid, GUID)
        self.assertEqual((self.root / DB).read_bytes(), original)
        self.assertEqual(list((self.root / MUSIC).rglob("*.mp3")), [])

    def test_readonly_reasons_cover_unsigned_mismatch_and_usb_failures(self):
        import system
        from library import readonly_explanation, readonly_log_detail, readonly_message
        info = self.root / "iPod_Control/Device/SysInfoExtended"
        # 1. Wrong GUID stored on device -> guid_mismatch
        info.write_bytes(plistlib.dumps({"FireWireGUID": 0x1122334455667788}))
        mismatch = Device.open(self.root)
        self.assertEqual((mismatch.guid, mismatch.readonly_reason, mismatch.guid_candidates), (None, "guid_mismatch", 1))
        self.assertIn("校验不匹配", readonly_message(mismatch))
        self.assertIn("iTunes", readonly_explanation(mismatch))
        # 2. Volume root without SysInfo: no hardware ids vs non-Apple USB disk
        info.unlink()
        with patch.object(system, "is_volume_root", return_value=True):
            with patch.object(system, "volume_ids", return_value=()):
                no_hw = Device.open(self.root)
            self.assertEqual(no_hw.readonly_reason, "no_hardware_id")
            self.assertIn("硬件标识", readonly_message(no_hw))
            with patch.object(system, "volume_ids", return_value=("DISK:disk4", "USBSTOR\\DISK&VEN_GENERIC")):
                no_apple = Device.open(self.root)
            self.assertEqual(no_apple.readonly_reason, "no_apple_usb")
            self.assertIn("Apple iPod", readonly_message(no_apple))
            self.assertIn("读卡器", readonly_explanation(no_apple))
            self.assertIn("原因=no_apple_usb", readonly_log_detail(no_apple))
            self.assertNotIn(GUID.hex(), readonly_log_detail(no_apple))
        # 3. Signed model (e.g. classic) with missing signature -> readonly unsigned; unknown scheme -> unsupported
        info.write_bytes(plistlib.dumps({"ModelNumStr": "MC293"}))
        raw = bytearray(self.device.original)
        raw[48:50] = (0).to_bytes(2, "little")
        (self.root / DB).write_bytes(bytes(raw))
        unsigned = Device.open(self.root)
        self.assertEqual((unsigned.writable, unsigned.readonly_reason, unsigned.signature_scheme), (False, "unsigned", 0))
        self.assertIn("签名", readonly_message(unsigned))
        with self.assertRaisesRegex(ValueError, "签名状态"):
            Device.open(self.root, GUID.hex())
        info.unlink()
        raw[48:50] = (9).to_bytes(2, "little")
        (self.root / DB).write_bytes(bytes(raw))
        other = Device.open(self.root)
        self.assertEqual((other.writable, other.readonly_reason, other.signature_scheme), (False, "unsupported_signature", 9))
        self.assertIn("不支持的签名", readonly_message(other))

    def test_invalid_usb_serial_mac_ipod_plist_and_windows_scsi_guid_fallback(self):
        from datetime import datetime, timezone
        import library
        import system
        from library import readonly_explanation, readonly_message

        info = self.root / "iPod_Control/Device/SysInfoExtended"
        info.unlink()
        short_usb = ("DISK:disk4", r"USB\VID_05AC&PID_1261\0000005BCD15")
        plist_file = self.site / "com.apple.iPod.plist"

        # 1. Apple iPod USB with truncated 12-char serial and no fallback -> invalid_usb_serial (not no_apple_usb).
        with patch.object(system, "is_volume_root", return_value=True), \
                patch.object(system, "volume_ids", return_value=short_usb), \
                patch.object(system, "MAC", True), \
                patch.object(system, "WINDOWS", False), \
                patch.object(library, "_mac_ipod_plist_path", return_value=plist_file):
            dev = Device.open(self.root)
            self.assertIn("com.apple.iPod.plist", readonly_explanation(dev))
        self.assertEqual((dev.writable, dev.readonly_reason, dev.guid_candidates), (False, "invalid_usb_serial", 0))
        self.assertIn("不是 16 位 GUID", readonly_message(dev))

        # 2. macOS com.apple.iPod.plist with only an unrelated device must NOT cause a false guid_mismatch.
        plist_file.write_bytes(plistlib.dumps({
            "Devices": {
                "1122334455667788": {"ID": "1122334455667788", "Connected": datetime(2026, 11, 29, tzinfo=timezone.utc)},
            }
        }))
        with patch.object(system, "is_volume_root", return_value=True), \
                patch.object(system, "volume_ids", return_value=short_usb), \
                patch.object(system, "MAC", True), \
                patch.object(system, "WINDOWS", False), \
                patch.object(library, "_mac_ipod_plist_path", return_value=plist_file):
            still_ro = Device.open(self.root)
        self.assertEqual((still_ro.writable, still_ro.readonly_reason), (False, "invalid_usb_serial"))

        # 3. macOS com.apple.iPod.plist containing the real matching 16-hex GUID unlocks writable automatically.
        plist_file.write_bytes(plistlib.dumps({
            "Devices": {
                "1122334455667788": {"ID": "1122334455667788", "Connected": datetime(2025, 1, 1, tzinfo=timezone.utc)},
                GUID.hex().upper(): {"ID": GUID.hex().upper(), "Connected": datetime(2026, 11, 30, tzinfo=timezone.utc)},
            }
        }))
        with patch.object(system, "is_volume_root", return_value=True), \
                patch.object(system, "volume_ids", return_value=short_usb), \
                patch.object(system, "MAC", True), \
                patch.object(system, "WINDOWS", False), \
                patch.object(library, "_mac_ipod_plist_path", return_value=plist_file):
            unlocked = Device.open(self.root)
        self.assertTrue(unlocked.writable)
        self.assertEqual(unlocked.guid, GUID)

        # 4. Windows SCSI SysInfoExtended fallback also rescues truncated USB serials automatically.
        scsi_xml = plistlib.dumps({"FireWireGUID": GUID.hex().upper(), "ModelNumStr": "MC293"})
        with patch.object(system, "is_volume_root", return_value=True), \
                patch.object(system, "volume_ids", return_value=short_usb), \
                patch.object(system, "WINDOWS", True), \
                patch.object(system, "MAC", False), \
                patch.object(system, "scsi_sysinfo", return_value=scsi_xml):
            win_unlocked = Device.open(self.root)
        self.assertTrue(win_unlocked.writable)
        self.assertEqual(win_unlocked.guid, GUID)

    def test_guid_found_only_over_scsi_is_noted_in_sysinfo_for_the_next_computer(self):
        from contextlib import ExitStack
        import library
        import system

        with patch.object(system, "is_volume_root", return_value=True):
            self.send([self.audio])  # the GUID is in SysInfoExtended: nothing to note
        sysinfo = self.root / library.SYSINFO
        self.assertFalse(sysinfo.exists())

        (self.root / "iPod_Control/Device/SysInfoExtended").unlink()
        sysinfo.write_bytes(b"ModelNumStr: MC293\r\nFirewireGuid: 0x1122334455667788\r\n")  # a stale line
        short_usb = ("DISK:disk4", r"USB\VID_05AC&PID_1261\0000005BCD15")
        scsi_xml = plistlib.dumps({"FireWireGUID": GUID.hex().upper(), "ModelNumStr": "MC293"})
        def as_windows():
            # Only opening the device acts as Windows; the write itself runs on the host's own platform code.
            stack = ExitStack()
            for item in (patch.object(system, "is_volume_root", return_value=True),
                         patch.object(system, "volume_ids", return_value=short_usb),
                         patch.object(system, "WINDOWS", True), patch.object(system, "MAC", False),
                         patch.object(system, "scsi_sysinfo", return_value=scsi_xml)):
                stack.enter_context(item)
            return stack
        with as_windows():
            self.device = Device.open(self.root)
        self.assertEqual((self.device.writable, self.device.guid_on_device), (True, False))
        with patch.object(system, "is_volume_root", return_value=True):
            self.send([FIXTURES / "aac.m4a"])
        noted = b"ModelNumStr: MC293\r\nFirewireGuid: 0x" + GUID.hex().upper().encode() + b"\r\n"
        self.assertEqual(sysinfo.read_bytes(), noted)
        with as_windows():
            again = Device.open(self.root)
        with patch.object(system, "is_volume_root", return_value=True):
            self.assertFalse(library.remember_guid(again))  # already noted: left alone
        self.assertEqual(list(sysinfo.parent.glob("SysInfo.*")), [])

        # A Mac, which has no SCSI path and has never seen this iPod, now finds the GUID on the iPod itself.
        with patch.object(system, "is_volume_root", return_value=True), \
                patch.object(system, "volume_ids", return_value=short_usb), \
                patch.object(system, "MAC", True), patch.object(system, "WINDOWS", False), \
                patch.object(library, "_mac_ipod_plist_path", return_value=self.site / "none.plist"):
            on_mac = Device.open(self.root)
        self.assertEqual((on_mac.writable, on_mac.guid, on_mac.guid_on_device), (True, GUID, True))

    def test_interruption_before_and_after_commit(self):
        files = [self.audio, FIXTURES / "aac.m4a"]
        def crash(message):
            if "2/2" in message and message.startswith("复制"):
                raise SystemExit()
        with self.assertRaises(SystemExit):
            self.send(files, report=crash)
        self.assertEqual((self.root / DB).read_bytes(), self.device.original)
        self.assertTrue((self.root / STAGE).exists())
        self.assertEqual(len(list((self.root / MUSIC).rglob("*.mp3"))), 1)
        recover_interrupted(self.device)
        self.assertFalse((self.root / STAGE).exists())
        self.assertEqual(list((self.root / MUSIC).rglob("*.mp3")), [])
        from transfer import recover
        def crash_after_commit(dev, backups=None):
            if (self.root / DB).read_bytes() != dev.original:
                raise SystemExit()
            recover(dev, backups)
        with patch("transfer.recover", side_effect=crash_after_commit), self.assertRaises(SystemExit):
            self.send(files)
        self.assertEqual(len(self.refresh().tracks), 2)
        recover_interrupted(self.device)
        self.assertEqual(self.send(files)[:2], (0, 2))

    def test_cancelling_before_the_commit_leaves_the_device_as_it_was(self):
        from progress import Cancelled
        from transfer import transfer_with_duplicates
        self.send([self.audio])
        before_db = (self.root / DB).read_bytes()
        before_files = sorted(p.name for p in (self.root / MUSIC).rglob("*") if p.is_file())
        wav = self.site / "convert.wav"
        from test_formats_playlists import write_wave
        write_wave(wav)
        files = [FIXTURES / "aac.m4a", FIXTURES / "lossless.m4a", wav]
        formats = {wav: "alac"}

        def stop_at(prefix, *, after=1):
            seen = []

            def report(line):
                seen.append(line)

            def cancelled():
                return sum(1 for line in seen if line.startswith(prefix)) >= after
            return report, cancelled, seen

        for prefix, after in (("正在转换", 1), ("检查媒体", 2), ("复制并校验", 2), ("复制并校验", 3)):
            with self.subTest(stage=prefix, after=after):
                self.refresh()
                report, cancelled, seen = stop_at(prefix, after=after)
                with self.assertRaises(Cancelled):
                    transfer(self.device, files, self.backups, report, formats=formats, cancelled=cancelled)
                self.assertFalse(any(getattr(line, "committing", False) for line in seen))
                self.assertEqual((self.root / DB).read_bytes(), before_db)
                self.assertFalse((self.root / STAGE).exists())
                self.assertEqual(sorted(p.name for p in (self.root / MUSIC).rglob("*") if p.is_file()), before_files)

        # Copy lines carry bytes for a speed; the commit line says it can no longer be stopped.
        self.refresh()
        seen, asked_after_commit = [], []

        def report(line):
            seen.append(line)

        def cancelled():
            if any(getattr(line, "committing", False) for line in seen):
                asked_after_commit.append(True)
            return False
        self.assertEqual(transfer(self.device, files[:2], self.backups, report, cancelled=cancelled)[:2], (2, 0))
        copying = [line for line in seen if line.startswith("复制并校验")]
        self.assertTrue(copying and all(line.total_bytes for line in copying))
        self.assertEqual([str(line) for line in seen if getattr(line, "committing", False)], ["提交曲库…"])
        self.assertEqual(asked_after_commit, [])

        # The path the window uses, with duplicate handling, passes it on as well.
        from music_import import scan_inputs
        snap = self.refresh()
        songs, errors = scan_inputs([wav], {}, lambda _: None, lambda: False)
        self.assertEqual(errors, [])
        with self.assertRaises(Cancelled):
            transfer_with_duplicates(self.device, {s.key: s for s in songs}, self.backups, cancelled=lambda: True)
        self.assertEqual(self.refresh(), snap)

    def test_dual_signature_and_stale_device(self):
        iv, random = bytes(range(16)), bytes(range(20, 32))
        dual = sign_hash58(sign_hash72(self.device.original, iv, random, hashing_scheme=1), GUID)
        (self.root / DB).write_bytes(dual)
        with self.assertRaises(ValueError):
            self.send([self.audio])
        self.refresh()
        self.send([self.audio])
        final = (self.root / DB).read_bytes()
        self.assertTrue(verify_hash72(final, iv, random, hashing_scheme=1))
        self.assertTrue(verify_hash58(final, GUID))
        self.assertEqual(len(IPodLibrary(final).snapshot.tracks), 1)

    def test_repairs_corrupt_legacy_sort36_album_index_and_formats_write_issues(self):
        """Legacy iTunesDB files with stale/truncated/noncontiguous Sort 36 (from 3rd-party tools) self-heal on write."""
        from iPodDB.iTunesDB.builder.build_iTunesDB import new_itunes_chunk
        from iPodDB.iTunesDB.parser.parse_iTunesDB import parse_iTunesDB
        from iPodDB.iTunesDB.writer.write_iTunesDB import write_iTunesDB
        from iPodDB.iTunesDB.shared.chunk_defs.mhip import MhipHeader
        from iPodDB.iTunesDB.shared.chunk_defs.mhod import DEFINITION as MHOD, MhodHeader
        from iPodDB.iTunesDB.shared.chunk_defs.mhod_payloads.library_index_mhod import (
            MhodLibraryIndexPayload, MhodLibraryIndexPrefix,
        )
        from iPodDB.library._album_index import is_album_index
        from iPodDB.library._playlist_datasets import is_master, playlist_rows
        from iPodDB.library.writing import WriteIssue

        # 1. Seed 3 tracks across 2 albums + a user playlist.
        t1, t2, t3 = self.audio, FIXTURES / "aac.m4a", FIXTURES / "lossless.m4a"
        self.send([t1, t2, t3], new_playlist_name="TOEFL2")
        snap = self.refresh()
        self.assertEqual(len(snap.tracks), 3)
        # Put track 0 and track 2 into the same album "Album A" and track 1 into "Album B".
        edited = (
            replace(snap.tracks[0], title="01 第一天", artist="老师", album="Album A"),
            replace(snap.tracks[1], title="02 第二天", artist="老师", album="Album B"),
            replace(snap.tracks[2], title="03 第三天", artist="老师", album="Album A"),
        )
        transfer(self.device, [], self.backups, desired=replace(snap, tracks=edited))
        self.refresh()

        def inject_sort36(indices):
            doc = parse_iTunesDB((self.root / DB).read_bytes())
            for kind, sel in playlist_rows(doc):
                master = sel.chunk
                if not is_master(kind, master.header):
                    continue
                children = [c for c in master.children if not is_album_index(c)]
                chunk = new_itunes_chunk(
                    MHOD, MhodHeader(mhod_type=52),
                    prefix=MhodLibraryIndexPrefix(sort_type=36),
                    payload=MhodLibraryIndexPayload(tuple(indices), b""),
                )
                pos = next((i for i, c in enumerate(children) if isinstance(c.header, MhipHeader)), len(children))
                children.insert(pos, chunk)
                doc = doc.replace_chunk(sel, replace(master, children=tuple(children)))
            (self.root / DB).write_bytes(sign_hash58(write_iTunesDB(doc), GUID))
            return self.refresh()

        def read_sort36_payloads():
            doc = parse_iTunesDB((self.root / DB).read_bytes())
            out = []
            for kind, sel in playlist_rows(doc):
                if is_master(kind, sel.chunk.header):
                    out.extend(c.payload.indices for c in sel.chunk.children if is_album_index(c))
            return out

        # Case A: Truncated Sort 36 (2 entries for 3 tracks -> previously raised
        # "Sort 36 must cover each Master Playlist position exactly once." twice).
        snap = inject_sort36((0, 1))
        transfer(self.device, [], self.backups, desired=replace(
            snap, tracks=(replace(snap.tracks[0], title="01 第一天（已改）"), *snap.tracks[1:])
        ))
        self.refresh()
        repaired = read_sort36_payloads()
        self.assertTrue(repaired)
        for idxs in repaired:
            self.assertEqual(sorted(idxs), [0, 1, 2])
            self.assertEqual(idxs, (0, 2, 1))  # Album A (0, 2) contiguous before Album B (1)

        # Case B: Duplicate / out-of-range Sort 36 + non-contiguous albums, then delete one track.
        snap = inject_sort36((0, 0, 99))
        transfer(self.device, [], self.backups, remove_ids=[snap.tracks[1].track_id])
        after_del = self.refresh()
        self.assertEqual(len(after_del.tracks), 2)
        for idxs in read_sort36_payloads():
            self.assertEqual(sorted(idxs), [0, 1])

        # Case C: Non-contiguous album order in Sort 36, then edit tags.
        self.send([t2])
        snap = self.refresh()
        snap = inject_sort36((0, 2, 1))  # splits Album A (0, 1) around track 2
        transfer(self.device, [], self.backups, desired=replace(
            snap, tracks=(*snap.tracks[:-1], replace(snap.tracks[-1], title="新曲目"))
        ))
        self.refresh()
        for idxs in read_sort36_payloads():
            self.assertEqual(sorted(idxs), [0, 1, 2])

        # Friendly Chinese formatting deduplicates repeated messages and translates Sort 36 errors.
        import library
        formatted = library._friendly_write_issues([
            WriteIssue("library.album_index", "Sort 36 must cover each Master Playlist position exactly once."),
            WriteIssue("library.album_index", "Sort 36 must cover each Master Playlist position exactly once."),
        ])
        self.assertIn("设备原有曲库排序索引结构异常", formatted)
        self.assertEqual(formatted.count("设备原有曲库排序索引结构异常"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
