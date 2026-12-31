import gc
import io
import json
from dataclasses import replace
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
import unicodedata
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlparse

from PIL import Image

from test_classicdrop import ROOT, mock_device
from test_formats_playlists import write_wave
from test_native_covers import ART_DB

sys.path.insert(0, str(ROOT))
import app
import cover_dialog
from cover_dialog import BatchCoverDialog, CoverSearchDialog
from library import Device
from music_import import Cover
from native_covers import device_covers, load_cover
import online_covers as oc
from transfer import apply_device_covers, transfer


class _FakeResponse:
    def __init__(self, payload, url):
        self._payload = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self._url = url
        self._pos = 0

    def geturl(self):
        return self._url

    def read(self, n=-1):
        if n < 0:
            chunk = self._payload[self._pos:]
            self._pos = len(self._payload)
            return chunk
        chunk = self._payload[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _png_bytes(size=(300, 300), color=(40, 120, 210)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class OnlineCoverSearchTests(unittest.TestCase):
    def setUp(self):
        oc.clear_cache()

    def test_clean_text_and_default_query_strip_rip_noise(self):
        self.assertEqual(oc.clean_text("[2001] 范特西 [FLAC 24bit-96kHz] CD1"), "范特西")
        self.assertEqual(oc.default_query("周杰伦", "[2001] 范特西 [FLAC]"), "周杰伦 范特西")
        self.assertEqual(oc.default_query("陈奕迅", "陈奕迅 - U87 (Remastered)"), "陈奕迅 - U87")
        self.assertEqual(oc.default_query("周杰伦", "", "03. 晴天"), "周杰伦 晴天")

    def test_search_albums_routes_cjk_ranks_studio_over_spam_and_deduplicates(self):
        calls = []

        def fake_urlopen(req, timeout=None, context=None):
            url = req.full_url
            calls.append(url)
            if "itunes.apple.com/search" in url and "country=hk" in url:
                return _FakeResponse({
                    "results": [
                        {
                            "artistName": "Tribute Band",
                            "collectionName": "范特西 (Karaoke Version)",
                            "releaseDate": "2010-01-01T00:00:00Z",
                            "trackCount": 10,
                            "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/a/100x100bb.jpg",
                        },
                        {
                            "artistName": "周杰倫",
                            "collectionName": "范特西 (Live)",
                            "releaseDate": "2002-01-01T00:00:00Z",
                            "trackCount": 10,
                            "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/live/100x100bb.jpg",
                        },
                        {
                            "artistName": "周杰倫",
                            "collectionName": "范特西",
                            "releaseDate": "2001-09-14T00:00:00Z",
                            "trackCount": 10,
                            "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/studio/100x100bb.jpg",
                        },
                    ]
                }, url)
            if "api.deezer.com/search/album" in url:
                return _FakeResponse({
                    "data": [
                        {
                            "title": "范特西",
                            "artist": {"name": "周杰倫"},
                            "nb_tracks": 10,
                            "cover_medium": "https://cdn-images.dzcdn.net/images/cover/dup/250x250.jpg",
                            "cover_xl": "https://cdn-images.dzcdn.net/images/cover/dup/1000x1000.jpg",
                        }
                    ]
                }, url)
            return _FakeResponse({"results": []}, url)

        with patch.object(oc, "urlopen", side_effect=fake_urlopen):
            hits = oc.search_albums("周杰伦 范特西", artist="周杰伦", album="范特西", limit=5)

        self.assertTrue(any("country=hk" in u and "lang=zh_cn" in u for u in calls))
        self.assertFalse(any("musicbrainz.org" in u for u in calls))
        self.assertEqual(hits[0].album, "范特西")
        self.assertEqual(hits[0].source, "Apple Music")
        self.assertTrue(hits[0].cover_url.endswith("/600x600bb.jpg"))
        self.assertTrue(hits[0].thumb_url.endswith("/200x200bb.jpg"))
        # Deduplicated identical (周杰倫, 范特西) from Deezer, and studio beat live & karaoke.
        self.assertEqual(sum(1 for h in hits if h.album == "范特西"), 1)
        self.assertGreater(hits[0].score, hits[-1].score)

    def test_search_albums_falls_back_to_musicbrainz_and_song_entity(self):
        calls = []

        def fake_urlopen(req, timeout=None, context=None):
            url = req.full_url
            calls.append(url)
            if "musicbrainz.org/ws/2/release/" in url:
                return _FakeResponse({
                    "releases": [
                        {
                            "id": "no-art-id",
                            "title": "Hidden Release",
                            "artist-credit": [{"name": "Indie Band"}],
                            "cover-art-archive": {"front": False},
                        },
                        {
                            "id": "11111111-2222-3333-4444-555555555555",
                            "title": "Rare CD",
                            "date": "1998-05-01",
                            "track-count": 9,
                            "artist-credit": [{"name": "Indie Band"}],
                            "cover-art-archive": {"front": True},
                        },
                    ]
                }, url)
            return _FakeResponse({"results": [], "data": []}, url)

        with patch.object(oc, "urlopen", side_effect=fake_urlopen):
            hits = oc.search_albums("Indie Band Rare Track", artist="Indie Band", album="", title="Rare Track")

        self.assertTrue(any("entity=song" in u for u in calls))
        self.assertTrue(any("musicbrainz.org" in u for u in calls))
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].source, "MusicBrainz")
        self.assertEqual(hits[0].album, "Rare CD")
        self.assertEqual(hits[0].year, "1998")
        self.assertEqual(hits[0].cover_url, "https://coverartarchive.org/release/11111111-2222-3333-4444-555555555555/front-500")

    def test_search_by_manual_song_title_scores_track_match_high_and_shows_track_summary(self):
        calls = []

        def fake_urlopen(req, timeout=None, context=None):
            url = req.full_url
            calls.append(url)
            if "itunes.apple.com/search" in url and "entity=song" in url:
                return _FakeResponse({
                    "results": [{
                        "artistName": "周杰伦",
                        "collectionName": "叶惠美",
                        "trackName": "晴天",
                        "releaseDate": "2003-07-31T00:00:00Z",
                        "trackCount": 11,
                        "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/yhm/100x100bb.jpg",
                    }]
                }, url)
            if "api.deezer.com/search/track" in url:
                return _FakeResponse({
                    "data": [{
                        "title": "晴天",
                        "artist": {"name": "周杰伦"},
                        "album": {
                            "title": "叶惠美",
                            "cover_medium": "https://cdn-images.dzcdn.net/images/cover/yhm/250x250.jpg",
                            "cover_xl": "https://cdn-images.dzcdn.net/images/cover/yhm/1000x1000.jpg",
                        },
                    }]
                }, url)
            return _FakeResponse({"results": [], "data": []}, url)

        with patch.object(oc, "urlopen", side_effect=fake_urlopen):
            hits = oc.search_albums("", artist="", album="奇怪命名目录_01", title="晴天", include_songs=True)

        self.assertTrue(any("entity=song" in u for u in calls))
        self.assertTrue(any("api.deezer.com/search/track" in u for u in calls))
        self.assertEqual(len(hits), 1)
        self.assertEqual((hits[0].album, hits[0].artist, hits[0].track_name), ("叶惠美", "周杰伦", "晴天"))
        self.assertGreaterEqual(hits[0].score, oc.AUTO_SELECT_SCORE)
        self.assertIn("含曲目「晴天」", hits[0].summary)

    def test_search_raises_only_when_every_source_fails(self):
        with patch.object(oc, "urlopen", side_effect=URLError("offline")):
            with self.assertRaises(oc.CoverSearchError):
                oc.search_albums("Radiohead OK Computer")

    def test_download_image_validates_host_redirect_payload_and_caches(self):
        png = _png_bytes((200, 200), (15, 200, 90))
        with self.assertRaises(ValueError):
            oc.download_image("http://is1-ssl.mzstatic.com/a.jpg")
        with self.assertRaises(ValueError):
            oc.download_image("https://evil.example.com/a.jpg")

        # Redirect to disallowed host is rejected.
        with patch.object(oc, "urlopen", return_value=_FakeResponse(png, "https://evil.example.com/x.png")):
            with self.assertRaises(ValueError):
                oc.download_image("https://coverartarchive.org/release/abc/front-500")

        # Corrupt bytes are rejected.
        with patch.object(oc, "urlopen", return_value=_FakeResponse(b"not an image", "https://is1-ssl.mzstatic.com/bad.jpg")):
            with self.assertRaises(OSError):
                oc.download_image("https://is1-ssl.mzstatic.com/bad.jpg")

        # Valid image is cached on second call.
        url = "https://is1-ssl.mzstatic.com/image/thumb/valid/600x600bb.jpg"
        with patch.object(oc, "urlopen", return_value=_FakeResponse(png, url)) as opener:
            first = oc.download_image(url)
            second = oc.download_image(url)
        self.assertEqual(first, png)
        self.assertEqual(second, png)
        self.assertEqual(opener.call_count, 1)

    def test_simplified_and_traditional_names_compare_equal(self):
        import opencc_chars
        for pairs in (opencc_chars.S2T, opencc_chars.T2S):
            self.assertEqual(len(pairs) % 2, 0)
            self.assertTrue(all(unicodedata.category(ch) == "Lo" for ch in pairs))
        self.assertLessEqual(set(opencc_chars.S2T_SHARED), set(opencc_chars.S2T[0::2]))
        self.assertLessEqual(set(opencc_chars.T2S_SHARED), set(opencc_chars.T2S[0::2]))

        self.assertEqual(oc._norm("周杰倫 葉惠美"), oc._norm("周杰伦 叶惠美"))
        self.assertEqual(oc._norm("真的見証"), oc._norm("真的见证"))
        self.assertEqual(oc._chinese_script("周杰伦 叶惠美"), "hans")
        self.assertEqual(oc._chinese_script("周杰倫 葉惠美"), "hant")
        self.assertEqual(oc._chinese_script("李健 似水流年"), "")
        self.assertEqual(oc._other_script("草东没有派对 丑奴儿"), "草東沒有派對 醜奴兒")
        self.assertEqual(oc._other_script("許巍 在別處"), "许巍 在别处")
        self.assertEqual(oc._other_script("宇多田ヒカル 初恋"), "")
        self.assertEqual(oc._other_script("Oasis Definitely Maybe"), "")
        # Rewriting names leaves characters 简体 text uses too, and anything with kana.
        cand = oc.AlbumCandidate("Apple Music", "乾隆下江南 夢", "鄭鈞", track_name="ヒカルの夢")
        self.assertEqual(oc._in_simplified(cand), replace(cand, album="乾隆下江南 梦", artist="郑钧"))

    def test_search_albums_retries_in_the_other_script_and_follows_the_query_script(self):
        calls = []

        def query_of(url):
            params = parse_qs(urlparse(url).query)
            return (params.get("q") or params.get("term") or [""])[0]

        def deezer_traditional_only(req, timeout=None, context=None):
            url = req.full_url
            calls.append(query_of(url))
            if "api.deezer.com/search/album" in url and "草東沒有派對" in query_of(url):
                return _FakeResponse({"data": [{
                    "title": "醜奴兒", "artist": {"name": "草東沒有派對"}, "nb_tracks": 10,
                    "cover_medium": "https://cdn-images.dzcdn.net/images/cover/cdmypd/250x250.jpg",
                    "cover_xl": "https://cdn-images.dzcdn.net/images/cover/cdmypd/1000x1000.jpg",
                }]}, url)
            return _FakeResponse({"results": [], "data": [], "releases": []}, url)

        with patch.object(oc, "urlopen", side_effect=deezer_traditional_only):
            hits = oc.search_albums("草东没有派对 丑奴儿", artist="草东没有派对", album="丑奴儿")
        self.assertIn("草東沒有派對 醜奴兒", calls)
        self.assertEqual((hits[0].album, hits[0].artist, hits[0].source), ("丑奴儿", "草东没有派对", "Deezer"))
        self.assertGreaterEqual(hits[0].score, oc.AUTO_SELECT_SCORE)

        def apple_hk(req, timeout=None, context=None):
            url = req.full_url
            calls.append(query_of(url))
            if "itunes.apple.com/search" in url and "country=hk" in url:
                return _FakeResponse({"results": [{
                    "artistName": "許巍", "collectionName": "在別處", "releaseDate": "1997-01-01T00:00:00Z",
                    "trackCount": 10, "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/zbc/100x100bb.jpg",
                }]}, url)
            return _FakeResponse({"results": [], "data": [], "releases": []}, url)

        # A good first match needs no second search; a 简体 search shows 简体 names, a 繁體 one keeps them.
        calls.clear()
        with patch.object(oc, "urlopen", side_effect=apple_hk):
            hits = oc.search_albums("许巍 在别处", artist="许巍", album="在别处")
        self.assertEqual({c for c in calls if c}, {"许巍 在别处"})
        self.assertEqual((hits[0].album, hits[0].artist, hits[0].score), ("在别处", "许巍", 100.0))
        with patch.object(oc, "urlopen", side_effect=apple_hk):
            hits = oc.search_albums("許巍 在別處", artist="許巍", album="在別處")
        self.assertEqual((hits[0].album, hits[0].artist), ("在別處", "許巍"))

    def test_download_pasted_image_takes_any_web_address_but_only_images(self):
        for bad in ("ftp://example.com/a.png", "file:///C:/a.png", "C:\\a.png", "https:///nohost.png"):
            with self.assertRaises(ValueError):
                oc.download_pasted_image(bad)
        png = _png_bytes((800, 800))
        # Unlike search results, a pasted address may point anywhere, but it has to be an image.
        with patch.object(oc, "urlopen", return_value=_FakeResponse(png, "http://example.com/a.png")) as opener:
            self.assertEqual(oc.download_pasted_image(" http://example.com/a.png\n"), png)
        self.assertEqual(opener.call_args[0][0].full_url, "http://example.com/a.png")
        with patch.object(oc, "urlopen", return_value=_FakeResponse(b"<html></html>", "https://example.com/a.png")):
            with self.assertRaises(OSError):
                oc.download_pasted_image("https://example.com/a.png")
        with patch.object(oc, "urlopen", return_value=_FakeResponse(png, "ftp://example.com/a.png")):
            with self.assertRaises(ValueError):
                oc.download_pasted_image("https://example.com/a.png")

    def test_pasted_qq_and_netease_addresses_ask_for_800px_first(self):
        self.assertEqual(
            oc._larger_cover_url("http://y.gtimg.cn/music/photo_new/T002R300x300M000003RMaRI1iFoYd_1.jpg?max_age=2592000"),
            "https://y.gtimg.cn/music/photo_new/T002R800x800M000003RMaRI1iFoYd_1.jpg?max_age=2592000")
        self.assertEqual(oc._larger_cover_url("http://p1.music.126.net/abc==/109951.jpg?param=130y130"),
                         "https://p1.music.126.net/abc==/109951.jpg?param=800y800")
        self.assertEqual(oc._larger_cover_url("https://example.com/a.jpg?x=1"), "https://example.com/a.jpg?x=1")
        self.assertEqual(oc.image_source_name("https://y.gtimg.cn/x.jpg"), "QQ 音乐")
        self.assertEqual(oc.image_source_name("https://p3.music.126.net/x.jpg"), "网易云音乐")
        self.assertEqual(oc.image_source_name("https://Images.Example.com/x.jpg"), "images.example.com")

        png = _png_bytes((300, 300))
        opened = []

        def no_800(req, timeout=None, context=None):
            opened.append(req.full_url)
            if "800x800" in req.full_url:
                raise HTTPError(req.full_url, 404, "Not Found", None, None)
            return _FakeResponse(png, req.full_url)

        # When the 800×800 copy is missing, the address as pasted still works.
        with patch.object(oc, "urlopen", side_effect=no_800):
            self.assertEqual(oc.download_pasted_image("https://y.gtimg.cn/music/photo_new/T002R300x300M000abc.jpg"), png)
        self.assertEqual(opened, ["https://y.gtimg.cn/music/photo_new/T002R800x800M000abc.jpg",
                                  "https://y.gtimg.cn/music/photo_new/T002R300x300M000abc.jpg"])

    def test_clipboard_bitmap_wins_over_an_image_address_and_keeps_real_transparency(self):
        class Widget:
            def __init__(self, text):
                self.text = text

            def clipboard_get(self):
                if self.text is None:
                    raise app.tk.TclError("CLIPBOARD selection doesn't exist")
                return self.text

        bitmap = Image.new("RGB", (10, 10))
        with patch.object(cover_dialog.ImageGrab, "grabclipboard", return_value=bitmap):
            self.assertEqual(cover_dialog._read_clipboard(Widget("https://img.example.com/a.jpg")), ("image", bitmap))
        with patch.object(cover_dialog.ImageGrab, "grabclipboard", side_effect=OSError("no access")):
            self.assertEqual(cover_dialog._read_clipboard(Widget(" https://img.example.com/a.jpg \n")),
                             ("url", "https://img.example.com/a.jpg"))
        with patch.object(cover_dialog.ImageGrab, "grabclipboard", return_value=["C:/covers/a.png"]):
            self.assertIsNone(cover_dialog._read_clipboard(Widget("周杰伦 叶惠美")))
            self.assertIsNone(cover_dialog._read_clipboard(Widget(None)))

        see_through = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
        see_through.putpixel((0, 0), (255, 0, 0, 255))
        with Image.open(io.BytesIO(cover_dialog._image_bytes(see_through))) as img:
            self.assertEqual(img.format, "PNG")
        with Image.open(io.BytesIO(cover_dialog._image_bytes(Image.new("RGBA", (8, 8), (9, 9, 9, 0))))) as img:
            self.assertEqual((img.format, img.mode), ("JPEG", "RGB"))


