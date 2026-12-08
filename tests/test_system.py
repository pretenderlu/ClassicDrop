"""system.py: platform-neutral wrappers, the macOS disk-id synthesis and macOS junk filtering."""
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import system
from test_classicdrop import GUID, mock_device
from library import _device_guids, _ipod_usb_instance

SERIAL = GUID.hex()
IOREG = [{
    "idVendor": 1452, "idProduct": 0x1261, "USB Serial Number": SERIAL,
    "IORegistryEntryChildren": [{"BSD Name": "disk4"}, {"BSD Name": "disk4s1"}],
}]


def completed(stdout=b"", returncode=0):
    return subprocess.CompletedProcess((), returncode, stdout=stdout, stderr=b"")


class FlushToDiskTests(unittest.TestCase):
    """Runs everywhere: macOS's fcntl is replaced by a stand-in that records the request."""

    def flush(self, *, mac, full_fsync_works=True):
        from types import SimpleNamespace
        requests, fsyncs = [], []

        def fcntl_call(fd, command):
            requests.append((fd, command))
            if not full_fsync_works:
                raise OSError(45, "Operation not supported")

        fake = SimpleNamespace(F_FULLFSYNC=51, fcntl=fcntl_call)
        with patch.object(system, "MAC", mac), patch.dict(sys.modules, {"fcntl": fake}), \
                patch.object(system.os, "fsync", side_effect=fsyncs.append):
            system.flush_to_disk(7)
        return requests, fsyncs

    def test_macos_asks_the_drive_to_write_its_cache_out(self):
        self.assertEqual(self.flush(mac=True), ([(7, 51)], []))

    def test_macos_falls_back_to_fsync_where_the_volume_refuses(self):
        self.assertEqual(self.flush(mac=True, full_fsync_works=False), ([(7, 51)], [7]))

    def test_windows_uses_fsync(self):
        self.assertEqual(self.flush(mac=False), ([], [7]))


class JunkTests(unittest.TestCase):
    def test_mac_metadata_names_are_junk(self):
        for name in ("._song.mp3", ".DS_Store", "._.DS_Store"):
            self.assertTrue(system.junk_file(name), name)
        for name in ("song.mp3", "cover.jpg", ".hidden-but-real.mp3"):
            self.assertFalse(system.junk_file(name), name)

    def test_folder_scan_skips_appledouble_files_and_metadata_dirs(self):
        from music_import import scan_inputs
        fixture = Path(__file__).parent / "fixtures" / "tone.mp3"
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            import shutil
            shutil.copy(fixture, folder / "real.mp3")
            shutil.copy(fixture, folder / "._real.mp3")
            (folder / ".DS_Store").write_bytes(b"junk")
            for name in (".Spotlight-V100", ".fseventsd", ".Trashes", ".TemporaryItems"):
                (folder / name).mkdir()
                shutil.copy(fixture, folder / name / "ghost.mp3")
            songs, errors = scan_inputs([folder], {}, lambda _: None, lambda: False)
        self.assertEqual([song.path.name for song in songs], ["real.mp3"])
        self.assertEqual(errors, [])


