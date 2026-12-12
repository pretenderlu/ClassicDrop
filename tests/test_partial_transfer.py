import gc
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from imageio_ffmpeg import get_ffmpeg_exe
from PIL import Image

from test_classicdrop import FIXTURES, ROOT, mock_device
from test_formats_playlists import write_wave

sys.path.insert(0, str(ROOT))
import app
from import_dialog import ImportDialog
from library import DB, Device, is_podcast, is_video
from music_import import scan_inputs
import native_photos
import theme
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


class PreserveSurroundPreviewTests(unittest.TestCase):
    def test_default_cancel_confirm_and_reopen(self):
        window = _make_window(self)
        with TemporaryDirectory() as tmp:
            src = Path(tmp).resolve() / "Surround.wav"
            write_wave(src, channels=6)
            tracks, errors = scan_inputs([src], {}, lambda _: None, lambda: False)
            self.assertEqual(errors, [])
            results = []
            dialog = ImportDialog(window, on_close=results.append, initial=tracks)
            window.update()
            self.assertFalse(dialog.preserve_channels.get())
            self.assertTrue(dialog.preserve_channels_check.winfo_manager())
            with patch("import_dialog.messagebox.askokcancel", side_effect=(False, True)) as confirm:
                dialog.preserve_channels_check.invoke()
                self.assertFalse(dialog.preserve_channels.get())
                self.assertFalse(dialog.rows[src].preserve_channels)
                dialog.preserve_channels_check.invoke()
                self.assertTrue(dialog.preserve_channels.get())
                self.assertTrue(dialog.rows[src].preserve_channels)
                self.assertEqual(confirm.call_count, 2)
                self.assertEqual(confirm.call_args.kwargs["default"], "cancel")
                dialog.finish(False)
                self.assertTrue(results[-1][0][src].preserve_channels)
                later = ImportDialog(window, on_close=lambda _: None, initial=results[-1][0].values())
                window.update()
                self.assertTrue(later.preserve_channels.get())
                later.preserve_channels_check.invoke()
                self.assertFalse(later.rows[src].preserve_channels)
                self.assertEqual(confirm.call_count, 2)
                later.cancel()


def _settle(testcase, window, ui, timeout=25):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        window.update()
        if not ui.busy:
            window.update()
            return
        time.sleep(0.01)
    testcase.fail("GUI operation timed out")


def _make_video(path):
    subprocess.run([
        get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc=duration=1:size=320x240:rate=24",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=44100",
        "-c:v", "libx264", "-c:a", "aac", str(path),
    ], check=True)
    return path


