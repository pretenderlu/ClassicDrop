import gc
import json
import shutil
import sys
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_classicdrop import FIXTURES, ROOT, mock_device
from test_formats_playlists import write_wave

sys.path.insert(0, str(ROOT))
import app
import duplicates as dup
from library import Device, MUSIC, playlist_edit
from music_import import scan_inputs
from transfer import transfer, transfer_with_duplicates


class DuplicateDetectionAndTransferTests(unittest.TestCase):
    def test_find_duplicates_detects_exact_same_album_and_different_album_without_false_positives(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")

            # Seed two tracks on the iPod: an MP3 and an AAC track.
            mp3_src = site / "qingtian.mp3"
            shutil.copyfile(FIXTURES / "tone.mp3", mp3_src)
            aac_src = site / "other.m4a"
            shutil.copyfile(FIXTURES / "aac.m4a", aac_src)
            transfer(dev, [mp3_src, aac_src], backups, new_playlist_name="常听")
            dev = Device.open(root)
            snap = dev.library.snapshot
            t0 = replace(snap.tracks[0], title="晴天", artist="周杰伦", album="叶惠美", rating=80, play_count=5)
            t1 = replace(snap.tracks[1], title="夜曲", artist="周杰伦", album="十一月的萧邦")
            transfer(dev, [], backups, desired=replace(snap, tracks=(t0, t1)))
            dev = Device.open(root)

            # Build incoming reviewed batch:
            # 1) Exact byte-identical MP3 (even with different filename)
            # 2) Lossless WAV/ALAC version of same song ("晴天" / "周杰伦" / "叶惠美") -> same_album
            # 3) Different album version of "夜曲" ("精选集") -> same_artist
            # 4) Different artist covering "晴天" -> NOT a duplicate
            # 5) Podcast with title "晴天" -> NOT a duplicate (different media category)
            exact_copy = site / "copy_raw.mp3"
            shutil.copyfile(mp3_src, exact_copy)
            hi_res = site / "qingtian_hires.wav"
            write_wave(hi_res)
            diff_alb = site / "yequ_best.wav"
            write_wave(diff_alb, channels=1)
            cover_song = site / "qingtian_cover.wav"
            write_wave(cover_song)
            pod_src = site / "qingtian_pod.m4a"
            shutil.copyfile(FIXTURES / "lossless.m4a", pod_src)

            songs, errs = scan_inputs([exact_copy, hi_res, diff_alb, cover_song, pod_src], {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            s_exact = songs[0]
            s_same_alb = replace(songs[1], title=" 晴天 ", artist="周杰伦", album="叶惠美")
            s_diff_alb = replace(songs[2], title="夜曲", artist="周杰伦", album="精选集")
            s_other_art = replace(songs[3], title="晴天", artist="翻唱歌手", album="翻唱集")
            s_pod = replace(songs[4], title="晴天", artist="周杰伦", album="播客节目", media_kind="podcast")
            reviewed = {s.key: s for s in (s_exact, s_same_alb, s_diff_alb, s_other_art, s_pod)}

            matches = dup.find_duplicates(dev, reviewed)
            by_key = {m.song_key: m for m in matches}
            self.assertEqual(set(by_key), {s_exact.key, s_same_alb.key, s_diff_alb.key})
            self.assertEqual(by_key[s_exact.key].reason, "exact")
            self.assertEqual(by_key[s_exact.key].existing_playlists, ("常听",))
            self.assertEqual(by_key[s_exact.key].existing_rating, 80)
            self.assertEqual(by_key[s_same_alb.key].reason, "same_album")
            self.assertEqual(by_key[s_diff_alb.key].reason, "same_artist")
            self.assertIn("MP3", dup.format_track_spec(by_key[s_same_alb.key].existing))
            self.assertIn("ALAC", dup.format_song_spec(s_same_alb))

    def test_transfer_with_duplicates_skip_keep_both_and_replace_preserves_playlist_and_rating(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")

            # Seed 3 tracks in playlist "通勤": [A, B(MP3), C]
            f_a = site / "a.m4a"
            f_b = site / "b.mp3"
            f_c = site / "c.m4a"
            shutil.copyfile(FIXTURES / "aac.m4a", f_a)
            shutil.copyfile(FIXTURES / "tone.mp3", f_b)
            shutil.copyfile(FIXTURES / "lossless.m4a", f_c)
            transfer(dev, [f_a, f_b, f_c], backups, new_playlist_name="通勤")
            dev = Device.open(root)
            snap = dev.library.snapshot
            t_a, t_b, t_c = snap.tracks
            desired = replace(snap, tracks=(
                replace(t_a, title="曲目A", artist="歌手A", album="专辑A"),
                replace(t_b, title="晴天", artist="周杰伦", album="叶惠美", rating=100, play_count=9),
                replace(t_c, title="曲目C", artist="歌手C", album="专辑C"),
            ))
            transfer(dev, [], backups, desired=desired)
            dev = Device.open(root)
            old_b = dev.library.snapshot.tracks[1]
            old_b_path = root / old_b.metadata.location
            self.assertTrue(old_b_path.is_file())

            # Incoming batch:
            # 1) Exact copy of f_a -> action="keep_both" (forces a 2nd copy even though bytes are identical!)
            # 2) Lossless WAV upgrade of "晴天" -> action="replace" (replaces old MP3, keeps position #1 in "通勤" + rating 100 + play_count 9!)
            # 3) Exact copy of f_c -> action="skip" (skipped, but still added to new playlist "本次新单")
            dup_a = site / "a_dup.m4a"
            shutil.copyfile(f_a, dup_a)
            new_b = site / "qingtian_alac.wav"
            write_wave(new_b)
            dup_c = site / "c_dup.m4a"
            shutil.copyfile(f_c, dup_c)

            songs, errs = scan_inputs([dup_a, new_b, dup_c], {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            s_a = replace(songs[0], title="曲目A", artist="歌手A", album="专辑A")
            s_b = replace(songs[1], title="晴天", artist="周杰伦", album="叶惠美", mode="alac")
            s_c = replace(songs[2], title="曲目C", artist="歌手C", album="专辑C")
            reviewed = {s.key: s for s in (s_a, s_b, s_c)}
            matches = dup.find_duplicates(dev, reviewed)
            self.assertEqual(len(matches), 3)
            match_existing = {m.song_key: m.existing.track_id for m in matches}
            decisions = {s_a.key: "keep_both", s_b.key: "replace", s_c.key: "skip"}

            added, skipped, replaced, backup = transfer_with_duplicates(
                dev, reviewed, backups,
                decisions=decisions, match_existing=match_existing,
                new_playlist_name="本次新单",
            )
            self.assertEqual((added, skipped, replaced), (1, 1, 1))
            self.assertIsNotNone(backup)

            after = Device.open(root).library.snapshot
            # 3 original - 1 replaced + 1 replacement + 1 keep_both = 4 tracks!
            self.assertEqual(len(after.tracks), 4)
            # Old MP3 file was freed from disk!
            self.assertFalse(old_b_path.exists())
            # Replacement track is ALAC, kept ★★★★★ (100) and play_count 9!
            rep_tracks = [t for t in after.tracks if t.title == "晴天"]
            self.assertEqual(len(rep_tracks), 1)
            rep_b = rep_tracks[0]
            self.assertIn("Lossless", rep_b.metadata.file_format)
            self.assertEqual(rep_b.rating, 100)
            self.assertEqual(rep_b.play_count, 9)
            # Playlist "通勤" preserved exact order: [曲目A, 晴天(new ALAC), 曲目C]!
            pl_commute = next(p for p in after.playlists if p.name == "通勤")
            self.assertEqual(pl_commute.track_ids, (t_a.track_id, rep_b.track_id, t_c.track_id))
            # New playlist "本次新单" includes keep_both copy + replacement + skipped existing t_c!
            pl_new = next(p for p in after.playlists if p.name == "本次新单")
            self.assertEqual(len(pl_new.track_ids), 3)
            self.assertIn(rep_b.track_id, pl_new.track_ids)
            self.assertIn(t_c.track_id, pl_new.track_ids)
            # keep_both resulted in 2 distinct "曲目A" tracks.
            self.assertEqual(sum(1 for t in after.tracks if t.title == "曲目A"), 2)

    def test_replace_preserves_duplicate_playlist_occurrences_and_resumes_interrupted_phases(self):
        """F-02 & F-03: Replace preserves [A, old, B, old] -> [A, new, B, new] and resumes across all 3 phase boundaries."""
        from library import playlist_entries
        import transfer as tf

        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")

            fa = site / "a.m4a"
            fold = site / "old.mp3"
            fb = site / "b.m4a"
            shutil.copyfile(FIXTURES / "aac.m4a", fa)
            shutil.copyfile(FIXTURES / "tone.mp3", fold)
            shutil.copyfile(FIXTURES / "lossless.m4a", fb)
            transfer(dev, [fa, fold, fb], backups, new_playlist_name="重复序")
            dev = Device.open(root)
            snap = dev.library.snapshot
            ta, told, tb = snap.tracks
            # Build legal playlist [A, old, B, old] where old appears TWICE!
            pl0 = snap.playlists[0]
            dup_pl = replace(pl0, entries=playlist_entries((ta.track_id, told.track_id, tb.track_id, told.track_id)))
            desired = replace(snap, tracks=(
                replace(ta, title="甲", artist="歌手A", album="专A"),
                replace(told, title="重播曲", artist="周杰伦", album="叶惠美", rating=80, play_count=12),
                replace(tb, title="乙", artist="歌手B", album="专B"),
            ), playlists=(dup_pl,))
            transfer(dev, [], backups, desired=desired)
            dev = Device.open(root)
            self.assertEqual(dev.library.snapshot.playlists[0].track_ids,
                             (ta.track_id, told.track_id, tb.track_id, told.track_id))

            # F-02: Replace "重播曲" while ALSO targeting playlist "重复序" -> must yield [A, new, B, new]!
            fnew = site / "new_alac.wav"
            write_wave(fnew)
            songs, errs = scan_inputs([fnew], {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            snew = replace(songs[0], title="重播曲", artist="周杰伦", album="叶惠美", mode="alac")
            reviewed = {snew.key: snew}
            matches = dup.find_duplicates(dev, reviewed)
            self.assertEqual(len(matches), 1)
            transfer_with_duplicates(
                dev, reviewed, backups,
                decisions={snew.key: "replace"},
                match_existing={snew.key: matches[0].existing.track_id},
                playlist_id=pl0.playlist_id,
            )
            after1 = Device.open(root).library.snapshot
            tnew = next(t for t in after1.tracks if t.title == "重播曲")
            self.assertEqual(len(after1.tracks), 3)
            self.assertEqual((tnew.rating, tnew.play_count), (80, 12))
            self.assertEqual(after1.playlists[0].track_ids,
                             (ta.track_id, tnew.track_id, tb.track_id, tnew.track_id))
            self.assertFalse(tf.has_pending_recovery(root))

            # F-03 Boundary 1: Interrupt right after Phase 1 (before Phase 2 migration runs), then recover_interrupted().
            dev = Device.open(root)
            fnew2 = site / "new_alac_2.wav"
            write_wave(fnew2, channels=1)
            songs2, _ = scan_inputs([fnew2], {}, lambda _: None, lambda: False)
            snew2 = replace(songs2[0], title="重播曲", artist="周杰伦", album="叶惠美", mode="alac")
            matches2 = dup.find_duplicates(dev, {snew2.key: snew2})
            with patch.object(tf, "_settle_replace_journal", side_effect=OSError("simulated USB drop after Phase 1")):
                with self.assertRaisesRegex(OSError, "恢复中断操作"):
                    transfer_with_duplicates(
                        dev, {snew2.key: snew2}, backups,
                        decisions={snew2.key: "replace"},
                        match_existing={snew2.key: matches2[0].existing.track_id},
                    )
            self.assertTrue(tf.has_pending_recovery(root))
            self.assertEqual(len(Device.open(root).library.snapshot.tracks), 4)  # both old & new present before recovery
            tf.recover_interrupted(Device.open(root), backups)
            self.assertFalse(tf.has_pending_recovery(root))
            after2 = Device.open(root).library.snapshot
            self.assertEqual(len(after2.tracks), 3)
            tnew2 = next(t for t in after2.tracks if t.title == "重播曲")
            self.assertNotEqual(tnew2.track_id, tnew.track_id)
            self.assertEqual((tnew2.rating, tnew2.play_count), (80, 12))
            self.assertEqual(after2.playlists[0].track_ids,
                             (ta.track_id, tnew2.track_id, tb.track_id, tnew2.track_id))

            # F-03 Boundary 2: Interrupt right after Phase 2 migration (before Phase 3 deletes old track), then recover.
            dev = Device.open(root)
            fnew3 = site / "new_alac_3.wav"
            write_wave(fnew3)
            songs3, _ = scan_inputs([fnew3], {}, lambda _: None, lambda: False)
            snew3 = replace(songs3[0], title="重播曲", artist="周杰伦", album="叶惠美", mode="alac")
            matches3 = dup.find_duplicates(dev, {snew3.key: snew3})
            real_transfer = tf.transfer
            def crash_on_delete(*args, **kwargs):
                if kwargs.get("remove_ids"):
                    raise OSError("simulated USB drop before Phase 3 delete")
                return real_transfer(*args, **kwargs)
            with patch.object(tf, "transfer", side_effect=crash_on_delete):
                with self.assertRaisesRegex(OSError, "恢复中断操作"):
                    transfer_with_duplicates(
                        dev, {snew3.key: snew3}, backups,
                        decisions={snew3.key: "replace"},
                        match_existing={snew3.key: matches3[0].existing.track_id},
                    )
            self.assertTrue((root / tf.REPLACE_JOURNAL).is_file())
            self.assertTrue(json.loads((root / tf.REPLACE_JOURNAL).read_text(encoding="utf8"))["migrated"])
            tf.recover_interrupted(Device.open(root), backups)
            self.assertFalse(tf.has_pending_recovery(root))
            after3 = Device.open(root).library.snapshot
            self.assertEqual(len(after3.tracks), 3)
            tnew3 = next(t for t in after3.tracks if t.title == "重播曲")
            self.assertEqual((tnew3.rating, tnew3.play_count), (80, 12))
            self.assertEqual(after3.playlists[0].track_ids,
                             (ta.track_id, tnew3.track_id, tb.track_id, tnew3.track_id))


class DuplicateResolutionUITests(unittest.TestCase):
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

    def wait_until(self, window, predicate, timeout=12.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            window.update()
            val = predicate()
            if val:
                return val
            time.sleep(0.015)
        self.fail("Timed out waiting for UI condition")

    def test_dialog_interactive_choice_cancel_and_remembered_default_policy(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            settings = site / "settings.json"
            dev = mock_device(root, model="MC293")

            base_mp3 = site / "song1.mp3"
            shutil.copyfile(FIXTURES / "tone.mp3", base_mp3)
            transfer(dev, [base_mp3], backups, new_playlist_name="最爱")
            dev = Device.open(root)
            snap = dev.library.snapshot
            transfer(dev, [], backups, desired=replace(
                snap, tracks=(replace(snap.tracks[0], title="稻香", artist="周杰伦", album="魔杰座", rating=80),)
            ))
            dev = Device.open(root)

            window = self.make_window()
            ui = app.App(window, settings=settings)
            window.geometry("960x620+28000+28000")
            ui.device = dev
            ui.render()
            window.update()

            # Prepare duplicate WAV upgrade of "稻香" + 1 brand-new track "新歌".
            dup_wav = site / "daoxiang.wav"
            write_wave(dup_wav)
            fresh_m4a = site / "fresh.m4a"
            shutil.copyfile(FIXTURES / "aac.m4a", fresh_m4a)
            songs, errs = scan_inputs([dup_wav, fresh_m4a], {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            s_dup = replace(songs[0], title="稻香", artist="周杰伦", album="魔杰座", mode="alac")
            s_fresh = replace(songs[1], title="新歌", artist="新人", album="新专")
            ui.pending = {s_dup.key: s_dup, s_fresh.key: s_fresh}
            ui.view = "queue"
            ui.render()

            with patch.object(app, "BACKUPS", backups), \
                 patch.object(app.messagebox, "showerror") as show_err:
                # 1. Trigger send -> DuplicateResolutionDialog pops up; clicking Cancel aborts cleanly.
                ui.send()
                ddlg = self.wait_until(window, lambda: next(
                    (w for w in window.winfo_children() if isinstance(w, dup.DuplicateResolutionDialog)), None))
                self.assertEqual(len(ddlg.matches), 1)
                self.assertEqual(ddlg.matches[0].reason, "same_album")
                ddlg.cancel()
                self.wait_until(window, lambda: not ddlg.winfo_exists())
                self.assertEqual(len(ui.pending), 2)
                self.assertIn("已取消", ui.status.get())

                # 2. Trigger send again -> choose "全部替换" and confirm!
                ui.send()
                ddlg = self.wait_until(window, lambda: next(
                    (w for w in window.winfo_children() if isinstance(w, dup.DuplicateResolutionDialog)), None))
                ddlg.btn_all_replace.invoke()
                self.assertEqual(ddlg.current_decisions(), {s_dup.key: "replace"})
                ddlg.confirm_button.invoke()
                self.wait_until(window, lambda: not ddlg.winfo_exists())
                self.wait_until(window, lambda: not ui.busy and not ui.pending)
                show_err.assert_not_called()

                after = ui.device.library.snapshot
                self.assertEqual(len(after.tracks), 2)
                dx = next(t for t in after.tracks if t.title == "稻香")
                self.assertIn("Lossless", dx.metadata.file_format)
                self.assertEqual(dx.rating, 80)
                self.assertEqual(after.playlists[0].track_ids, (dx.track_id,))
                self.assertIn("替换 1 首", ui.status.get())

                # 3. Re-send "新歌" -> choose "全部跳过" + check "记住此选择作为默认策略" -> persists & skips silently next time.
                ui.pending = {s_fresh.key: s_fresh}
                ui.send()
                ddlg = self.wait_until(window, lambda: next(
                    (w for w in window.winfo_children() if isinstance(w, dup.DuplicateResolutionDialog)), None))
                ddlg.btn_all_skip.invoke()
                ddlg.remember_var.set(True)
                ddlg.confirm_button.invoke()
                self.wait_until(window, lambda: not ddlg.winfo_exists())
                self.wait_until(window, lambda: not ui.busy and not ui.pending)
                self.assertEqual(ui.duplicate_mode, "skip")
                self.assertEqual(json.loads(settings.read_text(encoding="utf-8"))["duplicate_mode"], "skip")
                self.assertIn("已跳过 1 首重复歌曲", ui.status.get())

                # 4. Because duplicate_mode is now "skip", sending s_fresh again skips automatically with NO dialog!
                ui.pending = {s_fresh.key: s_fresh}
                ui.send()
                self.wait_until(window, lambda: not ui.busy and not ui.pending)
                self.assertFalse(any(isinstance(w, dup.DuplicateResolutionDialog) for w in window.winfo_children()))
                self.assertEqual(len(ui.device.library.snapshot.tracks), 2)

                # 5. Tools menu can switch duplicate_mode to "keep_both" and persist it.
                with patch.object(app.tk.Menu, "tk_popup", autospec=True):
                    ui.set_duplicate_mode("keep_both")
                self.assertEqual(json.loads(settings.read_text(encoding="utf-8"))["duplicate_mode"], "keep_both")
                ui.pending = {s_fresh.key: s_fresh}
                ui.send()
                self.wait_until(window, lambda: not ui.busy and not ui.pending)
                self.assertEqual(len(ui.device.library.snapshot.tracks), 3)
                show_err.assert_not_called()

    def test_dialog_checkbox_multi_select_invert_and_batch_apply(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            backups = site / "backups"
            dev = mock_device(root, model="MC293")

            files = []
            for idx, (src, name) in enumerate(((FIXTURES / "tone.mp3", "s1.mp3"),
                                               (FIXTURES / "aac.m4a", "s2.m4a"),
                                               (FIXTURES / "lossless.m4a", "s3.m4a"))):
                dst = site / name
                shutil.copyfile(src, dst)
                files.append(dst)
            transfer(dev, files, backups)
            dev = Device.open(root)
            songs, errs = scan_inputs(files, {}, lambda _: None, lambda: False)
            self.assertEqual(errs, [])
            matches = dup.find_duplicates(dev, {s.key: s for s in songs})
            self.assertEqual(len(matches), 3)

            window = self.make_window()
            window.geometry("800x600+28000+28000")
            window.update()

            captured = []
            ddlg = dup.DuplicateResolutionDialog(window, matches=matches, on_close=captured.append)
            try:
                ddlg.update_idletasks()
                ddlg.update()
                k0, k1, k2 = (m.song_key for m in matches)
                self.assertEqual(ddlg.checked_var.get(), "已选 3 / 3 项")
                self.assertLessEqual(ddlg.btn_all_keep.winfo_rootx() + ddlg.btn_all_keep.winfo_width(),
                                     ddlg.winfo_rootx() + ddlg.winfo_width())

                # Uncheck all -> batch buttons disable.
                ddlg.btn_clear_all.invoke()
                self.assertEqual(ddlg.checked_var.get(), "已选 0 / 3 项")
                self.assertEqual(str(ddlg.btn_all_replace["state"]), "disabled")

                # Check rows 0 and 2 -> set checked rows to replace; row 1 stays skip.
                ddlg.row_checks[k0].set(True)
                ddlg.row_checks[k2].set(True)
                ddlg._refresh_summary()
                self.assertEqual(ddlg.checked_var.get(), "已选 2 / 3 项")
                ddlg.btn_all_replace.invoke()
                self.assertEqual(ddlg.current_decisions(), {k0: "replace", k1: "skip", k2: "replace"})
                self.assertEqual(str(ddlg.remember_check["state"]), "disabled")

                # Invert selection -> only row 1 checked -> set to keep_both.
                ddlg.btn_invert.invoke()
                self.assertEqual(ddlg.checked_var.get(), "已选 1 / 3 项")
                ddlg.btn_all_keep.invoke()
                self.assertEqual(ddlg.current_decisions(), {k0: "replace", k1: "keep_both", k2: "replace"})

                ddlg.confirm_button.invoke()
                self.wait_until(window, lambda: not ddlg.winfo_exists())
            finally:
                if ddlg.winfo_exists():
                    ddlg.cancel()

            self.assertEqual(captured, [({k0: "replace", k1: "keep_both", k2: "replace"}, None)])


if __name__ == "__main__":
    unittest.main()
