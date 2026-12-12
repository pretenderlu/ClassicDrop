import gc
import io
import json
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from imageio_ffmpeg import get_ffmpeg_exe
from PIL import Image

from test_classicdrop import FIXTURES, ROOT, mock_device
from test_all_ipods import make_cdb_device, make_shuffle_device

sys.path.insert(0, str(ROOT))
from iPodDB.library import MediaType, WriteChecksum
import app
from import_dialog import MEDIA_KIND_NAMES
from library import Device, is_music, is_podcast, is_video
from music_import import scan_inputs
from native_covers import device_covers
from podcast_dialog import PodcastFeedDialog
import podcast_feed as pf
from transfer import transfer, transfer_with_duplicates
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
    def test_selected_subtitle_disappearing_cannot_send_a_video_without_it(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "classic"
            dev = mock_device(root, model="MC293")
            source = _make_video(site / "clip.mp4", size="320x240", duration=1)
            subtitle = site / "clip.srt"
            subtitle.write_text("1\n00:00:00,100 --> 00:00:00,800\n字幕\n", encoding="utf-8")
            songs, errors = scan_inputs([source], {}, lambda _: None, lambda: False, video_profile=dev.video_profile)
            self.assertEqual(errors, [])
            song = songs[0]
            self.assertEqual(song.subtitle, subtitle)
            before = (root / dev.db_relative).read_bytes()
            subtitle.unlink()
            rejected = []
            result = transfer_with_duplicates(dev, {song.key: song}, site / "backups", failed_out=rejected)
            self.assertEqual(result[:3], (0, 0, 0))
            self.assertEqual((root / dev.db_relative).read_bytes(), before)
            self.assertEqual(len(rejected), 1)
            self.assertIn("请重新选择", rejected[0][2])
            out = site / "prepared.m4v"
            with self.assertRaisesRegex(ValueError, "请重新选择"):
                vc.convert_video(source, out, dev.video_profile, subtitle_path=subtitle)
            self.assertFalse(out.exists())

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

    def test_short_response_and_cancel_remove_only_download_temporary_data(self):
        audio = (FIXTURES / "tone.mp3").read_bytes()
        episode = pf.PodcastEpisode("Trailer", "https://example.com/clip.mp3", "audio/mpeg", 0, 0, "", "trailer")
        with TemporaryDirectory() as tmp:
            site = Path(tmp)
            existing = site / "01 - Trailer.mp3"
            existing.write_bytes(audio)
            truncated = _FakeHttp(audio[:len(audio)//2], {"Content-Length": str(len(audio))})
            with patch.object(pf, "urlopen", return_value=truncated), self.assertRaisesRegex(ValueError, "下载不完整"):
                pf.download_episode(episode, site)
            self.assertEqual(list(site.iterdir()), [existing])
            self.assertEqual(existing.read_bytes(), audio)
            response = _FakeHttp(audio)
            response.status = 206
            with patch.object(pf, "urlopen", return_value=response), self.assertRaisesRegex(ValueError, "下载不完整"):
                pf.download_episode(episode, site, index=2)
            with patch.object(pf, "urlopen", return_value=_FakeHttp(audio)):
                checks = iter((False, True))
                self.assertIsNone(pf.download_episode(episode, site, index=2, cancelled=lambda: next(checks)))
            self.assertEqual(list(site.iterdir()), [existing])

    def test_episode_match_scopes_guid_and_title_to_a_show(self):
        first = pf.PodcastFeed("Show A", "Host", "https://example.com/a", "", ())
        second = pf.PodcastFeed("Show B", "Host", "https://example.com/b", "", ())
        duplicate_name_new_feed = replace(first, feed_url=second.feed_url)
        trailer = pf.PodcastEpisode("Trailer", "https://example.com/clip.mp3", "audio/mpeg", 0, 0, "", "first")
        index = pf.PodcastSyncIndex([
            (first.feed_url, first.title, first.author, "first", "Trailer"),
            ("", second.title, second.author, "", "Chapter 2"),
        ])
        self.assertTrue(index.contains(first, trailer))
        self.assertTrue(index.contains(first, replace(trailer, title="Renamed")))
        self.assertFalse(index.contains(first, replace(trailer, guid="new")))
        self.assertFalse(index.contains(second, trailer))
        self.assertFalse(index.contains(duplicate_name_new_feed, trailer))
        self.assertTrue(index.contains(second, replace(trailer, title=" Chapter 2 ")))
        self.assertFalse(index.contains(first, replace(trailer, title="Chapter 2", guid="new")))

    def test_every_episode_is_read_newest_first_whatever_the_feed_order(self):
        items = "".join(
            f"<item><title>Ep {n}</title><pubDate>{(datetime(2020, 1, 1, tzinfo=timezone.utc) + timedelta(days=n)).strftime('%a, %d %b %Y %H:%M:%S +0000')}"
            f"</pubDate><enclosure url='https://example.com/{n}.mp3' type='audio/mpeg' /></item>"
            for n in range(1, 151))  # oldest first, as some hosts publish
        undated = "<item><title>Trailer</title><enclosure url='https://example.com/t.mp3' type='audio/mpeg' /></item>"
        rss = f"<rss version='2.0'><channel><title>Long Show</title>{undated}{items}</channel></rss>".encode()
        feed = pf.parse_feed_xml(rss)
        self.assertEqual(len(feed.episodes), 151)
        self.assertEqual([e.title for e in feed.episodes[:2]], ["Ep 150", "Ep 149"])
        self.assertEqual(feed.episodes[-1].title, "Trailer")  # no date: after the dated ones
        self.assertEqual([e.title for e in pf.parse_feed_xml(rss, limit=2).episodes], ["Ep 150", "Ep 149"])

    def test_librivox_search_and_book_feed(self):
        book = {"id": "253", "title": "Pride and Prejudice", "url_rss": "https://librivox.org/rss/253",
                "language": "English", "totaltime": "13:06:44", "num_sections": "37",
                "url_iarchive": "https://www.archive.org/details/pride_and_prejudice_librivox",
                "authors": [{"first_name": "Jane", "last_name": "Austen"}]}
        asked = []

        def reply(url, **_):
            asked.append(url)
            if "title=" in url:
                return json.dumps({"books": [book, {"title": "no feed"}]}).encode()
            raise pf.HTTPError(url, 404, "Not Found", {}, None)  # how LibriVox says "nothing found"

        with patch.object(pf, "_http_read", side_effect=reply):
            shows = pf.search_librivox("Pride")
        self.assertIn("title=%5EPride", asked[0])  # a title-prefix search
        self.assertIn("author=Pride", asked[1])
        self.assertEqual(shows, [pf.PodcastShow(
            "Pride and Prejudice", "Jane Austen", "https://librivox.org/rss/253",
            "https://archive.org/services/img/pride_and_prejudice_librivox", "English · 13:06:44 · 37 章", "audiobook")])
        rss = (b"<rss version='2.0'><channel><title>Pride and Prejudice by Jane Austen (1775 - 1817)</title>"
               b"<item><title>Chapters 1-3</title><pubDate>file element=rss.pubDate</pubDate>"
               b"<enclosure url='https://archive.org/1.mp3' type='audio/mpeg' /></item>"
               b"<item><title>Chapters 4-5</title><pubDate>file element=rss.pubDate</pubDate>"
               b"<enclosure url='https://archive.org/2.mp3' type='audio/mpeg' /></item></channel></rss>")
        feed = pf.parse_feed_xml(rss, "https://librivox.org/rss/253")
        self.assertEqual((feed.title, feed.author), ("Pride and Prejudice", "Jane Austen"))
        self.assertEqual([e.title for e in feed.episodes], ["Chapters 1-3", "Chapters 4-5"])  # reading order kept

    def test_a_subscription_remembers_whether_it_is_an_audiobook(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "podcasts.json"
            path.write_text(json.dumps([{"title": "旧订阅", "feed_url": "https://example.com/old.xml"}]), encoding="utf-8")
            self.assertEqual([s.kind for s in pf.load_subscriptions(path)], ["podcast"])  # saved before kinds
            show = pf.PodcastShow("评书连播", "主播", "https://example.com/book.xml")
            pf.add_subscription(show, path, kind="audiobook")
            pf.add_subscription(show, path)  # refreshing the title keeps the choice
            pf.add_subscription(pf.PodcastShow("Emma", "Jane Austen", "https://librivox.org/rss/86"), path)
            subs = {s.title: s for s in pf.load_subscriptions(path)}
            self.assertEqual((subs["评书连播"].kind, subs["Emma"].kind, subs["旧订阅"].kind),
                             ("audiobook", "audiobook", "podcast"))
            self.assertTrue(subs["评书连播"].is_audiobook)
            pf.add_subscription(show, path, kind="podcast")
            self.assertEqual(next(s.kind for s in pf.load_subscriptions(path) if s.title == "评书连播"), "podcast")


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

    def test_reviewed_native_alac_transfers_as_aac_to_shuffle(self):
        from mutagen.mp4 import MP4
        window = self.make_window()
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "shuffle"
            dev = make_shuffle_device(root, version=1)
            self.assertFalse(dev.supports_alac)
            ui = app.App(window)
            ui.device = dev
            source = FIXTURES / "lossless.m4a"
            ui.add_files([source])
            preview = self.wait_until(window, lambda: next((
                w for w in window.winfo_children() if isinstance(w, app.ImportDialog) and w.rows and not w.scanning
            ), None))
            song = next(iter(preview.rows.values()))
            self.assertEqual((song.copy_requires_alac, song.mode, song.choices), (True, "aac", ("aac",)))
            preview.finish(False)
            self.assertEqual(ui.pending[song.key].mode, "aac")
            # Offline preview may still have selected copy; the real device must override that too.
            original, errors = scan_inputs([source], {}, lambda _: None, lambda: False)
            self.assertEqual(errors, [])
            self.assertEqual(original[0].mode, "copy")
            for reviewed in (ui.pending[song.key], original[0]):
                added, skipped, _, _ = transfer_with_duplicates(
                    dev, {song.key: reviewed}, site / "backup", decisions={song.key: "keep_both"})
                self.assertEqual((added, skipped), (1, 0))
                dev = Device.open(root)
                saved = root / dev.library.snapshot.tracks[-1].metadata.location
                self.assertTrue(MP4(saved).info.codec.startswith("mp4a"))

    def test_download_cache_keeps_preview_source_and_discards_failed_items(self):
        window = self.make_window()
        bad = pf.PodcastEpisode("Broken", "https://example.com/bad.mp3", "audio/mpeg", 0, 0, "", "bad")
        good = pf.PodcastEpisode("Trailer", "https://example.com/good.mp3", "audio/mpeg", 0, 0, "", "good")
        feed = pf.PodcastFeed("Show", "Host", "https://example.com/show.xml", "", (bad, good))
        with TemporaryDirectory() as tmp:
            site = Path(tmp)
            received = []
            cache_root = site / "cache"

            def download(ep, dest_dir, **_):
                local = dest_dir / (ep.guid + ".mp3")
                if ep == bad:
                    local.write_bytes(b"leftover")
                    raise ValueError("bad data")
                local.write_bytes((FIXTURES / "tone.mp3").read_bytes())
                return local

            with patch("podcast_dialog.PODCAST_CACHE", cache_root), patch.object(
                    pf, "download_episode", side_effect=download), patch("podcast_dialog.messagebox.showwarning") as warning:
                dialog = PodcastFeedDialog(window, on_ready=received.extend, subscriptions_path=site / "subs.json")
                self.addCleanup(lambda: dialog.winfo_exists() and dialog.destroy())
                dialog._render_feed(feed, None)
                for _, var, _ in dialog.episode_rows:
                    var.set(True)
                dialog.download_selected()
                self.wait_until(window, lambda: len(received) == 1)
                warning.assert_called_once()
            queued = replace(received.pop(), title="Renamed")
            self.assertTrue(queued.path.is_file())
            cache_entries = list(cache_root.iterdir())
            self.assertEqual(len(cache_entries), 1)
            # macOS may return /private/var for a path reached through /var.
            self.assertTrue(cache_entries[0].samefile(queued.path.parent))
            saved_path = queued.path
            del queued
            gc.collect()
            self.assertFalse(saved_path.exists())

    def test_long_show_is_listed_a_page_at_a_time(self):
        window = self.make_window()
        window.geometry("960x620+28000+28000")
        episodes = tuple(pf.PodcastEpisode(f"第 {n} 期", f"https://example.com/{n}.mp3", "audio/mpeg",
                                           1733300000 - n * 86400, 600, "", f"g{n}") for n in range(1, 131))
        feed = pf.PodcastFeed("长节目", "主播", "https://example.com/long.xml", "", episodes)
        with TemporaryDirectory() as tmp, patch.object(pf, "fetch_feed", return_value=feed):
            subs = Path(tmp) / "podcasts.json"
            dialog = PodcastFeedDialog(window, on_ready=lambda songs: None, subscriptions_path=subs,
                                       synced_episodes={(feed.feed_url, feed.title, feed.author, "g1", "第 1 期")})
            self.addCleanup(lambda: dialog.winfo_exists() and dialog.destroy())
            dialog.load_feed(feed.feed_url)
            self.wait_until(window, lambda: len(dialog.episode_rows) == 60)
            self.assertEqual(dialog.more_button["text"], "再显示 60 期（还有 70 期更早的）")
            self.assertEqual(dialog.show_sub_lbl["text"], "主播 · 共 130 期")
            self.assertIn("共 130 期，显示最新 60 期", dialog.status_var.get())
            dialog.more_button.invoke()
            self.assertEqual(len(dialog.episode_rows), 120)
            self.assertEqual(dialog.more_button["text"], "再显示 10 期（还有 10 期更早的）")
            dialog.more_button.invoke()
            self.assertEqual(len(dialog.episode_rows), 130)
            self.assertIsNone(dialog.more_button)
            self.assertIn("共 130 期，勾选后", dialog.status_var.get())
            # Only the newest episode not yet on the iPod starts ticked, however many pages are shown.
            self.assertEqual([ep.title for ep, var, _ in dialog.episode_rows if var.get()], ["第 2 期"])
            self.assertEqual([ep.title for ep, _, _ in dialog.episode_rows[:2]], ["第 1 期", "第 2 期"])

    def test_a_show_marked_as_audiobook_downloads_chapters_as_audiobooks_in_reading_order(self):
        from mutagen.easyid3 import EasyID3
        window = self.make_window()
        window.geometry("960x620+28000+28000")
        # A serial novel published newest first, as most podcast hosts do.
        episodes = tuple(pf.PodcastEpisode(f"第 {n} 回", f"https://example.com/{n}.mp3", "audio/mpeg",
                                           1733000000 + n * 86400, 600, "", f"g{n}") for n in range(3, 0, -1))
        feed = pf.PodcastFeed("三国演义评书", "主播", "https://example.com/sanguo.xml", "", episodes)
        received = []
        with TemporaryDirectory() as tmp:
            site = Path(tmp)
            subs = site / "podcasts.json"

            def fake_download(ep, dest_dir, **_):
                out = Path(dest_dir) / f"{ep.guid}.mp3"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes((FIXTURES / "tone.mp3").read_bytes())
                return out

            with patch.object(pf, "fetch_feed", return_value=feed), \
                    patch.object(pf, "download_cover", return_value=None), \
                    patch.object(pf, "download_episode", side_effect=fake_download), \
                    patch("podcast_dialog.PODCAST_CACHE", site / "cache"):
                dialog = PodcastFeedDialog(window, on_ready=received.extend, subscriptions_path=subs,
                                           synced_books=frozenset({("三国演义评书", "第 1 回")}))
                self.addCleanup(lambda: dialog.winfo_exists() and dialog.destroy())
                dialog.load_feed(feed.feed_url)
                self.wait_until(window, lambda: len(dialog.episode_rows) == 3)
                self.assertFalse(dialog.audiobook_var.get())
                self.assertEqual([ep.title for ep, _, _ in dialog.episode_rows], ["第 3 回", "第 2 回", "第 1 回"])
                dialog.toggle_current_subscription()  # subscribe, then mark it
                dialog.audiobook_check.invoke()
                self.assertEqual(pf.load_subscriptions(subs)[0].kind, "audiobook")
                self.assertIn("有声书", dialog.sub_cards[feed.feed_url][3]["text"])
                self.assertEqual([ep.title for ep, _, _ in dialog.episode_rows], ["第 1 回", "第 2 回", "第 3 回"])
                self.assertEqual(dialog.recent_button["text"], "选接下来 5 章")
                self.assertIn("共 3 章", dialog.show_sub_lbl["text"])
                # 第 1 回 is on the iPod already, so the next chapter starts ticked.
                self.assertEqual([ep.title for ep, var, _ in dialog.episode_rows if var.get()], ["第 2 回"])
                self.assertEqual(dialog.count_var.get(), "已勾选 1 章有声书")
                dialog.download_button.invoke()
                self.wait_until(window, lambda: received)
            song = received[0]
            self.assertEqual((song.media_kind, song.title, song.artist, song.album),
                             ("audiobook", "第 2 回", "主播", "三国演义评书"))
            self.assertEqual(EasyID3(song.path)["tracknumber"], ["2/3"])  # its place in the book

        # Reopened, the subscription still opens as an audiobook.
        with TemporaryDirectory() as tmp, patch.object(pf, "fetch_feed", return_value=feed), \
                patch.object(pf, "download_cover", return_value=None):
            subs = Path(tmp) / "podcasts.json"
            pf.add_subscription(feed, subs, kind="audiobook")
            again = PodcastFeedDialog(window, on_ready=lambda songs: None, subscriptions_path=subs)
            self.addCleanup(lambda: again.winfo_exists() and again.destroy())
            self.wait_until(window, lambda: len(again.episode_rows) == 3)
            self.assertTrue(again.audiobook_var.get())
            again.cancel()

    def test_librivox_books_are_searched_and_open_as_audiobooks(self):
        window = self.make_window()
        window.geometry("960x620+28000+28000")
        book = pf.PodcastShow("Emma", "Jane Austen", "https://librivox.org/rss/86", "", "English · 18:02:30 · 55 章",
                              "audiobook")
        chapters = tuple(pf.PodcastEpisode(f"Chapter {n}", f"https://archive.org/{n}.mp3", "audio/mpeg", 0, 600, "",
                                           f"c{n}") for n in range(1, 4))
        feed = pf.PodcastFeed("Emma", "Jane Austen", book.feed_url, "", chapters)
        with TemporaryDirectory() as tmp, \
                patch.object(pf, "search_librivox", return_value=[book]) as librivox, \
                patch.object(pf, "search_podcasts", return_value=[]) as podcasts, \
                patch.object(pf, "fetch_feed", return_value=feed), \
                patch.object(pf, "download_cover", return_value=None):
            dialog = PodcastFeedDialog(window, on_ready=lambda songs: None, subscriptions_path=Path(tmp) / "p.json")
            self.addCleanup(lambda: dialog.winfo_exists() and dialog.destroy())
            dialog.source_var.set("LibriVox 有声书")
            dialog._source_changed()
            dialog.input_var.set("Austen")
            dialog.go_button.invoke()
            self.wait_until(window, lambda: dialog.shows)
            librivox.assert_called_once_with("Austen", limit=20)
            podcasts.assert_not_called()
            dialog._open_show(book)
            self.wait_until(window, lambda: len(dialog.episode_rows) == 3)
            self.assertTrue(dialog.audiobook_var.get())
            self.assertEqual([ep.title for ep, _, _ in dialog.episode_rows], ["Chapter 1", "Chapter 2", "Chapter 3"])
            dialog.toggle_current_subscription()
            self.assertEqual(pf.load_subscriptions(Path(tmp) / "p.json")[0].kind, "audiobook")
            dialog.cancel()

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

                # Inspect video: subtitle row visible, lyrics row hidden, switch to tv_show.
                dlg.tree.selection_set(str(vid))
                window.update()
                self.assertTrue(dlg.sub_row.winfo_manager())
                self.assertFalse(dlg.lyrics_row.winfo_manager())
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
                    subscriptions_path=subs_file, synced_episodes={(fake_feed.feed_url, fake_feed.title, fake_feed.author, "old-guid", ep_old.title)},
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

    def test_video_framing_fill_pan_rotate_black_bar_trim_and_passthrough_override(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            # 640x360 video: top/bottom 60px black bars; active 640x240 split into RED (left) & BLUE (right).
            src = site / "split_bars.mp4"
            subprocess.run([
                get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "color=c=red:s=320x240:d=1.5:r=25",
                "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=1.5:r=25",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
                "-filter_complex", "[0:v][1:v]hstack=inputs=2,pad=640:360:0:60:black[v]",
                "-map", "[v]", "-map", "2:a",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", str(src),
            ], check=True)

            # 1) Auto black-bar detection finds the top/bottom 60px bars accurately.
            bars = vc.detect_video_black_bars(src)
            self.assertIsNotNone(bars)
            self.assertAlmostEqual(bars[1], 60 / 360, delta=0.03)
            self.assertAlmostEqual(bars[3], 300 / 360, delta=0.03)

            # 2) Fill + trim + pan_x=-1 keeps pure RED (left half) across the entire 320x240 iPod screen!
            left_fr = vc.VideoFraming(fit="fill", pan_x=-1.0, trim=bars)
            out_left = site / "left.m4v"
            vc.convert_video(src, out_left, vc.CLASSIC_VIDEO, framing=left_fr)
            frame_left = vc.extract_screen_frame(out_left, vc.CLASSIC_VIDEO, 0.5)
            r, g, b = frame_left.getpixel((160, 120))
            self.assertGreater(r, 180)
            self.assertLess(b, 60)
            # Top edge (formerly black bar!) is also pure red -> zero black bars!
            rt, gt, bt = frame_left.getpixel((160, 10))
            self.assertGreater(rt, 180)
            self.assertLess(bt, 60)

            # 3) Fill + trim + pan_x=+1 keeps pure BLUE (right half)!
            right_fr = vc.VideoFraming(fit="fill", pan_x=1.0, trim=bars)
            out_right = site / "right.m4v"
            vc.convert_video(src, out_right, vc.CLASSIC_VIDEO, framing=right_fr)
            frame_right = vc.extract_screen_frame(out_right, vc.CLASSIC_VIDEO, 0.5)
            r, g, b = frame_right.getpixel((160, 120))
            self.assertGreater(b, 180)
            self.assertLess(r, 60)

            # 4) Rotate 90 degrees + fill swaps left/right into top/bottom, and forces re-encode even on native M4V!
            rot_fr = vc.VideoFraming(fit="fill", rotate=90)
            out_rot = site / "rot.m4v"
            vc.convert_video(out_left, out_rot, vc.CLASSIC_VIDEO, mode="video-copy", framing=rot_fr)
            rot_info = vc.probe_video(out_rot)
            self.assertEqual((rot_info.width, rot_info.height), (320, 240))
            # Verify FFmpeg output matches Pillow memory preview closely.
            raw = vc.extract_source_frame(src, 0.5)
            pil_left = vc.render_framed_image(raw, 320, 240, framing=left_fr)
            pr, pg, pb = pil_left.getpixel((160, 120))
            self.assertGreater(pr, 180)
            self.assertLess(pb, 60)
            # Crop overlay renders dimmed frame + valid meta for mouse dragging.
            overlay, meta = vc.render_crop_overlay(raw, 560, 360, 320, 240, left_fr)
            self.assertEqual(overlay.size, (560, 360))
            self.assertGreater(meta["geometry"]["slack"][0], 100)

    def test_video_preview_dialog_crop_rotate_trim_cover_and_import_dialog_sync(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            settings_path = site / "settings.json"
            src = site / "movie.mp4"
            subprocess.run([
                get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "color=c=green:s=640x240:d=1.5:r=25",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
                "-vf", "pad=640:360:0:60:black",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", str(src),
            ], check=True)

            window = self.make_window()
            ui = app.App(window, settings=settings_path)
            window.geometry("960x620+28000+28000")
            window.update()

            dlg = None
            vprev = None
            try:
                ui.add_files([src])
                dlg = self.wait_until(window, lambda: next(
                    (w for w in window.winfo_children()
                     if isinstance(w, app.ImportDialog) and len(w.rows) == 1 and not w.scanning), None))
                # Quick dropdown switches to fill and persists video_fit to settings.json!
                dlg.video_fit_box.set(vc.VIDEO_FIT_MODES["fill"])
                dlg.video_fit_box.event_generate("<<ComboboxSelected>>")
                window.update()
                self.assertEqual(dlg.rows[src].video_framing.fit, "fill")
                self.assertEqual(ui.video_fit, "fill")
                self.assertEqual(app.json.loads(settings_path.read_text(encoding="utf8"))["video_fit"], "fill")

                # Open crop studio from ImportDialog ("裁切构图…").
                dlg.video_crop_btn.invoke()
                vprev = self.wait_until(window, lambda: next(
                    (w for w in dlg.winfo_children() if isinstance(w, app.VideoPreviewDialog)), None))
                self.assertTrue(vprev.editable)
                self.assertEqual(vprev.view_mode, "crop")
                self.assertIsNotNone(vprev._source_frame)

                # Auto-detect black bars in background worker.
                vprev.auto_trim_btn.invoke()
                self.wait_until(window, lambda: not vprev._trim_busy and vprev.framing.trim is not None)
                self.assertIsNotNone(vprev.framing.trim)

                # Zoom, pan, switch view, capture current frame as video cover, then apply framing!
                vprev._step_zoom(0.24)
                self.assertGreater(vprev.framing.zoom, 1.2)
                vprev.set_view_mode("screen")
                self.assertEqual(vprev.view_mode, "screen")
                vprev.capture_as_cover()
                self.assertIsNotNone(dlg.rows[src].cover)
                self.assertIn("视频截帧", dlg.rows[src].cover.label)

                vprev.rotate_by(90)
                self.assertEqual(vprev.framing.rotate, 90)
                # Secondary button ("仅保存构图") saves framing without preconverting.
                self.assertEqual(vprev.save_only_btn["text"], "仅保存构图")
                self.assertEqual(vprev.primary_btn["text"], "开始转码成片")
                vprev.save_only_btn.invoke()
                self.wait_until(window, lambda: not vprev.winfo_exists())

                applied = dlg.rows[src].video_framing
                self.assertEqual((applied.fit, applied.rotate), ("fill", 90))
                self.assertGreater(applied.zoom, 1.2)
                self.assertIsNone(dlg.rows[src].preconverted)
                self.assertEqual(dlg.video_fit_box.get(), "自定义裁切")
            finally:
                if vprev is not None and vprev.winfo_exists():
                    vprev.close()
                if dlg is not None and dlg.winfo_exists():
                    dlg.cancel()

    def test_video_preview_in_dialog_preconvert_verify_reuse_without_reencode_and_cleanup(self):
        import audio_convert as ac

        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            cache_dir = site / "VideoCache"
            src = site / "wide_demo.mp4"
            subprocess.run([
                get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "color=c=red:s=320x240:d=1.5:r=25",
                "-f", "lavfi", "-i", "color=c=blue:s=320x240:d=1.5:r=25",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
                "-filter_complex", "[0:v][1:v]hstack=inputs=2[v]",
                "-map", "[v]", "-map", "2:a",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", str(src),
            ], check=True)

            # 1) Cancellation immediately aborts and leaves no partial file behind.
            cancelled_dest = site / "cancelled.m4v"
            with self.assertRaises(vc.VideoTranscodeCancelled):
                vc.convert_video(src, cancelled_dest, vc.CLASSIC_VIDEO, cancelled=lambda: True)
            self.assertFalse(cancelled_dest.exists())

            # 2) Progress callback emits pct / elapsed / speed / bytes cleanly.
            prog_events = []
            direct_pre = vc.preconvert_video(
                src, vc.CLASSIC_VIDEO, framing=vc.VideoFraming(fit="fill", pan_x=-1.0),
                progress=prog_events.append, cache_dir=cache_dir,
            )
            self.assertTrue(direct_pre.path.is_file())
            self.assertTrue(any(ev["pct"] == 100 for ev in prog_events))
            vc.cleanup_video_cache(cache_dir=cache_dir)
            self.assertFalse(direct_pre.path.exists())

            # 3) Full UI loop: open studio -> preconvert -> verify output -> edit framing invalidates old ->
            #    re-transcode -> confirm -> rename title (keeps cache!) -> transfer with ZERO re-encoding -> auto cleanup!
            dev = mock_device(site / "classic", model="MC293")
            window = self.make_window()
            ui = app.App(window)
            window.geometry("960x620+28000+28000")
            ui.device = dev
            ui.render()
            window.update()

            dlg = vprev = None
            with patch.object(vc, "VIDEO_CACHE_DIR", cache_dir):
                try:
                    ui.add_files([src])
                    dlg = self.wait_until(window, lambda: next(
                        (w for w in window.winfo_children()
                         if isinstance(w, app.ImportDialog) and len(w.rows) == 1 and not w.scanning), None))
                    dlg.video_crop_btn.invoke()
                    vprev = self.wait_until(window, lambda: next(
                        (w for w in dlg.winfo_children() if isinstance(w, app.VideoPreviewDialog)), None))
                    vprev.set_fit_mode("fill")
                    self.assertEqual(vprev.primary_btn["text"], "开始转码成片")
                    vprev.primary_btn.invoke()
                    self.wait_until(window, lambda: not vprev.transcoding and vprev.preconverted is not None, timeout=30)
                    first_out = vprev.preconverted.path
                    self.assertTrue(first_out.is_file())
                    self.assertEqual(vprev.view_mode, "output")
                    self.assertTrue(vprev.ready_banner.winfo_manager())
                    self.assertEqual(vprev.primary_btn["text"], "确认用于导入")
                    self.assertEqual(vprev.save_only_btn["text"], "重新转码")

                    # Adjusting framing invalidates and deletes the old unaccepted output file!
                    vprev.rotate_by(90)
                    self.assertIsNone(vprev.preconverted)
                    self.assertFalse(first_out.exists())
                    self.assertEqual(vprev.primary_btn["text"], "开始转码成片")

                    # Preconvert again and accept for import.
                    vprev.primary_btn.invoke()
                    self.wait_until(window, lambda: not vprev.transcoding and vprev.preconverted is not None, timeout=30)
                    accepted_out = vprev.preconverted.path
                    vprev.primary_btn.invoke()
                    self.wait_until(window, lambda: not vprev.winfo_exists())

                    self.assertTrue(accepted_out.is_file())
                    self.assertIsNotNone(dlg.rows[src].valid_preconverted(dev.video_profile))
                    row_vals = dlg.tree.item(str(src), "values")
                    self.assertIn("已预转码 M4V", row_vals[3])

                    # Editing title does NOT invalidate the preconverted M4V!
                    dlg.values["title"].set("验收后改名")
                    window.update()
                    self.assertIsNotNone(dlg.rows[src].valid_preconverted(dev.video_profile))

                    # Transfer to mock iPod: assert audio_convert.convert_video is NEVER called!
                    with patch.object(app, "BACKUPS", site / "backups"), \
                         patch.object(ac, "convert_video", side_effect=AssertionError("Should reuse preconverted M4V!")), \
                         patch.object(app.messagebox, "showerror") as show_err, \
                         patch.object(app.messagebox, "showwarning") as show_warn:
                        dlg.send_button.invoke()
                        self.wait_until(window, lambda: not dlg.winfo_exists())
                        self.wait_until(window, lambda: not ui.busy, timeout=30)
                        show_err.assert_not_called()
                        show_warn.assert_not_called()

                    tracks = ui.device.library.snapshot.tracks
                    self.assertEqual(len(tracks), 1)
                    self.assertEqual(tracks[0].title, "验收后改名")
                    # Post-transfer cache prune automatically cleaned up the temporary M4V!
                    self.assertFalse(accepted_out.exists())
                finally:
                    if vprev is not None and vprev.winfo_exists():
                        vprev.close()
                    if dlg is not None and dlg.winfo_exists():
                        dlg.cancel()


if __name__ == "__main__":
    unittest.main()
