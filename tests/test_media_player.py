import gc
import json
import subprocess
import sys
import time
import wave
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from imageio_ffmpeg import get_ffmpeg_exe

from test_classicdrop import FIXTURES, ROOT, mock_device

sys.path.insert(0, str(ROOT))
import app
import media_player as mp
import video_convert as vc


def _make_video(path, *, size="640x360", duration=2, fps=24):
    subprocess.run([
        get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc=duration={duration}:size={size}:rate={fps}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}:sample_rate=44100",
        "-c:v", "libx264", "-c:a", "aac", str(path),
    ], check=True)
    return path


def _bright_bottom_pixels(img):
    w, h = img.size
    raw = img.convert("RGB").crop((0, int(h * 0.65), w, h)).tobytes()
    return sum(1 for i in range(0, len(raw), 3) if raw[i] > 210 and raw[i + 1] > 210 and raw[i + 2] > 210)


class SubtitleStyleAndMediaPlayerTests(unittest.TestCase):
    def test_subtitle_fonts_preview_compositing_and_custom_size_burn(self):
        fonts = vc.available_subtitle_fonts()
        self.assertTrue(fonts)
        self.assertEqual(fonts[0][0], vc.DEFAULT_SUBTITLE_FONT)

        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            src = _make_video(site / "demo.mp4")
            srt = site / "demo.srt"
            srt.write_text("1\n00:00:00,100 --> 00:00:01,800\n经典播放器字幕预览\nSubtitle Preview\n",
                           encoding="utf-8")

            frame = vc.extract_screen_frame(src, vc.CLASSIC_VIDEO, 0.8)
            self.assertEqual(frame.size, (320, 240))
            # 16:9 letterboxed into 4:3 leaves black bars at top and bottom.
            self.assertEqual(frame.getpixel((10, 5)), (0, 0, 0))
            self.assertEqual(frame.getpixel((10, 235)), (0, 0, 0))

            cues = vc.parse_srt(srt)
            lines = vc.active_subtitle_lines(cues, 0.8)
            self.assertEqual(lines, ["经典播放器字幕预览", "Subtitle Preview"])
            self.assertFalse(vc.active_subtitle_lines(cues, 1.95))

            small_img = vc.composite_subtitle(frame, lines, subtitle_size="small")
            xlarge_img = vc.composite_subtitle(frame, lines, subtitle_size="xlarge")
            self.assertEqual(small_img.size, (320, 240))
            self.assertEqual(xlarge_img.size, (320, 240))
            bright_small = _bright_bottom_pixels(small_img)
            bright_xlarge = _bright_bottom_pixels(xlarge_img)
            self.assertGreater(bright_small, 120)
            self.assertGreater(bright_xlarge, bright_small)

            out = site / "out.m4v"
            info = vc.convert_video(src, out, vc.CLASSIC_VIDEO, subtitle_path=srt,
                                    subtitle_font="auto", subtitle_size="large")
            self.assertEqual((info.width, info.height), (320, 240))
            burned = vc.extract_screen_frame(out, vc.CLASSIC_VIDEO, 0.8)
            self.assertGreater(_bright_bottom_pixels(burned), 120)

    def test_decode_audio_wav_clock_streamer_and_cross_platform_player(self):
        self.assertEqual(mp.format_clock(0), "0:00")
        self.assertEqual(mp.format_clock(75), "1:15")
        self.assertEqual(mp.format_clock(3661), "1:01:01")

        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            mp3_wav = site / "tone.wav"
            self.assertTrue(mp.decode_audio_wav(FIXTURES / "tone.mp3", mp3_wav))
            with wave.open(str(mp3_wav), "rb") as wf:
                self.assertEqual((wf.getnchannels(), wf.getsampwidth(), wf.getframerate()), (2, 2, 44100))
                self.assertGreater(wf.getnframes(), 10000)

            vid = _make_video(site / "clip.mp4", duration=2)
            vid_wav = site / "clip.wav"
            self.assertTrue(mp.decode_audio_wav(vid, vid_wav, start_s=0.3, duration_s=1.0))
            with wave.open(str(vid_wav), "rb") as wf:
                dur = wf.getnframes() / wf.getframerate()
                self.assertAlmostEqual(dur, 1.0, delta=0.2)

            # Test non-Windows (macOS/fallback) AudioPlayer state machine & WAV duration reading.
            with patch.object(mp.system, "WINDOWS", False), patch.object(mp.system, "MAC", False):
                player = mp.AudioPlayer()
                player.load_wav(vid_wav, autoplay=True)
                self.assertEqual(player.state, "playing")
                self.assertGreaterEqual(player.duration_ms, 800)
                player.pause()
                self.assertEqual(player.state, "paused")
                player.seek(500)
                self.assertEqual(player.position_ms, 500)
                player.resume()
                self.assertEqual(player.state, "playing")
                player.stop()
                self.assertEqual(player.state, "stopped")

            # VideoFrameStreamer produces exact target screen-size RGB frames and terminates cleanly.
            streamer = mp.VideoFrameStreamer(vid, 320, 240, start_s=0.0, fps=10)
            try:
                ts, frame = streamer.frames.get(timeout=5.0)
                self.assertEqual(frame.size, (320, 240))
                self.assertGreaterEqual(ts, 0.0)
            finally:
                streamer.close()


