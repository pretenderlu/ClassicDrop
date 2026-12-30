"""Move only library-owned music to private slots until the database commits."""

import base64
import hashlib
import json
import os
import plistlib
import re
import stat
from pathlib import Path

import cpuarch
import diagnostics
import system
from progress import counted
cpuarch.import_wasmtime()
from iPodDB.sidecars import (MAX_SIDECAR_BYTES, genius_playlist_number, is_playback_sidecar, otg_number,
                             parse_itunes_stats, parse_otg_playlist, parse_play_counts_plist, remap_genius_playlist,
                             remap_playback_sidecar)
from iPodDB.SQLiteDB.genius import GeniusData, GeniusDatabase, parse_genius_database, serialize_genius_database
from library import DB, MEDIA_SUFFIXES, MUSIC, STAGE, fingerprint, inside, write_file
from i18n import tr

GENIUS = "Extras.itdb"
MAX_GENIUS = 128 * 1024 * 1024


def genius_source(device, removed):
    """What the engine needs to delete songs that iTunes gave Genius identities.

    Returns the Genius database to hand to the engine and the bytes now on the iPod, or (None, None) when no
    removed song has such an identity. The engine drops the removed songs from the database, which is then
    published with the library. An iPod without the file has nothing to drop, so the engine is given an
    empty database and its output is not written.
    """
    if not any(t.ipod and t.ipod.genius_id for t in device.library.snapshot.tracks if t.track_id in removed):
        return None, None
    path = inside(device.root, "iPod_Control/iTunes/" + GENIUS)
    if not path.exists():
        return serialize_genius_database(GeniusDatabase(GeniusData())), None
    if not path.is_file() or path.stat().st_size > MAX_GENIUS:
        raise ValueError(tr("iPod 上的 Genius 数据（Extras.itdb）无法读取，已停止删除。"))
    data = path.read_bytes()
    try:
        parse_genius_database(data)
    except Exception as error:
        raise ValueError(tr("iPod 上的 Genius 数据（Extras.itdb）已损坏，已停止删除。\n{error}", error=error)) from error
    return data, data


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _sidecars(device):
    parent = inside(device.root, DB).parent
    return {p.name: inside(device.root, p.relative_to(device.root))
            for p in parent.iterdir() if is_playback_sidecar(p.name)}


def _remap(name, data, before, after, old_ids, new_ids):
    if not data:
        return data
    if genius_playlist_number(name) is not None:
        return remap_genius_playlist(data, tuple(t.ipod.db_track_id for t in before),
                                     tuple(t.ipod.db_track_id for t in after))
    if data[:4] in (b"mhdp", b"pdhm"):
        return remap_playback_sidecar(data, old_ids, new_ids)
    if data[:4] in (b"mhpo", b"ophm"):
        return _remap_otg(name, data, old_ids, new_ids)
    if name.casefold() == "playcounts.plist":
        counts = parse_play_counts_plist(data)
        deleted = {t.ipod.db_track_id for t in before} - {t.ipod.db_track_id for t in after}
        if not any(row.persistent_id in deleted for row in counts.entries):
            return data
        root = plistlib.loads(data)
        root["tracks"] = [v for v, row in zip(root["tracks"], counts.entries, strict=True)
                          if row.persistent_id not in deleted]
        fmt = plistlib.FMT_BINARY if data.startswith(b"bplist") else plistlib.FMT_XML
        return plistlib.dumps(root, fmt=fmt, sort_keys=False)
    if name.casefold() == "itunesstats":
        return _remap_itunes_stats(data, old_ids, new_ids)
    raise ValueError(tr("无法识别播放记录格式。"))


