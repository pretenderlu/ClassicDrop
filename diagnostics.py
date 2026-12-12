"""Run log and the diagnostics the 反馈 dialog prepares.

Song file names may appear in the log. The serial number, FireWire GUID and device name are
scrubbed everywhere, and the user's home folder is shown as ~.
"""

import errno
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path, PureWindowsPath
import plistlib
import re
import socket
import ssl
import time
import traceback
from urllib.error import HTTPError, URLError
import zipfile

import system
from i18n import tr

LOGS = system.LOGS
LOG_FILE = "classicdrop.log"
LOG_TAIL = 60

log = logging.getLogger("ClassicDrop")
log.addHandler(logging.NullHandler())

_secrets = set()
_ordered_secrets = ()
_home_cache = (None, None)
_last_error = None
_log_file = None


def hide(*values):
    """Register strings that must never reach the log or the report (serial, GUID, device name)."""
    global _ordered_secrets
    before = len(_secrets)
    for value in values:
        value = str(value).strip()
        if not value:
            continue
        _secrets.add(value)
        if re.fullmatch(r"(?:0x)?[0-9a-fA-F]{8,}", value):
            bare = value.removeprefix("0x").removeprefix("0X")
            _secrets.update((bare.lower(), bare.upper(), "0x" + bare.lower(), "0x" + bare.upper()))
    if len(_secrets) != before:
        _ordered_secrets = tuple(sorted(_secrets, key=len, reverse=True))


def scrub(text):
    """Hide the home folder and every registered secret in text of any shape, tracebacks included."""
    global _home_cache
    home = str(Path.home())
    if _home_cache[0] != home:
        candidates = sorted({home, home.replace("\\", "/")}, key=len, reverse=True)
        _home_cache = home, re.compile("|".join(re.escape(c) for c in candidates), re.I)
    text = _home_cache[1].sub("~", text)
    for secret in _ordered_secrets:
        if len(secret) < 3:
            # A one-letter device name must not erase every occurrence inside other words.
            text = re.sub(r"(?<!\w)" + re.escape(secret) + r"(?!\w)", "[已隐藏]", text)
        else:
            text = text.replace(secret, "[已隐藏]")
    return text


class _Scrubbed(logging.Formatter):
    def format(self, record):
        return scrub(super().format(record))


REPEAT_LIMIT = 3  # a run of the same message is written this many times, then counted