class ChunkedPlaybackTests(unittest.TestCase):
    """A long source is decoded a few seconds at a time here, so that the test sees several chunks."""

    def run_until(self, playback, predicate, timeout=20.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            playback.tick()
            if predicate():
                return
            time.sleep(0.01)
        self.fail(f"timed out in state {playback.state}")

    def test_plays_in_chunks_seeks_outside_them_and_ends(self):
        with TemporaryDirectory() as tmp, patch.object(mp.system, "WINDOWS", False), \
                patch.object(mp.system, "MAC", False):
            site = Path(tmp).resolve()
            source = _make_video(site / "long.mp4", duration=7)
            decoded = []
            real = mp.decode_audio_wav

            def counting(src, dest, **kw):
                decoded.append((round(kw["start_s"], 2), kw["duration_s"]))
                return real(src, dest, **kw)

            player = mp.AudioPlayer()
            with patch.object(mp, "decode_audio_wav", side_effect=counting):
                playback = mp.ChunkedPlayback(player, source, duration_ms=7000, chunk_s=2.0)
                playback.start(0)
                self.assertEqual(playback.state, "loading")
                self.run_until(playback, lambda: playback.state == "playing")
                self.assertEqual(decoded, [(0.0, 2.0)])  # only the first chunk before the first sound
                self.assertEqual(playback.duration_ms, 7000)

                # The next chunk is decoded ahead and follows when this one ends.
                self.run_until(playback, lambda: len(decoded) == 2)
                self.assertEqual(decoded[1], (2.0, 2.0))
                self.run_until(playback, lambda: playback.position_ms >= 2000 and playback.state == "playing")

                # Within the chunk the player just seeks; past it decoding starts again from there.
                before = len(decoded)
                playback.seek(playback.position_ms + 100)
                self.assertEqual(len(decoded), before)
                playback.seek(5500)
                self.run_until(playback, lambda: decoded[-1][0] == 5.5)  # recorded by the decoding thread
                self.assertEqual(decoded[-1], (5.5, 2.0))
                self.run_until(playback, lambda: playback.state in ("playing", "ended"))
                self.assertGreaterEqual(playback.position_ms, 5500)

                # Paused while a chunk is still decoding: it loads paused.
                playback.seek(500)
                playback.pause()
                self.run_until(playback, lambda: playback.state == "paused")
                playback.resume()
                self.assertEqual(playback.state, "playing")

                playback.seek(6800)
                self.run_until(playback, lambda: playback.state == "ended", timeout=30)
                self.assertEqual(playback.position_ms, 7000)
                playback.close()
            self.assertEqual(player.state, "stopped")

    def test_a_cue_span_stays_inside_its_bounds_and_an_unknown_length_is_probed(self):
        with TemporaryDirectory() as tmp, patch.object(mp.system, "WINDOWS", False), \
                patch.object(mp.system, "MAC", False):
            decoded = []
            real = mp.decode_audio_wav

            def counting(src, dest, **kw):
                decoded.append((round(kw["start_s"], 2), round(kw["duration_s"], 2)))
                return real(src, dest, **kw)

            source = _make_video(Path(tmp).resolve() / "album.mp4", duration=5)
            with patch.object(mp, "decode_audio_wav", side_effect=counting):
                span = mp.ChunkedPlayback(mp.AudioPlayer(), source, start_s=1.0, duration_s=1.5, chunk_s=60.0)
                span.start(0)
                self.run_until(span, lambda: span.state == "playing")
                self.assertEqual((decoded, span.duration_ms), ([(1.0, 1.5)], 1500))
                span.close()

                whole = mp.ChunkedPlayback(mp.AudioPlayer(), FIXTURES / "tone.mp3", chunk_s=60.0)
                whole.start(0)
                self.run_until(whole, lambda: whole.state == "playing")
                self.assertGreater(whole.duration_ms, 0)
                whole.close()

    def test_a_source_that_cannot_be_decoded_reports_an_error(self):
        with TemporaryDirectory() as tmp, patch.object(mp.system, "WINDOWS", False), \
                patch.object(mp.system, "MAC", False):
            broken = Path(tmp) / "broken.mp3"
            broken.write_bytes(b"not audio at all")
            playback = mp.ChunkedPlayback(mp.AudioPlayer(), broken, duration_ms=3000)
            playback.start(0)
            self.run_until(playback, lambda: playback.state == "error")
            self.assertTrue(playback.error)
            playback.close()


class PlaybackAndSubtitlePreviewUITests(unittest.TestCase):
    def make_window(self):
        window = app.TkinterDnD.Tk()
        def cleanup():
            try:
                for timer in window.tk.call("after", "info"):
                    try:
                        window.after_cancel(timer)
                    except Exception:
                        pass
            except Exception:
                pass
            if window.winfo_exists():
                window.destroy()
            gc.collect()
        self.addCleanup(cleanup)
        return window

    def wait_until(self, window, predicate, timeout=10.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            window.update()
            val = predicate()
            if val:
                return val
            time.sleep(0.02)
        self.fail("Timed out waiting for UI condition")

    def test_import_video_preview_subtitle_persistence_and_main_window_playback(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            vid = _make_video(site / "clip.mp4", duration=2)
            (site / "clip.srt").write_text("1\n00:00:00,100 --> 00:00:01,800\n中文字幕实时预览\n",
                                           encoding="utf-8")
            root = site / "classic"
            dev = mock_device(root, model="MC293")
            settings = site / "settings.json"

            window = self.make_window()
            ui = app.App(window, settings=settings)
            self.addCleanup(ui.stop_playback)
            window.geometry("960x620+28000+28000")
            ui.device = dev
            ui.render()
            window.update()

            # 1. ImportDialog: live video screen preview + subtitle font/size persistence + zero clipping.
            dlg = None
            try:
                ui.add_files([FIXTURES / "tone.mp3", vid])
                dlg = self.wait_until(window, lambda: next(
                    (w for w in window.winfo_children()
                     if isinstance(w, app.ImportDialog) and len(w.rows) == 2 and not w.scanning), None))

                mp3_key = (FIXTURES / "tone.mp3").resolve()
                dlg.tree.selection_set(str(mp3_key))
                window.update()
                self.assertTrue(dlg.cover_head.winfo_manager())
                self.assertFalse(dlg.video_head.winfo_manager())
                self.assertEqual(str(dlg.audition_button["state"]), "normal")

                dlg.tree.selection_set(str(vid))
                self.wait_until(window, lambda: dlg.video_preview_image is not None)
                dlg.update_idletasks()
                self.assertTrue(dlg.video_head.winfo_manager())
                self.assertFalse(dlg.cover_head.winfo_manager())
                self.assertEqual(dlg.video_preview_image.size, (320, 240))
                edit = dlg.video_head.master
                self.assertLessEqual(dlg.hint_box.winfo_y() + dlg.hint_box.winfo_height(),
                                     edit.winfo_height())

                bright_before = _bright_bottom_pixels(dlg.video_preview_image)
                self.assertGreater(bright_before, 100)

                dlg.sub_size_box.set("特大")
                dlg.sub_size_box.event_generate("<<ComboboxSelected>>")
                window.update()
                self.assertEqual(dlg.rows[vid].subtitle_size, "xlarge")
                self.assertGreater(_bright_bottom_pixels(dlg.video_preview_image), bright_before)
                self.assertEqual(ui.subtitle_size, "xlarge")
                saved = json.loads(settings.read_text(encoding="utf-8"))
                self.assertEqual(saved["subtitle_size"], "xlarge")

                if len(dlg.font_choices) > 1:
                    alt_key, alt_label = dlg.font_choices[1]
                    dlg.sub_font_box.set(alt_label)
                    dlg.sub_font_box.event_generate("<<ComboboxSelected>>")
                    window.update()
                    self.assertEqual(dlg.rows[vid].subtitle_font, alt_key)
                    self.assertEqual(ui.subtitle_font, alt_key)
                    saved = json.loads(settings.read_text(encoding="utf-8"))
                    self.assertEqual(saved["subtitle_font"], alt_key)

                with patch.object(app, "BACKUPS", site / "backups"), \
                     patch.object(app.messagebox, "showerror") as show_err, \
                     patch.object(app.messagebox, "showwarning") as show_warn:
                    dlg.send_button.invoke()
                    self.wait_until(window, lambda: not dlg.winfo_exists())
                    self.wait_until(window, lambda: not ui.busy)
                    show_err.assert_not_called()
                    show_warn.assert_not_called()
            finally:
                if dlg is not None and dlg.winfo_exists():
                    dlg.cancel()

            # 2. Main window audio playback bar (using deterministic non-hardware player backend).
            ui.view = "library"
            ui.render()
            window.update()
            self.assertEqual(len(ui.rows), 1)
            ui.tree.selection_set("0")
            window.update()
            self.assertEqual(ui.play_button["text"], "▶ 试听")
            self.assertEqual(str(ui.play_button["state"]), "normal")

            with patch.object(mp.system, "WINDOWS", False), patch.object(mp.system, "MAC", False):
                ui.play_selected()
                self.assertTrue(ui.player_bar.winfo_manager())
                self.wait_until(window, lambda: ui.audio_player.state == "playing")
                self.assertEqual(ui.player_toggle_btn["text"], "⏸ 暂停")
                ui.toggle_playback()
                self.assertEqual(ui.audio_player.state, "paused")
                self.assertEqual(ui.player_toggle_btn["text"], "▶ 继续")
                ui.toggle_playback()
                self.assertEqual(ui.audio_player.state, "playing")
                ui.stop_playback()
                self.assertFalse(ui.player_bar.winfo_manager())
                self.assertEqual(ui.audio_player.state, "stopped")

            # 3. Main window video preview dialog.
            ui.view = "videos"
            ui.render()
            window.update()
            self.assertEqual(len(ui.rows), 1)
            ui.tree.selection_set("0")
            window.update()
            self.assertEqual(ui.play_button["text"], "▶ 试看")
            with patch.object(mp.system, "WINDOWS", False), patch.object(mp.system, "MAC", False):
                ui.play_selected()
                self.assertIsInstance(ui._video_dialog, mp.VideoPreviewDialog)
                self.wait_until(window, lambda: ui._video_dialog.photo is not None)
                self.assertEqual(ui._video_dialog.screen_w, 320)
                self.assertEqual(ui._video_dialog.screen_h, 240)
                ui.stop_playback()
                self.assertIsNone(ui._video_dialog)

    def test_video_only_import_layout_headings_and_status_messages(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            vid = _make_video(site / "movie.mp4", duration=2)
            (site / "movie.srt").write_text("1\n00:00:00,100 --> 00:00:01,800\n电影字幕测试\n",
                                            encoding="utf-8")
            root = site / "classic"
            dev = mock_device(root, model="MC293")

            window = self.make_window()
            ui = app.App(window)
            self.addCleanup(ui.stop_playback)
            window.geometry("960x620+28000+28000")
            ui.device = dev
            ui.render()
            window.update()

            seen_status = []
            status_var = ui.status
            status_trace = status_var.trace_add("write", lambda *_: seen_status.append(status_var.get()))
            self.addCleanup(lambda: status_var.trace_remove("write", status_trace))

            dlg = None
            try:
                ui.add_files([vid])
                dlg = self.wait_until(window, lambda: next(
                    (w for w in window.winfo_children()
                     if isinstance(w, app.ImportDialog) and len(w.rows) == 1 and not w.scanning), None))
                self.wait_until(window, lambda: dlg.video_preview_image is not None)
                dlg.update_idletasks()
                dlg.update()

                heads = [dlg.tree.heading(c, "text") for c in dlg.tree["columns"]]
                self.assertEqual(heads, ["视频标题", "作者", "专辑/剧集", "格式"])
                self.assertEqual(dlg.field_labels["title"]["text"], "视频标题")
                self.assertIn("部视频", dlg.status.get())
                self.assertGreaterEqual(dlg.edit.winfo_width(), dlg.px(420))
                self.assertAlmostEqual(dlg.video_box_w / dlg.video_box_h, 320 / 240, delta=0.04)
                if dlg.winfo_screenheight() >= dlg.px(832):
                    self.assertEqual((dlg.video_box_w, dlg.video_box_h), (dlg.px(320), dlg.px(240)))
                self.assertLessEqual(dlg.hint_box.winfo_y() + dlg.hint_box.winfo_height(),
                                     dlg.edit.winfo_height())

                with patch.object(app, "BACKUPS", site / "backups"), \
                     patch.object(app.messagebox, "showerror") as show_err, \
                     patch.object(app.messagebox, "showwarning") as show_warn:
                    dlg.send_button.invoke()
                    self.wait_until(window, lambda: not dlg.winfo_exists())
                    self.wait_until(window, lambda: not ui.busy)
                    show_err.assert_not_called()
                    show_warn.assert_not_called()
            finally:
                if dlg is not None and dlg.winfo_exists():
                    dlg.cancel()

            self.assertEqual(ui.view, "videos")
            self.assertTrue(any("准备导入视频" in s for s in seen_status), seen_status)
            self.assertTrue(any("烧录字幕" in s for s in seen_status), seen_status)
            self.assertTrue(any("写入视频" in s for s in seen_status), seen_status)
            self.assertIn("已传入 1 部视频", ui.status.get())


if __name__ == "__main__":
    unittest.main()