def _remap_otg(name, data, old_ids, new_ids):
    """An On-The-Go playlist with its positions moved to the songs that remain.

    A file that can't be read, or that names positions past the end of the library, was written for another
    library (another program removed songs, say), so none of its positions can be trusted. It no longer stops the
    removal; the PC backup keeps it. OTGPlaylistInfo is left empty instead of removed: it is the switch for the
    saved On-The-Go playlists (OTGPlaylistInfo_1 and on, not read without it), and the firmware itself leaves it
    empty. A numbered file is removed.
    """
    try:
        stale = any(position >= len(old_ids) for position in parse_otg_playlist(data).positions)
        why = "列表中的位置超出曲库"
    except ValueError as error:
        stale, why = True, str(error)
    if not stale:
        return remap_playback_sidecar(data, old_ids, new_ids)
    switch = otg_number(name) == 0
    diagnostics.log.warning("%s 无法对应当前曲库（%s），备份到电脑后%s", name, why,
                            "清空（保留空文件，已保存的 On-The-Go 歌单照常保留）" if switch else "从 iPod 移除")
    return b"" if switch else None


_STATS_MINIMUM = {3: 18, 4: 32}  # shortest row of the 24-bit and 32-bit layouts


def _complete_stats_rows(data, word):
    """How many rows of one layout are complete, up to the count in the header (salvages a cut-off file)."""
    count = int.from_bytes(data[:word], "little")
    offset, rows = word * 2, 0
    while rows < count and offset + word <= len(data):
        width = int.from_bytes(data[offset:offset + word], "little")
        if width < _STATS_MINIMUM[word] or offset + width > len(data):
            break
        offset += width
        rows += 1
    return rows


def _remap_itunes_stats(data, old_ids, new_ids):
    """The shuffle's play counts, skips and bookmarks, one row per song in library order, without the removed songs.

    Never stops a removal: a file whose rows can't be matched to songs is retired (None; the PC backup keeps it),
    since rows left in place would be read as the counts of the songs that moved up.
    """
    if int.from_bytes(data[:3], "little") == 0:
        return data  # no rows in either layout, nothing to keep in step
    try:
        counts = parse_itunes_stats(data)
        word = 3 if counts.format == "iTunesStats24" else 4
        rows = len(counts.entries)
        tail = counts.trailing_data
    except ValueError as error:
        found = {word: _complete_stats_rows(data, word) for word in (3, 4)}
        usable = [word for word, rows in found.items() if rows]
        if len(usable) != 1:
            diagnostics.log.warning("iTunesStats 无法识别（%s），备份到电脑后从 iPod 移除，shuffle 会重新记录", error)
            return None
        word = usable[0]
        rows = found[word]
        tail = b""  # the cut-off row
        diagnostics.log.warning("iTunesStats 不完整（文件头写 %d 条，完整的 %d 条），保留完整的记录",
                                int.from_bytes(data[:word], "little"), rows)
    if rows > len(old_ids):
        diagnostics.log.warning("iTunesStats 有 %d 条记录，多于曲库的 %d 首歌，无法对应，备份到电脑后从 iPod 移除",
                                rows, len(old_ids))
        return None
    offset = word * 2
    keep = set(new_ids)
    kept = []
    for identity in old_ids[:rows]:
        size = int.from_bytes(data[offset:offset + word], "little")
        if identity in keep:
            kept.append(data[offset:offset + size])
        offset += size
    return len(kept).to_bytes(word, "little") + data[word:2 * word] + b"".join(kept) + tail


def _music_file(device, location):
    parts = Path(location).parts
    if (len(parts) == 4 and "/".join(parts[:2]).casefold() == MUSIC.casefold()
            and re.fullmatch(r"F[0-9]{2}", parts[2], re.I) and Path(parts[3]).suffix.lower() in MEDIA_SUFFIXES):
        return inside(device.root, location)
    return None


