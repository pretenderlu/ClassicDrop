"""End-to-end tests for .m4b support, Audiobook import classification, and device reclassification."""

from dataclasses import replace
import io
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from imageio_ffmpeg import get_ffmpeg_exe
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image

from test_classicdrop import FIXTURES, ROOT, mock_device
from test_all_ipods import make_cdb_device, make_shuffle_device

sys.path.insert(0, str(ROOT))
from iPodDB.library import MediaType, WriteChecksum
from duplicates import find_duplicates
from import_dialog import MEDIA_KIND_NAMES, _batch_kind, _paths_hint_kind
from library import Device, is_audiobook, is_managed_media, is_music, is_podcast, reclassify_tracks
from music_import import scan_inputs
from native_covers import device_covers
from transfer import transfer, update_library


def _make_aac_file(path, *, title="第一章", artist="作者甲", album="三体有声书", cover=True):
    subprocess.run([
        get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5:sample_rate=44100",
        "-c:a", "aac", "-b:a", "128k", "-f", "ipod", str(path),
    ], check=True)
    mp4 = MP4(path)
    mp4["©nam"] = [title]
    mp4["©ART"] = [artist]
    mp4["©alb"] = [album]
    if cover:
        buf = io.BytesIO()
        Image.new("RGB", (200, 200), (45, 110, 200)).save(buf, format="PNG")
        mp4["covr"] = [MP4Cover(buf.getvalue(), imageformat=MP4Cover.FORMAT_PNG)]
    mp4.save()
    return path


