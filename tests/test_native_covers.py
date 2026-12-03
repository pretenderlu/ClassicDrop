import io
import json
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_classicdrop import DB, FIXTURES, GUID, MUSIC, Device, fingerprint, mock_device
from test_formats_playlists import ffmpeg, write_wave
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.wave import WAVE
from PIL import Image
from iPodDB.iTunesDB.writer.signature import verify_hash58
from library import STAGE, playlist_edit
from native_covers import ART_DB, FORMATS
from transfer import recover, recover_interrupted, transfer


def picture(color):
    png = io.BytesIO()
    Image.new("RGB", (80, 80), color).save(png, format="PNG")
    return png.getvalue()


def covered_m4a(path, color="red"):
    shutil.copyfile(FIXTURES / "aac.m4a", path)
    audio = MP4(path)
    audio["©nam"] = [path.stem]
    audio["covr"] = [MP4Cover(picture(color), imageformat=MP4Cover.FORMAT_PNG)]
    audio.save()
    return path


class NativeCoverTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name).resolve()
        self.root = self.site / "IPC3"
        self.backups = self.site / "backups"
        self.device = mock_device(self.root)
        self.index = self.root / ART_DB

    def send(self, files=(), **kwargs):
        result = transfer(self.device, files, self.backups, **kwargs)
        self.device = Device.open(self.root)
        return result

    def art_files(self):
        return {p: p.read_bytes() for p in self.index.parent.glob("*") if p.is_file()}

    def library(self):
        self.assertTrue(verify_hash58(self.device.original, GUID))
        return self.device.library.with_artwork(self.index.read_bytes())

    def assert_cover(self, library, track, color):
        self.assertGreater(track.artwork_id, 0)
        self.assertEqual((track.ipod.artwork_id_ref, track.ipod.has_artwork), (track.artwork_id, 1))
        self.assertGreater(track.metadata.artwork_count, 0)
        for fmt in FORMATS:
            read = library.artwork_read(track.artwork_id, (fmt,), fmt.width)
            with (self.root / read.relative_path).open("rb") as stream:
                stream.seek(read.offset)
                pixels = read.decode(stream.read(read.length))
            self.assertEqual((pixels.width, pixels.height), (fmt.width, fmt.height))
            self.assertLessEqual(max(abs(channel - expected) for channel, expected in zip(pixels.rgb888[:3], color)), 7)

    def test_converted_flac_and_wav_keep_front_art_in_m4a_and_native_player(self):
        wav = self.site / "红色.wav"
        write_wave(wav)
        flac = self.site / "蓝色.flac"
        ffmpeg("-i", wav, flac)
        audio = FLAC(flac)
        for role, color in ((4, "red"), (3, "blue")):
            art = Picture()
            art.type, art.mime, art.data = role, "image/png", picture(color)
            audio.add_picture(art)
        audio.save()
        audio = WAVE(wav)
        audio.add_tags()
        audio.tags.add(APIC(mime="image/png", type=3, desc="front", data=picture("red")))
        audio.save()
        originals = {p: fingerprint(p) for p in (wav, flac)}
        self.assertEqual(self.send([flac, wav], formats={flac: "alac", wav: "aac"})[:2], (2, 0))
        library = self.library()
        for t, color, rgb, codec in zip(library.snapshot.tracks, ("blue", "red"), ((0, 0, 255), (255, 0, 0)),
                                        ("alac", "mp4a.40.2"), strict=True):
            self.assert_cover(library, t, rgb)
            audio = MP4(self.root / t.metadata.location)
            self.assertEqual((audio.info.codec, bytes(audio["covr"][0])), (codec, picture(color)))
        self.assertEqual({p: fingerprint(p) for p in originals}, originals)

    def test_repair_legacy_tracks_share_front_cover_and_skip_repeat_and_untagged(self):
        tracks = [covered_m4a(self.site / "一.m4a"), covered_m4a(self.site / "二.m4a"), FIXTURES / "tone.mp3"]
        with patch("transfer.prepare_covers", return_value=(None, 0)):
            self.send(tracks)
        self.assertFalse(self.index.exists())
        old = self.device.library.snapshot
        self.send(desired=playlist_edit(old, [old.tracks[1].track_id, old.tracks[0].track_id], name="保留次序"))
        before = self.device.library.snapshot
        count, missing, backup = self.send(repair_covers=True)
        self.assertEqual((count, missing), (2, 1))
        self.assertTrue(backup.is_file())
        library = self.library()
        a, b, plain = library.snapshot.tracks
        for t in (a, b):
            self.assert_cover(library, t, (255, 0, 0))
        self.assertEqual(library.artwork_read(a.artwork_id, FORMATS, 320), library.artwork_read(b.artwork_id, FORMATS, 320))
        self.assertEqual(plain.artwork_id, 0)
        self.assertEqual(library.snapshot.playlists, before.playlists)
        for old, new, src in zip(before.tracks, library.snapshot.tracks, tracks, strict=True):
            self.assertEqual((old.track_id, old.metadata.location, old.ipod.db_track_id),
                             (new.track_id, new.metadata.location, new.ipod.db_track_id))
            self.assertEqual(fingerprint(self.root / old.metadata.location), fingerprint(src))
        existing, db = self.art_files(), self.device.original
        self.assertEqual(self.send(repair_covers=True), (0, 1, None))
        self.assertEqual(self.send(tracks), (0, 3, None))
        self.assertEqual((self.device.original, self.art_files()), (db, existing))
        self.send(desired=playlist_edit(self.device.library.snapshot, [a.track_id], name="新歌单"))
        self.assert_cover(self.library(), self.library().snapshot.tracks[0], (255, 0, 0))
        self.assertEqual(self.art_files(), existing)

    def test_copy_mp3_and_recover_missing_entire_index(self):
        source = self.site / "front.mp3"
        shutil.copyfile(FIXTURES / "tone.mp3", source)
        tags = ID3(source)
        for role, color in ((4, "blue"), (3, "red")):
            tags.add(APIC(mime="image/png", type=role, desc=color, data=picture(color)))
        tags.save()
        self.send([source])
        library = self.library()
        self.assert_cover(library, library.snapshot.tracks[0], (255, 0, 0))
        self.index.unlink()
        self.assertEqual(self.send(repair_covers=True)[:2], (1, 0))
        library = self.library()
        self.assert_cover(library, library.snapshot.tracks[0], (255, 0, 0))
        self.assertEqual(fingerprint(self.root / library.snapshot.tracks[0].metadata.location), fingerprint(source))

    def test_coverless_import_with_unreadable_index(self):
        self.index.parent.mkdir()
        self.index.write_bytes(b"unreadable")
        source = self.site / "broken.m4a"
        shutil.copyfile(FIXTURES / "aac.m4a", source)
        audio = MP4(source)
        audio["covr"] = [MP4Cover(b"not an image")]
        audio.save()
        self.assertEqual(self.send([FIXTURES / "tone.mp3", source])[:2], (2, 0))
        self.assertEqual(self.index.read_bytes(), b"unreadable")

    def test_interrupted_append_preserves_old_images_and_commits_complete_new_images(self):
        first = covered_m4a(self.site / "old.m4a")
        second = covered_m4a(self.site / "new.m4a", "blue")
        self.send([first])
        before = self.art_files()
        audio = self.root / self.device.library.snapshot.tracks[0].metadata.location
        def interrupt(message):
            if message == "提交曲库…":
                raise SystemExit
        with self.assertRaises(SystemExit):
            self.send([second], report=interrupt)
        self.assertNotEqual(self.art_files(), before)
        self.assertEqual(self.device.original, (self.root / DB).read_bytes())
        recover_interrupted(self.device, self.backups)
        self.assertEqual(self.art_files(), before)
        self.assertEqual(list((self.root / MUSIC).rglob("*.m4a")), [audio])
        def after_commit(dev, backups):
            if (self.root / DB).read_bytes() != dev.original:
                raise SystemExit
            recover(dev, backups)
        with patch("transfer.recover", side_effect=after_commit), self.assertRaises(SystemExit):
            self.send([second])
        self.device = Device.open(self.root)
        recover_interrupted(self.device, self.backups)
        self.assertFalse((self.root / STAGE).exists())
        library = self.library()
        for t, rgb in zip(library.snapshot.tracks, ((255, 0, 0), (0, 0, 255)), strict=True):
            self.assert_cover(library, t, rgb)
        self.assertTrue(all(p.read_bytes().startswith(data) for p, data in before.items() if p != self.index))
        self.assertEqual(next(self.backups.rglob("ArtworkDB-*")).read_bytes(), before[self.index])

    def test_interruption_before_first_index_and_tampered_journal(self):
        song = covered_m4a(self.site / "one.m4a")
        def interrupt(message):
            if message == "提交曲库…":
                raise SystemExit
        with self.assertRaises(SystemExit):
            self.send([song], report=interrupt)
        staged = self.root / STAGE / "plan.json"
        original = staged.read_bytes()
        altered = json.loads(original)
        altered["files"] = []
        staged.write_text(json.dumps(altered), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "备份记录不符"):
            recover_interrupted(self.device, self.backups)
        self.assertTrue(self.index.exists())
        staged.write_bytes(original)
        shard = next(self.index.parent.glob("*.ithmb"))
        data = shard.read_bytes()
        shard.write_bytes(data[:-1])
        with self.assertRaisesRegex(OSError, "封面文件已变化"):
            recover_interrupted(self.device, self.backups)
        self.assertEqual(shard.read_bytes(), data[:-1])
        shard.write_bytes(data)
        recover_interrupted(self.device, self.backups)
        self.assertFalse(self.art_files())
        self.assertFalse(list((self.root / MUSIC).rglob("*.m4a")))

    def test_non_square_and_transparent_covers_support_white_black_and_crop_modes(self):
        from native_covers import load_cover, square_cover

        # 320x160 wide cover: pure red across the full width, so top/bottom letterbox bars appear unless cropped.
        wide_buf = io.BytesIO()
        Image.new("RGB", (320, 160), (255, 0, 0)).save(wide_buf, format="PNG")
        wide_png = wide_buf.getvalue()

        # 160x160 transparent RGBA PNG with a blue 80x80 center square.
        alpha_img = Image.new("RGBA", (160, 160), (0, 0, 0, 0))
        alpha_img.paste((0, 0, 255, 255), (40, 40, 120, 120))
        alpha_buf = io.BytesIO()
        alpha_img.save(alpha_buf, format="PNG")
        alpha_png = alpha_buf.getvalue()

        # Unit check on square_cover for all three modes + RGBA compositing.
        white_sq = square_cover(wide_png, 320, "white")
        self.assertEqual(white_sq.size, (320, 320))
        self.assertEqual(white_sq.getpixel((10, 10)), (255, 255, 255))
        self.assertEqual(white_sq.getpixel((160, 160)), (255, 0, 0))

        black_sq = square_cover(wide_png, 320, "black")
        self.assertEqual(black_sq.size, (320, 320))
        self.assertEqual(black_sq.getpixel((10, 10)), (0, 0, 0))
        self.assertEqual(black_sq.getpixel((160, 160)), (255, 0, 0))

        crop_sq = square_cover(wide_png, 320, "crop")
        self.assertEqual(crop_sq.size, (160, 160))
        self.assertEqual(crop_sq.getpixel((10, 10)), (255, 0, 0))
        self.assertEqual(crop_sq.getpixel((80, 80)), (255, 0, 0))

        self.assertEqual(square_cover(alpha_png, 320, "white").getpixel((5, 5)), (255, 255, 255))
        self.assertEqual(square_cover(alpha_png, 320, "white").getpixel((80, 80)), (0, 0, 255))
        self.assertEqual(square_cover(alpha_png, 320, "black").getpixel((5, 5)), (0, 0, 0))

        # End-to-end transfer check: default white, black, and crop write exact pixels into iPod iTHMB.
        def make_wide_m4a(name, tag_title):
            target = self.site / name
            shutil.copyfile(FIXTURES / "aac.m4a", target)
            audio = MP4(target)
            audio["©nam"] = [tag_title]
            audio["covr"] = [MP4Cover(wide_png, imageformat=MP4Cover.FORMAT_PNG)]
            audio.save()
            return target

        for mode, corner_rgb in (("white", (255, 255, 255)), ("black", (0, 0, 0)), ("crop", (255, 0, 0))):
            song = make_wide_m4a(f"wide_{mode}.m4a", f"标题-{mode}")
            self.send([song], cover_mode=mode)
            lib = self.library()
            track = lib.snapshot.tracks[-1]
            read = lib.artwork_read(track.artwork_id, (FORMATS[0],), FORMATS[0].width)
            img = load_cover(self.root, read)
            corner = img.getpixel((4, 4))
            center = img.getpixel((img.width // 2, img.height // 2))
            self.assertLessEqual(max(abs(a - b) for a, b in zip(corner, corner_rgb)), 8, (mode, corner))
            self.assertLessEqual(max(abs(a - b) for a, b in zip(center, (255, 0, 0))), 8, (mode, center))

        with self.assertRaisesRegex(ValueError, "封面填充方式"):
            self.send([], cover_mode="invalid")

    def test_aspect_mode_writes_native_mhni_padding_and_decodes_true_non_square_size(self):
        from coverflow import cover_with_reflection
        from iPodDB.ArtworkDB.parser.parse_ArtworkDB import parse_ArtworkDB
        from iPodDB.ArtworkDB.shared.artwork_index import build_artwork_index
        from native_covers import VIDEO_5, cover_formats, load_cover
        from test_all_ipods import make_unsigned_device

        def rect_m4a(name, dims, color):
            buf = io.BytesIO()
            Image.new("RGB", dims, color).save(buf, format="PNG")
            target = self.site / name
            shutil.copyfile(FIXTURES / "aac.m4a", target)
            audio = MP4(target)
            audio["©nam"] = [target.stem]
            audio["covr"] = [MP4Cover(buf.getvalue(), imageformat=MP4Cover.FORMAT_PNG)]
            audio.save()
            return target

        # 1. iPod video 5.5G (1028: 100x100, 1029: 200x200) with wide (even & odd margins) and tall covers.
        vroot = self.site / "video55"
        vdev = make_unsigned_device(vroot, "MA444")
        wide = rect_m4a("wide.m4a", (320, 160), (255, 0, 0))        # 2:1 -> 100x50 (vp=25), 200x100 (vp=50)
        odd_wide = rect_m4a("odd.m4a", (320, 214), (0, 255, 0))     # ~3:2 -> 100x67 (vp=16, odd margin 33)
        tall = rect_m4a("tall.m4a", (160, 320), (0, 0, 255))        # 1:2 -> 50x100 (hp=25), 100x200 (hp=50)
        transfer(vdev, [wide, odd_wide, tall], self.backups, cover_mode="aspect")
        vdev = Device.open(vroot)
        art_bytes = (vroot / ART_DB).read_bytes()
        vlib = vdev.library.with_artwork(art_bytes)
        vformats = cover_formats(VIDEO_5)
        art_index = build_artwork_index(parse_ArtworkDB(art_bytes))
        by_fmt = {}
        for track in vlib.snapshot.tracks:
            for loc in art_index.item_for_image_id(track.artwork_id).locations:
                by_fmt.setdefault(loc.format_id, []).append(
                    (loc.width, loc.height, loc.horizontal_padding, loc.vertical_padding)
                )
        self.assertEqual(by_fmt[1028], [(100, 75, 0, 25), (100, 83, 0, 16), (75, 100, 25, 0)])
        self.assertEqual(by_fmt[1029], [(200, 150, 0, 50), (200, 167, 0, 33), (150, 200, 50, 0)])

        expected_video = [((100, 50), (200, 100), (255, 0, 0)),
                          ((100, 67), (200, 134), (0, 255, 0)),
                          ((50, 100), (100, 200), (0, 0, 255))]
        for track, (sz100, sz200, rgb) in zip(vlib.snapshot.tracks, expected_video, strict=True):
            for fmt, expected_sz in zip(vformats, (sz100, sz200), strict=True):
                read = vlib.artwork_read(track.artwork_id, (fmt,), fmt.width)
                img = load_cover(vroot, read)
                self.assertEqual(img.size, expected_sz)
                # Every corner of the decoded visible image is pure cover color (no white/black borders).
                for pt in ((2, 2), (img.width - 3, img.height - 3), (img.width // 2, img.height // 2)):
                    self.assertLessEqual(max(abs(a - b) for a, b in zip(img.getpixel(pt), rgb)), 8)
            # Cover Flow reflection handles non-square decoded covers cleanly without stretching or error.
            reflected = cover_with_reflection(img, 120)
            self.assertEqual(reflected.width, 120)

        # 2. iPod classic (including odd-width 55x55 F1061 with 112-byte row stride) also round-trips cleanly.
        self.send([tall], cover_mode="aspect")
        clib = self.library()
        track = clib.snapshot.tracks[0]
        f1061 = next(f for f in FORMATS if f.format_id == 1061)
        img55 = load_cover(self.root, clib.artwork_read(track.artwork_id, (f1061,), 55))
        self.assertEqual(img55.size, (28, 55))
        self.assertLessEqual(max(abs(a - b) for a, b in zip(img55.getpixel((2, 2)), (0, 0, 255))), 8)
