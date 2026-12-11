import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_all_ipods import make_shuffle_device
from test_formats_playlists import ffmpeg
from library import Device
import system
from transfer import transfer

STATS = "iPod_Control/iTunes/iTunesStats"


def row24(play_count, bookmark=0, skipped=0):
    """One 18-byte row of a shuffle 1st/2nd gen iTunesStats."""
    return (18).to_bytes(3, "little") + bookmark.to_bytes(3, "little") + bytes(6) + \
        play_count.to_bytes(3, "little") + skipped.to_bytes(3, "little")


def stats24(count, rows, tail=b""):
    return count.to_bytes(3, "little") + b"\x00\x00\x00" + b"".join(rows) + tail


class ShuffleStatsRemovalTests(unittest.TestCase):
    """Issue #7: a shuffle's iTunesStats that can't be read in full no longer stops songs from being deleted."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name).resolve()
        self.songs = []
        for i, hz in enumerate((440, 550, 660)):
            song = self.site / f"tone{i}.mp3"
            ffmpeg("-f", "lavfi", "-i", f"sine=frequency={hz}:duration=1", "-metadata", f"title=歌{i}", song)
            self.songs.append(song)

    def remove_middle_song(self, name, stats):
        root = self.site / name
        backups = self.site / (name + "-backups")
        with patch.object(system, "volume_ids", return_value=(r"USB\VID_05AC&PID_1301\SHUF2",)):
            dev = make_shuffle_device(root, version=1)
            transfer(dev, self.songs, backups)
            dev = Device.open(root)
            titles = [t.title for t in dev.library.snapshot.tracks]
            self.assertEqual(titles, ["歌0", "歌1", "歌2"])
            (root / STATS).write_bytes(stats)
            transfer(dev, [], backups, remove_ids=[dev.library.snapshot.tracks[1].track_id])
            after = Device.open(root)
        self.assertEqual([t.title for t in after.library.snapshot.tracks], ["歌0", "歌2"])
        saved = list(backups.rglob("iTunesStats-*"))
        return (root / STATS).read_bytes() if (root / STATS).exists() else None, saved

    def test_rows_follow_the_songs_and_unreadable_files_are_kept_on_the_pc(self):
        # A normal file loses the removed song's row.
        result, saved = self.remove_middle_song("normal", stats24(3, [row24(1), row24(2, 9000), row24(3)]))
        self.assertEqual(result, stats24(2, [row24(1), row24(3)]))
        self.assertEqual(saved, [])

        # No rows (the layout looked ambiguous to the strict reader): left as it is.
        empty = stats24(0, [row24(5), row24(6)])
        result, _ = self.remove_middle_song("empty", empty)
        self.assertEqual(result, empty)
        result, _ = self.remove_middle_song("zeros", bytes(64))
        self.assertEqual(result, bytes(64))

        # Cut off inside the third row: the two complete rows are kept in step, the partial one dropped.
        result, saved = self.remove_middle_song("cut", stats24(3, [row24(1), row24(2)], row24(3)[:7]))
        self.assertEqual(result, stats24(1, [row24(1)]))
        self.assertEqual(saved, [])

        # Rows that can't be matched to the songs: retired from the iPod, the original kept with the PC backup.
        for name, stats in (("more-rows", stats24(5, [row24(n) for n in range(5)])),
                            ("garbage", stats24(3, [b"\x01\x00\x00" * 6]))):
            with self.subTest(name):
                result, saved = self.remove_middle_song(name, stats)
                self.assertIsNone(result)
                self.assertEqual([path.read_bytes() for path in saved], [stats])


if __name__ == "__main__":
    unittest.main()