class AudiobookTests(unittest.TestCase):
    def test_messages_count_every_kind_of_batch_in_its_own_words(self):
        # Audiobooks used to be reported as songs: the unit tables in app.py had no entry for them.
        import app
        self.assertEqual(set(app.BATCH_WORDS), {"music", "video", "podcast", "audiobook", "mixed"})
        self.assertEqual([app._counted(kind, 3) for kind in ("music", "video", "podcast", "audiobook", "mixed")],
                         ["3 首", "3 部视频", "3 期播客", "3 条有声书", "3 项"])
        book = [type("Song", (), dict(is_video=False, is_podcast=False, is_audiobook=True))()]
        self.assertEqual(app.BATCH_WORDS[app._media_batch_kind(book)], ("条", "有声书"))

    def test_m4b_auto_detection_and_classic_nano_shuffle_transfer(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            m4b = _make_aac_file(site / "chapter1.m4b", title="序章", artist="朗读者甲", album="长篇小说")
            m4a = _make_aac_file(site / "chapter2.m4a", title="第二章", artist="朗读者甲", album="长篇小说")

            self.assertEqual(MEDIA_KIND_NAMES["audiobook"], "有声书")
            self.assertEqual(_paths_hint_kind([m4b]), "audiobook")

            songs, errs = scan_inputs([m4b, m4a, FIXTURES / "tone.mp3"], {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            self.assertEqual(len(songs), 3)
            # .m4b defaults to audiobook; .m4a and .mp3 default to music.
            self.assertEqual(songs[0].media_kind, "audiobook")
            self.assertTrue(songs[0].is_audiobook)
            self.assertIsNotNone(songs[0].cover)
            self.assertEqual(songs[1].media_kind, "music")
            self.assertEqual(songs[2].media_kind, "music")
            self.assertEqual(_batch_kind([songs[0]]), "audiobook")
            self.assertEqual(_batch_kind(songs), "mixed")

            # Reclassify .m4a (AAC) and .mp3 as audiobook too.
            s_m4b = songs[0]
            s_m4a_book = replace(songs[1], media_kind="audiobook")
            s_mp3_book = replace(songs[2], media_kind="audiobook", title="第三章", artist="朗读者甲", album="长篇小说")
            reviewed = {s.key: s for s in (s_m4b, s_m4a_book, s_mp3_book)}

            # 1. iPod classic (HASH58)
            croot = site / "classic"
            cdev = mock_device(croot, model="MC293")
            added, skipped, _ = transfer(cdev, list(reviewed), site / "bak_c", reviewed=reviewed)
            self.assertEqual((added, skipped), (3, 0))

            cdev = Device.open(croot)
            tracks = cdev.library.snapshot.tracks
            self.assertEqual(len(tracks), 3)
            for tr in tracks:
                self.assertTrue(is_audiobook(tr))
                self.assertFalse(is_music(tr))
                self.assertFalse(is_podcast(tr))
                self.assertTrue(is_managed_media(tr))
                self.assertEqual(tr.media_types, (MediaType.AUDIOBOOK,))
                self.assertTrue(tr.metadata.remember_position)
                self.assertTrue(tr.metadata.skip_shuffle)
                self.assertFalse(tr.metadata.podcast)

            # Both native .m4b and AAC .m4a classified as audiobook must land as .m4b with M4B filetype.
            self.assertTrue(tracks[0].metadata.location.lower().endswith(".m4b"))
            self.assertTrue(tracks[1].metadata.location.lower().endswith(".m4b"))
            self.assertTrue(tracks[2].metadata.location.lower().endswith(".mp3"))
            self.assertEqual(tracks[0].ipod.filetype_code, int.from_bytes(b"M4B ", "big"))
            self.assertEqual(tracks[1].ipod.filetype_code, int.from_bytes(b"M4B ", "big"))
            self.assertGreater(tracks[0].artwork_id, 0)
            _, large = device_covers(cdev)
            self.assertIn(tracks[0].artwork_id, large)

            # Music-only removal protects audiobooks; full media removal deletes them + cleans files.
            with self.assertRaises(ValueError):
                transfer(cdev, [], site / "bak_c", remove_ids=[tracks[0].track_id], remove_music_only=True)
            rel0 = tracks[0].metadata.location
            self.assertTrue((croot / rel0).is_file())
            transfer(cdev, [], site / "bak_c", remove_ids=[tracks[0].track_id], remove_music_only=False)
            self.assertEqual(len(Device.open(croot).library.snapshot.tracks), 2)
            self.assertFalse((croot / rel0).exists())

            # 2. Nano 5G (HASH72 + SQLite)
            n5root = site / "nano5"
            n5 = make_cdb_device(n5root, "MC027", WriteChecksum.HASH72)
            added5, _, _ = transfer(n5, list(reviewed), site / "bak_n5", reviewed=reviewed)
            self.assertEqual(added5, 3)
            n5_tracks = Device.open(n5root).library.snapshot.tracks
            self.assertTrue(all(is_audiobook(t) for t in n5_tracks))

            # 3. Shuffle 4G (iTunesSD v2)
            sroot = site / "shuffle4"
            sdev = make_shuffle_device(sroot, 2)
            added_s, _, _ = transfer(sdev, [s_m4b.key], site / "bak_s", reviewed={s_m4b.key: s_m4b})
            self.assertEqual(added_s, 1)
            s_tracks = Device.open(sroot).library.snapshot.tracks
            self.assertEqual(len(s_tracks), 1)
            self.assertTrue(is_audiobook(s_tracks[0]))

    def test_m4b_overridden_to_music_uses_m4a_and_reclassify_on_device(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            m4b = _make_aac_file(site / "song_in_m4b.m4b", title="误标歌曲", artist="歌手乙", album="专辑乙")
            songs, errs = scan_inputs([m4b, FIXTURES / "tone.mp3"], {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            # Override .m4b to music; keep tone.mp3 as music initially.
            as_music = replace(songs[0], media_kind="music")
            mp3_song = replace(songs[1], title="双用音频", artist="作者丙", album="合集丙")
            reviewed = {as_music.key: as_music, mp3_song.key: mp3_song}

            croot = site / "classic"
            cdev = mock_device(croot, model="MC293")
            transfer(cdev, list(reviewed), site / "bak", reviewed=reviewed)
            cdev = Device.open(croot)
            t_m4a, t_mp3 = cdev.library.snapshot.tracks
            # Overridden .m4b saved as .m4a music, not audiobook.
            self.assertTrue(is_music(t_m4a) and not is_audiobook(t_m4a))
            self.assertTrue(t_m4a.metadata.location.lower().endswith(".m4a"))
            self.assertEqual(t_m4a.ipod.filetype_code, int.from_bytes(b"M4A ", "big"))
            self.assertFalse(t_m4a.metadata.remember_position)

            # Reclassify existing MP3 on device: music -> audiobook -> podcast -> music.
            desired_book = reclassify_tracks(cdev.library.snapshot, [t_mp3.track_id], "audiobook")
            update_library(cdev, desired_book, site / "bak")
            cdev = Device.open(croot)
            t_mp3 = next(t for t in cdev.library.snapshot.tracks if t.track_id == t_mp3.track_id)
            self.assertTrue(is_audiobook(t_mp3) and not is_music(t_mp3))
            self.assertTrue(t_mp3.metadata.remember_position and t_mp3.metadata.skip_shuffle)

            # Duplicate bucket isolates audiobook from music with same title/artist.
            same_as_music = replace(mp3_song, media_kind="music")
            same_as_book = replace(mp3_song, media_kind="audiobook")
            self.assertEqual(find_duplicates(cdev, {same_as_music.key: same_as_music}), [])
            self.assertEqual(len(find_duplicates(cdev, {same_as_book.key: same_as_book})), 1)

            desired_pod = reclassify_tracks(cdev.library.snapshot, [t_mp3.track_id], "podcast", now=1700000000)
            update_library(cdev, desired_pod, site / "bak")
            cdev = Device.open(croot)
            t_mp3 = next(t for t in cdev.library.snapshot.tracks if t.track_id == t_mp3.track_id)
            self.assertTrue(is_podcast(t_mp3) and not is_audiobook(t_mp3))
            self.assertEqual(t_mp3.metadata.release_date, 1700000000)

            desired_music = reclassify_tracks(cdev.library.snapshot, [t_mp3.track_id], "music")
            update_library(cdev, desired_music, site / "bak")
            cdev = Device.open(croot)
            t_mp3 = next(t for t in cdev.library.snapshot.tracks if t.track_id == t_mp3.track_id)
            self.assertTrue(is_music(t_mp3))
            self.assertFalse(t_mp3.metadata.remember_position or t_mp3.metadata.skip_shuffle)


if __name__ == "__main__":
    unittest.main()