def _file_stamp(path):
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def removal_receipt(device, desired, after_hash, report, genius=None):
    """genius is the Genius database before and after the removal, when the iPod keeps one that changes."""
    before, after = device.library.snapshot.tracks, desired.tracks
    old_ids, new_ids = tuple(t.track_id for t in before), tuple(t.track_id for t in after)
    keep = set(new_ids)
    protected = {_music_file(device, t.metadata.location) for t in after if t.metadata.location}
    media = {}
    for track in before:
        if track.track_id in keep:
            continue
        path = _music_file(device, track.metadata.location)
        if path is None or path in protected or path in media or not path.exists():
            continue
        if not path.is_file():
            raise ValueError(tr("音频文件不可用，已停止删除：{name}", name=path.name))
        stamp = _file_stamp(path)
        if stamp[0] != track.size_bytes:
            diagnostics.log.warning(
                "音频文件大小与曲库记录不符，仍按实际文件继续删除：%s（曲库 %d 字节，磁盘 %d 字节）",
                path.name, track.size_bytes, stamp[0],
            )
        media[path] = [path.relative_to(device.root).as_posix(), stamp]
    updates = {}
    for name, path in _sidecars(device).items():
        stats = name.casefold() == "itunesstats"
        if stats and path.is_file() and path.stat().st_size > MAX_SIDECAR_BYTES:
            diagnostics.log.warning("iTunesStats 有 %d 字节，超出读取上限，备份到电脑后从 iPod 移除", path.stat().st_size)
            updates[name] = [fingerprint(path), None, system.is_readonly(path.stat())]
            continue
        if not path.is_file() or path.stat().st_size > MAX_SIDECAR_BYTES:
            raise ValueError(tr("无法核对设备上的播放记录：{name}", name=name))
        data = path.read_bytes()
        try:
            result = _remap(name, data, before, after, old_ids, new_ids)
        except ValueError as error:
            raise ValueError(tr("无法保留《{name}》的播放记录，已停止删除。\n{error}", name=name, error=error)) from error
        if result == data:
            new = "same"
        elif result is None:
            new = None
        else:
            new = base64.b64encode(result).decode("ascii")
        readonly = system.is_readonly(path.stat())
        updates[name] = [_digest(data), new, readonly]
    if genius is not None:
        old, new = genius
        path = inside(device.root, "iPod_Control/iTunes/" + GENIUS)
        readonly = system.is_readonly(path.stat())
        updates[GENIUS] = [_digest(old), "same" if new == old else base64.b64encode(new).decode("ascii"), readonly]
    report(tr("已核对 {n} 个独立音频文件。", n=len(media)))
    return dict(before=device.version, after=after_hash, guid=device.backup_key,
                media=list(media.values()), sidecars=updates)


def merge_receipt(device, after_hash, counts):
    """A receipt that retires Play Counts once its stars and plays are part of the committed library."""
    updates = {}
    for name, path in _sidecars(device).items():
        if not path.is_file() or path.stat().st_size > MAX_SIDECAR_BYTES:
            raise ValueError(tr("无法核对设备上的播放记录：{name}", name=name))
        data = path.read_bytes()
        readonly = system.is_readonly(path.stat())
        retire = name.casefold() == "play counts"
        if retire and data != counts:
            raise ValueError(tr("设备上的播放记录已变化，请刷新后重试。"))
        updates[name] = [_digest(data), None if retire else "same", readonly]
    return dict(before=device.version, after=after_hash, guid=device.backup_key, media=[], sidecars=updates)


def quarantine(device, receipt, report):
    slots = inside(device.root, STAGE + "/removed")
    slots.mkdir()
    count = len(receipt["media"])
    for i, (relative, stamp) in enumerate(receipt["media"]):
        path = inside(device.root, relative)
        if _file_stamp(path) != stamp:
            raise ValueError(tr("歌曲在操作期间已变化，请刷新后重试：{name}", name=path.name))
        if i % 100 == 0 or i + 1 == count:
            report(counted(tr("准备删除 {value}/{count} · {name}", value=i + 1, count=count, name=path.name), i + 1, count))
        path.rename(slots / str(i))
    files = _sidecars(device)
    if GENIUS in receipt["sidecars"]:
        files[GENIUS] = inside(device.root, "iPod_Control/iTunes/" + GENIUS)
    if (files.keys() != receipt["sidecars"].keys() or any(not path.is_file() for path in files.values()) or
            any(fingerprint(path) != receipt["sidecars"][name][0] for name, path in files.items())):
        raise ValueError(tr("设备上的播放记录已变化，请刷新后重试。"))


