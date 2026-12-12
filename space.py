"""Room a transfer needs on the iPod and in the computer's temp folder, and the batches it is split into.

Converted and retagged copies are staged in the temp folder until the batch is committed, and the cover
step keeps a working copy of every existing .ithmb shard there too. A send of thousands of songs used to
stage all of it at once, so it could fill the computer's disk long before the iPod was full.
"""
import errno
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import diagnostics
from i18n import tr

MB = 1024 * 1024
GB = 1024 * MB
AAC_STEREO = 256_000 // 8
AAC_MONO = 128_000 // 8
TAG_ROOM = 512 * 1024  # embedded cover, lyrics and tags written into each converted copy
VIDEO_AUDIO = 160_000 // 8
COVER_ROOM = 320 * 1024  # thumbnails a new cover adds to the .ithmb shards (classic: 320², 128², 56² and more)
DATABASE_ROOM = 64 * MB  # iTunesDB, SQLite, play counts and the journal written next to the songs
TEMP_RESERVE = 512 * MB  # left free for Windows and other programs while a batch is staged
MAX_BATCH_ITEMS = 500
MIN_BUDGET = 256 * MB


@dataclass(frozen=True)
class ItemSize:
    device: int  # bytes the item takes on the iPod
    temp: int  # bytes staged in the temp folder before the commit


@dataclass(frozen=True)
class Plan:
    batches: tuple  # tuples of indices into the items, in order
    device_bytes: int
    temp_bytes: int
    temp_free: int | None
    cover_reserve: int


class NoSpaceError(OSError):
    """A disk ran out of room; the message already names which one (no errno, so it is shown as is)."""


def human(size):
    size = max(0, int(size))
    if size >= GB:
        return f"{size / GB:.1f} GB"
    if size >= MB:
        return f"{size / MB:.0f} MB"
    return f"{max(1, size // 1024)} KB"


# Temp folder ---------------------------------------------------------------------------------------------

def temp_folder():
    return Path(tempfile.gettempdir())


def check_temp_folder(path, *, forbidden=()):
    """Return the resolved folder when ClassicDrop can stage files there, else raise ValueError."""
    folder = Path(path).expanduser()
    if not folder.is_absolute():
        raise ValueError(tr("请选择一个完整路径的文件夹。"))
    try:
        folder = folder.resolve(strict=True)
    except OSError:
        raise ValueError(tr("找不到这个文件夹：{path}", path=path)) from None
    if not folder.is_dir():
        raise ValueError(tr("这不是文件夹：{path}", path=path))
    for root in forbidden:
        try:
            if folder.is_relative_to(Path(root).resolve()):
                raise ValueError(tr("临时文件夹不能放在 iPod 上，请选择电脑上的磁盘。"))
        except OSError:
            continue
    try:
        with tempfile.NamedTemporaryFile(dir=folder, prefix="ClassicDrop-check-"):
            pass
    except OSError as exc:
        raise ValueError(tr("这个文件夹无法写入：{folder}\n{value}", folder=folder, value=diagnostics.friendly_error(exc))) from exc
    return folder


def apply_temp_folder(path):
    """Use path (empty for the system default) for every temp file the app makes from now on."""
    tempfile.tempdir = None
    if path:
        tempfile.tempdir = str(check_temp_folder(path))
    return temp_folder()


def free_space(path):
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None


# Errors --------------------------------------------------------------------------------------------------

def disk_full(exc):
    if not isinstance(exc, OSError) or isinstance(exc, NoSpaceError):
        return False
    return exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (39, 112)


def temp_full_message(folder=None, *, needed=None, free=None):
    folder = Path(folder) if folder else temp_folder()
    free = free_space(folder) if free is None else free
    lines = [tr("电脑临时文件夹所在的磁盘空间不足：{folder}", folder=folder)]
    if needed:
        lines.append(tr("这一步预计需要约 {value}，该磁盘只剩 {value2}。", value=human(needed), value2=human(free or 0)))
    elif free is not None:
        lines.append(tr("该磁盘只剩 {value}。", value=human(free)))
    lines.append(tr("这一批没有写入 iPod。请清理这个磁盘，或在「设置 → 传输 → 临时文件夹」换到空间更大的磁盘后重试。"))
    return "\n".join(lines)


