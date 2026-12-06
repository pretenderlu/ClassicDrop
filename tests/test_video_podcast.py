import gc
import io
import json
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
from test_all_ipods import make_cdb_device

sys.path.insert(0, str(ROOT))
from iPodDB.library import MediaType, WriteChecksum
import app
from import_dialog import MEDIA_KIND_NAMES
from library import Device, is_music, is_podcast, is_video
from music_import import scan_inputs
from native_covers import device_covers
from podcast_dialog import PodcastFeedDialog
import podcast_feed as pf
from transfer import transfer
import video_convert as vc


def _make_video(path, *, size="1280x720", duration=2, fps=30):
    subprocess.run([
        get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc=duration={duration}:size={size}:rate={fps}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}:sample_rate=48000",
        "-c:v", "libx264", "-c:a", "aac", str(path),
    ], check=True)
    return path


def _png_bytes(color=(60, 140, 220)):
    buf = io.BytesIO()
    Image.new("RGB", (200, 200), color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeHttp:
    def __init__(self, data, headers=None):
        self._data = data if isinstance(data, bytes) else json.dumps(data).encode("utf-8")
        self._pos = 0
        self.headers = headers or {"Content-Length": str(len(self._data))}

    def read(self, n=-1):
        if n < 0:
            chunk = self._data[self._pos:]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class VideoConvertAndTransferTests(unittest.TestCase):
    def test_video_profiles_transcode_subtitles_and_native_passthrough(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            src = _make_video(site / "clip.mp4")
            srt = site / "clip.srt"
            # GB18030 encoded Chinese subtitle to verify auto encoding detection.
            srt.write_bytes("1\r\n00:00:00,100 --> 00:00:01,500\r\n你好经典播放器\r\n".encode("gb18030"))

            info = vc.probe_video(src)
            self.assertEqual((info.width, info.height), (1280, 720))
            self.assertTrue(info.has_audio)
            self.assertFalse(vc.is_native_ipod_video(src, info, vc.CLASSIC_VIDEO))
            self.assertEqual(vc.find_sidecar_subtitle(src), srt)
            frame = vc.extract_video_frame(src, info.duration)
            self.assertGreater(len(frame), 500)

            # Classic 320x240 native screen resolution with burned-in Chinese subtitle.
            classic_out = site / "classic.m4v"
            out_info = vc.convert_video(src, classic_out, vc.CLASSIC_VIDEO, subtitle_path=srt)
            self.assertEqual(out_info.video_codec, "h264")
            self.assertIn("baseline", out_info.video_profile.lower())
            self.assertEqual((out_info.width, out_info.height), (320, 240))
            self.assertTrue(out_info.has_ipod_uuid)
            self.assertTrue(vc.is_native_ipod_video(classic_out, out_info, vc.CLASSIC_VIDEO))
            # Verify burned-in Chinese subtitle pixels appear in the bottom letterbox area.
            frame_png = site / "sub_check.png"
            subprocess.run([get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                            "-ss", "0.8", "-i", str(classic_out), "-frames:v", "1", str(frame_png)], check=True)
            with Image.open(frame_png) as fimg:
                bottom = fimg.convert("RGB").crop((0, 190, 320, 240))
                bright = sum(1 for r, g, b in bottom.getdata() if r > 180 and g > 180 and b > 180)
                self.assertGreater(bright, 80)

            # Video 5G / Nano 3G 320x240 L1.3.
            small_out = site / "v5g.m4v"
            small_info = vc.convert_video(src, small_out, vc.VIDEO_5G)
            self.assertEqual((small_info.width, small_info.height), (320, 240))
            self.assertIn("baseline", small_info.video_profile.lower())

    def test_classic_and_nano5_podcast_and_video_full_lifecycle(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            vid = _make_video(site / "show.mp4")
            srt = site / "show.srt"
            srt.write_text("1\n00:00:00,100 --> 00:00:01,500\n中文字幕\n", encoding="utf-8")

            # Non-video model rejects video cleanly during scan.
            nano6 = make_cdb_device(site / "nano6", "MC525", WriteChecksum.HASHAB)
            self.assertFalse(nano6.supports_video)
            self.assertTrue(nano6.supports_podcasts)
            scanned_n6, errs_n6 = scan_inputs([vid], {}, lambda _: None, lambda: False, allow_video=nano6.supports_video)
            self.assertEqual(scanned_n6, [])
            self.assertTrue(any("不支持视频" in e for e in errs_n6))

            # iPod classic: import music + audio podcast + movie + tv_show + video_podcast.
            croot = site / "classic"
            cdev = mock_device(croot, model="MC293")
            self.assertTrue(cdev.supports_video and cdev.supports_podcasts)
            songs, errs = scan_inputs([FIXTURES / "tone.mp3", vid], {}, lambda _: None, lambda: False,
                                      default_kind="podcast", video_profile=cdev.video_profile, allow_video=True)
            self.assertEqual(errs, [])
            # Local videos always default to 'movie' even when imported while browsing Podcasts.
            self.assertEqual(songs[0].media_kind, "podcast")
            self.assertEqual(songs[1].media_kind, "movie")
            pod = replace(songs[0], title="第一期播客", artist="主播甲", album="科技频道",
                          podcast_rss_url="https://example.com/rss", podcast_guid="ep-1")
            tv = replace(songs[1], title="第一集", artist="导演甲", album="经典剧集",
                         media_kind="tv_show", show="经典剧集", season_number=1, episode_number=1)
            reviewed = {pod.key: pod, tv.key: tv}
            added, skipped, _ = transfer(cdev, list(reviewed), site / "bak_c", reviewed=reviewed)
            self.assertEqual((added, skipped), (2, 0))

            cdev = Device.open(croot)
            tracks = cdev.library.snapshot.tracks
            self.assertEqual(len(tracks), 2)
            t_pod, t_tv = tracks
            self.assertTrue(is_podcast(t_pod) and not is_music(t_pod))
            self.assertTrue(t_pod.metadata.remember_position and t_pod.metadata.skip_shuffle)
            self.assertEqual(t_pod.metadata.podcast_rss_url, "https://example.com/rss")
            self.assertTrue(is_video(t_tv) and not is_music(t_tv))
            self.assertEqual(t_tv.media_types, (MediaType.TV_SHOW,))
            self.assertEqual(t_tv.show, "经典剧集")
            self.assertGreater(t_tv.artwork_id, 0)
            _, large = device_covers(cdev)
            self.assertIn(t_tv.artwork_id, large)

            # Music-only removal protects podcasts and videos; full media removal deletes them + frees files.
            with self.assertRaises(ValueError):
                transfer(cdev, [], site / "bak_c", remove_ids=[t_pod.track_id], remove_music_only=True)
            vid_rel = t_tv.metadata.location
            self.assertTrue((croot / vid_rel).is_file())
            transfer(cdev, [], site / "bak_c", remove_ids=[t_pod.track_id, t_tv.track_id], remove_music_only=False)
            self.assertEqual(Device.open(croot).library.snapshot.tracks, ())
            self.assertFalse((croot / vid_rel).exists())

            # Nano 5G (HASH72 + SQLite) writes video + subtitle metadata + podcast cleanly.
            n5root = site / "nano5"
            n5 = make_cdb_device(n5root, "MC027", WriteChecksum.HASH72)
            self.assertTrue(n5.supports_video and n5.uses_sqlite)
            added5, skipped5, _ = transfer(n5, list(reviewed), site / "bak_n5", reviewed=reviewed)
            self.assertEqual((added5, skipped5), (2, 0))
            n5_after = Device.open(n5root)
            self.assertEqual(len(n5_after.library.snapshot.tracks), 2)
            self.assertTrue(is_video(n5_after.library.snapshot.tracks[1]))


class PodcastFeedTests(unittest.TestCase):
    def test_search_parse_rss_and_download_episode(self):
        search_json = {
            "results": [{
                "collectionName": "声东击西",
                "artistName": "ETW Studio",
                "feedUrl": "https://feeds.example.com/sdjx.xml",
                "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/p/100x100bb.jpg",
                "primaryGenreName": "科技",
            }]
        }
        with patch.object(pf, "urlopen", return_value=_FakeHttp(search_json)):
            shows = pf.search_podcasts("声东击西", limit=5)
        self.assertEqual(len(shows), 1)
        self.assertEqual(shows[0].title, "声东击西")
        self.assertTrue(shows[0].cover_url.endswith("/600x600bb.jpg"))

        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
          <channel>
            <title>Test Show</title>
            <itunes:author>Host Name</itunes:author>
            <itunes:image href="https://example.com/show.jpg" />
            <item>
              <title>Ep 1: Audio</title>
              <pubDate>Fri, 04 Dec 2026 08:00:00 +0000</pubDate>
              <itunes:duration>45:12</itunes:duration>
              <description><![CDATA[<p>Hello <b>World</b></p>]]></description>
              <guid>guid-1</guid>
              <enclosure url="https://example.com/ep1.mp3" type="audio/mpeg" length="12345" />
            </item>
            <item>
              <title>Ep 2: Video</title>
              <itunes:duration>1:02:03</itunes:duration>
              <guid>guid-2</guid>
              <enclosure url="https://example.com/ep2.mp4" type="video/mp4" length="99999" />
            </item>
          </channel>
        </rss>"""
        feed = pf.parse_feed_xml(rss_xml, "https://feeds.example.com/rss")
        self.assertEqual((feed.title, feed.author, feed.cover_url), ("Test Show", "Host Name", "https://example.com/show.jpg"))
        self.assertEqual(len(feed.episodes), 2)
        ep1, ep2 = feed.episodes
        self.assertEqual((ep1.title, ep1.duration_s, ep1.duration_text, ep1.description, ep1.is_video),
                         ("Ep 1: Audio", 2712, "45:12", "Hello World", False))
        self.assertGreater(ep1.published, 1700000000)
        self.assertTrue(ep2.is_video)
        self.assertEqual(ep2.duration_text, "1:02:03")

        with TemporaryDirectory() as tmp:
            audio_bytes = (FIXTURES / "tone.mp3").read_bytes()
            marks = []
            with patch.object(pf, "urlopen", return_value=_FakeHttp(audio_bytes)):
                out = pf.download_episode(ep1, Path(tmp), report=marks.append)
            self.assertEqual(out.suffix, ".mp3")
            self.assertEqual(out.read_bytes(), audio_bytes)
            self.assertTrue(marks)


class VideoPodcastUITests(unittest.TestCase):
    def make_window(self):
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
        self.addCleanup(cleanup)
        return window

    def wait_until(self, window, predicate, timeout=8.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            window.update()
            val = predicate()
            if val:
                return val
            time.sleep(0.015)
        self.fail("Timed out waiting for UI condition")

    def test_import_dialog_kind_switching_rss_dialog_and_sidebar_views(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            vid = _make_video(site / "clip.mp4")
            (site / "clip.srt").write_text("1\n00:00:00,100 --> 00:00:01,500\n字幕\n", encoding="utf-8")
            root = site / "classic"
            dev = mock_device(root, model="MC293")

            window = self.make_window()
            ui = app.App(window)
            window.geometry("960x620+28000+28000")
            ui.device = dev
            ui.render()
            window.update()

            # 1. ImportDialog: switch audio to podcast, video to tv_show, and transfer both + 1 song.
            dlg = None
            try:
                ui.add_files([FIXTURES / "tone.mp3", FIXTURES / "aac.m4a", vid])
                dlg = self.wait_until(window, lambda: next(
                    (w for w in window.winfo_children()
                     if isinstance(w, app.ImportDialog) and len(w.rows) == 3 and not w.scanning), None))
                # Mark aac.m4a as Podcast with a distinct show name.
                aac_key = (FIXTURES / "aac.m4a").resolve()
                dlg.tree.selection_set(str(aac_key))
                window.update()
                dlg.kind_box.set(MEDIA_KIND_NAMES["podcast"])
                dlg.kind_box.event_generate("<<ComboboxSelected>>")
                window.update()
                dlg.values["album"].set("周末播客")
                window.update()
                self.assertEqual(dlg.rows[aac_key].media_kind, "podcast")
                self.assertEqual(dlg.field_labels["album"]["text"], "播客节目")

                # Inspect video: subtitle row visible, lossless_mode_box hidden, switch to tv_show.
                dlg.tree.selection_set(str(vid))
                window.update()
                self.assertTrue(dlg.sub_row.winfo_manager())
                self.assertFalse(dlg.lossless_mode_box.winfo_manager())
                dlg.kind_box.set(MEDIA_KIND_NAMES["tv_show"])
                dlg.kind_box.event_generate("<<ComboboxSelected>>")
                window.update()
                self.assertEqual(dlg.rows[vid].media_kind, "tv_show")
                dlg.values["album"].set("周末剧集")
                window.update()
                self.assertEqual(dlg.rows[vid].show, "周末剧集")

                with patch.object(app, "BACKUPS", site / "backups"), \
                     patch.object(app.messagebox, "showerror") as show_err, \
                     patch.object(app.messagebox, "showwarning") as show_warn:
                    dlg.send_button.invoke()
                    self.wait_until(window, lambda: not dlg.winfo_exists())
                    self.wait_until(window, lambda: not ui.busy)
                    show_err.assert_not_called()
                    show_warn.assert_not_called()
                    self.assertEqual(len(ui.device.library.snapshot.tracks), 3)
            finally:
                if dlg is not None and dlg.winfo_exists():
                    dlg.cancel()

            # 2. Sidebar separates 所有歌曲 (1), 播客 (1), 视频 (1)!
            self.assertIn("podcasts", ui.keys)
            self.assertIn("videos", ui.keys)
            ui.view = "library"
            ui.render()
            self.assertEqual(len(ui.rows), 1)
            ui.view = "podcasts"
            ui.render()
            self.assertEqual(len(ui.rows), 1)
            ui.view = "videos"
            ui.render()
            self.assertEqual(len(ui.rows), 1)
            self.assertEqual(ui.tree.item("0", "values")[2], "电视节目")

            # 3. PodcastFeedDialog: persistent subscriptions + synced badge + download into ImportDialog!
            subs_file = site / "podcasts.json"
            fake_show = pf.PodcastShow("测试电台", "测试主播", "https://example.com/feed.xml", "https://example.com/c.png")
            ep_old = pf.PodcastEpisode("已传旧期", "https://example.com/0.mp3", "audio/mpeg", 1733200000, 500, "旧简介", "old-guid")
            ep_new = pf.PodcastEpisode("第 1 期", "https://example.com/1.mp3", "audio/mpeg", 1733300000, 600, "简介", "g1")
            fake_feed = pf.PodcastFeed("测试电台", "测试主播", "https://example.com/feed.xml", "https://example.com/c.png", (ep_old, ep_new))
            dl_mp3 = site / "dl" / "ep1.mp3"
            dl_mp3.parent.mkdir(exist_ok=True)
            dl_mp3.write_bytes((FIXTURES / "tone.mp3").read_bytes())

            with patch.object(pf, "SUBSCRIPTIONS_FILE", subs_file), \
                 patch.object(pf, "search_podcasts", return_value=[fake_show]), \
                 patch.object(pf, "fetch_feed", return_value=fake_feed), \
                 patch.object(pf, "download_cover", return_value=_png_bytes()), \
                 patch.object(pf, "download_episode", return_value=dl_mp3):
                pdlg = PodcastFeedDialog(
                    window, on_ready=lambda songs: ui.add_files((), initial=songs),
                    subscriptions_path=subs_file, synced_guids=frozenset({"old-guid"}),
                )
                pdlg.input_var.set("测试电台")
                pdlg.go_button.invoke()
                self.wait_until(window, lambda: bool(pdlg.shows))
                # Subscribe & verify persistence in podcasts.json and left rail!
                pdlg.subscribe_item(fake_show)
                self.assertEqual([s.title for s in pf.load_subscriptions(subs_file)], ["测试电台"])
                self.assertIn(fake_show.feed_url, pdlg.sub_cards)
                pdlg.select_subscription(fake_show.feed_url)
                self.wait_until(window, lambda: pdlg.feed is not None and len(pdlg.episode_rows) == 2)
                # Old synced episode is NOT auto-checked; new episode IS auto-checked!
                self.assertFalse(pdlg.episode_rows[0][1].get())
                self.assertTrue(pdlg.episode_rows[1][1].get())
                pdlg.download_button.invoke()
                self.wait_until(window, lambda: not pdlg.winfo_exists())
                preview = self.wait_until(window, lambda: next(
                    (w for w in window.winfo_children() if isinstance(w, app.ImportDialog) and len(w.rows) == 1), None))
                imported = next(iter(preview.rows.values()))
                self.assertEqual((imported.media_kind, imported.title, imported.artist, imported.album),
                                 ("podcast", "第 1 期", "测试主播", "测试电台"))
                self.assertIsNotNone(imported.cover)
                self.assertEqual(imported.podcast_rss_url, "https://example.com/feed.xml")
                preview.cancel()

                # Unsubscribe persists removal cleanly.
                pf.remove_subscription(fake_show.feed_url, subs_file)
                self.assertEqual(pf.load_subscriptions(subs_file), [])


if __name__ == "__main__":
    unittest.main()