class MacDiskIdTests(unittest.TestCase):
    """diskutil/ioreg output is synthesised into the id shape the Windows parsers already consume."""

    def ids(self, ioreg=IOREG, whole="disk4"):
        def run(command, **kwargs):
            if command[0] == "diskutil":
                return completed(plistlib.dumps({"ParentWholeDisk": whole}))
            return completed(plistlib.dumps(ioreg))
        with patch.object(system.subprocess, "run", side_effect=run):
            return system._mac_disk_ids(Path("/Volumes/IPOD"))

    def test_whole_disk_and_usb_instance_are_derived(self):
        ids = self.ids()
        expected = f"USB\\VID_05AC&PID_1261\\{SERIAL}"
        self.assertIn("DISK:disk4", ids)
        self.assertIn(expected, ids)
        self.assertEqual(_ipod_usb_instance(ids), expected)
        with TemporaryDirectory() as tmp:
            root = mock_device(Path(tmp) / "iPod").root
            self.assertIn(GUID, set(_device_guids(root, ids)))

    def test_ioreg_without_the_disk_yields_only_the_whole_disk_id(self):
        ids = self.ids(ioreg=[{"idVendor": 1452, "idProduct": 0x1261,
                               "USB Serial Number": SERIAL, "BSD Name": "disk9"}])
        self.assertEqual(ids, ("DISK:disk4",))
        self.assertIsNone(_ipod_usb_instance(ids))

    def test_failures_return_empty(self):
        def run(command, **kwargs):
            raise subprocess.TimeoutExpired(command[0], 12)
        with patch.object(system.subprocess, "run", side_effect=run):
            self.assertEqual(system._mac_disk_ids(Path("/Volumes/IPOD")), ())
        with patch.object(system.subprocess, "run", return_value=completed(b"not a plist")):
            self.assertEqual(system._mac_disk_ids(Path("/Volumes/IPOD")), ())

    def test_nested_hub_and_apple_adapter_resolve_deepest_ipod(self):
        nested = [{
            "idVendor": 0x0BDA, "idProduct": 0x5411, "USB Serial Number": "HUB123",
            "IORegistryEntryChildren": [{
                "idVendor": 0x05AC, "idProduct": 0x1463, "USB Serial Number": "ADAPTER999",
                "IORegistryEntryChildren": [{
                    "idVendor": 0x05AC, "idProduct": 0x1261, "USB Serial Number": SERIAL,
                    "IORegistryEntryChildren": [{"BSD Name": "disk4s2"}],
                }],
            }],
        }]
        def run(command, **kwargs):
            if command[0] == "diskutil":
                return completed(plistlib.dumps({"ParentWholeDisk": "disk4", "DeviceIdentifier": "disk4s2"}))
            return completed(plistlib.dumps(nested))
        with patch.object(system.subprocess, "run", side_effect=run):
            ids = system._mac_disk_ids(Path("/Volumes/IPOD"))
        self.assertEqual(ids, ("DISK:disk4", f"USB\\VID_05AC&PID_1261\\{SERIAL}"))

    def test_dirty_xml_control_bytes_in_ioreg_still_parse_ipod(self):
        xml = plistlib.dumps(IOREG, fmt=plistlib.FMT_XML)
        # Inject an illegal XML 1.0 control byte inside a sibling string (as cheap USB hubs do).
        dirty = xml.replace(b"</array>", b"<dict><key>Note</key><string>bad\x01\x07hub</string></dict></array>")
        def run(command, **kwargs):
            if command[0] == "diskutil":
                return completed(plistlib.dumps({"ParentWholeDisk": "disk4"}))
            return completed(dirty)
        with patch.object(system.subprocess, "run", side_effect=run):
            ids = system._mac_disk_ids(Path("/Volumes/IPOD"))
        self.assertEqual(ids, ("DISK:disk4", f"USB\\VID_05AC&PID_1261\\{SERIAL}"))

    def test_system_profiler_spusbhost_fallback_resolves_ipod(self):
        sp_tree = [{
            "_items": [{
                "_name": "USB4 Hub",
                "vendor_id": "0x2109",
                "_items": [{
                    "_name": "iPod",
                    "vendor_id": "0x05ac (Apple Inc.)",
                    "product_id": "0x1261",
                    "serial_num": SERIAL,
                    "Media": [{"bsd_name": "disk6", "volumes": [{"bsd_name": "disk6s2"}]}],
                }],
            }],
        }]
        def run(command, **kwargs):
            if command[0] == "diskutil":
                return completed(plistlib.dumps({"ParentWholeDisk": "disk6", "DeviceIdentifier": "disk6s2"}))
            if command[0] == "ioreg":
                return completed(b"")
            if command[0] == "system_profiler" and command[1] == "SPUSBHostDataType":
                return completed(plistlib.dumps(sp_tree, fmt=plistlib.FMT_XML))
            return completed(b"")
        with patch.object(system.subprocess, "run", side_effect=run):
            ids = system._mac_disk_ids(Path("/Volumes/IPOD"))
        self.assertEqual(ids, ("DISK:disk6", f"USB\\VID_05AC&PID_1261\\{SERIAL}"))

    def test_mac_online_ipod_crypto_fallback_unlocks_identifies_and_ejects(self):
        from library import Device, _guid
        with TemporaryDirectory() as tmp:
            root = mock_device(Path(tmp) / "iPod").root
            # Strip SysInfo files so GUID cannot come from files.
            for name in ("SysInfo", "SysInfoExtended"):
                (root / "iPod_Control/Device" / name).unlink(missing_ok=True)
            # Simulate macOS 26 where diskutil yields DISK:disk4 but BSD Name is detached from USB tree.
            with patch.object(system, "MAC", True), \
                 patch.object(system, "WINDOWS", False), \
                 patch.object(system, "is_volume_root", return_value=True), \
                 patch.object(system, "volume_ids", return_value=("DISK:disk4",)), \
                 patch.object(system, "mac_usb_apple_devices", return_value=(
                     ("1261", "1111222233334444", frozenset()),
                     ("1261", SERIAL, frozenset()),
                 )), \
                 patch.object(system, "eject_device") as mock_eject:
                dev = Device.open(root)
                self.assertTrue(dev.writable)
                self.assertEqual(dev.guid, GUID)
                self.assertIsNotNone(dev.profile)
                self.assertEqual(dev.profile.family, "iPod Classic")
                self.assertEqual(dev.usb_instance, f"USB\\VID_05AC&PID_1261\\{SERIAL}")
                dev.eject()
                mock_eject.assert_called_once_with(dev.usb_instance, ("DISK:disk4",))

            # Unmatched serial stays safely read-only (zero false positives).
            with patch.object(system, "MAC", True), \
                 patch.object(system, "WINDOWS", False), \
                 patch.object(system, "is_volume_root", return_value=True), \
                 patch.object(system, "volume_ids", return_value=("DISK:disk4",)), \
                 patch.object(system, "mac_usb_apple_devices", return_value=(
                     ("1261", "1111222233334444", frozenset()),
                 )):
                dev_ro = Device.open(root)
                self.assertFalse(dev_ro.writable)
                self.assertEqual(dev_ro.mac_usb_count, 1)
                self.assertEqual(dev_ro.mac_usb_shapes, ("16hex",))

        # Manual GUID parser tolerates spaces/colons/dashes while rejecting 11-char chassis serials.
        spaced = " ".join(SERIAL[i:i + 4] for i in range(0, 16, 4))
        dashed = "-".join(SERIAL[i:i + 4] for i in range(0, 16, 4))
        self.assertEqual(_guid(spaced), GUID)
        self.assertEqual(_guid(dashed), GUID)
        self.assertIsNone(_guid("8K9451239ZU"))