def ipod_full_message(device_root, *, needed=None, done=None):
    free = free_space(device_root)
    lines = [tr("iPod 的可用空间不足。")]
    if needed:
        short = max(0, needed - (free or 0))
        lines.append(tr("这次传输预计需要约 {value}，iPod 只剩 {value2}，还差约 {value3}。", value=human(needed), value2=human(free or 0), value3=human(short)))
    elif free is not None:
        lines.append(tr("iPod 只剩 {value}。", value=human(free)))
    lines.append(done or tr("这次没有写入任何歌曲。请少选一些，或先在 iPod 上删掉不需要的内容后重试。"))
    return "\n".join(lines)


def backup_full_message(backups):
    free = free_space(backups)
    left = tr("，只剩 {value}", value=human(free)) if free is not None else ""
    return (tr("存放曲库备份的磁盘空间不足{left}：{backups}\n这一批没有写入 iPod。请清理这个磁盘，或在「工具与备份」里删掉旧备份后重试。", left=left, backups=backups))


def explain(exc, *, where, device_root=None, backups=None):
    """A NoSpaceError naming the disk for an out-of-space OSError, else None.

    where is the step that was running: "temp", "backup" or "ipod". A filename on the error wins over it.
    """
    if not disk_full(exc):
        return None
    name = getattr(exc, "filename", None) or getattr(exc, "filename2", None)
    if name:
        try:
            target = Path(os.fsdecode(name)).resolve()
            if device_root is not None and target.is_relative_to(Path(device_root).resolve()):
                where = "ipod"
            elif backups is not None and target.is_relative_to(Path(backups).resolve()):
                where = "backup"
            elif target.is_relative_to(temp_folder().resolve()):
                where = "temp"
        except (OSError, ValueError, TypeError):
            pass
    if where == "ipod" and device_root is not None:
        text = ipod_full_message(device_root, done=tr("iPod 已恢复到这一批开始之前的状态。请先删掉一些内容后重试。"))
    elif where == "backup" and backups is not None:
        text = backup_full_message(backups)
    else:
        text = temp_full_message()
    return NoSpaceError(text)


# Estimates -----------------------------------------------------------------------------------------------

def _read(song):
    """(seconds, info) of the item's audio, either None when its header cannot be read."""
    info = getattr(song, "video_info", None)
    if getattr(info, "duration", 0):
        return float(info.duration), None
    try:
        from audio_convert import READERS, source_audio
        if song.path.suffix.lower() not in READERS:
            return None, None
        info = source_audio(song.path).info
        length = float(info.length or 0)
        if song.cue is not None:
            length = song.cue.duration_seconds(length)
        return (length if length > 0 else None), info
    except Exception:
        return None, None


def _source_size(song):
    try:
        size = song.path.stat().st_size
    except OSError:
        return 0
    if song.cue is not None:
        total = max(1, getattr(song.cue, "total_tracks", 1) or 1)
        return size // total
    return size


