"""Tests for replacing device covers from local images and clearing device covers."""

import io
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from PIL import Image

from test_classicdrop import FIXTURES, ROOT, mock_device
from test_all_ipods import make_cdb_device

sys.path.insert(0, str(ROOT))
from iPodDB.library import WriteChecksum
from library import Device
from native_covers import DEFAULT_COVER_MODE, device_covers
from transfer import apply_device_covers, clear_device_covers, transfer


def _img_bytes(color, size=(240, 240), fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


class DeviceCoverEditTests(unittest.TestCase):
    def test_replace_from_local_image_and_clear_on_classic(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "classic"
            dev = mock_device(root, model="MC293")

            # Import two songs (no cover yet).
            s1 = site / "a.mp3"
            s2 = site / "b.mp3"
            s1.write_bytes((FIXTURES / "tone.mp3").read_bytes())
            # Give s2 a distinct byte payload so deduplication keeps both tracks.
            s2.write_bytes((FIXTURES / "tone.mp3").read_bytes() + b"\x00" * 16)
            added, _, _ = transfer(dev, [s1, s2], site / "bak")
            self.assertEqual(added, 2)

            dev = Device.open(root)
            t1, t2 = dev.library.snapshot.tracks
            self.assertEqual(t1.artwork_id, 0)
            self.assertEqual(t2.artwork_id, 0)

            # 1. Apply local PNG cover to both tracks.
            blue_png = _img_bytes((30, 90, 210), size=(300, 200), fmt="PNG")
            count, missing, _ = apply_device_covers(dev, {t1.track_id: blue_png, t2.track_id: blue_png},
                                                    site / "bak", cover_mode=DEFAULT_COVER_MODE)
            self.assertEqual((count, missing), (2, 0))

            dev = Device.open(root)
            t1, t2 = dev.library.snapshot.tracks
            self.assertGreater(t1.artwork_id, 0)
            self.assertEqual(t1.artwork_id, t2.artwork_id)
            _, large = device_covers(dev)
            self.assertIn(t1.artwork_id, large)

            # 2. Replace only t1 with a different local JPEG cover.
            red_jpg = _img_bytes((220, 40, 40), size=(240, 240), fmt="JPEG")
            count, missing, _ = apply_device_covers(dev, {t1.track_id: red_jpg}, site / "bak")
            self.assertEqual((count, missing), (1, 0))

            dev = Device.open(root)
            t1, t2 = dev.library.snapshot.tracks
            self.assertGreater(t1.artwork_id, 0)
            self.assertGreater(t2.artwork_id, 0)
            self.assertNotEqual(t1.artwork_id, t2.artwork_id)

            # 3. Clear only t1's cover while keeping t2's cover intact.
            count, missing, _ = clear_device_covers(dev, [t1.track_id], site / "bak")
            self.assertEqual((count, missing), (1, 0))

            dev = Device.open(root)
            t1, t2 = dev.library.snapshot.tracks
            self.assertEqual(t1.artwork_id, 0)
            self.assertGreater(t2.artwork_id, 0)
            _, large = device_covers(dev)
            self.assertIn(t2.artwork_id, large)

            # 4. Clearing a track that already has no cover is a clean no-op.
            count, missing, _ = clear_device_covers(dev, [t1.track_id], site / "bak")
            self.assertEqual((count, missing), (0, 0))

            # 5. Clear the last remaining cover (t2) cleanly.
            count, missing, _ = clear_device_covers(dev, [t2.track_id], site / "bak")
            self.assertEqual((count, missing), (1, 0))

            dev = Device.open(root)
            t1, t2 = dev.library.snapshot.tracks
            self.assertEqual((t1.artwork_id, t2.artwork_id), (0, 0))

    def test_replace_and_clear_on_nano5_sqlite(self):
        with TemporaryDirectory() as tmp:
            site = Path(tmp).resolve()
            root = site / "nano5"
            dev = make_cdb_device(root, "MC027", WriteChecksum.HASH72)
            added, _, _ = transfer(dev, [FIXTURES / "tone.mp3"], site / "bak")
            self.assertEqual(added, 1)

            dev = Device.open(root)
            tid = dev.library.snapshot.tracks[0].track_id
            green_png = _img_bytes((40, 180, 90), fmt="PNG")
            count, missing, _ = apply_device_covers(dev, {tid: green_png}, site / "bak")
            self.assertEqual((count, missing), (1, 0))

            dev = Device.open(root)
            self.assertGreater(dev.library.snapshot.tracks[0].artwork_id, 0)

            count, missing, _ = clear_device_covers(dev, [tid], site / "bak")
            self.assertEqual((count, missing), (1, 0))

            dev = Device.open(root)
            self.assertEqual(dev.library.snapshot.tracks[0].artwork_id, 0)


if __name__ == "__main__":
    unittest.main()