@unittest.skipIf(system.WINDOWS, "macOS volume enumeration")
class MacVolumeTests(unittest.TestCase):
    def test_eject_uses_diskutil_on_the_whole_disk(self):
        instance = f"USB\\VID_05AC&PID_1261\\{SERIAL}"
        calls = []
        with patch.object(system.subprocess, "run",
                          side_effect=lambda c, **k: calls.append(c) or completed()):
            system.eject_device(instance, ("DISK:disk4", instance))
        self.assertEqual(calls, [["diskutil", "eject", "disk4"]])

    def test_eject_failure_raises_the_chinese_error(self):
        with patch.object(system.subprocess, "run", return_value=completed(b"busy", 1)):
            with self.assertRaisesRegex(OSError, "推出"):
                system.eject_device("USB\\x", ("DISK:disk4",))

    def test_flock_conflict_reports_the_lock_error(self):
        import fcntl
        with TemporaryDirectory() as tmp:
            lock = Path(tmp) / "iTunesLock"
            db = Path(tmp) / "iTunesDB"
            db.write_bytes(b"db")
            handle = os.open(lock, os.O_RDWR | os.O_CREAT)
            try:
                fcntl.flock(handle, fcntl.LOCK_EX)
                with self.assertRaisesRegex(OSError, "无法锁定 iPod"):
                    with system.lock_file(lock, db):
                        pass
            finally:
                os.close(handle)

    def test_is_readonly_follows_the_mode(self):
        import stat
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "f"
            file.write_bytes(b"x")
            self.assertFalse(system.is_readonly(file.stat()))
            file.chmod(file.stat().st_mode & ~stat.S_IWUSR)
            self.assertTrue(system.is_readonly(file.stat()))


class MacIdentifyTests(unittest.TestCase):
    """A classic over USB with empty SysInfo resolves to a writable classic player on any platform."""

    def test_pid_1261_without_sysinfo_identifies_the_classic(self):
        from device_identity import identify
        with TemporaryDirectory() as tmp:
            device = mock_device(Path(tmp) / "iPod")
            (device.root / "iPod_Control/Device/SysInfoExtended").write_bytes(b"")
            instance = f"USB\\VID_05AC&PID_1261\\{SERIAL}"
            player = identify(device.root, instance)
        self.assertIsNotNone(player)
        self.assertEqual(player.family, "iPod Classic")


if __name__ == "__main__":
    unittest.main()