class OnlineCoverStorageTests(unittest.TestCase):
    def test_cover_from_bytes_and_apply_device_covers_atomic_commit(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "iPod"
            backups = site / "backups"
            device = mock_device(root)

            # Import two coverless songs first.
            a = site / "01.wav"
            b = site / "02.wav"
            write_wave(a)
            write_wave(b, channels=1)
            transfer(device, [a, b], backups)
            device = Device.open(root)
            tracks = list(device.library.snapshot.tracks)
            self.assertEqual(len(tracks), 2)
            self.assertTrue(all(t.artwork_id == 0 for t in tracks))

            # Cover.from_bytes produces a hashable Cover usable by ImportSong.
            img_bytes = _png_bytes((320, 200), (20, 140, 240))
            online = Cover.from_bytes(img_bytes, "在线封面 · Apple Music")
            self.assertEqual(online.label, "在线封面 · Apple Music")
            self.assertEqual(online.read(), img_bytes)
            tag_bytes, mime = online.for_tag()
            self.assertEqual((tag_bytes, mime), (img_bytes, "image/png"))

            # Apply cover + metadata atomically to both device tracks; identical bytes share one ArtworkAsset.
            desired = replace(
                device.library.snapshot,
                tracks=tuple(replace(t, artist="在线歌手", album="在线专辑") for t in tracks),
            )
            custom = {t.track_id: img_bytes for t in tracks}
            count, missing, backup = apply_device_covers(
                device, custom, backups, desired=desired, cover_mode="aspect",
            )
            self.assertEqual((count, missing), (2, 0))
            self.assertTrue(backup.is_file())
            self.assertTrue((root / ART_DB).is_file())

            reloaded = Device.open(root)
            after = list(reloaded.library.snapshot.tracks)
            self.assertEqual([(t.artist, t.album) for t in after], [("在线歌手", "在线专辑")] * 2)
            self.assertGreater(after[0].artwork_id, 0)
            self.assertEqual(after[0].artwork_id, after[1].artwork_id)
            small, large = device_covers(reloaded)
            self.assertIn(after[0].artwork_id, large)
            decoded = load_cover(root, large[after[0].artwork_id])
            self.assertGreater(decoded.width, decoded.height)

            # Reject combining custom_covers with unrelated transfer mutations.
            with self.assertRaises(ValueError):
                transfer(reloaded, [], backups, remove_ids=(after[0].track_id,), custom_covers=custom)


class OnlineCoverUITests(unittest.TestCase):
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
            value = predicate()
            if value:
                return value
            time.sleep(0.015)
        self.fail("Timed out waiting for UI condition")

    def test_import_dialog_single_search_and_batch_missing_covers(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            music = site / "Music"
            music.mkdir()
            a = music / "01.wav"
            b = music / "02.wav"
            write_wave(a)
            write_wave(b, channels=1)

            cover_a = _png_bytes((240, 240), (200, 40, 40))
            cover_b = _png_bytes((240, 240), (40, 180, 60))
            cand_a = oc.AlbumCandidate("Apple Music", "专辑甲", "歌手甲", "2020", 10,
                                       "https://is1-ssl.mzstatic.com/a/200x200bb.jpg",
                                       "https://is1-ssl.mzstatic.com/a/600x600bb.jpg", 92.0)
            cand_b = oc.AlbumCandidate("Deezer", "专辑乙", "歌手乙", "2021", 8,
                                       "https://cdn-images.dzcdn.net/b/250x250.jpg",
                                       "https://cdn-images.dzcdn.net/b/1000x1000.jpg", 88.0)

            def fake_search(query, **kwargs):
                return [cand_a] if "01" in query else [cand_b]

            def fake_download(url):
                return cover_a if "/a/" in url else cover_b

            window = self.make_window()
            ui = app.App(window)
            window.geometry("900x560+28000+28000")
            window.update()

            dlg = None
            try:
                with patch.object(oc, "search_albums", side_effect=fake_search), \
                     patch.object(oc, "download_image", side_effect=fake_download):
                    ui.add_files([a, b])
                    dlg = self.wait_until(window, lambda: next(
                        (w for w in window.winfo_children()
                         if isinstance(w, app.ImportDialog) and len(w.rows) == 2 and not w.scanning), None))
                    self.assertEqual(str(dlg.fetch_missing_button["state"]), "normal")

                    # Single online search on song 'a' fills cover + blank artist/album.
                    dlg.tree.selection_set(str(a))
                    window.update()
                    dlg.search_cover_button.invoke()
                    search_dlg = self.wait_until(window, lambda: next(
                        (w for w in dlg.winfo_children() if isinstance(w, CoverSearchDialog) and w.candidates), None))
                    self.assertTrue(search_dlg.apply_meta_var.get())
                    search_dlg.apply_button.invoke()
                    self.wait_until(window, lambda: not search_dlg.winfo_exists())
                    self.assertIsNotNone(dlg.rows[a].cover)
                    self.assertEqual((dlg.rows[a].artist, dlg.rows[a].album), ("歌手甲", "专辑甲"))
                    self.assertEqual(dlg.rows[a].cover.read(), cover_a)

                    # Re-opening search on 'a' now that artist & album are filled defaults apply_meta to False.
                    dlg.search_cover_button.invoke()
                    search_again = self.wait_until(window, lambda: next(
                        (w for w in dlg.winfo_children() if isinstance(w, CoverSearchDialog) and w.candidates), None))
                    self.assertFalse(search_again.apply_meta_var.get())
                    search_again.cancel()

                    # Batch missing-cover dialog fetches only remaining coverless song 'b'.
                    dlg.fetch_missing_button.invoke()
                    batch_dlg = self.wait_until(window, lambda: next(
                        (w for w in dlg.winfo_children()
                         if isinstance(w, BatchCoverDialog) and not w.fetching and w.rows[0]["chosen"] is not None), None))
                    self.assertEqual(len(batch_dlg.rows), 1)
                    self.assertTrue(batch_dlg.rows[0]["var"].get())
                    batch_dlg.apply_button.invoke()
                    self.wait_until(window, lambda: not batch_dlg.winfo_exists())
                    self.assertIsNotNone(dlg.rows[b].cover)
                    self.assertEqual((dlg.rows[b].artist, dlg.rows[b].album), ("歌手乙", "专辑乙"))
                    self.assertEqual(str(dlg.fetch_missing_button["state"]), "disabled")
            finally:
                if dlg is not None and dlg.winfo_exists():
                    dlg.cancel()

    def test_app_device_single_search_and_batch_fetch_write_covers_to_ipod(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "iPod"
            backups = site / "backups"
            device = mock_device(root)
            s1 = site / "track1.wav"
            s2 = site / "track2.wav"
            write_wave(s1)
            write_wave(s2, channels=1)
            transfer(device, [s1, s2], backups)
            device = Device.open(root)
            # Give track1 existing artist/album so we verify apply_meta=False keeps its tags intact.
            snap = device.library.snapshot
            desired = replace(snap, tracks=(
                replace(snap.tracks[0], artist="原歌手", album="原专辑"),
                snap.tracks[1],
            ))
            transfer(device, [], backups, desired=desired)
            device = Device.open(root)

            cover_1 = _png_bytes((240, 240), (220, 60, 60))
            cover_2 = _png_bytes((240, 240), (180, 90, 220))
            cand_1 = oc.AlbumCandidate("Apple Music", "繁體原專輯", "繁體原歌手", "2022", 10,
                                       "https://is1-ssl.mzstatic.com/c1/200x200bb.jpg",
                                       "https://is1-ssl.mzstatic.com/c1/600x600bb.jpg", 95.0)
            cand_2 = oc.AlbumCandidate("Apple Music", "机内新专辑", "机内歌手", "2022", 12,
                                       "https://is1-ssl.mzstatic.com/c2/200x200bb.jpg",
                                       "https://is1-ssl.mzstatic.com/c2/600x600bb.jpg", 90.0)

            window = self.make_window()
            ui = app.App(window)
            window.geometry("900x560+28000+28000")
            ui.device = device
            ui.render()
            window.update()

            with patch.object(app, "BACKUPS", backups), \
                 patch.object(oc, "search_albums", side_effect=lambda q, **kw: [cand_1] if "原" in q else [cand_2]), \
                 patch.object(oc, "download_image", side_effect=lambda u: cover_1 if "/c1/" in u else cover_2):
                # 1. Single-album search on track1 preserves existing Simplified Chinese tags by default.
                t1 = ui.device.library.snapshot.tracks[0]
                ui.search_device_cover([t1])
                search_dlg = self.wait_until(window, lambda: next(
                    (w for w in window.winfo_children() if isinstance(w, CoverSearchDialog) and w.candidates), None))
                self.assertFalse(search_dlg.apply_meta_var.get())
                search_dlg.apply_button.invoke()
                self.wait_until(window, lambda: not search_dlg.winfo_exists())
                self.wait_until(window, lambda: not ui.busy and bool(ui.covers))

                after1 = ui.device.library.snapshot.tracks[0]
                self.assertGreater(after1.artwork_id, 0)
                self.assertEqual((after1.artist, after1.album), ("原歌手", "原专辑"))

                # 2. Batch missing-cover fetch finds only remaining coverless track2 and fills its blank metadata.
                ui.fetch_missing_device_covers()
                batch_dlg = self.wait_until(window, lambda: next(
                    (w for w in window.winfo_children()
                     if isinstance(w, BatchCoverDialog) and not w.fetching and w.rows[0]["chosen"] is not None), None))
                self.assertEqual(len(batch_dlg.rows), 1)
                batch_dlg.apply_button.invoke()
                self.wait_until(window, lambda: not batch_dlg.winfo_exists())
                self.wait_until(window, lambda: not ui.busy and all(t.artwork_id > 0 for t in ui.device.library.snapshot.tracks))

            after2 = ui.device.library.snapshot.tracks[1]
            self.assertGreater(after2.artwork_id, 0)
            self.assertEqual((after2.artist, after2.album), ("机内歌手", "机内新专辑"))
            self.assertIn(after2.artwork_id, ui.covers)

    def test_cover_search_dialog_manual_album_and_song_input_overrides_weird_tags(self):
        seen_calls = []
        cover_bytes = _png_bytes((240, 240), (30, 150, 210))
        cand_album = oc.AlbumCandidate("Apple Music", "叶惠美", "周杰伦", "2003", 11,
                                       "https://is1-ssl.mzstatic.com/yhm/200x200bb.jpg",
                                       "https://is1-ssl.mzstatic.com/yhm/600x600bb.jpg", 94.0,
                                       track_name="晴天")

        def fake_search(query, **kwargs):
            seen_calls.append((query, kwargs))
            if "晴天" in query or "叶惠美" in query:
                return [cand_album]
            return []

        window = self.make_window()
        window.geometry("600x400+28000+28000")
        window.update()

        applied = []
        with patch.object(oc, "search_albums", side_effect=fake_search), \
             patch.object(oc, "download_image", return_value=cover_bytes):
            dlg = CoverSearchDialog(
                window,
                artist="unknown_ripper_99",
                album="新建文件夹_001",
                title="xyz_999_weird_file",
                on_apply=lambda data, cand, meta: applied.append((data, cand, meta)),
                missing_meta=False,
            )
            try:
                # Initial auto-search with weird filename returns empty.
                self.wait_until(window, lambda: not dlg.searching and len(seen_calls) == 1)
                self.assertEqual(dlg.candidates, [])
                self.assertEqual(str(dlg.apply_button["state"]), "disabled")

                # Clear weird tags and manually enter song title only ("晴天") -> hits album cover.
                dlg.clear_fields_button.invoke()
                self.assertEqual((dlg.artist_var.get(), dlg.album_var.get(), dlg.title_var.get()), ("", "", ""))
                dlg.title_var.set("晴天")
                dlg.start_search(prefer_title=True)
                self.wait_until(window, lambda: not dlg.searching and len(dlg.candidates) == 1)
                q2, kw2 = seen_calls[-1]
                self.assertEqual(q2, "晴天")
                self.assertEqual((kw2["artist"], kw2["album"], kw2["title"]), ("", "", "晴天"))
                self.assertTrue(kw2["include_songs"])

                # Also test manual album name input ("叶惠美").
                dlg.clear_fields()
                dlg.album_var.set("叶惠美")
                dlg.search_button.invoke()
                self.wait_until(window, lambda: not dlg.searching and len(seen_calls) == 3 and len(dlg.candidates) == 1)
                q3, kw3 = seen_calls[-1]
                self.assertEqual(q3, "叶惠美")
                self.assertEqual((kw3["artist"], kw3["album"], kw3["title"]), ("", "叶惠美", ""))

                dlg.apply_meta_var.set(True)
                dlg.apply_button.invoke()
                self.wait_until(window, lambda: not dlg.winfo_exists())
            finally:
                if dlg.winfo_exists():
                    dlg.cancel()

        self.assertEqual(len(applied), 1)
        self.assertEqual((applied[0][1].artist, applied[0][1].album, applied[0][2]), ("周杰伦", "叶惠美", True))

    def test_search_albums_six_regions_uk_alias_badges_and_regional_dedup(self):
        self.assertEqual(oc.normalize_region("uk"), "gb")
        self.assertEqual(oc.normalize_region("UK"), "gb")
        self.assertEqual(oc.normalize_region("JP"), "jp")
        self.assertEqual(oc.normalize_region("unknown"), "auto")

        # 1) Auto routing: CJK -> hk/cn/tw, Kana -> jp/hk, Latin -> us/gb.
        for query, expected_countries in (
            ("周杰伦 范特西", ("country=hk", "country=cn", "country=tw")),
            ("宇多田ヒカル First Love", ("country=jp", "country=hk")),
            ("Oasis Definitely Maybe", ("country=us", "country=gb")),
        ):
            calls = []
            def fake_auto(req, timeout=None, context=None, _calls=calls):
                _calls.append(req.full_url)
                return _FakeResponse({"results": [], "data": [], "releases": []}, req.full_url)
            with patch.object(oc, "urlopen", side_effect=fake_auto):
                oc.search_albums(query)
            for token in expected_countries:
                self.assertTrue(any(token in u for u in calls), f"{query} missing {token} in {calls}")

        # 2) Explicit region="uk" queries country=gb and labels summary as Apple Music · UK.
        for region_in, country_param, badge in (
            ("hk", "country=hk", "Apple Music · HK"),
            ("tw", "country=tw", "Apple Music · TW"),
            ("cn", "country=cn", "Apple Music · CN"),
            ("jp", "country=jp", "Apple Music · JP"),
            ("us", "country=us", "Apple Music · US"),
            ("uk", "country=gb", "Apple Music · UK"),
        ):
            calls = []
            def fake_explicit(req, timeout=None, context=None, _calls=calls, _cp=country_param):
                url = req.full_url
                _calls.append(url)
                if "itunes.apple.com/search" in url and _cp in url:
                    return _FakeResponse({
                        "results": [{
                            "artistName": "Test Artist",
                            "collectionName": "Regional Album",
                            "releaseDate": "2020-01-01T00:00:00Z",
                            "trackCount": 10,
                            "artworkUrl100": f"https://is1-ssl.mzstatic.com/image/thumb/{region_in}/100x100bb.jpg",
                        }]
                    }, url)
                return _FakeResponse({"results": [], "data": []}, url)
            with patch.object(oc, "urlopen", side_effect=fake_explicit):
                hits = oc.search_albums("Test Artist Regional Album", artist="Test Artist",
                                        album="Regional Album", region=region_in)
            self.assertTrue(any(country_param in u for u in calls))
            self.assertEqual(hits[0].source, "Apple Music")
            self.assertIn(badge, hits[0].summary)

        # 3) Distinct regional covers for same album are both kept, while identical artwork paths on different CDN shards dedup.
        def fake_regional(req, timeout=None, context=None):
            url = req.full_url
            if "country=hk" in url:
                return _FakeResponse({"results": [{
                    "artistName": "宇多田ヒカル", "collectionName": "First Love",
                    "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/shared-art/100x100bb.jpg",
                }]}, url)
            if "country=jp" in url:
                return _FakeResponse({"results": [
                    {
                        "artistName": "宇多田ヒカル", "collectionName": "First Love",
                        "artworkUrl100": "https://is5-ssl.mzstatic.com/image/thumb/shared-art/100x100bb.jpg",
                    },
                    {
                        "artistName": "宇多田ヒカル", "collectionName": "First Love",
                        "artworkUrl100": "https://is2-ssl.mzstatic.com/image/thumb/jp-edition/100x100bb.jpg",
                    },
                ]}, url)
            return _FakeResponse({"results": [], "data": []}, url)

        with patch.object(oc, "urlopen", side_effect=fake_regional):
            hits = oc.search_albums("宇多田ヒカル First Love", artist="宇多田ヒカル", album="First Love")
        self.assertEqual(len(hits), 2)
        self.assertEqual({h.country for h in hits}, {"jp", "hk"})
        self.assertEqual(len({h.cover_url for h in hits}), 2)

    def test_cover_dialog_region_selector_persists_and_re_searches(self):
        seen = []
        cover_bytes = _png_bytes((200, 200), (80, 120, 200))

        def fake_search(query, **kwargs):
            reg = kwargs.get("region", "auto")
            seen.append((query, reg))
            return [oc.AlbumCandidate("Apple Music", f"Album-{reg}", "Artist", "2022", 8,
                                      f"https://is1-ssl.mzstatic.com/{reg}/200x200bb.jpg",
                                      f"https://is1-ssl.mzstatic.com/{reg}/600x600bb.jpg", 90.0,
                                      country="gb" if reg == "gb" else reg)]

        window = self.make_window()
        window.geometry("640x480+28000+28000")
        window.update()

        changed = []
        with patch.object(oc, "search_albums", side_effect=fake_search), \
             patch.object(oc, "download_image", return_value=cover_bytes):
            dlg = CoverSearchDialog(
                window, artist="Artist", album="Album",
                on_apply=lambda *_: None, region="hk",
                on_region_change=changed.append,
            )
            try:
                self.wait_until(window, lambda: not dlg.searching and len(seen) == 1)
                self.assertEqual(seen[0][1], "hk")
                dlg.region_var.set(oc.COVER_REGIONS["jp"])
                dlg._region_selected()
                self.wait_until(window, lambda: not dlg.searching and len(seen) == 2)
                self.assertEqual(seen[1][1], "jp")
                self.assertEqual(changed, ["jp"])
            finally:
                if dlg.winfo_exists():
                    dlg.cancel()

            batch = BatchCoverDialog(
                window, targets=[oc.AlbumTarget("k1", "Artist", "Album", "Song", 1)],
                on_apply=lambda *_: None, region="jp",
                on_region_change=changed.append,
            )
            try:
                self.wait_until(window, lambda: not batch.fetching and batch.rows[0]["chosen"] is not None)
                self.assertEqual(batch.rows[0]["chosen"].album, "Album-jp")
                batch.region_var.set(oc.COVER_REGIONS["gb"])
                batch._region_selected()
                self.wait_until(window, lambda: not batch.fetching and batch.rows[0]["chosen"] is not None
                                and batch.rows[0]["chosen"].album == "Album-gb")
                self.assertEqual(changed, ["jp", "gb"])
            finally:
                if batch.winfo_exists():
                    batch.cancel()

    def test_cover_dialog_pastes_images_and_addresses_and_opens_web_searches(self):
        small_cover = _png_bytes((240, 240), (30, 150, 210))
        found = oc.AlbumCandidate("Apple Music", "叶惠美", "周杰伦", "2003", 11,
                                  "https://is1-ssl.mzstatic.com/yhm/200x200bb.jpg",
                                  "https://is1-ssl.mzstatic.com/yhm/600x600bb.jpg", 94.0)
        window = self.make_window()
        window.geometry("600x400+28000+28000")
        window.update()
        applied = []
        clipboard = [None]
        address = "https://y.gtimg.cn/music/photo_new/T002R300x300M000abc.jpg"
        with patch.object(oc, "search_albums", return_value=[found]), \
             patch.object(oc, "download_image", return_value=small_cover), \
             patch.object(oc, "download_pasted_image", return_value=small_cover) as fetched, \
             patch.object(cover_dialog, "_read_clipboard", side_effect=lambda widget: clipboard[0]), \
             patch.object(cover_dialog.webbrowser, "open") as opened:
            dlg = CoverSearchDialog(window, artist="周杰伦", album="叶惠美",
                                    on_apply=lambda data, cand, meta: applied.append((data, cand, meta)))
            try:
                self.wait_until(window, lambda: not dlg.searching and dlg.candidates)
                # The menu says both sites need a sign-in; an entry opens its album search for what is typed.
                self.assertEqual([dlg.web_menu.entrycget(i, "label") for i in range(dlg.web_menu.index("end") + 1)],
                                 ["QQ 音乐（需登录）", "网易云音乐（需登录）"])
                dlg.web_menu.invoke(1)
                opened.assert_called_once_with(
                    "https://music.163.com/#/search/m/?s=" + quote("周杰伦 叶惠美") + "&type=10", new=2)
                self.assertIn("要先在网页上登录", dlg.status_var.get())

                # Nothing usable on the clipboard: the results stay and the status says what to copy.
                dlg.paste_image()
                self.assertIn("剪贴板里没有图片", dlg.status_var.get())
                self.assertEqual(dlg.candidates, [found])
                self.assertEqual(str(dlg.meta_check["state"]), "normal")

                # A QQ 音乐 image address becomes the only card, flagged as too small for the iPod.
                clipboard[0] = ("url", address)
                dlg.paste_image()
                self.wait_until(window, lambda: dlg.candidates and cover_dialog._is_pasted(dlg.candidates[0]))
                fetched.assert_called_once_with(address)
                _card, _canvas, title_lbl, info_lbl, badge_lbl = dlg.cards[0]
                self.assertEqual(title_lbl.cget("text"), "粘贴的图片")
                self.assertEqual(info_lbl.cget("text"), "QQ 音乐 · 240×240")
                self.assertEqual(badge_lbl.cget("text"), "尺寸偏小")
                self.assertIn("尺寸偏小", dlg.status_var.get())
                self.assertEqual(str(dlg.meta_check["state"]), "disabled")

                # A copied bitmap replaces it. Windows' unused alpha channel doesn't make it transparent.
                clipboard[0] = ("image", Image.new("RGBA", (500, 500), (200, 40, 40, 0)))
                dlg.paste_image()
                self.assertEqual(len(dlg.candidates), 1)
                self.assertIn("500×500", dlg.status_var.get())
                dlg.apply_meta_var.set(True)
                dlg.apply_button.invoke()
                self.wait_until(window, lambda: not dlg.winfo_exists())
            finally:
                if dlg.winfo_exists():
                    dlg.cancel()

            data, cand, _meta = applied[0]
            with Image.open(io.BytesIO(data)) as img:
                self.assertEqual((img.format, img.size), ("JPEG", (500, 500)))
                self.assertGreater(img.convert("RGB").getpixel((250, 250))[0], 180)
            self.assertEqual((cand.artist, cand.album, cand.source), ("", "", "剪贴板图片"))

            # A pasted image picked for one album of a batch shows as chosen.
            batch = BatchCoverDialog(window, targets=[oc.AlbumTarget("k1", "周杰伦", "叶惠美", "晴天", 1)],
                                     on_apply=lambda *_: None)
            try:
                self.wait_until(window, lambda: not batch.fetching and batch.rows[0]["chosen"] is not None)
                batch._pick_for_row(0)
                child = self.wait_until(window, lambda: next(
                    (w for w in batch.winfo_children() if isinstance(w, CoverSearchDialog)), None))
                clipboard[0] = ("image", Image.new("RGB", (400, 400), (0, 90, 200)))
                child.paste_image()
                child.apply_button.invoke()
                self.wait_until(window, lambda: not child.winfo_exists())
                self.assertEqual(batch.rows[0]["info_lbl"].cget("text"), "已选用：剪贴板图片")
                self.assertIsNotNone(batch.rows[0]["bytes"])
            finally:
                if batch.winfo_exists():
                    batch.cancel()

    def test_support_footer_link_dialog_qr_and_cover_region_settings(self):
        with TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            window = self.make_window()
            ui = app.App(window, settings=settings_path)
            window.update()

            # Footer support entry exists and opens a centered single-instance modal with the bundled QR.
            self.assertEqual(ui.support_link.cget("text"), "请我喝一杯")
            ui.open_support()
            window.update()
            dlg = ui.support_dialog
            self.assertIsNotNone(dlg)
            self.assertTrue(dlg.winfo_exists())
            self.assertIsNotNone(dlg._qr_photo)
            # Re-opening while visible keeps the existing instance.
            ui.open_support()
            self.assertIs(ui.support_dialog, dlg)

            # Collect all text labels and verify tier copy + white QR quiet zone.
            texts = []
            white_cards = 0
            def walk(widget):
                nonlocal white_cards
                if isinstance(widget, app.tk.Frame) and widget.cget("bg").lower() == "#ffffff":
                    white_cards += 1
                if isinstance(widget, app.tk.Label):
                    texts.append(widget.cget("text"))
                for child in widget.winfo_children():
                    walk(child)
            walk(dlg)
            joined = " ".join(texts)
            for token in ("中杯", "¥3", "大杯", "¥6", "超大杯", "¥12", "微信"):
                self.assertIn(token, joined)
            self.assertGreaterEqual(white_cards, 1)
            ui.close_support()
            window.update()
            self.assertIsNone(ui.support_dialog)

            # Cover region persists across App reloads (normalizing uk -> gb).
            ui.set_cover_region("uk")
            self.assertEqual(ui.cover_region, "gb")
            saved = app.json.loads(settings_path.read_text(encoding="utf8"))
            self.assertEqual(saved["cover_region"], "gb")

            window2 = self.make_window()
            ui2 = app.App(window2, settings=settings_path)
            self.assertEqual(ui2.cover_region, "gb")
            # Dark mode still renders a pure-white QR card behind the QR code.
            ui2.set_theme("dark")
            ui2.open_support()
            window2.update()
            dark_white_cards = 0
            def walk_dark(widget):
                nonlocal dark_white_cards
                if isinstance(widget, app.tk.Frame) and widget.cget("bg").lower() == "#ffffff":
                    dark_white_cards += 1
                for child in widget.winfo_children():
                    walk_dark(child)
            walk_dark(ui2.support_dialog)
            self.assertGreaterEqual(dark_white_cards, 1)
            self.assertIsNotNone(ui2.support_dialog._qr_photo)
            ui2.close_support()


if __name__ == "__main__":
    unittest.main()
