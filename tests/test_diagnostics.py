import logging
import system
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import diagnostics
from version import __version__


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.site = Path(temp.name).resolve()
        diagnostics.reset()
        self.addCleanup(diagnostics.reset)
        # test_classicdrop silences INFO for the whole suite; these tests need the file handler to see it.
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.WARNING)

    def file(self):
        return self.site / "logs" / "classicdrop.log"

    def test_setup_writes_a_rotating_log_once(self):
        diagnostics.setup(self.site / "logs")
        diagnostics.setup(self.site / "logs")
        handlers = [h for h in diagnostics.log.handlers if isinstance(h, RotatingFileHandler)]
        ipod_handlers = [h for h in logging.getLogger("iPodDB").handlers if isinstance(h, RotatingFileHandler)]
        self.assertEqual(len(handlers), 1)
        self.assertEqual(ipod_handlers, handlers)
        self.assertIs(ipod_handlers[0], handlers[0])
        self.assertEqual((handlers[0].maxBytes, handlers[0].backupCount), (1_000_000, 2))
        self.assertEqual(diagnostics.log.level, logging.INFO)
        self.assertEqual(logging.getLogger("iPodDB").level, logging.WARNING)
        diagnostics.log.info("第一行")
        diagnostics.log.info("第二行")
        text = self.file().read_text(encoding="utf8")
        self.assertIn("INFO ClassicDrop: 第一行", text)
        self.assertIn("INFO ClassicDrop: 第二行", text)

    def test_home_and_secrets_are_scrubbed_in_messages_and_tracebacks(self):
        home = Path.home()
        variants = {str(home), str(home).replace("\\", "/"), str(home).lower(), str(home).upper()}
        diagnostics.hide("SECRET-SERIAL", "0011223344556677")
        self.assertNotIn(str(home), diagnostics.scrub(str(home)))
        for variant in variants:
            self.assertEqual(diagnostics.scrub(variant), "~")
        self.assertEqual(diagnostics.scrub("id 0011223344556677"), "id [已隐藏]")
        self.assertEqual(diagnostics.scrub("id " + "0011223344556677".upper()), "id [已隐藏]")
        self.assertEqual(diagnostics.scrub("sn SECRET-SERIAL"), "sn [已隐藏]")
        diagnostics.setup(self.site / "logs")
        try:
            raise ValueError(f"在 {home} 坏了 SECRET-SERIAL")
        except ValueError as exc:
            diagnostics.remember("操作失败", exc)
        text = self.file().read_text(encoding="utf8")
        self.assertIn("操作失败", text)
        self.assertEqual(text.count("Traceback"), 1)
        self.assertIn("[已隐藏]", text)
        for secret in ("SECRET-SERIAL", "0011223344556677", *variants - {str(home)}):
            self.assertNotIn(secret, text)
        self.assertNotIn(str(home), text)

    def test_report_has_environment_last_error_and_log_tail_without_secrets(self):
        diagnostics.setup(self.site / "logs")
        diagnostics.hide("SECRET-SERIAL")
        for n in range(70):
            diagnostics.log.info("行 %d SECRET-SERIAL", n)
        try:
            raise RuntimeError("SECRET-SERIAL 报错")
        except RuntimeError as exc:
            diagnostics.remember("出错了", exc)
        text = diagnostics.report("iPod classic（第 7 代）")
        self.assertIn("ClassicDrop：v" + __version__, text)
        self.assertIn("macOS" if system.MAC else "Windows", text)
        self.assertIn("iPod classic（第 7 代）", text)
        self.assertIn("出错了", text)
        self.assertIn("RuntimeError", text)
        self.assertIn("行 69", text)
        self.assertNotIn("行 9 ", text)
        self.assertNotIn("SECRET-SERIAL", text)
        self.assertNotIn(str(Path.home()), text)

    def test_report_works_without_a_log_or_error(self):
        text = diagnostics.report()
        self.assertIn("ClassicDrop：v" + __version__, text)
        self.assertIn("未连接", text)
        self.assertIn("本次运行没有报错", text)
        self.assertIn("最近的日志", text)


    def test_a_loaded_device_hides_the_disk_serial_guid_and_its_name(self):
        from types import SimpleNamespace
        import app
        device = SimpleNamespace(root=self.site, guid=bytes.fromhex("0011223344556677"), profile=None,
                                 usb_instance=r"USB\VID_05AC&PID_1261\0011223344556677", disk_ids=("ZZ1234567AB",),
                                 library=SimpleNamespace(snapshot=SimpleNamespace(device_name="小明的 iPod")))
        app.App._hide_device(None, device)
        self.assertEqual(diagnostics.scrub("ZZ1234567AB 0011223344556677 小明的 iPod"), "[已隐藏] [已隐藏] [已隐藏]")
        device.library.snapshot.device_name = "iPod"
        diagnostics.reset()
        app.App._hide_device(None, device)
        self.assertEqual(diagnostics.scrub("iPod"), "iPod")

    def test_short_device_names_stay_out_of_the_log_and_report_without_breaking_words(self):
        from types import SimpleNamespace
        import app
        diagnostics.setup(self.site / "logs")
        device = SimpleNamespace(guid=None, profile=None, usb_instance="usb-device", disk_ids=(),
                                 writable=True, library=SimpleNamespace(snapshot=SimpleNamespace(device_name="小白")))
        app.App._hide_device(None, device)
        diagnostics.log.info("正在安全弹出「%s」…", device.library.snapshot.device_name)
        device.library.snapshot.device_name = "a"
        app.App._hide_device(None, device)
        diagnostics.log.info("ClassicDrop: “a” /Volumes/小白/iPod_Control")
        for text in (self.file().read_text(encoding="utf8"), diagnostics.report()):
            self.assertNotIn("小白", text)
            self.assertIn("ClassicDrop: “[已隐藏]” /Volumes/[已隐藏]/iPod_Control", text)

    def test_readonly_device_logs_reason_without_leaking_secrets(self):
        from types import SimpleNamespace
        import app
        diagnostics.setup(self.site / "logs")
        device = SimpleNamespace(root=self.site, guid=None, profile=None,
                                 usb_instance=r"USB\VID_05AC&PID_1261\0011223344556677",
                                 disk_ids=("ZZ1234567AB",), secrets=("SN987654321",),
                                 readonly_reason="guid_mismatch", signature_scheme=1,
                                 guid_candidates=1, sysinfo_files=1,
                                 library=SimpleNamespace(snapshot=SimpleNamespace(device_name="小明的 iPod")))
        app.App._hide_device(None, device)
        text = self.file().read_text(encoding="utf8")
        self.assertIn("只读", text)
        self.assertIn("原因=guid_mismatch", text)
        self.assertIn("candidates=1", text)
        self.assertIn("serial=16hex", text)
        for secret in ("0011223344556677", "ZZ1234567AB", "SN987654321", "小明的 iPod"):
            self.assertNotIn(secret, text)

    def test_readonly_line_describes_each_usb_serial_by_length_and_kind_only(self):
        from types import SimpleNamespace
        import library
        self.assertEqual([library.serial_shape(v) for v in ("000A27001A2B3C4D", "A1B2C3", "YM8270AB12X", "", None, "ab-1")],
                         ["16hex", "6hex", "11alnum", "0", "0", "4other"])
        device = SimpleNamespace(root=self.site, usb_instance=r"USB\VID_05AC&PID_1261\YM8270AB12X",
                                 readonly_reason="invalid_usb_serial", mac_usb_count=2,
                                 mac_usb_shapes=("16hex", "11alnum"))
        with patch.object(system, "MAC", True):
            detail = library.readonly_log_detail(device)
        self.assertIn("serial=11alnum", detail)
        self.assertIn("mac_usb=2（16hex/11alnum）", detail)
        self.assertNotIn("YM8270AB12X", detail)

    def test_a_run_of_one_warning_is_written_three_times_and_then_counted(self):
        diagnostics.setup(self.site / "logs")
        engine = logging.getLogger("iPodDB.ArtworkDB.shared.artwork_index")
        for n in range(40):
            engine.warning("Ambiguous ArtworkDB reverse Track identity %#x; retaining images", n + 1)
        diagnostics.log.info("已识别设备：iPod classic")
        engine.warning("Ambiguous ArtworkDB reverse Track identity %#x; retaining images", 99)
        lines = self.file().read_text(encoding="utf8").splitlines()
        self.assertEqual(sum("Ambiguous" in line for line in lines), 4)
        self.assertIn("同类消息又出现了 37 次，未逐条记录。", lines[3])
        self.assertIn("已识别设备", lines[4])
        # Different messages are never merged, and a run still going is counted before the report reads the log.
        for n in range(5):
            diagnostics.log.info("正在读取 iPod 曲库…")
        self.assertIn("又出现了 2 次", diagnostics.report())
        for n in range(5):
            diagnostics.log.info("正在下载更新 %.1f MB", n)  # same template, different text: all kept
        self.assertEqual(self.file().read_text(encoding="utf8").count("正在下载更新"), 5)

    def test_friendly_error_translates_os_network_format_and_preserves_custom_messages(self):
        import errno
        import socket
        import ssl
        from urllib.error import HTTPError, URLError
        from PIL import UnidentifiedImageError

        def win_err(err_no, text, filename, winerror):
            err = OSError(err_no, text, filename)
            err.winerror = winerror
            return err

        # WinError 1005: Mac-formatted (HFS+) iPod on Windows
        mac_vol = win_err(errno.EINVAL, "此卷不包含可识别的文件系统", r"H:\iPod_Control\iTunes\iTunesDB", 1005)
        msg = diagnostics.friendly_error(mac_vol)
        self.assertIn("H:", msg)
        self.assertIn("Macintosh", msg)
        self.assertIn("不要点击 Windows 弹出的「格式化」", msg)
        self.assertNotIn("WinError 1005", msg)

        # Common disk / sharing / disconnect / permission errors
        disk_full = OSError(errno.ENOSPC, "No space left on device")
        self.assertIn("磁盘空间不足", diagnostics.friendly_error(disk_full))

        in_use = win_err(errno.EACCES, "being used", r"H:\iPod_Control\iTunes\iTunesDB", 32)
        self.assertIn("正被其他程序占用", diagnostics.friendly_error(in_use))
        self.assertIn("iTunesDB", diagnostics.friendly_error(in_use))

        not_ready = win_err(errno.EIO, "device not ready", r"H:\\", 21)
        self.assertIn("可能已断开连接", diagnostics.friendly_error(not_ready))

        # Network & SSL errors
        self.assertIn("网络连接超时", diagnostics.friendly_error(URLError(TimeoutError("timed out"))))
        self.assertIn("安全连接", diagnostics.friendly_error(URLError(ssl.SSLError("cert verify failed"))))
        self.assertIn("无法解析服务器地址", diagnostics.friendly_error(URLError(socket.gaierror("getaddrinfo failed"))))
        self.assertIn("HTTP 503", diagnostics.friendly_error(HTTPError("https://x", 503, "err", {}, None)))

        # Format / image / raw FFmpeg dump cleanup
        self.assertIn("无法识别这张图片", diagnostics.friendly_error(UnidentifiedImageError("bad image")))
        raw_ffmpeg = ValueError("020. song.flac\n处理音频失败。\n[alac @ 0x12760d0d0] invalid samples per frame: 0")
        cleaned = diagnostics.friendly_error(raw_ffmpeg)
        self.assertIn("020. song.flac", cleaned)
        self.assertIn("处理音频失败", cleaned)
        self.assertNotIn("0x12760d0d0", cleaned)

        # Already-human custom errors pass through verbatim
        self.assertEqual(diagnostics.friendly_error(ValueError("这个 GUID 与当前曲库校验不匹配。")),
                         "这个 GUID 与当前曲库校验不匹配。")
        self.assertEqual(diagnostics.friendly_error(OSError("offline")), "offline")
        self.assertIn("division by zero", diagnostics.friendly_error(ZeroDivisionError("division by zero")))


if __name__ == "__main__":
    unittest.main()