def _make_corrupt_midstream_flac(src_wav, dst_flac):
    """Create a FLAC with valid headers/tags (passes scan_inputs) but corrupted audio frames."""
    subprocess.run([
        get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src_wav), "-c:a", "flac", str(dst_flac),
    ], check=True)
    raw = bytearray(dst_flac.read_bytes())
    # Corrupt the last 64 bytes of the compressed audio stream so header reads fine but decode/MD5 fails.
    for i in range(max(len(raw) - 64, len(raw) // 2), len(raw)):
        raw[i] ^= 0xFF
    dst_flac.write_bytes(bytes(raw))
    return dst_flac


class PartialTransferFaultIsolationTests(unittest.TestCase):
    def test_music_batch_skips_bad_sources_preserves_replace_target_and_commits_good_tracks(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")

            # Seed one existing track that we'll try to "replace" with a corrupted file.
            existing_mp3 = site / "existing.mp3"
            shutil.copyfile(FIXTURES / "tone.mp3", existing_mp3)
            tr.transfer(dev, [existing_mp3], backups)
            dev = Device.open(root)
            old_track = dev.library.snapshot.tracks[0]

            # Build batch: valid AAC + corrupt mid-stream FLAC (marked replace) + corrupt raw MP3 + valid WAV.
            good_aac = site / "good_aac.m4a"
            shutil.copyfile(FIXTURES / "aac.m4a", good_aac)
            good_wav = site / "good_wav.wav"
            write_wave(good_wav)
            bad_flac = _make_corrupt_midstream_flac(good_wav, site / "bad_midstream.flac")
            bad_copy_mp3 = site / "bad_copy.mp3"
            bad_copy_mp3.write_bytes(b"ID3\x03\x00\x00\x00\x00\x00\x00not_valid_mp3_frames")

            # 1) Unreviewed direct transfer with failed_out skips corrupt files and commits valid ones.
            failed = []
            added, skipped, backup = tr.transfer(
                dev, [good_aac, bad_flac, bad_copy_mp3, good_wav], backups,
                new_playlist_name="容错歌单", failed_out=failed,
            )
            self.assertEqual((added, skipped), (2, 0))
            self.assertIsNotNone(backup)
            self.assertEqual({name for _, name, _ in failed}, {bad_flac.name, bad_copy_mp3.name})
            dev = Device.open(root)
            self.assertEqual(len(dev.library.snapshot.tracks), 3)
            pl = next(p for p in dev.library.snapshot.playlists if p.name == "容错歌单")
            self.assertEqual(len(pl.track_ids), 2)

            # 2) Reviewed transfer_with_duplicates: failed "replace" item keeps original track intact!
            good_lossless = site / "good_alac.m4a"
            shutil.copyfile(FIXTURES / "lossless.m4a", good_lossless)
            songs, errs = scan_inputs([bad_flac, good_lossless], {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            reviewed = {s.key: s for s in songs}
            failed2 = []
            added2, skipped2, replaced2, backup2 = tr.transfer_with_duplicates(
                dev, reviewed, backups,
                decisions={bad_flac.resolve(): "replace"},
                match_existing={bad_flac.resolve(): old_track.track_id},
                failed_out=failed2,
            )
            self.assertEqual((added2, skipped2, replaced2), (1, 0, 0))
            self.assertIsNotNone(backup2)
            self.assertEqual(len(failed2), 1)
            self.assertIn(bad_flac.name, failed2[0][1])
            dev_after = Device.open(root)
            # Original track targeted by failed replace MUST still be present!
            self.assertIn(old_track.track_id, {t.track_id for t in dev_after.library.snapshot.tracks})
            self.assertEqual(len(dev_after.library.snapshot.tracks), 4)

            # 3) All-failed batch does not touch iPod or create an empty playlist.
            before_db = (root / DB).read_bytes()
            failed3 = []
            res3 = tr.transfer(dev_after, [bad_flac, bad_copy_mp3], backups, new_playlist_name="不应创建", failed_out=failed3)
            self.assertEqual(res3, (0, 0, None))
            self.assertEqual(len(failed3), 2)
            self.assertEqual((root / DB).read_bytes(), before_db)

    def test_video_and_podcast_batches_skip_bad_or_conflicting_items(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")

            # Seed one music track with album="同名冲突", artist="作者甲".
            seed = site / "seed.mp3"
            shutil.copyfile(FIXTURES / "tone.mp3", seed)
            tr.transfer(dev, [seed], backups)
            dev = Device.open(root)
            t0 = replace(dev.library.snapshot.tracks[0], title="音乐曲", artist="作者甲", album="同名冲突")
            tr.transfer(dev, (), backups, desired=replace(dev.library.snapshot, tracks=(t0,)))
            dev = Device.open(root)

            # Video batch: 1 valid MP4 + 1 corrupt MP4.
            good_vid = _make_video(site / "good_clip.mp4")
            bad_vid = site / "bad_clip.mp4"
            bad_vid.write_bytes(b"\x00\x00\x00\x18ftypmp42broken_video_data")
            v_failed = []
            v_added, _, _ = tr.transfer(dev, [good_vid, bad_vid], backups, failed_out=v_failed)
            self.assertEqual(v_added, 1)
            self.assertEqual([n for _, n, _ in v_failed], [bad_vid.name])
            dev = Device.open(root)
            self.assertEqual(len([t for t in dev.library.snapshot.tracks if is_video(t)]), 1)

            # Podcast batch: 1 valid podcast + 1 corrupt FLAC podcast + 1 album-name-conflicting podcast.
            good_pod = site / "good_pod.m4a"
            shutil.copyfile(FIXTURES / "aac.m4a", good_pod)
            conflict_pod = site / "conflict_pod.m4a"
            shutil.copyfile(FIXTURES / "lossless.m4a", conflict_pod)
            src_wav = site / "tmp.wav"
            write_wave(src_wav)
            bad_pod = _make_corrupt_midstream_flac(src_wav, site / "bad_pod.flac")
            songs, errs = scan_inputs([good_pod, conflict_pod, bad_pod], {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            s_good = replace(songs[0], title="正常节目", artist="主播乙", album="技术播客", media_kind="podcast")
            s_conf = replace(songs[1], title="冲突节目", artist="作者甲", album="同名冲突", media_kind="podcast")
            s_bad = replace(songs[2], title="损坏节目", artist="主播乙", album="技术播客", media_kind="podcast")
            reviewed = {s.key: s for s in (s_good, s_conf, s_bad)}
            p_failed = []
            p_added, _, _, _ = tr.transfer_with_duplicates(dev, reviewed, backups, failed_out=p_failed)
            self.assertEqual(p_added, 1)
            self.assertEqual(len(p_failed), 2)
            self.assertTrue(any("同名" in reason for _, _, reason in p_failed))
            dev2 = Device.open(root)
            self.assertEqual([t.title for t in dev2.library.snapshot.tracks if is_podcast(t)], ["正常节目"])

    def test_photo_batch_skips_corrupt_and_missing_files_without_aborting_good_photos(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")

            good1 = site / "good1.jpg"
            good2 = site / "good2.png"
            Image.new("RGB", (160, 120), (220, 60, 60)).save(good1)
            Image.new("RGB", (120, 160), (60, 180, 90)).save(good2)
            bad_jpg = site / "corrupt.jpg"
            bad_jpg.write_bytes(b"\xff\xd8\xffcorrupt_not_jpeg")
            missing = site / "gone.jpg"

            # All-bad batch returns 0 without touching the device.
            failed_all = []
            with patch("native_photos.device_lock") as lock:
                count_all = native_photos.add_photos(dev, [bad_jpg, missing], backups, failed_out=failed_all)
            lock.assert_not_called()
            self.assertEqual(count_all, 0)
            self.assertEqual(len(failed_all), 2)
            self.assertIn("无法识别这张图片", failed_all[0][2])

            # Mixed batch commits both good photos and reports the 2 bad ones.
            failed = []
            count = native_photos.add_photos(dev, [good1, bad_jpg, good2, missing], backups, failed_out=failed)
            self.assertEqual(count, 2)
            self.assertEqual([n for _, n, _ in failed], [bad_jpg.name, missing.name])
            _, plib = native_photos.load_photo_library(dev)
            self.assertEqual(len(plib.photos), 2)

    def test_ui_keeps_only_failed_items_in_pending_and_shows_summary_for_music_and_photos(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            mock_device(root, model="MC293")

            good_mp3 = site / "ok.mp3"
            shutil.copyfile(FIXTURES / "tone.mp3", good_mp3)
            good_wav = site / "ok.wav"
            write_wave(good_wav)
            bad_flac = _make_corrupt_midstream_flac(good_wav, site / "broken.flac")

            songs, errs = scan_inputs([good_mp3, bad_flac, good_wav], {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])

            good_img = site / "ok.jpg"
            Image.new("RGB", (100, 100), (80, 120, 220)).save(good_img)
            bad_img = site / "broken.jpg"
            bad_img.write_bytes(b"\xff\xd8\xffinvalid")

            window = _make_window(self)
            ui = app.App(window)
            with patch.object(app, "BACKUPS", backups):
                ui.load(root)
                _settle(self, window, ui)

                # Music queue with 2 good + 1 bad track: 2 written, only bad stays in pending!
                # The outcome stays in the transfer panel; the failed file is one click away instead of a popup.
                ui.pending = {s.key: s for s in songs}
                with patch.object(app.messagebox, "showwarning") as warn:
                    ui.send()
                    _settle(self, window, ui)
                    warn.assert_not_called()
                    panel = ui.transfer_panel
                    self.assertEqual(panel.state, "finished")
                    self.assertEqual(panel.title["text"], "✓ 传输完成")
                    self.assertIn("1 项未能传入", panel.failures["text"])
                    panel.failures.event_generate("<Button-1>")
                    warn.assert_called_once()
                    self.assertEqual(warn.call_args.args[0], "部分文件未能传入")
                    self.assertIn("broken.flac", warn.call_args.args[1])
                    panel.done_button.invoke()
                    self.assertFalse(panel.winfo_manager())
                self.assertEqual(list(ui.pending.keys()), [bad_flac.resolve()])
                self.assertIn("另有 1 首因源文件异常已跳过", ui.status.get())
                self.assertEqual(len(Device.open(root).library.snapshot.tracks), 2)

                # Photo mixed batch: good photo imported, the bad one listed from the transfer panel's link.
                with patch.object(app.messagebox, "showwarning") as warn:
                    ui.import_photo_paths([good_img, bad_img])
                    _settle(self, window, ui)
                    warn.assert_not_called()
                    self.assertIn("1 项未能传入", panel.failures["text"])
                    panel.failures.event_generate("<Button-1>")
                    warn.assert_called_once()
                    self.assertIn("broken.jpg", warn.call_args.args[1])
                    panel.done_button.invoke()
                self.assertIn("已传入 1 张照片", ui.status.get())
                self.assertIn("另有 1 张因文件异常已跳过", ui.status.get())

                # Photo all-bad batch: the panel says nothing went in, the link shows why, device untouched.
                with patch.object(app.messagebox, "showerror") as err_box:
                    ui.import_photo_paths([bad_img])
                    _settle(self, window, ui)
                    self.assertIn("未能传入", panel.title["text"])
                    panel.failures.event_generate("<Button-1>")
                    err_box.assert_called_once()
                    self.assertEqual(err_box.call_args.args[0], "未能传入文件")
                    panel.done_button.invoke()
                _, plib = native_photos.load_photo_library(Device.open(root))
                self.assertEqual(len(plib.photos), 1)

    def test_transfer_panel_follows_the_batch_and_cancel_undoes_it_before_the_commit(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root, backups = site / "ipod", site / "backups"
            mock_device(root, model="MC293")
            sources = []
            for n in range(4):
                path = site / f"{n}.mp3"
                shutil.copyfile(FIXTURES / "tone.mp3", path)
                from mutagen.easyid3 import EasyID3
                tags = EasyID3(path)
                tags["title"] = f"歌 {n}"
                tags.save(path)
                sources.append(path)
            songs, errs = scan_inputs(sources, {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            window = _make_window(self)
            ui = app.App(window)
            panel = ui.transfer_panel
            with patch.object(app, "BACKUPS", backups):
                ui.load(root)
                _settle(self, window, ui)
                before = (root / DB).read_bytes()

                # Press 取消 as soon as the window shows the second song being copied. Small files copy faster
                # than the window looks at its queue, so the worker waits at its next check until the press.
                import threading
                seen, steps, pressed = [], [], threading.Event()
                real_update, real_check, real_copied = panel.update_line, tr.check, tr.copied

                def update_line(line):
                    seen.append(line)
                    real_update(line)
                    if str(line).startswith("复制并校验 2/4") and not pressed.is_set():
                        self.assertEqual(str(panel.cancel_button["state"]), "normal")
                        panel.cancel_button.invoke()
                        self.assertEqual(panel.cancel_button["text"], "正在取消…")
                        pressed.set()

                def copied(text, step, *args):
                    steps.append(step)
                    return real_copied(text, step, *args)

                def check(cancelled):
                    if 2 in steps:
                        pressed.wait(10)
                    real_check(cancelled)

                ui.pending = {s.key: s for s in songs}
                with patch.object(panel, "update_line", side_effect=update_line), \
                        patch.object(tr, "copied", side_effect=copied), patch.object(tr, "check", side_effect=check):
                    ui.send()
                    self.assertTrue(panel.running and panel.winfo_manager())
                    _settle(self, window, ui)
                self.assertEqual(panel.state, "finished")
                self.assertEqual(panel.title["text"], "已取消")
                self.assertIn("设备没有改动", panel.detail["text"])
                self.assertEqual((root / DB).read_bytes(), before)
                self.assertFalse((root / tr.STAGE).exists())
                self.assertEqual(len(ui.pending), 4)
                self.assertFalse(any(getattr(line, "committing", False) for line in seen))
                self.assertFalse(ui.progress.winfo_manager())  # the panel replaces the footer bar
                panel.done_button.invoke()

                # Uncancelled: the commit line disables 取消, and the summary stays until 完成.
                states = []

                def watch(line):
                    real_update(line)
                    if getattr(line, "committing", False):
                        states.append((panel.cancel_button["text"], str(panel.cancel_button["state"])))

                with patch.object(panel, "update_line", side_effect=watch):
                    ui.send()
                    _settle(self, window, ui)
                    _settle(self, window, ui)  # the reload that follows a transfer
                self.assertEqual(states, [("正在提交", "disabled")])
                self.assertEqual(panel.title["text"], "✓ 传输完成")
                self.assertIn("已传入 4 首。", panel.detail["text"])  # nothing skipped, so not "跳过 0 首"
                self.assertFalse(panel.failures.winfo_manager())
                self.assertEqual(ui.pending, {})
                self.assertEqual(len(Device.open(root).library.snapshot.tracks), 4)
                self.assertEqual(str(panel.eject_button["state"]), "disabled")  # a folder, not a USB volume

    def test_tkdnd_load_failure_falls_back_to_plain_tk_for_app_and_import_dialog(self):
        from tkinterdnd2 import TkinterDnD

        def broken_tk(*args, **kwargs):
            # Simulate TkinterDnD.Tk.__init__ creating a root and then _require() failing on older macOS.
            stale = app.tk.Tk()
            stale.withdraw()
            raise RuntimeError("Unable to load tkdnd library.")

        with patch.object(TkinterDnD, "Tk", side_effect=broken_tk):
            window = theme.create_root_window()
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
        self.addCleanup(cleanup)
        window.geometry("1100x700+28000+28000")
        self.assertIsNone(getattr(window, "TkdndVersion", None))
        ui = app.App(window)
        self.assertFalse(theme.enable_file_drop((window, ui.tree), lambda _: None))
        dlg = ImportDialog(window, on_close=lambda _: None, paths=(), initial=(), known={})
        window.update_idletasks()
        dlg.destroy()


if __name__ == "__main__":
    unittest.main()
