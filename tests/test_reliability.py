import gc
import json
import os
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_classicdrop import ROOT, mock_device

sys.path.insert(0, str(ROOT))
import app
from library import Device, rename_device
from music_import import DRM_AUDIO_MESSAGE, scan_inputs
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


if __name__ == "__main__":
    unittest.main()
