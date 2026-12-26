import gc
import json
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from imageio_ffmpeg import get_ffmpeg_exe
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TALB, TIT2, TPE1, TXXX, USLT, ID3NoHeaderError
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4

from test_all_ipods import make_cdb_device, make_unsigned_device
from test_classicdrop import FIXTURES, GUID, ROOT, mock_device
from test_formats_playlists import write_wave

sys.path.insert(0, str(ROOT))
import app
import dialogs
from import_dialog import ImportDialog
from iPodDB.iTunesDB.writer.signature import verify_hash58
from iPodDB.library import WriteChecksum
from library import DB, SQLITE_DIR, SQLITE_NAMES, Device, fingerprint
import lyrics as lyr
from music_import import scan_inputs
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


def _make_flac_with_lyrics(wav_path, flac_path, lyrics_text):
    subprocess.run([
        get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(wav_path), "-c:a", "flac", str(flac_path),
    ], check=True)
    audio = FLAC(flac_path)
    audio["title"] = ["无损有词"]
    audio["artist"] = ["测试歌手"]
    audio["album"] = ["无损专辑"]
    audio["lyrics"] = [lyrics_text]
    audio.save()
    return flac_path


def _tagged_mp3(path, *frames, version=3):
    shutil.copyfile(FIXTURES / "tone.mp3", path)
    try:
        ID3(path).delete(path)
    except ID3NoHeaderError:
        pass
    tags = ID3()
    for frame in frames:
        tags.add(frame)
    tags.save(path, v2_version=version)
    return path


def _lyrics_frames(path):
    """(ID3 version, [(USLT encoding, text)], [TXXX descs]) of an MP3."""
    tags = ID3(path)
    return tags.version, [(int(f.encoding), f.text) for f in tags.getall("USLT")], [f.desc for f in tags.getall("TXXX")]


