"""Recover an iTunesSD-only shuffle without permitting edits to an incomplete index."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_all_ipods import FIXTURES, make_shuffle_device, system
from library import DB, MUSIC, SD, STAGE, Device
from transfer import can_recover_incomplete_shuffle, recover_interrupted, transfer


class ShuffleRecoveryRegressionTests(unittest.TestCase):
    def test_explicit_recovery_restores_companion_missing_mid_swap(self):
        with TemporaryDirectory() as temp:
            site = Path(temp).resolve()
            root, backups = site / "shuffle", site / "backups"
            hardware = (r"USB\VID_05AC&PID_1303\SHUF4",)
            with patch.object(system, "volume_ids", return_value=hardware):
                dev = make_shuffle_device(root, version=2)
                transfer(dev, [FIXTURES / "tone.mp3"], backups)
                (root / DB).unlink()
                sd_only = Device.open(root)
                before_sd = (root / SD).read_bytes()
                before_music = sorted(str(p.relative_to(root)) for p in (root / MUSIC).rglob("*") if p.is_file())

                def interrupt(message):
                    if message == "提交曲库…":
                        raise SystemExit

                with self.assertRaises(SystemExit):
                    transfer(sd_only, [FIXTURES / "aac.m4a"], backups, report=interrupt)
                (root / SD).unlink()  # interrupted filesystem replacement state

                incomplete = Device.open(root)
                self.assertFalse(incomplete.writable)
                self.assertTrue(can_recover_incomplete_shuffle(incomplete))
                with self.assertRaisesRegex(ValueError, "只读"):
                    transfer(incomplete, [FIXTURES / "aac.m4a"], backups)
                recover_interrupted(incomplete, backups)
                self.assertEqual((root / SD).read_bytes(), before_sd)
                self.assertEqual(sorted(str(p.relative_to(root)) for p in (root / MUSIC).rglob("*") if p.is_file()),
                                 before_music)
                self.assertFalse((root / STAGE).exists())
                self.assertTrue(Device.open(root).writable)
