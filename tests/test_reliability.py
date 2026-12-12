import gc
import json
import os
import plistlib
import shutil
import sys
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from test_classicdrop import FIXTURES, GUID, ROOT, mock_device
from test_native_covers import covered_m4a

sys.path.insert(0, str(ROOT))
import app
from iPodDB.ArtworkDB.parser.parse_ArtworkDB import parse_ArtworkDB
from iPodDB.ArtworkDB.shared.chunk_defs.mhii import MhiiHeader as ArtMhiiHeader
from iPodDB.ArtworkDB.writer.write_ArtworkDB import write_ArtworkDB
from iPodDB.iTunesDB.parser.parse_iTunesDB import parse_iTunesDB
from iPodDB.iTunesDB.shared.chunk_defs.mhit import MhitHeader
from iPodDB.iTunesDB.shared.chunk_defs.mhsd import MhsdHeader
from iPodDB.iTunesDB.writer.signature import sign_hash58, verify_hash58
from iPodDB.iTunesDB.writer.write_iTunesDB import write_iTunesDB
from iPodDB.library import PhotoAlbumKind, WriteChecksum, WriteIssue, WriteTarget, create_empty_library
from iPodDB.PhotosDB.parser.parse_PhotosDB import parse_PhotosDB
from iPodDB.PhotosDB.shared.constants import PhotosDatasetType
from iPodDB.PhotosDB.writer.write_PhotosDB import write_PhotosDB
from library import DB, MUSIC, Device, _friendly_write_issues, is_podcast, rename_device
from music_import import DRM_AUDIO_MESSAGE, scan_inputs
import native_covers
import native_photos
from native_photos import PHOTO_STAGE
import transfer as tr


def _make_window(testcase):
    window = app.TkinterDnD.Tk()

    def cleanup():
        try:
            for timer in window.tk.call("after", "info"):
                try:
                    window.after_cancel(timer)
                except (TypeError, app.tk.TclError):
                    window.tk.call("after", "cancel", timer)
        except Exception:
            pass
        if window.winfo_exists():
            window.destroy()
        gc.collect()

    testcase.addCleanup(cleanup)
    window.geometry("1100x700+28000+28000")
    return window