class LyricsEngineAndDeviceTests(unittest.TestCase):
    def test_lrc_parsing_cleaning_chorus_expansion_bilingual_credits_and_sidecar_matching(self):
        raw_lrc = "\n".join([
            "[ti:晴天]",
            "[ar:周杰伦]",
            "[al:叶惠美]",
            "[by:LRC制作]",
            "[offset:500]",
            '{"t":0,"c":[{"tx":"作词："},{"tx":"周杰伦"}]}',
            "[00:01.00]作曲：周杰伦",
            "[00:02.50][Verse 1]",
            "[00:10.00]故事的小黄花",
            "[00:20.00][01:00.00]刮风这天我试过握着你手",
            "[00:25.00][01:05.00]但偏偏雨渐渐",
            "[00:40.00]",
            "[00:41.00]",
            "[00:45.00]<00:45.10>Hello <00:45.50>world",
            "[00:45.00]你好世界",
            "[00:50.00]【合唱】啦啦啦",
        ])
        self.assertTrue(lyr.has_timestamps(raw_lrc))
        cleaned = lyr.clean_lyrics(raw_lrc)
        self.assertFalse(lyr.has_timestamps(cleaned))
        self.assertEqual(
            cleaned.splitlines(),
            [
                "作词：周杰伦",
                "作曲：周杰伦",
                "[Verse 1]",
                "故事的小黄花",
                "刮风这天我试过握着你手",
                "但偏偏雨渐渐",
                "",
                "Hello world",
                "你好世界",
                "【合唱】啦啦啦",
                "刮风这天我试过握着你手",
                "但偏偏雨渐渐",
            ],
        )

        # Multi-encoding decoding & sidecar matching (.lrc wins over .txt, readme.txt ignored).
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            song_a = site / "晴天.mp3"
            song_a.write_bytes(b"x")
            (site / "晴天.txt").write_text("普通文本歌词", encoding="utf8")
            (site / "晴天.lrc").write_bytes("[00:01.00]GBK 编码歌词\n".encode("gb18030"))
            txt, src = lyr.find_sidecar_lyrics(song_a)
            self.assertEqual(src, "晴天.lrc")
            self.assertIn("GBK 编码歌词", txt)

            # UTF-16 LE BOM .txt matched when no .lrc exists.
            song_b = site / "夜曲.mp3"
            song_b.write_bytes(b"x")
            (site / "夜曲.txt").write_bytes("UTF16 歌词内容".encode("utf-16"))
            txt_b, src_b = lyr.find_sidecar_lyrics(song_b)
            self.assertEqual((src_b, txt_b), ("夜曲.txt", "UTF16 歌词内容"))

            # Generic readme.txt is ignored.
            readme_song = site / "readme.mp3"
            readme_song.write_bytes(b"x")
            (site / "readme.txt").write_text("Album info", encoding="utf8")
            self.assertEqual(lyr.find_sidecar_lyrics(readme_song), ("", ""))

    def test_scan_lists_each_folder_once_for_sidecar_lyrics(self):
        # Every song used to list and stat its whole folder again, which is quadratic in songs per folder.
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            album = site / "合集"
            (album / "Lyrics").mkdir(parents=True)
            for n in range(12):
                shutil.copyfile(FIXTURES / "tone.mp3", album / f"{n:02} 歌.mp3")
            (album / "03 歌.lrc").write_text("[00:01.00]同目录歌词\n", encoding="utf8")
            (album / "Lyrics" / "07 歌.LRC").write_text("[00:01.00]子目录歌词\n", encoding="utf8")
            other = site / "另一张"
            other.mkdir()
            shutil.copyfile(FIXTURES / "aac.m4a", other / "单曲.m4a")

            with patch.object(lyr, "_sidecar_index", wraps=lyr._sidecar_index) as listed:
                songs, errors = scan_inputs([site], {}, lambda _: None, lambda: False)
            self.assertEqual(errors, [])
            self.assertEqual(len(songs), 13)
            self.assertEqual(sorted(call.args[0] for call in listed.call_args_list), sorted([album, other]))
            found = {song.path.name: (song.lyrics_source, song.lyrics) for song in songs}
            self.assertEqual(found["03 歌.mp3"][0], "03 歌.lrc")
            self.assertIn("同目录歌词", found["03 歌.mp3"][1])
            self.assertEqual(found["07 歌.mp3"][0], "07 歌.LRC")
            self.assertIn("子目录歌词", found["07 歌.mp3"][1])
            self.assertEqual(found["05 歌.mp3"], ("", ""))
            self.assertEqual(found["单曲.m4a"], ("", ""))

    def test_import_lyrics_across_mp3_flac_classic_nano5_and_unsupported_mini(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            classic_root = site / "classic"
            nano5_root = site / "nano5"
            mini_root = site / "mini"
            backups = site / "backups"

            classic = mock_device(classic_root, model="MC293")
            nano5 = make_cdb_device(nano5_root, "MC027", WriteChecksum.HASH72)
            mini = make_unsigned_device(mini_root, "M9160")  # iPod mini 1G (supports_lyrics=False)
            self.assertTrue(classic.supports_lyrics)
            self.assertTrue(nano5.supports_lyrics)
            self.assertFalse(mini.supports_lyrics)

            # 1) MP3 + GBK .lrc sidecar -> Classic gets cleaned ID3v2.3 UTF-16 USLT & lyrics_flag=1.
            mp3 = site / "song1.mp3"
            shutil.copyfile(FIXTURES / "tone.mp3", mp3)
            orig_mp3 = mp3.read_bytes()
            (site / "song1.lrc").write_bytes(
                "[ti:晴天]\n[00:01.00]作词：周杰伦\n[00:10.00]第一句\n".encode("gb18030")
            )

            # 2) FLAC with embedded timestamped Vorbis LYRICS -> converted ALAC .m4a keeps cleaned ©lyr.
            wav = site / "tmp.wav"
            write_wave(wav)
            flac = _make_flac_with_lyrics(wav, site / "lossless.flac", "[00:05.00]FLAC 内嵌歌词\n[00:12.00]第二行")

            # 3) MP3 with ID3v2.4 UTF-8 USLT (no timestamps) -> upgraded to ID3v2.3 UTF-16 USLT!
            mp3_v24 = site / "v24.mp3"
            shutil.copyfile(FIXTURES / "tone.mp3", mp3_v24)
            m = MP3(mp3_v24)
            if m.tags is None:
                m.add_tags()
            m.tags.delall("USLT")
            m.tags.add(USLT(encoding=3, lang="eng", desc="", text="已是纯文本的歌词"))
            m.save(v2_version=4)
            self.assertTrue(lyr.mp3_needs_v23_lyrics(mp3_v24))

            songs, errs = scan_inputs([mp3, flac, mp3_v24], {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            reviewed = {s.key: s for s in songs}
            added, skipped, _ = tr.transfer(classic, [s.key for s in songs], backups, reviewed=reviewed)
            self.assertEqual((added, skipped), (3, 0))
            self.assertEqual(mp3.read_bytes(), orig_mp3)  # PC original untouched!

            classic_after = Device.open(classic_root)
            self.assertTrue(verify_hash58(classic_after.original, GUID))
            tracks = classic_after.library.snapshot.tracks
            self.assertTrue(all(t.metadata.has_lyrics for t in tracks))
            self.assertEqual(lyr.read_embedded_lyrics(classic_root / tracks[0].metadata.location), "作词：周杰伦\n第一句")
            self.assertFalse(lyr.mp3_needs_v23_lyrics(classic_root / tracks[0].metadata.location))
            self.assertEqual(lyr.read_embedded_lyrics(classic_root / tracks[1].metadata.location), "FLAC 内嵌歌词\n第二行")
            self.assertEqual(lyr.read_embedded_lyrics(classic_root / tracks[2].metadata.location), "已是纯文本的歌词")
            self.assertFalse(lyr.mp3_needs_v23_lyrics(classic_root / tracks[2].metadata.location))

            # 4) lyrics_mode="none" suppresses lyrics completely.
            shutil.copyfile(FIXTURES / "aac.m4a", site / "no_lyr.m4a")
            (site / "no_lyr.lrc").write_text("[00:01.00]不应导入\n", encoding="utf8")
            tr.transfer(classic_after, [site / "no_lyr.m4a"], backups, lyrics_mode="none")
            t_none = Device.open(classic_root).library.snapshot.tracks[-1]
            self.assertFalse(t_none.metadata.has_lyrics)
            self.assertEqual(lyr.read_embedded_lyrics(classic_root / t_none.metadata.location), "")

            # 5) Nano 5G SQLite Extras.itdb lyrics table receives cleaned text!
            tr.transfer(nano5, [mp3], backups)
            con = sqlite3.connect(nano5_root / SQLITE_DIR / "Extras.itdb")
            rows = con.execute("SELECT lyrics FROM lyrics").fetchall()
            con.close()
            self.assertEqual(rows, [("作词：周杰伦\n第一句",)])

            # 6) iPod mini (supports_lyrics=False) transfers cleanly with has_lyrics=False.
            tr.transfer(mini, [mp3], backups)
            t_mini = Device.open(mini_root).library.snapshot.tracks[0]
            self.assertFalse(t_mini.metadata.has_lyrics)

    def test_mp3_copies_keep_their_lyrics_where_the_ipod_reads_them(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "classic"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")
            folder = site / "周杰伦 - 叶惠美"
            folder.mkdir()
            plain = "故事的小黄花\n从出生那年就飘着"
            known = (TPE1(encoding=3, text=["周杰伦"]), TALB(encoding=3, text=["叶惠美"]))
            # Copied to fill in the artist and album from the folder name; saving that copy used to leave ID3v2.4.
            filled = _tagged_mp3(folder / "filled.mp3", TIT2(encoding=3, text=["filled"]),
                                 USLT(encoding=1, lang="chi", desc="Lyrics", text=plain))
            # Lyrics only in TXXX, which the iPod ignores.
            txxx = _tagged_mp3(folder / "txxx.mp3", TIT2(encoding=3, text=["txxx"]), *known,
                               TXXX(encoding=1, desc="LYRICS", text=[plain]))
            # Already readable on the iPod, so it is sent as is.
            ready = _tagged_mp3(folder / "ready.mp3", TIT2(encoding=3, text=["ready"]), *known,
                                USLT(encoding=1, lang="eng", desc="", text=plain))
            self.assertEqual([lyr.mp3_needs_v23_lyrics(p) for p in (filled, txxx, ready)], [False, True, False])

            songs, errs = scan_inputs([filled, txxx, ready], {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            self.assertEqual({s.path.name: s.needs_copy for s in songs},
                             {"filled.mp3": True, "txxx.mp3": True, "ready.mp3": False})
            tr.transfer(dev, [s.key for s in songs], backups, reviewed={s.key: s for s in songs})

            tracks = {t.title: t for t in Device.open(root).library.snapshot.tracks}
            for title in ("filled", "txxx", "ready"):
                with self.subTest(title):
                    path = root / tracks[title].metadata.location
                    self.assertTrue(tracks[title].metadata.has_lyrics)
                    self.assertEqual(_lyrics_frames(path), ((2, 3, 0), [(1, plain)], []))
                    self.assertFalse(lyr.mp3_needs_v23_lyrics(path))
            self.assertEqual((root / tracks["ready"].metadata.location).read_bytes(), ready.read_bytes())

    def test_organize_moves_txxx_lyrics_on_the_ipod_into_uslt(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "classic"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")
            song = _tagged_mp3(site / "old.mp3", TIT2(encoding=3, text=["old"]), TPE1(encoding=3, text=["歌手"]),
                               TALB(encoding=3, text=["专辑"]))
            tr.transfer(dev, [song], backups)
            dev = Device.open(root)
            (track,) = dev.library.snapshot.tracks
            # Lyrics another tool left in a TXXX frame on the iPod.
            path = root / track.metadata.location
            tags = ID3(path)
            tags.add(TXXX(encoding=1, desc="LYRICS", text=["机内 TXXX 歌词"]))
            tags.save(path, v2_version=3)

            scan = tr.scan_device_lyrics(dev)
            self.assertEqual((scan.v23_upgrades, scan.flag_fixes), ({track.track_id: "机内 TXXX 歌词"}, {}))
            _, rew, flg, _ = tr.organize_device_lyrics(dev, backups)
            self.assertEqual((rew, flg), (1, 0))
            dev = Device.open(root)
            (track,) = dev.library.snapshot.tracks
            self.assertTrue(track.metadata.has_lyrics)
            self.assertEqual(_lyrics_frames(root / track.metadata.location), ((2, 3, 0), [(1, "机内 TXXX 歌词")], []))
            self.assertEqual(tr.scan_device_lyrics(dev).merged_updates, {})

    def test_clearing_mp3_lyrics_also_clears_a_txxx_copy(self):
        with TemporaryDirectory() as tmp:
            path = _tagged_mp3(Path(tmp) / "a.mp3", TXXX(encoding=1, desc="Lyrics", text=["旧歌词"]), version=4)
            self.assertTrue(lyr.write_embedded_lyrics(path, ""))
            self.assertEqual(lyr.read_embedded_lyrics(path), "")
            self.assertEqual(_lyrics_frames(path), ((2, 3, 0), [], []))

    def test_in_place_edit_batch_organize_and_crash_rollback_recovery(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "classic"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")

            # Seed 3 tracks with various legacy lyrics problems:
            # T1: M4A with timestamped lyrics (lyrics_mode="keep")
            # T2: MP3 with ID3v2.4 UTF-8 USLT and lyrics_flag=0 (written directly onto iPod like an old sync tool)
            # T3: M4A with clean embedded lyrics but lyrics_flag=0 (missing flag!)
            m4a1 = site / "t1.m4a"
            shutil.copyfile(FIXTURES / "aac.m4a", m4a1)
            (site / "t1.lrc").write_text("[00:05.00]带时间戳歌词\n[00:10.00]第二句\n", encoding="utf8")
            mp3_2 = site / "t2.mp3"
            shutil.copyfile(FIXTURES / "tone.mp3", mp3_2)
            m4a3 = site / "t3.m4a"
            shutil.copyfile(FIXTURES / "lossless.m4a", m4a3)

            tr.transfer(dev, [m4a1], backups, lyrics_mode="keep")
            dev = Device.open(root)
            tr.transfer(dev, [mp3_2, m4a3], backups, lyrics_mode="none")
            dev = Device.open(root)
            t1, t2, t3 = dev.library.snapshot.tracks

            # Inject legacy ID3v2.4 USLT into T2 and clean ©lyr into T3 behind iTunesDB's back (simulating old tool).
            p2 = root / t2.metadata.location
            m2 = MP3(p2)
            if m2.tags is None:
                m2.add_tags()
            m2.tags.add(USLT(encoding=3, lang="eng", desc="", text="老工具写入的ID3v24歌词"))
            m2.save(v2_version=4)
            p3 = root / t3.metadata.location
            m3 = MP4(p3)
            m3["©lyr"] = ["老工具写入但漏置标志的歌词"]
            m3.save()

            scan = tr.scan_device_lyrics(dev)
            self.assertEqual(scan.scanned_tracks, 3)
            self.assertEqual(scan.timestamp_updates, {t1.track_id: "带时间戳歌词\n第二句"})
            self.assertEqual(scan.v23_upgrades, {t2.track_id: "老工具写入的ID3v24歌词"})
            self.assertEqual(scan.flag_fixes, {t3.track_id: "老工具写入但漏置标志的歌词"})

            _, rew, flg, _ = tr.organize_device_lyrics(dev, backups)
            self.assertEqual((rew, flg), (2, 1))
            dev2 = Device.open(root)
            nt1, nt2, nt3 = dev2.library.snapshot.tracks
            self.assertTrue(all(t.metadata.has_lyrics for t in (nt1, nt2, nt3)))
            self.assertEqual(lyr.read_embedded_lyrics(root / nt1.metadata.location), "带时间戳歌词\n第二句")
            self.assertEqual(lyr.read_embedded_lyrics(root / nt2.metadata.location), "老工具写入的ID3v24歌词")
            self.assertFalse(lyr.mp3_needs_v23_lyrics(root / nt2.metadata.location))
            self.assertEqual(lyr.read_embedded_lyrics(root / nt3.metadata.location), "老工具写入但漏置标志的歌词")
            # Re-scanning finds nothing left to fix.
            self.assertEqual(tr.scan_device_lyrics(dev2).merged_updates, {})

            # Crash recovery test for LYRICS_STAGE (pre-commit rollback restores original audio bytes).
            live1 = root / nt1.metadata.location
            orig_bytes = live1.read_bytes()
            orig_sha = fingerprint(live1)
            stage_dir = root / tr.LYRICS_STAGE
            stage_dir.mkdir()
            (stage_dir / "old-1.m4a").write_bytes(orig_bytes)
            # A valid pre-commit rollback has the known new audio in place. Unknown bytes
            # may instead be a user's later edit and must not be overwritten.
            lyr.write_embedded_lyrics(live1, "中断前的新歌词")
            plan = {
                "version": 1,
                "before": dev2.version,
                "after": dev2.version,  # identical-DB-hash case without committed.ok -> must roll back!
                "db": DB,
                "files": [[nt1.metadata.location, len(orig_bytes), orig_sha, live1.stat().st_size,
                           fingerprint(live1), "old-1.m4a"]],
            }
            (stage_dir / "plan.json").write_text(json.dumps(plan), encoding="utf8")
            self.assertTrue(tr.has_pending_recovery(root))
            tr.recover_interrupted(dev2, backups)
            self.assertFalse(stage_dir.exists())
            self.assertEqual(live1.read_bytes(), orig_bytes)

            # Unknown stray file inside LYRICS_STAGE is rejected safely.
            stage_dir.mkdir()
            (stage_dir / "stray.tmp").write_bytes(b"unknown")
            with self.assertRaisesRegex(ValueError, "无法识别的文件"):
                tr.recover_interrupted(Device.open(root), backups)
            (stage_dir / "stray.tmp").unlink()
            stage_dir.rmdir()

    def test_interrupted_lyrics_update_on_a_nano_restores_its_companion_databases(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "nano5"
            backups = site / "backups"
            tr.transfer(make_cdb_device(root, "MC027", WriteChecksum.HASH72), [FIXTURES / "tone.mp3"], backups,
                        lyrics_mode="none")
            dev = Device.open(root)
            track = dev.library.snapshot.tracks[0]
            audio = root / track.metadata.location
            audio_before = audio.read_bytes()

            def companions():
                return {name: (root / SQLITE_DIR / name).read_bytes() for name in SQLITE_NAMES}

            def abort_before_commit(message):
                if message == "提交曲库…":
                    raise SystemExit()

            before = companions()
            with self.assertRaises(SystemExit):
                tr.update_device_lyrics(dev, {track.track_id: "第一句\n第二句"}, backups, report=abort_before_commit)
            self.assertNotEqual(companions(), before)

            # The restore used to be staged in the music stage folder, which a lyrics update never creates.
            tr.recover_interrupted(dev, backups)
            self.assertFalse((root / tr.LYRICS_STAGE).exists())
            self.assertEqual(companions(), before)
            self.assertEqual(audio.read_bytes(), audio_before)

    def test_ui_lyrics_dialog_import_preview_settings_and_organize(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "classic"
            backups = site / "backups"
            settings = site / "settings.json"
            dev = mock_device(root, model="MC293")

            m4a = site / "demo.m4a"
            shutil.copyfile(FIXTURES / "aac.m4a", m4a)
            (site / "demo.lrc").write_text("[ti:测试]\n[00:01.00]作词：甲\n[00:08.00]正文歌词\n", encoding="utf8")
            tr.transfer(dev, [m4a], backups, lyrics_mode="keep")

            window = _make_window(self)
            ui = app.App(window, settings=settings)
            with patch.object(app, "BACKUPS", backups):
                ui.load(root)
                _settle(self, window, ui)

                # 1) Persisting lyrics_mode setting.
                ui.set_lyrics_mode("keep")
                self.assertEqual(json.loads(settings.read_text(encoding="utf8"))["lyrics_mode"], "keep")
                ui.set_lyrics_mode("clean")
                self.assertEqual(json.loads(settings.read_text(encoding="utf8"))["lyrics_mode"], "clean")

                # 2) ImportDialog displays .lrc status & supports opening lyrics editor.
                songs, errs = scan_inputs([m4a], {}, lambda _: None, lambda: False)
                self.assertEqual(errs, [])
                dlg = ImportDialog(window, on_close=lambda _: None, initial=songs, lyrics_mode="clean")
                window.update_idletasks()
                self.assertIn("demo.lrc", dlg.lyrics_label["text"])
                self.assertIn("自动清理时间戳", dlg.lyrics_label["text"])
                dlg.destroy()

                # 3) Standalone lyrics editor cleans timestamps live and saves.
                saved_val = []
                ldlg = dialogs.open_lyrics_dialog(
                    window, ui.px, title="测试曲", initial_text="[00:02.00]作词：甲\n[00:05.00]歌词行",
                    source_label="demo.lrc", on_save=saved_val.append,
                )
                window.update_idletasks()
                # Trigger clean + save buttons via widget tree.
                buttons = []
                def walk(w):
                    for c in w.winfo_children():
                        if isinstance(c, app.ttk.Button):
                            buttons.append(c)
                        walk(c)
                walk(ldlg)
                next(b for b in buttons if b["text"] == "精简清理时间戳").invoke()
                next(b for b in buttons if b["text"] == "保存歌词").invoke()
                window.update_idletasks()
                self.assertEqual(saved_val, ["作词：甲\n歌词行"])

                # 4) App.organize_lyrics() scans, confirms, cleans on-device lyrics, and reloads.
                with patch.object(app.messagebox, "askyesno", return_value=True) as ask:
                    ui.organize_lyrics()
                    _settle(self, window, ui)
                    ask.assert_called_once()
                    self.assertIn("1 首带有 LRC 时间戳", ask.call_args.args[1])
                self.assertIn("已精简/更新 1 首音频歌词", ui.status.get())
                t = Device.open(root).library.snapshot.tracks[0]
                self.assertEqual(lyr.read_embedded_lyrics(root / t.metadata.location), "作词：甲\n正文歌词")


if __name__ == "__main__":
    unittest.main()