class _CollapsingFileHandler(RotatingFileHandler):
    """A rotating log that writes a run of one kind of message a few times and then a single count.

    The engine can warn once per track (40 identical "Ambiguous ArtworkDB" lines per device open were seen), which
    would leave nothing else in the feedback report's last LOG_TAIL lines.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._run_key, self._run_length, self._run_record = None, 0, None

    def _flush_run(self):
        hidden = self._run_length - REPEAT_LIMIT
        if hidden > 0:
            last = self._run_record
            summary = logging.LogRecord(last.name, last.levelno, last.pathname, last.lineno,
                                        tr("同类消息又出现了 %d 次，未逐条记录。"), (hidden,), None)
            summary.created, summary.msecs = last.created, last.msecs
            super().handle(summary)
        self._run_key, self._run_length, self._run_record = None, 0, None

    def handle(self, record):
        with self.lock:
            # The engine repeats one warning per track with only an ID changed, so its runs are matched by
            # template; ClassicDrop's own lines (download progress, say) only when the text is the same.
            text = str(record.msg) if record.name.startswith("iPodDB") else record.getMessage()
            key = (record.name, record.levelno, text)
            if key != self._run_key:
                self._flush_run()
                self._run_key = key
            self._run_length += 1
            self._run_record = record
            if self._run_length > REPEAT_LIMIT:
                return False
        return super().handle(record)

    def write_pending(self):
        """Write the count of a run still in progress, before the log is read or closed."""
        with self.lock:
            self._flush_run()

    def close(self):
        self.write_pending()
        super().close()


def setup(folder=LOGS):
    """Attach one shared rotating file handler to the ClassicDrop and iPodDB loggers. Safe to call twice."""
    global _log_file
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    _log_file = folder / LOG_FILE
    shared = None
    for name in ("ClassicDrop", "iPodDB"):
        shared = next((h for h in logging.getLogger(name).handlers
                       if isinstance(h, RotatingFileHandler) and getattr(h, "_classicdrop", False)), shared)
    if shared is None:
        shared = _CollapsingFileHandler(_log_file, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
        shared._classicdrop = True
        shared.setFormatter(_Scrubbed("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    for name, level in (("ClassicDrop", logging.INFO), ("iPodDB", logging.WARNING)):
        logger = logging.getLogger(name)
        logger.setLevel(level)
        if shared not in logger.handlers:
            logger.addHandler(shared)


def reset():
    """Drop handlers, secrets and the remembered error. Only tests need a clean slate."""
    global _last_error, _log_file, _ordered_secrets
    closed = set()
    for name in ("ClassicDrop", "iPodDB"):
        logger = logging.getLogger(name)
        for handler in [h for h in logger.handlers if getattr(h, "_classicdrop", False)]:
            logger.removeHandler(handler)
            if handler not in closed:
                handler.close()
                closed.add(handler)
    _secrets.clear()
    _ordered_secrets = ()
    _last_error = None
    _log_file = None


def remember(message, exc=None):
    """Keep the latest error for the feedback report and log it, traceback included."""
    global _last_error
    head = str(message) or (type(exc).__name__ if exc else "")
    detail = head
    if exc is not None:
        detail += "\n" + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
    _last_error = (time.strftime("%Y-%m-%d %H:%M:%S"), scrub(detail))
    log.error("%s", head, exc_info=exc)


def report(device=""):
    """Environment, the last error and the tail of the log, ready for the feedback dialog. Scrubbed."""
    from updates import environment_lines
    lines = [tr("## 环境"), *environment_lines(device), "", tr("## 最近一次报错"), ""]
    if _last_error:
        stamp, detail = _last_error
        lines += [f"{stamp} · {detail}", ""]
    else:
        lines += [tr("本次运行没有报错"), ""]
    lines += [tr("## 最近的日志"), ""]
    tail = []
    file = _log_file or LOGS / LOG_FILE
    for handler in {h for name in ("ClassicDrop", "iPodDB") for h in logging.getLogger(name).handlers}:
        if isinstance(handler, _CollapsingFileHandler):
            handler.write_pending()
    try:
        tail = file.read_text(encoding="utf-8", errors="replace").splitlines()[-LOG_TAIL:]
    except OSError:
        pass
    lines += tail or [tr("（还没有日志）")]
    return scrub("\n".join(lines))


def _short_target(exc):
    name = getattr(exc, "filename", None)
    if not name:
        return ""
    text = str(name)
    cls = PureWindowsPath if getattr(exc, "winerror", None) is not None else Path
    leaf = cls(text).name
    return leaf or cls(text).drive or text


def _drive_hint(exc):
    name = getattr(exc, "filename", None)
    if not name:
        return ""
    drive = PureWindowsPath(str(name)).drive
    return tr("（{drive}）", drive=drive) if drive else ""


def _disk_full(exc):
    drive = _drive_hint(exc)
    where = tr("磁盘{drive}", drive=drive) if drive else tr("磁盘")
    return (tr("{where}空间不足，无法继续写入。请先清理 iPod 或电脑上的磁盘；转换歌曲和处理封面用的是电脑的临时文件夹，可以在「设置 → 传输 → 临时文件夹」换到空间更大的磁盘。", where=where))


def _friendly_os_error(exc):
    win = getattr(exc, "winerror", None)
    code = getattr(exc, "errno", None)
    if win is None and code is None:
        return None
    target = _short_target(exc)
    suffix = tr("（{target}）", target=target) if target else ""

    # Windows-specific error codes first (more granular than errno on Windows).
    if win == 1005:  # ERROR_UNRECOGNIZED_VOLUME
        drive = _drive_hint(exc)
        return (tr("Windows 无法识别该磁盘{drive}的文件系统，最常见的原因是这台 iPod 为 Mac 格式（HFS+）。\n\n请先不要点击 Windows 弹出的「格式化」，先在 iPod 上打开「设置 → 关于本机」查看「格式」：\n· 若显示 Macintosh：请改用 Mac 电脑管理（可保留歌曲），或在 Windows 安装官方 iTunes 点击「恢复 iPod」转为 Windows 格式（会清空歌曲）；\n· 若显示 Windows：请更换数据线直插电脑 USB 口重试，或检查磁盘是否损坏。", drive=drive))
    if win in (21, 55, 433, 1006, 1167):
        return tr("无法访问设备，iPod 可能已断开连接或尚未就绪。请检查数据线并直插电脑 USB 口后点「刷新」。")
    if win in (23, 1117):
        return tr("读写设备时发生硬件 I/O 错误（可能是数据线接触不良、供电不足，或老硬盘/改卡存在坏道）。请更换数据线并直插电脑后置 USB 口重试。")
    if win in (39, 112):
        return _disk_full(exc)
    if win == 19:
        return tr("目标磁盘处于写保护或只读状态，无法写入。请检查设备或存储卡的写保护设置。")
    if win in (32, 33):
        return tr("文件正被其他程序占用，暂时无法操作{suffix}。请关闭 iTunes、播放器、杀毒软件或打开了该目录的窗口后重试。", suffix=suffix)
    if win == 5:
        return tr("没有访问该文件或设备的权限{suffix}。请检查文件是否为只读、是否被杀毒软件拦截，或关闭占用程序后重试。", suffix=suffix)
    if win in (2, 3):
        return tr("找不到所需的文件或文件夹{suffix}。可能已被移动、删除，或设备已断开连接，请刷新后重试。", suffix=suffix)
    if win == 123:
        return tr("路径或文件名包含系统不支持的特殊字符，请重命名后再试。")
    if win == 206:
        return tr("文件路径或文件名过长，系统无法处理。请先缩短文件夹或歌曲文件名后再试。")
    if win in (1392, 1393):
        return tr("磁盘上的文件或目录结构已损坏，系统拒绝读写。请先检查磁盘错误，或备份音乐后再修复。")
    if win == 183:
        return tr("目标位置已存在同名文件，已停止覆盖以防数据丢失。请刷新后重试。")
    if win == 10060:
        return tr("网络连接超时，请检查网络或代理设置后重试。")
    if win in (10053, 10054, 10061):
        return tr("网络连接被中断或拒绝，请检查网络或代理设置后重试。")
    if win in (11001, 11002):
        return tr("无法解析服务器地址，请检查网络连接或 DNS 设置。")

    # POSIX / cross-platform errno codes.
    edquot = getattr(errno, "EDQUOT", None)
    if code == errno.ENOSPC or (edquot is not None and code == edquot):
        return _disk_full(exc)
    if code == errno.EROFS:
        return tr("目标磁盘处于只读状态，无法写入。请检查磁盘格式或权限设置。")
    if code in (errno.EACCES, errno.EPERM):
        if system.MAC:
            return (tr("没有访问该文件或设备的权限{suffix}。请在 macOS「系统设置 → 隐私与安全性 → 文件与文件夹」中允许 ClassicDrop 访问可移动宗卷和对应文件夹。", suffix=suffix))
        return tr("没有访问该文件或设备的权限{suffix}。请检查文件是否为只读、是否被杀毒软件拦截，或关闭占用程序后重试。", suffix=suffix)
    if code == errno.ENOENT:
        return tr("找不到所需的文件或文件夹{suffix}。可能已被移动、删除，或设备已断开连接，请刷新后重试。", suffix=suffix)
    if code in (errno.EIO, errno.ENXIO, errno.ENODEV):
        return tr("无法读写设备，iPod 可能已断开连接、数据线接触不良或磁盘存在读写错误。请重新插紧数据线后点「刷新」。")
    if code == errno.EBUSY:
        return tr("设备或文件正被其他程序占用，暂时无法操作{suffix}。请关闭占用程序后重试。", suffix=suffix)
    if code == errno.ENAMETOOLONG:
        return tr("文件路径或文件名过长，系统无法处理。请先缩短文件夹或歌曲文件名后再试。")
    if code == errno.EEXIST:
        return tr("目标位置已存在同名文件，已停止覆盖以防数据丢失。请刷新后重试。")
    if code in (errno.EISDIR, errno.ENOTDIR):
        return tr("文件路径类型不正确（文件与文件夹不匹配），请重新选择后再试。")
    if code == errno.ETIMEDOUT:
        return tr("连接或操作超时，请检查网络或设备连接后重试。")

    err_code = f"WinError {win}" if win is not None else f"Errno {code}"
    return tr("系统读写操作失败（{err_code}），请检查设备连接、磁盘状态或权限后重试。", err_code=err_code)


def _clean_ffmpeg_message(text):
    marker = tr("处理音频失败。\n")
    if marker not in text:
        return text
    head, tail = text.split(marker, 1)
    # Only replace raw FFmpeg internal diagnostics (e.g. "[alac @ 0x...] ..."); keep plain messages intact.
    if not re.search(r"\[[^\]]+@\s*0x[0-9a-fA-F]+\]|Invalid data found|Error (while|processing)|Terminating thread", tail):
        return text
    return tr("{head}处理音频失败：音频文件可能已损坏、编码异常或暂不支持转换。详细解码日志已记录，点右下角「反馈」可查看。", head=head)


def friendly_error(exc):
    """Turn low-level OS, network, and format exceptions into clear Chinese messages for users.

    Already-human messages (ValueError, custom OSError without errno/winerror, etc.) pass through cleanly,
    while diagnostics.remember() continues storing the full raw exception and traceback for logs/feedback.
    """
    if isinstance(exc, HTTPError):
        if exc.code in (403, 429):
            return tr("服务器暂时限制访问或请求过于频繁（HTTP {code}），请稍后再试。", code=exc.code)
        if exc.code == 404:
            return tr("服务器上找不到请求的资源（HTTP 404），请稍后再试。")
        if exc.code >= 500:
            return tr("服务器暂时繁忙（HTTP {code}），请稍后再试。", code=exc.code)
        return tr("网络请求失败（HTTP {code}），请稍后再试。", code=exc.code)
    if isinstance(exc, URLError):
        reason = exc.reason
        if isinstance(reason, TimeoutError):
            return tr("网络连接超时，请检查网络或代理设置后重试。")
        if isinstance(reason, BaseException):
            translated = friendly_error(reason)
            if translated and translated != str(reason):
                return translated
        return tr("网络连接失败，请检查网络或代理设置后重试。")
    if isinstance(exc, ssl.SSLError):
        return tr("安全连接（HTTPS）验证失败，请检查系统时间、代理或网络环境。")
    if isinstance(exc, socket.gaierror):
        return tr("无法解析服务器地址，请检查网络连接或 DNS 设置。")
    if isinstance(exc, TimeoutError):
        return tr("连接或操作超时，请检查网络或设备连接后重试。")
    if isinstance(exc, ConnectionError):
        return tr("网络连接被中断或拒绝，请检查网络或代理设置后重试。")
    name = type(exc).__name__
    module = type(exc).__module__
    if name == "UnidentifiedImageError":
        return tr("无法识别这张图片，请选择有效的 JPG、PNG 等常见图片文件。")
    if name == "DecompressionBombError":
        return tr("这张图片分辨率过大，已停止读取以保护内存。请换一张较小的图片。")
    if isinstance(exc, zipfile.BadZipFile):
        return tr("压缩包损坏或格式无效，无法读取。")
    if isinstance(exc, (json.JSONDecodeError, plistlib.InvalidFileException)):
        return tr("数据或配置文件格式损坏，无法解析。")
    if isinstance(exc, UnicodeDecodeError):
        return tr("文件内容编码无法识别，无法正常读取。")
    if module.startswith("mutagen"):
        return tr("无法读取该音频文件的格式或标签信息，文件可能已损坏或格式不受支持。")
    if isinstance(exc, OSError):
        translated = _friendly_os_error(exc)
        if translated:
            return translated
        raw_os = str(exc)
        low_os = raw_os.lower()
        if "image file is truncated" in low_os or "broken data stream" in low_os or "decoder" in low_os:
            return tr("图片文件数据不完整或已损坏，无法读取。")
        return raw_os or tr("系统读写操作失败，请重试。")
    if isinstance(exc, MemoryError):
        return tr("电脑可用内存不足，操作无法完成。请关闭部分程序或分批导入后再试。")

    text = str(exc).strip()
    if isinstance(exc, ValueError):
        return _clean_ffmpeg_message(text) if text else tr("输入或文件数据无效，操作未能完成。")
    if text:
        if type(exc).__module__ == "builtins" and not isinstance(exc, RuntimeError):
            return tr("程序遇到了意外错误（{text}）。请重试，若反复出现可点「反馈」提交日志。", text=text)
        return text
    return tr("程序遇到了意外错误（{name}）。请重试，若反复出现可点「反馈」提交日志。", name=name)