def _settle(testcase, window, ui, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        window.update()
        if not ui.busy:
            window.update()
            return
        time.sleep(0.01)
    testcase.fail("GUI operation timed out")


class BackupRetentionAndUnverifiedGateTests(unittest.TestCase):
    def test_backup_retention_prunes_oldest_and_respects_pending_recovery_journals(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")
            dev_dir = backups / dev.backup_key
            photos_dir = dev_dir / "Photos"
            photos_dir.mkdir(parents=True)
            other_dir = backups / "other-device-key"

            base_time = time.time() - 3600
            for idx in range(8):
                snap_dir = dev_dir / f"snap{idx:04d}"
                snap_dir.mkdir(parents=True)
                f = snap_dir / "iTunesDB"
                f.write_bytes(b"M" * (4096 + idx))
                ts = base_time + idx * 60
                os.utime(f, (ts, ts))
                os.utime(snap_dir, (ts, ts))

                pf = photos_dir / f"Photo Database-hash{idx:04d}"
                pf.write_bytes(b"P" * (2048 + idx))
                os.utime(pf, (ts, ts))

            for idx in range(7):
                od = other_dir / f"other{idx:04d}"
                od.mkdir(parents=True)
                f = od / "iTunesDB"
                f.write_bytes(b"O" * 1024)
                ts = base_time + idx * 60
                os.utime(f, (ts, ts))
                os.utime(od, (ts, ts))

            # Clean state: 8 music + 8 photo + 7 offline = 23 total; keeping 3 per type -> 5+5+4 = 14 removable.
            summary = tr.backup_summary(backups, device=dev, keep=3, all_devices=True)
            self.assertEqual(summary.total_snapshots, 23)
            self.assertEqual(summary.removable_snapshots, 14)
            self.assertGreater(summary.removable_bytes, 0)
            self.assertFalse(summary.skipped_pending_device)

            # Strict safety red line: pending music STAGE must skip active device completely.
            stage_dir = root / tr.STAGE
            stage_dir.mkdir(parents=True)
            try:
                summary_pending = tr.backup_summary(backups, device=dev, keep=3, all_devices=True)
                self.assertTrue(summary_pending.skipped_pending_device)
                self.assertEqual(summary_pending.removable_snapshots, 4)  # offline device only
                self.assertEqual(tr.prune_backups(backups, device=dev, keep=3, all_devices=False), (0, 0))
            finally:
                stage_dir.rmdir()

            # Pending PHOTO_STAGE must also block active device pruning.
            photo_stage = root / PHOTO_STAGE
            photo_stage.mkdir(parents=True)
            try:
                self.assertEqual(tr.prune_backups(backups, device=dev, keep=3, all_devices=False), (0, 0))
            finally:
                photo_stage.rmdir()

            # Pending REPLACE_JOURNAL must also block active device pruning.
            replace_journal = root / tr.REPLACE_JOURNAL
            replace_journal.write_text('{"version":1,"pairs":[]}', encoding="utf8")
            try:
                self.assertEqual(tr.prune_backups(backups, device=dev, keep=3, all_devices=False), (0, 0))
            finally:
                replace_journal.unlink()

            # Protected snapshot key stays even if it is the oldest; oldest unprotected snapshots are removed.
            removed, freed = tr.prune_backups(
                backups, device=dev, keep=3, all_devices=False,
                protected_keys=frozenset({"snap0000"}),
                protected_photo_shas=frozenset({"hash0000"}),
            )
            self.assertEqual(removed, 8)  # 4 music + 4 photo
            self.assertGreater(freed, 0)
            remaining_music = sorted(p.name for p in dev_dir.iterdir() if p.is_dir() and p.name != "Photos")
            self.assertEqual(remaining_music, ["snap0000", "snap0005", "snap0006", "snap0007"])
            remaining_photos = sorted(p.name for p in photos_dir.iterdir())
            self.assertEqual(
                remaining_photos,
                [
                    "Photo Database-hash0000",
                    "Photo Database-hash0005",
                    "Photo Database-hash0006",
                    "Photo Database-hash0007",
                ],
            )
            # Offline device untouched when all_devices=False.
            self.assertEqual(len(list(other_dir.iterdir())), 7)

            # Automatic pruning after transfer() keeps at most DEFAULT_BACKUP_KEEP snapshots.
            auto_backups = site / "auto_backups"
            with patch.object(tr, "DEFAULT_BACKUP_KEEP", 2):
                cur = Device.open(root)
                last_backup = None
                for i in range(4):
                    desired = rename_device(cur.library.snapshot, f"测试机-{i}")
                    _, _, last_backup = tr.transfer(cur, (), auto_backups, desired=desired)
                    cur = Device.open(root)
                    time.sleep(0.02)
                kept = [p for p in (auto_backups / cur.backup_key).iterdir() if p.is_dir() and p.name != "Photos"]
                self.assertEqual(len(kept), 2)
                self.assertIn(last_backup.parent, kept)

    def test_cleanup_backups_ui_reports_and_prunes_safely(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")
            dev_dir = backups / dev.backup_key
            base_time = time.time() - 1000
            for idx in range(7):
                d = dev_dir / f"ver{idx:04d}"
                d.mkdir(parents=True)
                f = d / "iTunesDB"
                f.write_bytes(b"X" * 8192)
                ts = base_time + idx * 30
                os.utime(f, (ts, ts))
                os.utime(d, (ts, ts))

            window = _make_window(self)
            ui = app.App(window)
            with patch.object(app, "BACKUPS", backups):
                ui.load(root)
                _settle(self, window, ui)

                # Declining leaves all 7 snapshots intact.
                with patch.object(app.messagebox, "askyesno", return_value=False) as ask:
                    ui.cleanup_backups()
                    _settle(self, window, ui)
                    ask.assert_called_once()
                    self.assertIn("清理其余 2 份旧备份", ask.call_args.args[1])
                self.assertEqual(len(list(dev_dir.iterdir())), 7)

                # Confirming prunes to MANUAL_BACKUP_KEEP (5).
                with patch.object(app.messagebox, "askyesno", return_value=True):
                    ui.cleanup_backups()
                    _settle(self, window, ui)
                self.assertEqual(len(list(dev_dir.iterdir())), tr.MANUAL_BACKUP_KEEP)
                self.assertIn("已清理 2 份旧曲库备份", ui.status.get())

                # Running again reports nothing to prune.
                with patch.object(app.messagebox, "showinfo") as info:
                    ui.cleanup_backups()
                    _settle(self, window, ui)
                    info.assert_called_once()
                    self.assertIn("无需清理", info.call_args.args[1])

    def test_unverified_model_prompts_once_before_first_write_and_persists_confirmation(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            nano_root = site / "nano4"
            classic_root = site / "classic7"
            backups = site / "backups"
            settings = site / "settings.json"
            mock_device(nano_root, model="MB754")      # nano 4G (unverified)
            mock_device(classic_root, model="MC293")   # classic 7G (verified)

            window = _make_window(self)
            ui = app.App(window, settings=settings)
            with patch.object(app, "BACKUPS", backups):
                ui.load(nano_root)
                _settle(self, window, ui)
                self.assertFalse(ui.device.profile.proven)

                # First write declined -> no change, not remembered.
                desired1 = rename_device(ui.device.library.snapshot, "试写名称1")
                with patch.object(app.messagebox, "askyesno", return_value=False) as ask:
                    ui._save(desired1, "已改名。")
                    _settle(self, window, ui)
                    ask.assert_called_once()
                    self.assertIn("未真机验证机型确认", ask.call_args.args[0])
                    self.assertIn("1～2 首测试歌曲", ask.call_args.args[1])
                self.assertEqual(Device.open(nano_root).library.snapshot.device_name, "测试 iPod")
                self.assertEqual(ui.status.get(), "已取消写入未验证机型。")
                self.assertEqual(ui.confirmed_unverified, set())

                # First write confirmed -> succeeds and persists model key in settings.json.
                with patch.object(app.messagebox, "askyesno", return_value=True) as ask:
                    ui._save(desired1, "已改名。")
                    _settle(self, window, ui)
                    ask.assert_called_once()
                self.assertEqual(Device.open(nano_root).library.snapshot.device_name, "试写名称1")
                saved = json.loads(settings.read_text(encoding="utf8"))
                self.assertEqual(saved["confirmed_unverified"], ["iPod Nano|4th Gen"])

                # Second write in same session does NOT prompt again.
                desired2 = rename_device(ui.device.library.snapshot, "试写名称2")
                with patch.object(app.messagebox, "askyesno", return_value=False) as ask:
                    ui._save(desired2, "已再次改名。")
                    _settle(self, window, ui)
                    ask.assert_not_called()
                self.assertEqual(Device.open(nano_root).library.snapshot.device_name, "试写名称2")

            # New session reading same settings.json does NOT prompt again for nano 4G.
            window2 = _make_window(self)
            ui2 = app.App(window2, settings=settings)
            with patch.object(app, "BACKUPS", backups):
                ui2.load(nano_root)
                _settle(self, window2, ui2)
                desired3 = rename_device(ui2.device.library.snapshot, "试写名称3")
                with patch.object(app.messagebox, "askyesno", return_value=False) as ask:
                    ui2._save(desired3, "已第三次改名。")
                    _settle(self, window2, ui2)
                    ask.assert_not_called()
                self.assertEqual(Device.open(nano_root).library.snapshot.device_name, "试写名称3")

            # Verified iPod classic NEVER prompts even with fresh settings.
            window3 = _make_window(self)
            ui3 = app.App(window3, settings=site / "fresh_settings.json")
            with patch.object(app, "BACKUPS", backups):
                ui3.load(classic_root)
                _settle(self, window3, ui3)
                self.assertTrue(ui3.device.profile.proven)
                desired_c = rename_device(ui3.device.library.snapshot, "经典已改名")
                with patch.object(app.messagebox, "askyesno", return_value=False) as ask:
                    ui3._save(desired_c, "已改名。")
                    _settle(self, window3, ui3)
                    ask.assert_not_called()
                self.assertEqual(Device.open(classic_root).library.snapshot.device_name, "经典已改名")

    def test_m4p_drm_files_report_clear_message_for_direct_drop_and_folder(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            direct = site / "apple_music.m4p"
            direct.write_bytes(b"ftypM4P ")
            folder = site / "album"
            folder.mkdir()
            nested = folder / "track01.m4p"
            nested.write_bytes(b"ftypM4P ")

            songs, errs = scan_inputs([direct], {}, lambda _: None, lambda: False)
            self.assertEqual(songs, [])
            self.assertEqual(len(errs), 1)
            self.assertIn(DRM_AUDIO_MESSAGE, errs[0])

            songs2, errs2 = scan_inputs([folder], {}, lambda _: None, lambda: False)
            self.assertEqual(songs2, [])
            self.assertEqual(len(errs2), 1)
            self.assertIn(DRM_AUDIO_MESSAGE, errs2[0])

    def test_legacy_photo_db_missing_master_u32_overflow_and_uninitialized_album(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")
            img1 = site / "one.jpg"
            img2 = site / "two.jpg"
            Image.new("RGB", (120, 90), (210, 80, 60)).save(img1)
            Image.new("RGB", (90, 120), (60, 130, 210)).save(img2)

            # 1) Uninitialized photo DB + create_photo_album yields clear Chinese guidance (no raw English).
            with self.assertRaises(ValueError) as ctx:
                native_photos.create_photo_album(dev, "旅行", backups)
            self.assertIn("请先添加至少一张照片", str(ctx.exception))

            # Seed one valid photo DB, then craft legacy edge-case variants from it.
            self.assertEqual(native_photos.add_photos(dev, [img1], backups), 1)
            seeded_raw = (root / native_photos.PHOTO_DB).read_bytes()

            # 2) Existing empty Photo Database (0 photos, 0 albums -> missing Master): add_photos heals it!
            doc_empty = parse_PhotosDB(seeded_raw)
            empty_children = []
            for ds in doc_empty.children:
                if ds.header.dataset_type in (PhotosDatasetType.IMAGE_LIST, PhotosDatasetType.PHOTO_ALBUM_LIST):
                    empty_children.append(replace(ds, children=(replace(ds.children[0], children=()),)))
                else:
                    empty_children.append(ds)
            empty_raw = write_PhotosDB(replace(doc_empty, children=tuple(empty_children)))
            (root / native_photos.PHOTO_DB).write_bytes(empty_raw)
            self.assertEqual(native_photos.add_photos(dev, [img1], backups), 1)
            _, plib = native_photos.load_photo_library(dev)
            self.assertEqual(len(plib.photos), 1)
            self.assertEqual(plib.albums[0].kind, PhotoAlbumKind.MASTER)
            self.assertEqual(plib.albums[0].photo_ids, (plib.photos[0].photo_id,))

            # 3) Existing empty Photo Database (0 photos, 0 albums): create_photo_album heals Master + adds album!
            (root / native_photos.PHOTO_DB).write_bytes(empty_raw)
            native_photos.create_photo_album(dev, "回忆", backups)
            _, plib = native_photos.load_photo_library(dev)
            self.assertEqual(plib.albums[0].kind, PhotoAlbumKind.MASTER)
            user_alb = next(a for a in plib.albums if a.kind is PhotoAlbumKind.ALBUM)
            self.assertEqual(user_alb.name, "回忆")
            self.assertEqual(native_photos.add_photos(dev, [img2], backups, album_id=user_alb.album_id), 1)
            _, plib = native_photos.load_photo_library(dev)
            self.assertEqual(len(plib.photos), 1)
            self.assertEqual(next(a for a in plib.albums if a.album_id == user_alb.album_id).photo_ids,
                             (plib.photos[0].photo_id,))

            # 4) Existing Photo Database with album_id=1 (non-master) and NO Master: Master gets free ID and goes first.
            doc_nomaster = parse_PhotosDB(seeded_raw)
            nm_children = []
            for ds in doc_nomaster.children:
                if ds.header.dataset_type == PhotosDatasetType.PHOTO_ALBUM_LIST:
                    lst = ds.children[0]
                    mhba = lst.children[0]
                    non_master = replace(mhba, header=replace(mhba.header, album_id=1, album_type=2))
                    nm_children.append(replace(ds, children=(replace(lst, children=(non_master,)),)))
                else:
                    nm_children.append(ds)
            (root / native_photos.PHOTO_DB).write_bytes(write_PhotosDB(replace(doc_nomaster, children=tuple(nm_children))))
            self.assertEqual(native_photos.add_photos(dev, [img2], backups), 1)
            _, plib = native_photos.load_photo_library(dev)
            self.assertEqual(plib.albums[0].kind, PhotoAlbumKind.MASTER)
            self.assertEqual(len(plib.photos), 2)
            self.assertEqual(len(plib.albums[0].photo_ids), 2)

            # 5) Existing Master album_id=0xFFFFFFFF and photo_id=0xFFFFFFFF: u32 allocator wraps safely!
            doc_max = parse_PhotosDB(seeded_raw)
            max_children = []
            for ds in doc_max.children:
                if ds.header.dataset_type == PhotosDatasetType.IMAGE_LIST:
                    lst = ds.children[0]
                    mhii = lst.children[0]
                    mhii_max = replace(mhii, header=replace(mhii.header, image_id=0xFFFFFFFF))
                    max_children.append(replace(ds, children=(replace(lst, children=(mhii_max,)),)))
                elif ds.header.dataset_type == PhotosDatasetType.PHOTO_ALBUM_LIST:
                    lst = ds.children[0]
                    mhba = lst.children[0]
                    mhias = tuple(replace(c, header=replace(c.header, image_id=0xFFFFFFFF))
                                  if hasattr(c.header, "image_id") else c for c in mhba.children)
                    mhba_max = replace(mhba, header=replace(mhba.header, album_id=0xFFFFFFFF), children=mhias)
                    max_children.append(replace(ds, children=(replace(lst, children=(mhba_max,)),)))
                else:
                    max_children.append(ds)
            (root / native_photos.PHOTO_DB).write_bytes(write_PhotosDB(replace(doc_max, children=tuple(max_children))))
            native_photos.create_photo_album(dev, "溢出测试", backups)
            self.assertEqual(native_photos.add_photos(dev, [img2], backups, new_album_name="第二册"), 1)
            _, plib = native_photos.load_photo_library(dev)
            self.assertEqual(len(plib.photos), 2)
            self.assertTrue(all(0 < p.photo_id <= 0xFFFFFFFF for p in plib.photos))
            self.assertTrue(all(0 < a.album_id <= 0xFFFFFFFF for a in plib.albums))
            self.assertEqual({a.name for a in plib.albums if a.kind is PhotoAlbumKind.ALBUM}, {"溢出测试", "第二册"})

    def test_legacy_itunesdb_without_dataset3_self_heals_on_podcast_transfer(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            (root / DB).parent.mkdir(parents=True)
            (root / MUSIC / "F00").mkdir(parents=True)
            info = root / "iPod_Control/Device/SysInfoExtended"
            info.parent.mkdir()
            info.write_bytes(plistlib.dumps({"FireWireGUID": int.from_bytes(GUID, "big"), "ModelNumStr": "MC293"}))
            # Build a legacy iTunesDB WITHOUT Dataset 3 (supports_podcasts=False).
            target = WriteTarget(checksum=WriteChecksum.HASH58, firewire_guid=GUID, database_version=0x30)
            legacy_db = create_empty_library("老库 iPod", target, supports_podcasts=False).prepared.itunes
            self.assertNotIn(3, [s.chunk.header.dataset_type for s in parse_iTunesDB(legacy_db).find_chunks(MhsdHeader)])
            (root / DB).write_bytes(legacy_db)

            # Seed one normal music track + playlist first.
            dev = Device.open(root)
            music_src = site / "song.mp3"
            shutil.copyfile(FIXTURES / "tone.mp3", music_src)
            tr.transfer(dev, [music_src], backups, new_playlist_name="常听")

            # Now transfer a podcast episode into this Dataset-2-only legacy DB.
            dev = Device.open(root)
            pod_src = site / "ep1.mp3"
            shutil.copyfile(FIXTURES / "aac.m4a", pod_src.with_suffix(".m4a"))
            pod_file = pod_src.with_suffix(".m4a")
            songs, errs = scan_inputs([pod_file], {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            pod_song = replace(songs[0], title="第一期", artist="主播甲", album="技术电台", media_kind="podcast")
            added, skipped, _ = tr.transfer(dev, [pod_song.key], backups, reviewed={pod_song.key: pod_song})
            self.assertEqual((added, skipped), (1, 0))

            dev2 = Device.open(root)
            self.assertTrue(verify_hash58(dev2.original, GUID))
            ds_types = [s.chunk.header.dataset_type for s in parse_iTunesDB(dev2.original).find_chunks(MhsdHeader)]
            self.assertIn(3, ds_types)
            self.assertLess(ds_types.index(3), ds_types.index(2))
            self.assertEqual(len(dev2.library.snapshot.tracks), 2)
            self.assertEqual([t.title for t in dev2.library.snapshot.tracks if is_podcast(t)], ["第一期"])
            self.assertIn("常听", [p.name for p in dev2.library.snapshot.playlists])

            # Second podcast episode also succeeds cleanly.
            pod2_file = site / "ep2.m4a"
            shutil.copyfile(FIXTURES / "lossless.m4a", pod2_file)
            songs2, errs2 = scan_inputs([pod2_file], {}, lambda _: None, lambda: False)
            self.assertEqual(errs2, [])
            pod_song2 = replace(songs2[0], title="第二期", artist="主播甲", album="技术电台", media_kind="podcast")
            added2, _, _ = tr.transfer(dev2, [pod_song2.key], backups, reviewed={pod_song2.key: pod_song2})
            self.assertEqual(added2, 1)
            self.assertEqual(len([t for t in Device.open(root).library.snapshot.tracks if is_podcast(t)]), 2)

    def test_legacy_artworkdb_max_u32_identity_wraps_safely(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")

            first = covered_m4a(site / "first.m4a", "red")
            second = covered_m4a(site / "second.m4a", "blue")
            tr.transfer(dev, [first], backups)

            # Mutate ArtworkDB + iTunesDB to simulate a 3rd-party DB with next_mhii_id=0xFFFFFFFF & image_id=0xFFFFFFFF.
            art_path = root / native_covers.ART_DB
            art_doc = parse_ArtworkDB(art_path.read_bytes())
            mhii_sel = art_doc.find_chunks(ArtMhiiHeader)[0]
            art_doc = art_doc.replace_chunk(
                mhii_sel, replace(mhii_sel.chunk, header=replace(mhii_sel.chunk.header, image_id=0xFFFFFFFF)),
            )
            art_doc = replace(art_doc, header=replace(art_doc.header, next_mhii_id=0xFFFFFFFF))
            art_path.write_bytes(write_ArtworkDB(art_doc))

            db_doc = parse_iTunesDB((root / DB).read_bytes())
            mhit_sel = db_doc.find_chunks(MhitHeader)[0]
            db_doc = db_doc.replace_chunk(
                mhit_sel, replace(mhit_sel.chunk, header=replace(mhit_sel.chunk.header, artwork_id_ref=0xFFFFFFFF)),
            )
            (root / DB).write_bytes(sign_hash58(write_iTunesDB(db_doc), GUID))

            dev = Device.open(root)
            added, skipped, _ = tr.transfer(dev, [second], backups)
            self.assertEqual((added, skipped), (1, 0))
            dev2 = Device.open(root)
            art_ids = [t.artwork_id for t in dev2.library.snapshot.tracks]
            self.assertEqual(len(art_ids), 2)
            self.assertEqual(art_ids[0], 0xFFFFFFFF)
            self.assertTrue(0 < art_ids[1] < 0xFFFFFFFF)
            small, _ = native_covers.device_covers(dev2)
            self.assertEqual(set(small), set(art_ids))

    def test_friendly_write_and_photo_issue_translations(self):
        msg = _friendly_write_issues([
            WriteIssue("playlist.podcast_capability", "Creating the special Podcasts playlist requires an established podcast-aware dataset."),
            WriteIssue("library.identity_exhausted", "No unused 32-bit identities remain."),
            WriteIssue("resources.invalid_video_metadata", "Video metadata requires a video media write."),
        ])
        self.assertIn("缺少播客专用分区结构", msg)
        self.assertIn("编号空间已满", msg)
        self.assertIn("视频播放信息校验未通过", msg)

        pmsg = native_photos._friendly_photo_issues([
            WriteIssue("photo_album.invalid_creation_policy", "Creating a Photo Album requires a unique u32 identity."),
            WriteIssue("photos.empty_creation", "Create a Photo Database by adding a prepared Photo."),
        ])
        self.assertIn("照片相册编号或机型相册类型校验未通过", pmsg)
        self.assertIn("请先添加至少一张照片", pmsg)

    def test_tolerant_scsi_xml_data_and_short_hex_guid_extraction(self):
        import base64
        import library
        import system
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            dev = mock_device(root, model="MC293")
            (root / "iPod_Control/Device/SysInfoExtended").unlink()
            short_usb = ("DISK:disk4", r"USB\VID_05AC&PID_1261\000000BC614E")

            # 1) Wrapped & truncated SCSI XML (missing </dict></plist>) still unlocks writable in 1 SCSI call!
            truncated_scsi = (
                b"\x00\x01junk<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
                b"<plist version=\"1.0\"><dict>"
                b"<key>ModelNumStr</key><string>MC293</string>"
                b"<key>FireWireGUID</key><string>" + GUID.hex().upper().encode() + b"</string>"
            )
            with patch.object(system, "is_volume_root", return_value=True), \
                    patch.object(system, "volume_ids", return_value=short_usb), \
                    patch.object(system, "WINDOWS", True), \
                    patch.object(system, "MAC", False), \
                    patch.object(system, "scsi_sysinfo", return_value=truncated_scsi) as scsi_mock:
                opened = Device.open(root)
            self.assertTrue(opened.writable)
            self.assertEqual(opened.guid, GUID)
            self.assertEqual(scsi_mock.call_count, 1)
            self.assertEqual(opened.scsi_bytes, len(truncated_scsi))
            self.assertEqual(opened.scsi_guids, 1)

            # 2) <data> base64 GUID in truncated SCSI XML also unlocks cleanly.
            b64 = base64.b64encode(GUID)
            data_scsi = (
                b"<plist><dict><key>ModelNumStr</key><string>MC293</string>"
                b"<key>FireWireGUID</key><data>" + b64 + b"</data>"
            )
            with patch.object(system, "is_volume_root", return_value=True), \
                    patch.object(system, "volume_ids", return_value=short_usb), \
                    patch.object(system, "WINDOWS", True), \
                    patch.object(system, "MAC", False), \
                    patch.object(system, "scsi_sysinfo", return_value=data_scsi):
                opened_data = Device.open(root)
            self.assertTrue(opened_data.writable)
            self.assertEqual(opened_data.guid, GUID)

            # 3) 12-char short hex USB serial left-padded to 16 hex unlocks when iTunesDB is signed with it.
            short_guid = bytes.fromhex("0000000000BC614E")
            (root / DB).write_bytes(sign_hash58(dev.original, short_guid))
            with patch.object(system, "is_volume_root", return_value=True), \
                    patch.object(system, "volume_ids", return_value=short_usb), \
                    patch.object(system, "WINDOWS", True), \
                    patch.object(system, "MAC", False), \
                    patch.object(system, "scsi_sysinfo", side_effect=OSError("denied")):
                opened_short = Device.open(root)
            self.assertTrue(opened_short.writable)
            self.assertEqual(opened_short.guid, short_guid)
            self.assertEqual(opened_short.scsi_bytes, -1)

            # 4) Privacy-safe readonly_log_detail reports scsi_bytes and scsi_guids without leaking GUID.
            (root / DB).write_bytes(dev.original)
            with patch.object(system, "is_volume_root", return_value=True), \
                    patch.object(system, "volume_ids", return_value=short_usb), \
                    patch.object(system, "WINDOWS", True), \
                    patch.object(system, "MAC", False), \
                    patch.object(system, "scsi_sysinfo", return_value=b"<plist><dict><key>ModelNumStr</key><string>MC293</string></dict></plist>"):
                ro_dev = Device.open(root)
            detail = library.readonly_log_detail(ro_dev)
            self.assertIn("scsi_bytes=", detail)
            self.assertIn("scsi_guids=0", detail)
            self.assertNotIn(GUID.hex(), detail)

    def test_sidebar_nav_count_column_fits_five_digit_library_counts(self):
        from types import SimpleNamespace
        from iPodDB.library import MediaType, Track, TrackMetadata
        window = _make_window(self)
        ui = app.App(window)
        tracks = tuple(
            Track(i, f"Song {i}", "Artist", "Album", 1000, media_types=(MediaType.AUDIO,),
                  metadata=TrackMetadata(location="iPod_Control/Music/F00/CD000000000001.mp3"))
            for i in range(1, 12778)
        )
        snap = SimpleNamespace(tracks=tracks, playlists=(), device_name="测试 iPod")
        ui.device = SimpleNamespace(
            root=Path("C:/mock"), writable=True, profile=None, library=SimpleNamespace(snapshot=snap),
            supports_covers=True, supports_photos=False, supports_podcasts=True, supports_video=False,
            supports_lyrics=True, supports_alac=True, video_profile=None, guid=None, usb_instance=None,
        )
        ui.render()
        window.update_idletasks()
        col_w = int(ui.nav.column("count", "width"))
        needed_w = ui._nav_count_font.measure("12777") + ui.px(12)
        self.assertGreaterEqual(col_w, needed_w)
        self.assertEqual(str(ui.nav.item("0", "values")[0]), "12777")

    def test_cleanup_failure_after_final_batch_keeps_the_recovery_message(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            window = _make_window(self)
            ui = app.App(window)
            ui.device = mock_device(site / "ipod")
            songs, errors = scan_inputs([FIXTURES / "tone.mp3"], {}, lambda _: None, lambda: False)
            self.assertFalse(errors)
            reviewed = {song.key: song for song in songs}
            ui.pending.update(reviewed)
            cause = "替换收尾中断，请恢复中断操作。\n原曲保留"
            failure = tr.PartialTransfer(OSError(cause), added=1, skipped=0, replaced=0, backup=site / "backup",
                                         done_keys=tuple(reviewed), parts=1, done_parts=1)
            with patch.object(app, "transfer_with_duplicates", side_effect=failure):
                ui._execute_send(ui.device, reviewed, None)
                _settle(self, window, ui)
            self.assertFalse(ui.pending)
            self.assertIn(cause, ui.status.get())
            self.assertNotIn("2/1", ui.status.get())
            self.assertNotIn("可以安全弹出设备", ui.status.get())

    def test_eject_only_shows_the_device_name_in_the_user_interface(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            dev = mock_device(site / "ipod")
            tr.transfer(dev, [], site / "backups", desired=rename_device(dev.library.snapshot, "小白"))
            window = _make_window(self)
            ui = app.App(window)
            ui.device = replace(Device.open(dev.root), usb_instance="mock-usb")
            ui.render()
            with patch.object(Device, "eject") as eject, patch.object(app.diagnostics.log, "info") as logged:
                ui.eject_button.invoke()
                _settle(self, window, ui)
            eject.assert_called_once()
            self.assertIn("小白", ui.status.get())
            self.assertNotIn("小白", str(logged.call_args_list))

    def test_only_recovery_is_enabled_for_an_incomplete_shuffle_with_a_plan(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "ipod"
            dev = replace(mock_device(root), synthesized_db=True, shuffle_version=1,
                          readonly_reason="shuffle_incomplete", guid=None)
            ui = app.App(_make_window(self))
            ui.device = dev
            plan = root / tr.STAGE / "plan.json"
            plan.parent.mkdir(parents=True)
            with patch.object(app.tk.Menu, "tk_popup", autospec=True) as popup:
                def state(label):
                    ui.tools_button.invoke()
                    return popup.call_args.args[0].entrycget(label, "state")
                self.assertEqual(state("恢复中断操作"), "disabled")
                plan.write_text("{}", encoding="utf8")
                self.assertEqual(state("恢复中断操作"), "normal")
                self.assertEqual(state("填写设备 GUID"), "disabled")
                self.assertEqual(state("修改设备名称"), "disabled")
                ui.busy = True
                self.assertEqual(state("恢复中断操作"), "disabled")
                ui.busy = False
                ui.device = replace(dev, readonly_reason="unsigned")
                self.assertEqual(state("恢复中断操作"), "disabled")

    def test_replacing_an_ipod_in_one_poll_opens_only_a_unique_new_device(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            first, second, third = (site / name for name in ("one", "two", "three"))
            mock_device(first, model="MC293")
            mock_device(second, model="MC293")
            window = _make_window(self)
            ui = app.App(window)
            ui._volumes_changed({first}, [first])
            _settle(self, window, ui)
            self.assertEqual(ui.device.root, first)
            ui.pending_ratings = {42: 60}
            ui._volumes_changed({second}, [second])
            _settle(self, window, ui)
            self.assertEqual(ui.device.root, second)
            self.assertFalse(ui.pending_ratings)
            ui._volumes_changed({first, third}, [first, third])
            self.assertFalse(ui.busy)
            self.assertIsNone(ui.device)

    def test_ipod_is_noticed_when_plugged_in_and_when_pulled(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root, stick = site / "ipod", site / "usb-stick"
            mock_device(root, model="MC293")
            stick.mkdir()
            window = _make_window(self)
            ui = app.App(window)

            ui._volumes_changed({stick}, [])  # the first look only records what is there
            self.assertIsNone(ui.device)
            ui._volumes_changed({stick, root}, [root])
            _settle(self, window, ui)
            self.assertEqual(ui.device.root, root)
            ui._volumes_changed({stick, root}, [])
            self.assertEqual(ui.device.root, root)
            ui._volumes_changed({stick}, [])
            self.assertIsNone(ui.device)
            self.assertIn("已断开", ui.status.get())

            # The look itself runs off the interface thread and only inspects the volume that is new.
            with patch.object(app.system, "volumes", return_value=[stick, root]), \
                    patch.object(app, "_has_library", wraps=app._has_library) as looked_into:
                ui._watch_devices()
                deadline = time.monotonic() + 20
                while ui.device is None and time.monotonic() < deadline:
                    window.update()
                    time.sleep(0.01)
                _settle(self, window, ui)
            self.assertEqual(ui.device.root, root)
            self.assertEqual([call.args[0] for call in looked_into.call_args_list], [root])

            # While work is in progress nothing is recorded, so the change is still seen afterwards.
            ui.busy = True
            ui._volumes_changed({stick}, [])
            self.assertEqual(ui.device.root, root)
            ui.busy = False
            ui._volumes_changed({stick}, [])
            self.assertIsNone(ui.device)


if __name__ == "__main__":
    unittest.main()