def checked_receipt(device, plan, backups, kind):
    for key in ("before", "after", "receipt"):
        if not re.fullmatch(r"[0-9a-f]{64}", plan[key]):
            raise ValueError(tr("操作记录的校验值无效。"))
    if backups is None:
        raise ValueError(tr("请在发起操作的电脑上打开「恢复中断操作」。"))
    path = Path(backups) / device.backup_key / plan["before"][:20] / (kind + "-" + plan["receipt"] + ".json")
    if not path.is_file():
        raise ValueError(tr("需要本次操作的电脑备份记录：{path}", path=path))
    data = path.read_bytes()
    if _digest(data) != plan["receipt"]:
        raise ValueError(tr("电脑上的操作记录未通过校验。"))
    receipt = json.loads(data)
    if (receipt["before"], receipt["after"], receipt["guid"]) != (plan["before"], plan["after"], device.backup_key):
        raise ValueError(tr("操作记录与设备曲库不匹配。"))
    return receipt, path.parent


def settle_removal(device, plan, backups, committed):
    receipt, _ = checked_receipt(device, plan, backups, "delete")
    slots = inside(device.root, STAGE + "/removed")
    if slots.exists():
        expected = {str(i) for i in range(len(receipt["media"]))}
        if any(p.name not in expected and not system.stage_junk(p) for p in slots.iterdir()):
            raise ValueError(tr("暂存目录中出现其他文件，请检查后再恢复。"))
    for i, (relative, stamp) in enumerate(receipt["media"]):
        slot = inside(device.root, STAGE + "/removed/" + str(i))
        if slot.exists():
            if not slot.is_file() or _file_stamp(slot) != stamp:
                raise ValueError(tr("暂存音频已改变，已保留：{relative}", relative=relative))
            if committed:
                try:
                    slot.unlink()
                except PermissionError:
                    if not system.is_readonly(slot.stat()):
                        raise
                    slot.chmod(slot.stat().st_mode | stat.S_IWUSR)
                    slot.unlink()
            else:
                target = inside(device.root, relative)
                if not system.WINDOWS and (target.exists() or target.is_symlink()):
                    raise FileExistsError(tr("原路径已存在文件，已保留暂存音频：{relative}", relative=relative))
                # Windows rename never overwrites a file recreated at the original path.
                slot.rename(target)
        elif not committed:
            original = inside(device.root, relative)
            if not original.is_file():
                raise ValueError(tr("暂存音频和原文件均不可用：{relative}", relative=relative))
    if slots.is_dir():
        system.clean_stage_junk(slots)
        slots.rmdir()
    if committed:
        _apply_sidecars(device, receipt["sidecars"])


def _apply_sidecars(device, updates):
    # Release the deleted music's space before allocating a replacement sidecar.
    part = inside(device.root, STAGE + "/sidecar.part")
    for name, (old, new, readonly) in updates.items():
        if new == "same":
            continue
        live = inside(device.root, "iPod_Control/iTunes/" + name)
        result = base64.b64decode(new, validate=True) if new is not None else None
        actual = fingerprint(live) if live.exists() else None
        wanted = _digest(result) if result is not None else None
        if actual == wanted:
            if readonly and result is not None:
                live.chmod(stat.S_IREAD)
            continue
        # FAT can lose the target entry mid-swap. Only finish a move proved by the checked PC receipt.
        if actual is None and part.is_file() and fingerprint(part) == wanted:
            part.rename(live)
            if readonly:
                live.chmod(stat.S_IREAD)
            continue
        if actual != old:
            raise ValueError(tr("播放记录已经改变，已保留现场：{name}", name=name))
        if result is not None:
            part.unlink(missing_ok=True)
            write_file(part, result)
            if fingerprint(part) != wanted:
                raise OSError(tr("播放记录写入校验失败：{name}", name=name))
        if readonly:
            live.chmod(stat.S_IWRITE)
        try:
            if result is None:
                live.unlink()
            else:
                os.replace(part, live)
        finally:
            if readonly and live.exists():
                live.chmod(stat.S_IREAD)
