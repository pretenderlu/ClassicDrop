import errno
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_classicdrop import ROOT, mock_device
from test_formats_playlists import write_wave

sys.path.insert(0, str(ROOT))
from library import Device
from music_import import scan_inputs
from progress import Cancelled
import space
import transfer as tr


def songs_in(site, count):
    paths = []
    for index in range(count):
        path = site / f"song{index}.wav"
        write_wave(path, rate=44100 if index % 2 else 48000)
        paths.append(path)
    songs, errors = scan_inputs(paths, {}, lambda _: None, lambda: False)
    assert not errors, errors
    songs = [replace(song, title=f"歌 {index}", artist="歌手", album="专辑", mode="alac")
             for index, song in enumerate(sorted(songs, key=lambda s: s.path.name))]
    return {song.key: song for song in songs}


class Estimates(unittest.TestCase):
    def test_sizes_follow_what_each_item_becomes(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            song = next(iter(songs_in(site, 1).values()))
            source = song.path.stat().st_size
            kept = space.item_size(song, "copy", staged=False)
            self.assertEqual((kept.device, kept.temp), (source, 0))
            retagged = space.item_size(song, "copy", staged=True)
            self.assertEqual(retagged.device, retagged.temp)
            self.assertGreater(retagged.temp, source)
            seconds = 4097 / 48000
            aac = space.item_size(song, "aac", staged=True)
            self.assertAlmostEqual(aac.device - space.TAG_ROOM, seconds * space.AAC_STEREO * 1.05, delta=2)
            alac = space.item_size(song, "alac", staged=True)
            self.assertLessEqual(alac.device - space.TAG_ROOM, source * 1.15)

    def test_batches_fit_the_temp_folder_and_a_size_limit(self):
        sizes = [space.ItemSize(100 * space.MB, 100 * space.MB)] * 10
        with patch.object(space, "free_space", return_value=10**15):
            free = space.TEMP_RESERVE + 500 * space.MB
            plan = space.plan(sizes, device_root=".", temp_free=free)
            self.assertEqual(plan.batches, ((0, 1, 2, 3), (4, 5, 6, 7), (8, 9)))
            self.assertEqual(space.plan(sizes, device_root=".", temp_free=10**15).batches, (tuple(range(10)),))
            self.assertEqual(space.plan(sizes, device_root=".", temp_free=10**15, max_items=4).batches,
                             ((0, 1, 2, 3), (4, 5, 6, 7), (8, 9)))
            copies = [space.ItemSize(100 * space.MB, 0)] * 3
            self.assertEqual(space.plan(copies, device_root=".", temp_free=0).batches, ((0, 1, 2),))

    def test_not_enough_room_names_the_disk_and_the_shortfall(self):
        sizes = [space.ItemSize(2 * space.GB, 0)] * 3
        with patch.object(space, "free_space", return_value=1 * space.GB):
            with self.assertRaises(space.NoSpaceError) as raised:
                space.plan(sizes, device_root=".", temp_free=10**15)
        text = str(raised.exception)
        self.assertIn("iPod", text)
        self.assertIn("还差约", text)
        self.assertIn("没有写入任何歌曲", text)
        big = [space.ItemSize(10, 3 * space.GB)]
        with patch.object(space, "free_space", side_effect=lambda path: 10**15 if path == "." else 1 * space.GB):
            with self.assertRaises(space.NoSpaceError) as raised:
                space.plan(big, device_root=".", temp_free=1 * space.GB)
        self.assertIn("电脑临时文件夹", str(raised.exception))
        self.assertIn("设置 → 传输 → 临时文件夹", str(raised.exception))


class TempFolder(unittest.TestCase):
    def tearDown(self):
        space.apply_temp_folder("")

    def test_temp_folder_can_be_moved_but_not_onto_the_ipod(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            ipod = site / "ipod"
            (ipod / "inner").mkdir(parents=True)
            elsewhere = site / "staging"
            elsewhere.mkdir()
            self.assertEqual(space.apply_temp_folder(str(elsewhere)), elsewhere)
            self.assertEqual(Path(tempfile.gettempdir()), elsewhere)
            with tempfile.TemporaryFile() as stream:
                self.assertTrue(Path(stream.name).parent == elsewhere if isinstance(stream.name, str) else True)
            with self.assertRaises(ValueError) as raised:
                space.check_temp_folder(ipod / "inner", forbidden=[ipod])
            self.assertIn("iPod", str(raised.exception))
            with self.assertRaises(ValueError):
                space.check_temp_folder(site / "missing")
            space.apply_temp_folder("")
            self.assertNotEqual(Path(tempfile.gettempdir()), elsewhere)


class BatchedSend(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.site = Path(self.tmp.name).resolve()
        self.root = self.site / "ipod"
        self.backups = self.site / "backups"
        self.device = mock_device(self.root, model="MC293")
        self.reviewed = songs_in(self.site, 5)
        self.keys = list(self.reviewed)

    def tearDown(self):
        self.tmp.cleanup()

    def send(self, **options):
        lines = []
        with patch.object(tr, "send_batches", return_value=((0, 1), (2, 3), (4,))):
            result = tr.transfer_with_duplicates(self.device, self.reviewed, self.backups, lines.append, **options)
        return result, lines

    def test_a_large_send_goes_in_batch_by_batch_into_one_new_playlist(self):
        before = self.device.version
        (added, skipped, replaced, backup), lines = self.send(new_playlist_name="大批量")
        self.assertEqual((added, skipped, replaced), (5, 0, 0))
        after = Device.open(self.root).library.snapshot
        self.assertEqual([t.title for t in after.tracks], [f"歌 {i}" for i in range(5)])
        playlists = [p for p in after.playlists if p.name == "大批量"]
        self.assertEqual(len(playlists), 1)
        by_id = {t.track_id: t.title for t in after.tracks}
        self.assertEqual([by_id[i] for i in playlists[0].track_ids], [f"歌 {i}" for i in range(5)])
        self.assertEqual(backup.parent.name, before[:20])  # the library as it was before the whole send
        self.assertTrue(backup.is_file())
        self.assertTrue(any(line.startswith("第 3/3 批 · ") for line in lines))
        self.assertTrue(any(getattr(line, "cancellable", False) and line.startswith("第 2/3 批") for line in lines))
        self.assertFalse(any(getattr(line, "cancellable", False) and line.startswith("第 1/3 批") for line in lines))

    def test_cancelling_a_later_batch_keeps_the_batches_already_on_the_ipod(self):
        lines = []
        stop = lambda: any(line.startswith("第 2/3 批") for line in lines)
        with patch.object(tr, "send_batches", return_value=((0, 1), (2, 3), (4,))):
            with self.assertRaises(tr.PartialTransfer) as raised:
                tr.transfer_with_duplicates(self.device, self.reviewed, self.backups, lines.append, cancelled=stop)
        partial = raised.exception
        self.assertTrue(partial.cancelled)
        self.assertEqual((partial.added, partial.done_parts, partial.parts), (2, 1, 3))
        self.assertEqual(partial.done_keys, tuple(self.keys[:2]))
        self.assertEqual(len(Device.open(self.root).library.snapshot.tracks), 2)

    def test_a_failure_in_a_later_batch_says_what_went_in(self):
        real = tr.transfer
        calls = []

        def failing(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise OSError("U 盘被拔出")
            return real(*args, **kwargs)

        with patch.object(tr, "transfer", side_effect=failing), \
                patch.object(tr, "send_batches", return_value=((0, 1), (2, 3), (4,))):
            with self.assertRaises(tr.PartialTransfer) as raised:
                tr.transfer_with_duplicates(self.device, self.reviewed, self.backups)
        partial = raised.exception
        self.assertFalse(partial.cancelled)
        self.assertIn("U 盘被拔出", str(partial.cause))
        self.assertEqual(partial.done_keys, tuple(self.keys[:2]))

    def test_a_failure_in_the_first_batch_raises_as_it_is(self):
        with patch.object(tr, "send_batches", return_value=((0, 1), (2, 3), (4,))):
            with self.assertRaises(Cancelled):
                tr.transfer_with_duplicates(self.device, self.reviewed, self.backups, cancelled=lambda: True)

    def test_send_batches_splits_by_the_room_in_the_temp_folder(self):
        one = max(space.item_size(s, "alac", staged=True).temp for s in self.reviewed.values())
        free = space.TEMP_RESERVE + space.cover_reserve(self.device) + int(one * 2 / 0.8) + 1
        with patch.object(space, "MIN_BUDGET", 0):
            batches = tr.send_batches(self.device, self.keys, self.reviewed, {k: "alac" for k in self.keys},
                                      temp_free=free)
        self.assertGreater(len(batches), 1)
        self.assertEqual([i for batch in batches for i in batch], list(range(5)))

    def test_running_out_of_room_names_the_disk(self):
        full = OSError(errno.ENOSPC, "No space left on device")
        with patch.object(tr, "prepare_covers", side_effect=full):
            with self.assertRaises(space.NoSpaceError) as raised:
                tr.transfer(self.device, self.keys, self.backups, reviewed=self.reviewed)
        self.assertIn("电脑临时文件夹", str(raised.exception))
        self.assertIn("这一批没有写入 iPod", str(raised.exception))
        with patch.object(tr, "_copy_media", side_effect=full):
            with self.assertRaises(space.NoSpaceError) as raised:
                tr.transfer(self.device, self.keys, self.backups, reviewed=self.reviewed)
        self.assertIn("iPod 的可用空间不足", str(raised.exception))
        self.assertEqual(Device.open(self.root).library.snapshot.tracks, ())


class SendWindow(unittest.TestCase):
    def test_the_window_says_which_batches_went_in_and_keeps_the_rest_queued(self):
        import app
        from test_partial_transfer import _make_window, _settle
        from progress import committing, in_batch
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "ipod"
            mock_device(root, model="MC293")
            reviewed = songs_in(site, 3)
            keys = list(reviewed)
            window = _make_window(self)
            ui = app.App(window)
            real = tr.transfer
            calls = []

            def failing(*args, **kwargs):
                calls.append(1)
                if len(calls) == 2:
                    raise OSError("U 盘被拔出")
                return real(*args, **kwargs)

            with patch.object(app, "BACKUPS", site / "backups"), patch.object(tr, "transfer", side_effect=failing),                     patch.object(tr, "send_batches", return_value=((0,), (1,), (2,))):
                ui.load(root)
                _settle(self, window, ui)
                ui.pending = dict(reviewed)
                ui.send()
                _settle(self, window, ui)
            panel = ui.transfer_panel
            self.assertEqual(panel.title["text"], "部分完成")
            self.assertIn("第 2/3 批出错", ui.status.get())
            self.assertIn("U 盘被拔出", ui.status.get())
            self.assertIn("剩下 2 首没有传", ui.status.get())
            self.assertEqual(list(ui.pending), keys[1:])
            self.assertEqual(len(Device.open(root).library.snapshot.tracks), 1)

            # 取消 comes back when the next batch starts after a commit.
            panel.start("正在传入 iPod")
            panel.update_line(in_batch(committing("提交曲库…"), 1, 3))
            self.assertEqual(str(panel.cancel_button["state"]), "disabled")
            panel.update_line(in_batch("正在转换 1/2 · 歌", 2, 3, first=True))
            self.assertEqual((panel.cancel_button["text"], str(panel.cancel_button["state"])), ("取消", "normal"))


if __name__ == "__main__":
    unittest.main()