def item_size(song, mode, *, staged, video_profile=None):
    """Bytes the reviewed song takes on the iPod and in the temp folder.

    staged says whether a copy is made in the temp folder (a conversion, or new tags / lyrics written into
    a copy). Errs on the large side: this guards against running out of room, not for an exact figure.
    """
    source = _source_size(song)
    if mode == "copy":
        size = source + (TAG_ROOM if staged else 0)
        return ItemSize(size, size if staged else 0)
    if mode in ("video-fit", "video-copy") or getattr(song, "is_video", False):
        ready = getattr(song, "preconverted", None)
        if ready is not None and getattr(ready, "size_bytes", 0):
            size = ready.size_bytes
        elif mode == "video-copy" or video_profile is None:
            size = source
        else:
            seconds, _ = _read(song)
            rate = video_profile.max_bitrate_kbps * 1000 // 8 + VIDEO_AUDIO
            size = int(seconds * rate * 1.1) if seconds else source
        size += TAG_ROOM
        return ItemSize(size, size)
    seconds, info = _read(song)
    channels = int(getattr(info, "channels", 2) or 2)
    preserve = getattr(song, "preserve_channels", False) and channels > 2
    if not preserve:
        channels = min(2, channels)
    if mode == "aac":
        from audio_convert import aac_bitrate
        rate = aac_bitrate(channels) / 8 if preserve else (AAC_STEREO if channels == 2 else AAC_MONO)
        size = int(seconds * rate * 1.05) if seconds else source
    else:
        from audio_convert import CD_ALAC_BITS, CD_ALAC_RATE, MAX_ALAC_BITS, MAX_ALAC_RATE
        if mode == "alac-cd":
            rate, bits = CD_ALAC_RATE, CD_ALAC_BITS
        elif mode == "alac-48":
            rate, bits = MAX_ALAC_RATE, MAX_ALAC_BITS
        else:
            rate = int(getattr(info, "sample_rate", 0) or 44100)
            bits = MAX_ALAC_BITS if (getattr(info, "bits_per_sample", 0) or 16) > 16 else 16
        pcm = int(seconds * rate * channels * bits / 8) if seconds else 0
        # ALAC is at most about 3/4 of the PCM it holds, and about the size of another lossless source.
        if preserve:
            size = int(pcm * 1.05) if pcm else source
        else:
            size = min(int(pcm * 0.75), int(source * 1.15)) if pcm and source else (int(pcm * 0.75) or source)
    size += TAG_ROOM
    return ItemSize(size, size)


def cover_reserve(device):
    """Temp room the cover step takes: a copy of every .ithmb shard and the new shards built from them."""
    try:
        from native_covers import cover_layout
        if cover_layout(device) is None:
            return 0
    except Exception:
        return 0
    folder = Path(device.root) / "iPod_Control" / "Artwork"
    shards = 0
    try:
        for path in folder.glob("*.ithmb"):
            try:
                shards += path.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return 2 * shards + 64 * MB


def plan(sizes, *, device_root, cover_bytes=0, temp_free=None, max_items=MAX_BATCH_ITEMS):
    """Split items with these ItemSizes into batches that fit the temp folder, or raise NoSpaceError.

    temp_free defaults to the free space of the temp folder now. Each batch is committed and its temp files
    removed before the next one is staged, so the temp folder only has to hold one batch at a time.
    """
    sizes = tuple(sizes)
    device_bytes = sum(s.device for s in sizes)
    temp_bytes = sum(s.temp for s in sizes)
    ipod_free = free_space(device_root)
    needed_on_ipod = device_bytes + DATABASE_ROOM + (COVER_ROOM * len(sizes) if cover_bytes else 0)
    if ipod_free is not None and needed_on_ipod > ipod_free:
        raise NoSpaceError(ipod_full_message(device_root, needed=needed_on_ipod))
    if temp_free is None:
        temp_free = free_space(temp_folder())
    if temp_free is None:
        budget = None
    else:
        budget = temp_free - cover_bytes - TEMP_RESERVE
        largest = max((s.temp for s in sizes), default=0)
        if largest and budget < largest:
            raise NoSpaceError(temp_full_message(needed=largest + cover_bytes + TEMP_RESERVE, free=temp_free))
        if budget < MIN_BUDGET and temp_bytes > max(budget, 0):
            raise NoSpaceError(temp_full_message(needed=min(temp_bytes, MIN_BUDGET) + cover_bytes + TEMP_RESERVE,
                                                 free=temp_free))
        # Keep each batch well under the room left so other programs writing meanwhile are no problem.
        budget = max(largest, int(budget * 0.8))
    batches, current, staged = [], [], 0
    for index, size in enumerate(sizes):
        over = budget is not None and current and staged + size.temp > budget
        if over or len(current) >= max_items:
            batches.append(tuple(current))
            current, staged = [], 0
        current.append(index)
        staged += size.temp
    if current:
        batches.append(tuple(current))
    return Plan(tuple(batches), device_bytes, temp_bytes, temp_free, cover_bytes)
