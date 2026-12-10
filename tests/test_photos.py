import gc
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image

from test_classicdrop import ROOT, mock_device
from test_all_ipods import make_cdb_device, make_shuffle_device

sys.path.insert(0, str(ROOT))
from iPodDB.library import PhotoAlbumKind, WriteChecksum
import app
import native_photos as np


class PhotoLibraryTests(unittest.TestCase):
    def test_classic_and_nano7_photo_full_lifecycle_and_shuffle_guard(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            p1 = site / "land.jpg"
            p2 = site / "port.png"
            p3 = site / "sq.png"
            Image.new("RGB", (800, 500), (210, 60, 40)).save(p1, format="JPEG")
            Image.new("RGBA", (450, 800), (40, 160, 220, 190)).save(p2, format="PNG")
            Image.new("RGB", (400, 400), (40, 200, 80)).save(p3, format="PNG")

            # Classic MC293 full lifecycle
            root = site / "classic"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")
            self.assertTrue(dev.supports_photos)

            self.assertEqual(np.add_photos(dev, [p1, p2], backups, new_album_name="周末旅行"), 2)
            _, lib1 = np.load_photo_library(dev)
            self.assertEqual(len(lib1.photos), 2)
            alb = next(a for a in lib1.albums if a.kind is PhotoAlbumKind.ALBUM and a.name == "周末旅行")
            self.assertEqual(len(alb.photo_ids), 2)

            # Second batch appends to existing .ithmb shard preserving prefix bytes
            self.assertEqual(np.add_photos(dev, [p3], backups, album_id=alb.album_id), 1)
            _, lib2 = np.load_photo_library(dev)
            self.assertEqual(len(lib2.photos), 3)
            fmts = np.photo_formats(np.photo_layout(dev))
            thumb_land = np.load_photo_thumbnail(root, lib2.photos[0], fmts, target_px=160)
            thumb_port = np.load_photo_thumbnail(root, lib2.photos[1], fmts, target_px=160)
            self.assertIsNotNone(thumb_land)
            self.assertGreater(thumb_land.width, thumb_land.height)
            self.assertIsNotNone(thumb_port)
            self.assertLess(thumb_port.width, thumb_port.height)

            # Export originals
            exp = site / "exported"
            exp.mkdir()
            self.assertEqual(np.export_photos(dev, lib2.photos, exp), 3)
            self.assertEqual(len(list(exp.glob("*.jpg"))), 3)

            # Rename album, delete 1 photo (frees its owned Full Resolution JPG), delete album
            np.rename_photo_album(dev, alb.album_id, "秋游精选", backups)
            _, lib3 = np.load_photo_library(dev)
            self.assertTrue(any(a.name == "秋游精选" for a in lib3.albums))

            victim = lib3.photos[0]
            victim_orig = next(r.relative_path for r in victim.representations if r.relative_path.startswith("Photos/Full Resolution/"))
            self.assertTrue((root / victim_orig).is_file())
            np.delete_photos(dev, [victim.photo_id], backups)
            self.assertFalse((root / victim_orig).exists())
            _, lib4 = np.load_photo_library(dev)
            self.assertEqual(len(lib4.photos), 2)

            np.delete_photo_album(dev, alb.album_id, backups)
            _, lib5 = np.load_photo_library(dev)
            self.assertEqual(len(lib5.albums), 1)
            self.assertEqual(len(lib5.photos), 2)

            # Nano 7G (album_type=6)
            n7root = site / "nano7"
            n7 = make_cdb_device(n7root, "MD475", WriteChecksum.HASHAB)
            self.assertTrue(n7.supports_photos)
            self.assertEqual(np.add_photos(n7, [p1], site / "bak_n7", new_album_name="Nano相册"), 1)
            _, n7lib = np.load_photo_library(n7)
            self.assertEqual(len(n7lib.photos), 1)

            # Screenless shuffle does not support photos
            sroot = site / "shuffle"
            shuf = make_shuffle_device(sroot, 2)
            self.assertFalse(shuf.supports_photos)
            with self.assertRaisesRegex(ValueError, "不支持照片"):
                np.add_photos(shuf, [p1], site / "bak_s")

    def test_photo_stage_isolation_crash_rollback_post_commit_and_unknown_file(self):
        """F-01: Photo writes use isolated Photos/ClassicDrop.photo-stage with versioned journal recovery."""
        from transfer import recover_interrupted, transfer
        from test_classicdrop import FIXTURES

        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "classic"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")

            p1 = site / "p1.jpg"
            p2 = site / "p2.jpg"
            Image.new("RGB", (600, 400), (200, 60, 50)).save(p1, format="JPEG")
            Image.new("RGB", (500, 500), (40, 180, 120)).save(p2, format="JPEG")

            # 1. Seed 1 photo cleanly; record initial shard sizes & Photo Database bytes.
            np.add_photos(dev, [p1], backups)
            db_before = (root / np.PHOTO_DB).read_bytes()
            shards_before = {p.name: p.read_bytes() for p in (root / np.PHOTO_THUMBS).glob("*.ithmb")}
            origs_before = set((root / np.PHOTO_ORIGINALS).glob("*.jpg"))
            self.assertFalse((root / np.PHOTO_STAGE).exists())

            # 2. Simulate crash right BEFORE replacing Photo Database (after writing new original & appending shards!).
            real_replace = np.os.replace
            def crash_before_db(src, dst):
                if Path(dst).resolve() == (root / np.PHOTO_DB).resolve():
                    raise SystemExit("simulated power loss before Photo Database commit")
                return real_replace(src, dst)

            with patch.object(np.os, "replace", side_effect=crash_before_db):
                with self.assertRaises(SystemExit):
                    np.add_photos(dev, [p2], backups)

            # Photo stage exists (NOT music STAGE!), shards grew, new original exists, DB untouched.
            self.assertTrue((root / np.PHOTO_STAGE).is_dir())
            self.assertFalse((root / "iPod_Control/iTunes/ClassicDrop.transfer").exists())
            self.assertEqual((root / np.PHOTO_DB).read_bytes(), db_before)
            self.assertGreater(len(set((root / np.PHOTO_ORIGINALS).glob("*.jpg"))), len(origs_before))

            # Music transfer is NOT blocked by interrupted photo stage!
            added, skipped, _ = transfer(dev, [FIXTURES / "tone.mp3"], backups)
            self.assertEqual((added, skipped), (1, 0))
            dev = app.Device.open(root)

            # Universal recover_interrupted() cleanly rolls back new original + truncates appended shards!
            recover_interrupted(dev, backups)
            self.assertFalse((root / np.PHOTO_STAGE).exists())
            self.assertEqual(set((root / np.PHOTO_ORIGINALS).glob("*.jpg")), origs_before)
            for name, old_bytes in shards_before.items():
                self.assertEqual((root / np.PHOTO_THUMBS / name).read_bytes(), old_bytes)
            # Idempotent repeated recovery succeeds cleanly.
            recover_interrupted(dev, backups)

            # Subsequent photo add works cleanly after recovery!
            np.add_photos(dev, [p2], backups)
            _, lib_after = np.load_photo_library(dev)
            self.assertEqual(len(lib_after.photos), 2)

            # 3. Simulate crash right AFTER replacing Photo Database during delete (orphan original still on disk).
            victim = lib_after.photos[1]
            victim_rel = next(r.relative_path for r in victim.representations
                              if r.relative_path.startswith("Photos/Full Resolution/"))
            with patch.object(np, "recover_photos", side_effect=[None, SystemExit("crash after DB commit")]):
                with self.assertRaises(SystemExit):
                    np.delete_photos(dev, [victim.photo_id], backups)
            self.assertTrue((root / np.PHOTO_STAGE).is_dir())
            self.assertTrue((root / victim_rel).is_file())
            recover_interrupted(dev, backups)
            self.assertFalse((root / np.PHOTO_STAGE).exists())
            self.assertFalse((root / victim_rel).exists())

            # 4. Unknown foreign file in photo stage is refused safely without deleting it.
            stage = root / np.PHOTO_STAGE
            stage.mkdir(parents=True)
            stray = stage / "mystery.bin"
            stray.write_bytes(b"keep")
            with self.assertRaisesRegex(ValueError, "无法识别"):
                recover_interrupted(dev, backups)
            self.assertTrue(stray.is_file())


class PhotoUITests(unittest.TestCase):
    def make_window(self):
        window = app.TkinterDnD.Tk()
        def cleanup():
            for timer in window.tk.call("after", "info"):
                try:
                    window.after_cancel(timer)
                except (TypeError, app.tk.TclError):
                    window.tk.call("after", "cancel", timer)
            if window.winfo_exists():
                window.destroy()
            gc.collect()
        self.addCleanup(cleanup)
        return window

    def wait_until(self, window, predicate, timeout=15.0, diag=None):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            window.update()
            val = predicate()
            if val:
                return val
            time.sleep(0.015)
        detail = f" ({diag()})" if diag else ""
        self.fail(f"Timed out waiting for UI condition{detail}")

    def test_app_photos_view_import_album_and_delete(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "classic"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")
            img1 = site / "pic1.jpg"
            img2 = site / "pic2.png"
            Image.new("RGB", (600, 400), (220, 80, 60)).save(img1, format="JPEG")
            Image.new("RGB", (400, 600), (60, 140, 220)).save(img2, format="PNG")

            window = self.make_window()
            ui = app.App(window)
            window.geometry("960x620+28000+28000")
            ui.device = dev
            ui.render()
            window.update()

            self.assertIn("photos", ui.keys)
            self.assertTrue(ui.send_button.winfo_manager())
            ui.view = "photos"
            ui.render()
            window.update()
            self.assertTrue(ui.photo_panel.winfo_manager())
            # Photos go to the iPod as soon as they are added, so 传入 iPod (the queue's button) is not shown.
            self.assertFalse(ui.send_button.winfo_manager())

            with patch.object(app, "BACKUPS", backups), \
                 patch.object(app.messagebox, "showerror") as show_err:
                ui.import_photo_paths([img1, img2])
                self.assertTrue(ui.transfer_panel.running)  # the import shows in the transfer panel
                self.wait_until(
                    window,
                    lambda: (show_err.called or (not ui.busy and ui.photo_lib and len(ui.photo_lib.photos) == 2)),
                    diag=lambda: f"busy={ui.busy} status={ui.status.get()!r} err={show_err.call_args_list!r} lib={ui.photo_lib!r}",
                )
                show_err.assert_not_called()
                self.assertEqual(len(ui.photo_panel.cards), 2)
                self.assertEqual(ui.transfer_panel.state, "finished")
                self.assertIn("2 张照片", ui.transfer_panel.detail.cget("text"))
                ui.transfer_panel.hide()

                # 取消 before the write step leaves the photo library as it was.
                real_prepare = np._prepare_rgb_and_jpeg

                def prepare_then_cancel(path):
                    ui._transfer_cancel.set()  # pressed while the first photo is being read
                    return real_prepare(path)

                with patch.object(np, "_prepare_rgb_and_jpeg", side_effect=prepare_then_cancel):
                    ui.import_photo_paths([img1, img2])
                    self.wait_until(window, lambda: not ui.busy, diag=lambda: f"status={ui.status.get()!r}")
                show_err.assert_not_called()
                self.assertEqual(len(np.load_photo_library(dev)[1].photos), 2)
                self.assertIn("已取消", ui.transfer_panel.title.cget("text"))
                ui.transfer_panel.hide()

            ui.view = "library"
            ui.render()
            window.update()
            self.assertTrue(ui.send_button.winfo_manager())  # back for the queue in the other views
            ui.view = "photos"
            ui.render()
            window.update()

            with patch.object(app, "BACKUPS", backups), \
                 patch.object(app.messagebox, "showerror") as show_err:

                with patch.object(app.simpledialog, "askstring", return_value="精选相册"):
                    ui.new_photo_album((ui.photo_lib.photos[0].photo_id,))
                self.wait_until(
                    window,
                    lambda: (show_err.called or (not ui.busy and len(ui.photo_lib.albums) == 2)),
                    diag=lambda: f"busy={ui.busy} status={ui.status.get()!r} err={show_err.call_args_list!r}",
                )
                show_err.assert_not_called()

                ui.photo_panel.select_all()
                with patch.object(app.messagebox, "askyesno", return_value=True):
                    ui.delete_selected_photos((ui.photo_lib.photos[0].photo_id,))
                self.wait_until(
                    window,
                    lambda: (show_err.called or (not ui.busy and len(ui.photo_lib.photos) == 1)),
                    diag=lambda: f"busy={ui.busy} status={ui.status.get()!r} err={show_err.call_args_list!r}",
                )
                show_err.assert_not_called()


if __name__ == "__main__":
    unittest.main()
