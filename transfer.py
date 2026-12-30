"""Publish an already-verified iPod database after its audio and companion files are durable."""

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from audio_convert import prepared_files, supported_audio_mode
import cpuarch
import diagnostics
import shuffle_db
import space
import system
from progress import Cancelled, check, committing, copied, counted, in_batch
cpuarch.import_wasmtime()
from iPodDB.library import FileDependency, IPodLibrary, PreparedLyrics, WriteResources
from library import (CDB, DB, EMPTY_SD_DIGEST, MUSIC, PLAY_COUNTS, SD, SQLITE_DIR, SQLITE_NAMES, STAGE, Device, delete_playlist,
                     append_tracks, editable_playlist, fingerprint, inside, is_managed_media, is_podcast, is_video,
                     listening, playlist_edit, playlist_entries, prepared_database, read_sqlite_sources,
                     remember_guid, select_additions, validate_playlist_name, with_listening, without_tracks,
                     write_file)
from lyrics import (DEFAULT_LYRICS_MODE, LYRICS_MODES, clean_lyrics, has_timestamps, mp3_needs_v23_lyrics,
                    normalize_newlines, read_embedded_lyrics, supports_embedded_lyrics, write_embedded_lyrics)
from native_covers import COVER_MODES, DEFAULT_COVER_MODE, prepare_covers, publish_covers, settle_covers
from removal import (GENIUS, checked_receipt, genius_source, merge_receipt, quarantine, removal_receipt,
                     settle_removal)
from i18n import tr

NEW_FILE = re.compile(r"iPod_Control/Music/F\d{2}/CD[0-9A-F]{12}\.(?:mp3|m4a|m4b|wav|m4v)", re.I)
ALLOWED_EXTRAS = {SD, *(f"{SQLITE_DIR}/{name}" for name in SQLITE_NAMES)}
REPLACE_JOURNAL = "iPod_Control/iTunes/ClassicDrop.replace.json"
LYRICS_STAGE = "iPod_Control/iTunes/ClassicDrop.lyrics-stage"
_LYRICS_ORIG_FILE = re.compile(r"old-\d+\.[a-z0-9]{1,5}", re.I)
_SHA256 = re.compile(r"[0-9a-f]{64}")
RESTORE_SUFFIX = ".classicdrop-restore"
DEFAULT_BACKUP_KEEP = 30
MANUAL_BACKUP_KEEP = 5


@dataclass(frozen=True)
class BackupSummary:
    total_bytes: int
    total_snapshots: int
    removable_snapshots: int
    removable_bytes: int
    skipped_pending_device: bool = False


def format_bytes(size):
    """Human-readable byte size for backup summaries and cleanup prompts."""
    if not size or size <= 0:
        return "0 KB"
    if size < 1024 * 1024:
        return f"{max(1, round(size / 1024))} KB"
    if size < 1024 ** 3:
        return f"{size / (1024 * 1024):.1f} MB"
    return f"{size / (1024 ** 3):.2f} GB"


def _path_bytes(path):
    """Sum regular file sizes beneath path without following symlinks."""
    if path.is_symlink():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    if path.is_dir():
        for dirpath, _, filenames in os.walk(path, followlinks=False):
            base = Path(dirpath)
            for name in filenames:
                fp = base / name
                try:
                    if not fp.is_symlink():
                        total += fp.stat().st_size
                except OSError:
                    pass
    return total


def _snapshot_mtime(path):
    """Recency timestamp of a backup directory or photo backup file."""
    try:
        latest = path.stat().st_mtime
    except OSError:
        return 0.0
    if path.is_dir() and not path.is_symlink():
        try:
            for child in path.iterdir():
                if not child.is_symlink():
                    try:
                        latest = max(latest, child.stat().st_mtime)
                    except OSError:
                        pass
        except OSError:
            pass
    return latest


def _device_pending_refs(device):
    """Return (has_pending, music_backup_keys, photo_backup_shas) for an active device."""
    if device is None:
        return False, frozenset(), frozenset()
    root = Path(device.root)
    pending = has_pending_recovery(root)
    music_keys = set()
    photo_shas = set()
    stage_plan = root / STAGE / "plan.json"
    if stage_plan.is_file():
        try:
            data = json.loads(stage_plan.read_text(encoding="utf8"))
            before = data.get("before")
            if isinstance(before, str) and before:
                music_keys.add(before[:20])
        except (OSError, ValueError):
            pass
    from native_photos import PHOTO_STAGE
    photo_plan = root / PHOTO_STAGE / "plan.json"
    if photo_plan.is_file():
        try:
            data = json.loads(photo_plan.read_text(encoding="utf8"))
            before = data.get("before")
            if isinstance(before, str) and before:
                photo_shas.add(before)
        except (OSError, ValueError):
            pass
    return pending, frozenset(music_keys), frozenset(photo_shas)


def _plan_device_prune(dev_dir, keep, *, protected_keys=frozenset(), protected_photo_shas=frozenset()):
    """Inspect one device's backup directory and return (total_bytes, total_snaps, rem_dirs, rem_photos)."""
    music_dirs = []
    photo_files = []
    try:
        for entry in dev_dir.iterdir():
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if entry.name == "Photos":
                    try:
                        for p in entry.iterdir():
                            if not p.is_symlink() and p.is_file() and p.name.startswith("Photo Database-"):
                                photo_files.append(p)
                    except OSError:
                        pass
                else:
                    music_dirs.append(entry)
    except OSError:
        return 0, 0, [], []

    music_dirs.sort(key=lambda p: (_snapshot_mtime(p), p.name), reverse=True)
    photo_files.sort(key=lambda p: (_snapshot_mtime(p), p.name), reverse=True)

    rem_dirs = [d for d in music_dirs[keep:] if d.name not in protected_keys]
    rem_photos = [
        p for p in photo_files[keep:]
        if p.name[len("Photo Database-"):] not in protected_photo_shas
    ]
    total_snaps = len(music_dirs) + len(photo_files)
    total_bytes = _path_bytes(dev_dir)
    return total_bytes, total_snaps, rem_dirs, rem_photos


def _backup_device_dirs(backups_root, *, device=None, all_devices=False):
    root = Path(backups_root)
    if not root.is_dir() or root.is_symlink():
        return []
    if all_devices:
        try:
            return sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            return []
    if device is not None:
        target = root / device.backup_key
        if target.is_dir() and not target.is_symlink():
            return [target]
    return []


def backup_summary(backups_root, *, device=None, keep=MANUAL_BACKUP_KEEP, all_devices=True):
    """Measure backup disk usage and how many old snapshots can be safely pruned."""
    keep = max(1, int(keep))
    dev_dirs = _backup_device_dirs(backups_root, device=device, all_devices=all_devices)
    pending, p_music, p_photo = _device_pending_refs(device)
    active_key = device.backup_key if device is not None else None

    total_bytes = total_snaps = rem_snaps = rem_bytes = 0
    skipped_pending = False
    for dev_dir in dev_dirs:
        is_active = active_key is not None and dev_dir.name == active_key
        d_bytes, d_snaps, rem_dirs, rem_photos = _plan_device_prune(
            dev_dir, keep,
            protected_keys=p_music if is_active else frozenset(),
            protected_photo_shas=p_photo if is_active else frozenset(),
        )
        total_bytes += d_bytes
        total_snaps += d_snaps
        if is_active and pending:
            skipped_pending = True
            continue
        rem_snaps += len(rem_dirs) + len(rem_photos)
        rem_bytes += sum(_path_bytes(d) for d in rem_dirs) + sum(_path_bytes(p) for p in rem_photos)

    return BackupSummary(
        total_bytes=total_bytes,
        total_snapshots=total_snaps,
        removable_snapshots=rem_snaps,
        removable_bytes=rem_bytes,
        skipped_pending_device=skipped_pending,
    )


def _rmtree_backup(path):
    def _onexc(func, target, _exc):
        os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
        func(target)
    shutil.rmtree(path, onexc=_onexc)


def prune_backups(backups_root, *, device=None, keep=DEFAULT_BACKUP_KEEP, all_devices=False,
                  protected_keys=frozenset(), protected_photo_shas=frozenset()):
    """Delete oldest backup snapshots beyond `keep` per device, returning (removed_count, freed_bytes).

    Strictly refuses to prune any backup of a connected device that has pending recovery journals.
    """
    keep = max(1, int(keep))
    dev_dirs = _backup_device_dirs(backups_root, device=device, all_devices=all_devices)
    pending, p_music, p_photo = _device_pending_refs(device)
    active_key = device.backup_key if device is not None else None

    removed = 0
    freed = 0
    for dev_dir in dev_dirs:
        is_active = active_key is not None and dev_dir.name == active_key
        if is_active and pending:
            continue
        prot_m = (frozenset(protected_keys) | p_music) if is_active else frozenset(protected_keys)
        prot_p = (frozenset(protected_photo_shas) | p_photo) if is_active else frozenset(protected_photo_shas)
        _, _, rem_dirs, rem_photos = _plan_device_prune(
            dev_dir, keep, protected_keys=prot_m, protected_photo_shas=prot_p,
        )
        for d in rem_dirs:
            if d.is_symlink():
                continue
            size = _path_bytes(d)
            try:
                _rmtree_backup(d)
                removed += 1
                freed += size
            except OSError as exc:
                diagnostics.log.warning("删除旧曲库备份目录失败 %s：%s", d.name, exc)
        for p in rem_photos:
            if p.is_symlink():
                continue
            size = _path_bytes(p)
            try:
                p.chmod(stat.S_IWRITE | stat.S_IREAD)
                p.unlink()
                removed += 1
                freed += size
            except OSError as exc:
                diagnostics.log.warning("删除旧照片库备份失败 %s：%s", p.name, exc)
    return removed, freed


def has_pending_recovery(root):
    """Return True if the device has any unfinished music, photo, lyrics, or replacement journal."""
    from native_photos import PHOTO_STAGE
    root = Path(root)
    return (
        (root / STAGE).exists()
        or (root / PHOTO_STAGE).exists()
        or (root / LYRICS_STAGE).exists()
        or (root / REPLACE_JOURNAL).exists()
    )


def can_recover_incomplete_shuffle(device):
    """Recognize an explicit recovery path, not permission for a new device write."""
    return bool(
        device.synthesized_db
        and device.readonly_reason == "shuffle_incomplete"
        and (device.root / STAGE / "plan.json").is_file()
    )


@contextmanager
def device_lock(device, *, recovery=False):
    incomplete_recovery = recovery and can_recover_incomplete_shuffle(device)
    if not device.writable and not incomplete_recovery:
        raise ValueError(tr("设备处于只读状态，无法写入。"))
    path = inside(device.root, "iPod_Control/iTunes/iTunesLock")
    lock_target = inside(device.root, device.lock_target_relative)
    if incomplete_recovery and not lock_target.is_file():
        # The companion file may be missing mid-swap. Hold the journal instead;
        # recover_interrupted releases the read handle before settling the journal.
        lock_target = _stage_file(device, "plan.json")
    elif (device.synthesized_db and device.shuffle_sd_digest == EMPTY_SD_DIGEST
          and not lock_target.exists() and not lock_target.is_symlink()):
        # A blank shuffle has no iTunesSD yet. The lock needs a file to hold; the commit replaces this empty one.
        lock_target.parent.mkdir(parents=True, exist_ok=True)
        with lock_target.open("xb"):
            pass
    with system.lock_file(path, lock_target) as release_database:
        if device.synthesized_db:
            # Recovery checks the on-disk transaction rather than expecting the
            # companion database to still match the pre-transaction snapshot.
            journal_recovery = recovery and _stage_file(device, "plan.json").is_file()
            device.assert_shuffle_baseline(check_sd=not journal_recovery)
        elif fingerprint(inside(device.root, device.db_relative)) != device.version:
            raise ValueError(tr("读取后曲库已改变。请刷新设备，再传入歌曲。"))
        yield release_database


def backup_bytes(destination, data, digest):
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists():
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
            temp = Path(stream.name)
        try:
            with temp.open("wb") as out:
                out.write(data)
                out.flush()
                system.flush_to_disk(out.fileno())
            if fingerprint(temp) != digest:
                raise OSError(tr("电脑上的备份校验失败。"))
            os.replace(temp, destination)
        finally:
            temp.unlink(missing_ok=True)
    if fingerprint(destination) != digest:
        raise OSError(tr("电脑上的备份文件未通过校验：{destination}", destination=destination))
    try:
        os.utime(destination, None)
        os.utime(destination.parent, None)
    except OSError:
        pass
    return destination


def _stage_file(device, name):
    return inside(device.root, f"{STAGE}/{name}")


def _retire_play_counts(device, digest):
    """Remove the Play Counts file whose stars and plays the committed library now contains.

    A file with other content was written by the iPod since then and is left alone.
    """
    file = inside(device.root, PLAY_COUNTS)
    if file.is_file() and fingerprint(file) == digest:
        file.chmod(stat.S_IWRITE)
        file.unlink()


def _publish_extras(device, extra_records, extra_bytes):
    """Atomically write companion databases (SQLite set for nano 5-7G, or iTunesSD for shuffle)."""
    part = _stage_file(device, "extra.part")
    for rel, old_sha, new_sha, _ in extra_records:
        if rel not in ALLOWED_EXTRAS:
            raise ValueError(tr("伴随曲库路径无效：{rel}", rel=rel))
        target = inside(device.root, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        part.unlink(missing_ok=True)
        write_file(part, extra_bytes[rel])
        actual_old = fingerprint(target) if target.is_file() else None
        if fingerprint(part) != new_sha or actual_old != old_sha:
            raise OSError(tr("伴随曲库写入前未通过校验：{name}", name=target.name))
        os.replace(part, target)


def _settle_extras(device, extra_records, backup_dir, committed, part=None):
    """Verify published companion files on commit, or restore originals from PC backup on rollback.

    A file that is missing altogether was caught in the middle of being swapped (FAT drops the old directory
    entry before the new one arrives) and is restored like one that already holds the new content.
    part is where a restored file is staged; it has to lie in the stage folder of the journal being settled.
    """
    part = part or _stage_file(device, "extra.part")
    for rel, old_sha, new_sha, backup_name in reversed(extra_records):
        if rel not in ALLOWED_EXTRAS:
            raise ValueError(tr("伴随曲库恢复记录路径无效：{rel}", rel=rel))
        target = inside(device.root, rel)
        actual = fingerprint(target) if target.is_file() else None
        wanted = new_sha if committed else old_sha
        if actual == wanted:
            continue
        if committed or actual not in (new_sha, None):
            raise OSError(tr("伴随曲库文件已变化，保留恢复记录：{name}", name=target.name))
        if old_sha is None:
            target.unlink(missing_ok=True)
        else:
            if backup_dir is None or not backup_name:
                raise ValueError(tr("请在发起操作的电脑上打开「恢复中断操作」。"))
            data = (backup_dir / backup_name).read_bytes()
            if hashlib.sha256(data).hexdigest() != old_sha:
                raise OSError(tr("电脑上的伴随曲库备份未通过校验：{backup_name}", backup_name=backup_name))
            target.parent.mkdir(parents=True, exist_ok=True)
            part.unlink(missing_ok=True)
            write_file(part, data)
            if fingerprint(part) != old_sha:
                raise OSError(tr("恢复伴随曲库时校验失败：{name}", name=target.name))
            os.replace(part, target)


def library_swap_pending(root):
    """Whether the device carries the journal of a commit that swaps the main library.

    A power cut inside that swap leaves no iTunesDB to recognize the iPod by; the journal is what remains.
    """
    root = Path(root)
    return any((root / stage / "plan.json").is_file() for stage in (STAGE, LYRICS_STAGE))


def _media_matches(root, rel, size, digest):
    path = inside(root, rel)
    return path.is_file() and path.stat().st_size == size and fingerprint(path) == digest


def _swap_was_last_step(root, stage, plan):
    """Whether everything else the journal lists is in place, as it is once only the library swap remains.

    Media and companion files are published and verified before the library is swapped. If one of them is
    missing or differs, the library went missing for some other reason and the staged one must not be installed.
    """
    try:
        for entry in plan.get("files", ()):
            rel = entry[0]
            if stage == STAGE and not NEW_FILE.fullmatch(rel):
                return False
            size, digest = entry[1:3] if stage == STAGE else entry[3:5]
            if not _media_matches(root, rel, size, digest):
                return False
        for rel, _old_sha, new_sha, _backup_name in plan.get("extras", ()):
            if rel not in ALLOWED_EXTRAS:
                return False
            target = inside(root, rel)
            if not target.is_file() or fingerprint(target) != new_sha:
                return False
    except (OSError, ValueError, TypeError, IndexError):
        return False
    return True


def _library_backup(backups, name, digest):
    """The PC backup of the library file with this SHA-256, whichever device folder it was filed under."""
    if backups is None:
        return None
    try:
        candidates = sorted(Path(backups).glob(f"*/{digest[:20]}/{name}"))
    except OSError:
        return None
    for candidate in candidates:
        try:
            if candidate.is_file() and not candidate.is_symlink() and fingerprint(candidate) == digest:
                return candidate
        except OSError:
            continue
    return None


def _repair_swap(root, stage, backups):
    journal = inside(root, f"{stage}/plan.json")
    if not journal.is_file() or journal.stat().st_size > 32 * 1024 * 1024:
        return None
    try:
        plan = json.loads(journal.read_text(encoding="utf8"))
    except ValueError:
        return None  # the usual recovery reports an unreadable journal
    if not isinstance(plan, dict) or plan.get("synthesized"):
        return None  # a shuffle that only had iTunesSD has no library to lose
    db_rel = plan.get("db") or DB
    before, after = plan.get("before"), plan.get("after")
    if db_rel not in (DB, CDB) or not all(isinstance(v, str) and _SHA256.fullmatch(v) for v in (before, after)):
        return None
    live = inside(root, db_rel)
    if live.exists():
        return None
    folder = journal.parent
    staged = inside(root, f"{stage}/new.db")
    with system.lock_file(inside(root, "iPod_Control/iTunes/iTunesLock"), journal):
        if live.exists():
            return None
        if staged.is_file() and fingerprint(staged) == after and _swap_was_last_step(root, stage, plan):
            os.replace(staged, live)
            if fingerprint(live) != after:
                raise OSError(tr("把暂存的新曲库放回原位后校验失败。已保留暂存文件：{folder}", folder=folder))
            diagnostics.log.warning("上次写入在替换曲库时中断，已把暂存的新曲库放回原位")
            return "forward"
        source = _library_backup(backups, Path(db_rel).name, before)
        if source is None:
            raise ValueError(
                tr("上次写入在替换曲库索引的最后一步中断，设备上暂时没有曲库索引。暂存的新曲库不完整，这台电脑上也没有那次写入前的备份，无法自动还原。\n请把 iPod 接回当时操作的电脑，再打开 ClassicDrop。机内的音频文件都还在。\n暂存目录：{folder}", folder=folder))
        temp = inside(root, db_rel + RESTORE_SUFFIX)
        temp.unlink(missing_ok=True)
        write_file(temp, source.read_bytes())
        if fingerprint(temp) != before:
            temp.unlink(missing_ok=True)
            raise OSError(tr("从电脑备份还原曲库时校验失败，设备未改动。"))
        os.replace(temp, live)
        diagnostics.log.warning("上次写入在替换曲库时中断，已用电脑上的备份还原原曲库")
        return "back"


def repair_missing_database(root, backups=None):
    """Put the library back when a commit was cut off in the middle of swapping it.

    FAT cannot rename over an existing file in one step: the old directory entry goes first. Power lost
    between the two steps leaves the device with no library, although the new one is still staged beside
    its journal and the old one is in the PC backup. The staged library is installed when the rest of the
    batch is in place, which makes the batch committed; otherwise the backup is written back. The journal
    stays either way, and the usual recovery settles the rest once the device opens again.

    Returns "forward", "back", or None when there was nothing to repair.
    """
    root = Path(root).resolve(strict=True)
    for stage in (STAGE, LYRICS_STAGE):
        outcome = _repair_swap(root, stage, backups)
        if outcome:
            return outcome
    return None


def _itunessd_locations(device):
    """Casefolded locations of the songs the iTunesSD on the device lists; empty without a readable one."""
    sd = inside(device.root, SD)
    if not sd.is_file() or not 0 < sd.stat().st_size <= shuffle_db.MAX_SD:
        return set()
    return {rel.replace("\\", "/").casefold() for rel in shuffle_db.parse_itunessd(sd.read_bytes())}


class _DamagedJournal(ValueError):
    """plan.json can't be read as the journal this program writes, typically after a write that never fully
    reached the iPod's disk. Writes stay blocked until 恢复中断操作 settles it (see _rebuild_journal)."""

    def __init__(self, raw):
        super().__init__(tr("iPod 上的中断写入记录已损坏，暂时不能写入。请点「工具与备份 → 恢复中断操作」处理。"))
        self.raw = raw


def _read_journal(journal):
    raw = journal.read_bytes()
    try:
        plan = json.loads(raw.decode("utf8"))
    except ValueError:  # UnicodeDecodeError and JSONDecodeError alike
        raise _DamagedJournal(raw) from None
    if not isinstance(plan, dict) or not isinstance(plan.get("before"), str) or not isinstance(plan.get("after"), str):
        raise _DamagedJournal(raw)
    return plan


def _write_journal(device, plan):
    raw = json.dumps(plan).encode()
    temp = _stage_file(device, "plan.tmp")
    temp.unlink(missing_ok=True)
    write_file(temp, raw)
    if fingerprint(temp) != hashlib.sha256(raw).hexdigest():
        raise OSError(tr("中断记录写入校验失败。"))
    os.replace(temp, _stage_file(device, "plan.json"))


# json.dumps writes a journal's version and library hashes first, so they survive the loss of its later bytes.
_JOURNAL_HEAD = re.compile(rb'\{"version": ([123]), "before": "([0-9a-f]{64})", "after": "([0-9a-f]{64})"')
_JOURNAL_RECEIPT = re.compile(rb'"receipt": "([0-9a-f]{64})"')


def _cannot_rebuild():
    return ValueError(tr("iPod 上的中断写入记录已损坏，无法自动处理，已保留现场。请点右下角「反馈」把运行日志发给开发者。"))


def _salvaged_receipt(backup_dir, kind, before, after, raw):
    """The digest of this batch's receipt on the PC: as far as the journal still shows it, else the only receipt
    of that kind in the batch's backup folder recorded for the same libraries before and after."""
    found = _JOURNAL_RECEIPT.search(raw)
    if found:
        return found[1].decode()
    matches = []
    for path in sorted(backup_dir.glob(f"{kind}-*.json")) if backup_dir.is_dir() else ():
        try:
            data = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and (data.get("before"), data.get("after")) == (before, after):
            matches.append(path.stem.split("-", 1)[1])
    if len(matches) != 1:
        raise _cannot_rebuild()
    return matches[0]


def _staged_additions(device, after):
    """[rel, size, sha] of the new media of an uncommitted batch, from the library it staged as new.db."""
    staged = _stage_file(device, "new.db")
    if not staged.is_file() or fingerprint(staged) != after:
        return []  # nothing to tell them by: they stay, unlisted, rather than risk another file
    live = {t.metadata.location.replace("\\", "/").casefold() for t in device.library.snapshot.tracks}
    files = []
    for track in IPodLibrary(staged.read_bytes()).snapshot.tracks:
        rel = (track.metadata.location or "").replace("\\", "/")
        path = inside(device.root, rel) if NEW_FILE.fullmatch(rel) else None
        if path is not None and rel.casefold() not in live and path.is_file():
            files.append([rel, path.stat().st_size, fingerprint(path)])
    return files


# What a batch may leave in its stage besides songs a deletion set aside in removed/.
_STAGE_TEMPORARIES = {"plan.json", "plan.tmp", "new.db", "media.part", "cover.part", "cover.rollback.part",
                      "sidecar.part", "extra.part"}


def _set_aside_stage(device, backups, current, why):
    """Last resort for a damaged journal that names no library the iPod has: keep the stage on the PC and go on
    from the library on the iPod, which opened and verified.

    Only while the stage holds nothing but this program's temporary files: the songs and covers a batch
    publishes are already in place, and a batch that never committed only leaves files the library doesn't
    list. Songs a deletion set aside in removed/ are only ever moved by their receipt, so then nothing changes.
    """
    folder = inside(device.root, STAGE)
    entries = [path for path in folder.iterdir() if not system.stage_junk(path)]
    listing = "，".join(f"{path.name}（{path.stat().st_size if path.is_file() else '文件夹'}）" for path in entries)
    diagnostics.log.warning("中断写入记录已损坏：%s。曲库 %s，暂存内容：%s", why, (current or "无")[:12], listing or "无")
    if current is None or current != device.version or any(
            path.name not in _STAGE_TEMPORARIES or path.is_symlink() or not path.is_file() for path in entries):
        raise _cannot_rebuild()
    saved = Path(backups) / device.backup_key / device.version[:20] / "damaged-stage"
    for path in entries:
        if path.name == "media.part":
            continue  # a song copied part way: nothing in it to keep
        digest = fingerprint(path)
        target = saved / f"{path.name}-{digest}"
        if not target.is_file():
            saved.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        if fingerprint(target) != digest:
            raise OSError(tr("电脑上的备份校验失败。"))
    system.clean_stage_junk(folder)
    for path in entries:
        path.unlink()
    folder.rmdir()
    diagnostics.log.warning("已把无法识别的暂存内容保存到电脑（%s），按 iPod 现在的曲库继续", saved)


def _rebuild_journal(device, backups, raw):
    """Settle a damaged journal: rebuild it from what it still shows and the PC backups, or stop unchanged.

    The journal begins with its version and the hashes of the library before and after the batch. With the
    library on the iPod matching one of them, the rest comes from the PC backup of that batch (its receipt for
    deletions and covers) or from the library the batch staged. The damaged journal is kept with that backup.
    Devices with companion databases (shuffle, nano 5th-7th gen) record those only in the journal, so their
    damaged journals are not rebuilt. Returns the rebuilt plan, which is also written as plan.json, or None once
    a journal that names neither library has been set aside (_set_aside_stage).
    """
    if backups is None or device.synthesized_db or device.shuffle_version or device.uses_sqlite or device.is_cdb:
        diagnostics.log.warning("中断写入记录已损坏（%d 字节），这台设备或这次操作无法自动处理", len(raw))
        raise _cannot_rebuild()
    live = inside(device.root, device.db_relative)
    current = fingerprint(live) if live.is_file() else None
    head = _JOURNAL_HEAD.match(raw)
    if head is None:
        return _set_aside_stage(device, backups, current, f"{len(raw)} 字节，开头也无法识别")
    version, before, after = int(head[1]), head[2].decode(), head[3].decode()
    committed = current == after
    if not committed and (current != before or current != device.version):
        # Typically a journal whose first bytes are an older one's, or a library changed since by another program.
        return _set_aside_stage(device, backups, current,
                                f"{len(raw)} 字节，记录的写入前 {before[:12]}、写入后 {after[:12]} 都不是现在的曲库")
    backup_dir = Path(backups) / device.backup_key / before[:20]
    digest = hashlib.sha256(raw).hexdigest()
    backup_bytes(backup_dir / f"plan-damaged-{digest}.json", raw, digest)
    plan = dict(version=version, before=before, after=after)
    if version == 2:
        plan["receipt"] = _salvaged_receipt(backup_dir, "delete", before, after, raw)
    else:
        if version == 3:
            plan["receipt"] = _salvaged_receipt(backup_dir, "covers", before, after, raw)
            try:
                receipt = json.loads((backup_dir / f"covers-{plan['receipt']}.json").read_bytes())
                plan["files"] = receipt["files"]
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise _cannot_rebuild() from exc
        else:
            plan["files"] = [] if committed else _staged_additions(device, after)
        counts = inside(device.root, PLAY_COUNTS)
        if committed and counts.is_file():
            # The batch merged the Play Counts it backed up; retire them as the commit would have.
            sha = fingerprint(counts)
            if (backup_dir / f"Play Counts-{sha}").is_file():
                plan["counts"] = sha
    _write_journal(device, plan)
    diagnostics.log.warning("中断写入记录已损坏（%d 字节），已按%s的曲库重建（第 %d 类）；原记录保存在电脑备份中",
                            len(raw), "写入后" if committed else "写入前", version)
    return plan


def recover(device, backups=None, *, verified_files=(), known_plan=None, settle_damaged=False, changed_covers=None):
    """Under the device lock, settle an interrupted batch against the actual DB.

    known_plan is the journal the caller just wrote, used if the copy on the iPod reads back damaged.
    settle_damaged lets an explicit 恢复中断操作 rebuild a damaged journal, and put back the backed-up cover index
    when the one on the iPod changed under a batch that never went in; other writes stop with a message. The
    names of cover files put back that way are added to changed_covers.
    Returns "rebuilt" or "set_aside" when it settled a damaged journal, else None.
    """
    folder = inside(device.root, STAGE)
    if not folder.exists():
        return None
    journal = _stage_file(device, "plan.json")
    plan = outcome = None
    if journal.exists():
        if journal.stat().st_size > 32 * 1024 * 1024:
            raise ValueError(tr("中断记录超出可读取范围。"))
        try:
            plan = _read_journal(journal)
        except _DamagedJournal as damaged:
            if known_plan is not None:
                plan = json.loads(json.dumps(known_plan))  # as it would read back
                diagnostics.log.warning("刚写入的中断记录读回时已损坏，按内存中的记录处理")
                _write_journal(device, plan)
            elif settle_damaged:
                plan = _rebuild_journal(device, backups, damaged.raw)
                if plan is None:
                    return "set_aside"
                outcome = "rebuilt"
            else:
                raise
    deletion = plan is not None and plan.get("version") == 2
    covers = plan is not None and plan.get("version") == 3
    extras = plan.get("extras") if plan is not None else None
    allowed = {"plan.json", "plan.tmp", "new.db"}
    allowed.update(("sidecar.part", "removed") if deletion else ("media.part",))
    if covers:
        allowed.update(("cover.part", "cover.rollback.part"))
    if extras:
        allowed.add("extra.part")
    if {p.name for p in folder.iterdir() if not system.stage_junk(p)} - allowed:
        raise ValueError(tr("暂存目录内含有无法识别的文件，请检查：{folder}", folder=folder))
    if plan is not None:
        db_rel = plan.get("db") or device.db_relative
        if db_rel not in (DB, CDB):
            raise ValueError(tr("中断记录中的主曲库路径无效。"))
        live = inside(device.root, db_rel)
        current = fingerprint(live) if live.is_file() else None
        synthesized = bool(plan.get("synthesized"))
        before_matches = (current is None if synthesized else current == plan["before"])
        committed = current == plan["after"]
        if plan["version"] not in (1, 2, 3) or not (before_matches or committed):
            raise ValueError(tr("曲库与中断记录不一致。已保留暂存文件：{folder}", folder=folder))
        backup_dir = (Path(backups) / device.backup_key / plan["before"][:20]) if backups is not None else None
        if committed and not deletion:
            # Only the uninterrupted commit holds proof of the just-verified writes in memory.
            files = tuple(tuple(entry) for entry in plan["files"])
            if files != verified_files:
                for rel, size, digest in files:
                    if not NEW_FILE.fullmatch(rel) or not _media_matches(device.root, rel, size, digest):
                        raise ValueError(tr("已写入的媒体已变化或丢失，已保留恢复记录：{rel}", rel=rel))
        if extras:
            _settle_extras(device, extras, backup_dir, committed=committed)
        if covers:
            receipt, cover_backup_dir = checked_receipt(device, plan, backups, "covers")
            if plan["files"] != receipt["files"]:
                raise ValueError(tr("暂存歌曲列表与电脑上的备份记录不符。"))
            keep = None
            if settle_damaged:
                def keep(name, data, digest):
                    # Saved next to the backup that replaces it, before anything on the iPod changes.
                    backup_bytes(cover_backup_dir / "changed-covers" / f"{Path(name).name}-{digest}", data, digest)
                    if changed_covers is not None:
                        changed_covers.append(name)
            settle_covers(device, receipt["covers"], cover_backup_dir, committed=committed, keep=keep)
        if deletion:
            if committed:
                for identity in plan.get("replacement_keep", ()):
                    _check_replace_file(device, identity)
            settle_removal(device, plan, backups, committed=committed)
        elif before_matches:
            if not synthesized and current != device.version:
                raise ValueError(tr("请刷新曲库后重试恢复。"))
            if synthesized:
                # A shuffle that only has iTunesSD is read from that file, and after an interruption it may
                # have been read from the one this batch published. The one back in place now is what counts.
                protected = _itunessd_locations(device)
            else:
                protected = {t.metadata.location.replace("\\", "/").casefold()
                             for t in device.library.snapshot.tracks}
            removals = []
            for rel, size, sha in plan["files"]:
                if not NEW_FILE.fullmatch(rel) or rel.casefold() in protected:
                    raise ValueError(tr("中断记录中有非本次可清理的音乐文件。"))
                candidate = inside(device.root, rel)
                if candidate.exists():
                    if candidate.stat().st_size != size or fingerprint(candidate) != sha:
                        raise ValueError(tr("暂存的歌曲已被改动，已保留：{rel}", rel=rel))
                    removals.append(candidate)
            for file in removals:
                file.unlink()
        if plan.get("counts") and committed:
            _retire_play_counts(device, plan["counts"])
        if committed and "replacement" in plan:
            _handoff_replacement(device, plan)
    elif _stage_file(device, "media.part").exists() or _stage_file(device, "new.db").exists():
        raise ValueError(tr("缺少传输记录，已保留暂存文件：{folder}", folder=folder))
    system.clean_stage_junk(folder)
    if covers:
        _stage_file(device, "cover.part").unlink(missing_ok=True)
        _stage_file(device, "cover.rollback.part").unlink(missing_ok=True)
    if extras:
        _stage_file(device, "extra.part").unlink(missing_ok=True)
    for name in (("sidecar.part" if deletion else "media.part"), "new.db", "plan.tmp", "plan.json"):
        _stage_file(device, name).unlink(missing_ok=True)
    folder.rmdir()
    return outcome


def _lyrics_stage_file(device, name):
    return inside(device.root, f"{LYRICS_STAGE}/{name}")


def recover_lyrics(device, backups=None):
    """Under the device lock, settle an interrupted in-place lyrics update against the live database."""
    folder = inside(device.root, LYRICS_STAGE)
    if not folder.exists():
        return
    base_allowed = {"plan.json", "plan.tmp", "new.db", "media.part", "extra.part", "committed.ok"}
    entries = [p for p in folder.iterdir() if not system.stage_junk(p)]
    for entry in entries:
        if entry.name not in base_allowed and not _LYRICS_ORIG_FILE.fullmatch(entry.name):
            raise ValueError(tr("歌词暂存目录内含有无法识别的文件，请检查：{folder}", folder=folder))
    journal = _lyrics_stage_file(device, "plan.json")
    plan = None
    if journal.exists():
        if journal.stat().st_size > 16 * 1024 * 1024:
            raise ValueError(tr("歌词中断记录超出可读取范围。"))
        plan = json.loads(journal.read_text(encoding="utf8"))
    if plan is not None:
        if plan.get("version") != 1:
            raise ValueError(tr("无法识别的歌词中断记录版本。已保留暂存文件：{folder}", folder=folder))
        db_rel = plan.get("db", DB)
        if db_rel not in (DB, CDB):
            raise ValueError(tr("歌词中断记录中的曲库路径无效。"))
        current = fingerprint(inside(device.root, db_rel))
        marker_done = _lyrics_stage_file(device, "committed.ok").is_file()
        if plan["before"] == plan["after"]:
            if current != plan["before"]:
                raise ValueError(tr("曲库与歌词中断记录不一致。已保留暂存文件：{folder}", folder=folder))
            committed = marker_done
            rolled_back = not marker_done
        else:
            committed = current == plan["after"]
            rolled_back = current == plan["before"]
            if not (committed or rolled_back):
                raise ValueError(tr("曲库与歌词中断记录不一致。已保留暂存文件：{folder}", folder=folder))
        # Validate the entire set before modifying any companion database or original. A live file
        # matching neither version can be an independent tag edit made after the interruption.
        restore = []
        for rel, old_size, old_sha, new_size, new_sha, backup_name in plan.get("files", ()):
            if not rel.casefold().startswith(MUSIC.casefold() + "/") or not _LYRICS_ORIG_FILE.fullmatch(backup_name):
                raise ValueError(tr("歌词中断记录中的音频路径无效。"))
            live = inside(device.root, rel)
            saved = _lyrics_stage_file(device, backup_name)
            actual = (live.stat().st_size, fingerprint(live)) if live.is_file() else None
            if committed:
                if actual != (new_size, new_sha):
                    raise ValueError(tr("歌词音频已变化或丢失，已保留暂存副本：{rel}", rel=rel))
                continue
            if actual == (old_size, old_sha):
                continue
            if live.exists() and actual != (new_size, new_sha):
                raise ValueError(tr("歌词音频已变化或丢失，已保留暂存副本：{rel}", rel=rel))
            if not saved.is_file() or saved.stat().st_size != old_size or fingerprint(saved) != old_sha:
                raise ValueError(tr("无法验证歌词回滚副本，已保留现场：{rel}", rel=rel))
            restore.append((saved, live, old_sha, rel))
        extras = plan.get("extras", ())
        backup_dir = (Path(backups) / device.backup_key / plan["before"][:20]) if backups is not None else None
        if extras:
            # The music stage folder does not exist during a lyrics update, so restores are staged here.
            _settle_extras(device, extras, backup_dir, committed=committed,
                           part=_lyrics_stage_file(device, "extra.part"))
        for saved, live, old_sha, rel in restore:
            os.replace(saved, live)
            if fingerprint(live) != old_sha:
                raise OSError(tr("回滚歌词修改的音频后校验失败：{rel}", rel=rel))
    elif _lyrics_stage_file(device, "media.part").exists() or _lyrics_stage_file(device, "new.db").exists():
        raise ValueError(tr("缺少歌词中断记录，已保留暂存文件：{folder}", folder=folder))
    system.clean_stage_junk(folder)
    for entry in entries:
        if entry != journal:
            entry.unlink(missing_ok=True)
    journal.unlink(missing_ok=True)
    folder.rmdir()


def recover_interrupted(device, backups=None, report=lambda _: None):
    """Settle every interrupted operation on the device. Returns a note for the user, or None."""
    from native_photos import recover_photos
    incomplete_shuffle = can_recover_incomplete_shuffle(device)
    with device_lock(device, recovery=True) as release_database:
        if device.synthesized_db:
            # The lock holds iTunesSD on a shuffle without an iTunesDB, and rolling back may have to replace
            # that very file, which Windows refuses while it is open. iTunesLock stays exclusive.
            release_database()
        changed = []
        outcome = recover(device, backups, settle_damaged=True, changed_covers=changed)
        if incomplete_shuffle:
            return None
        recover_lyrics(device, backups)
        recover_photos(device, backups)
        check = (tr("在「此电脑」里右键 iPod → 属性 → 工具 → 检查") if system.WINDOWS
                 else tr("在「磁盘工具」里选中 iPod → 急救"))
        notes = [tr("iPod 上的中断写入记录已损坏，已根据电脑上的备份处理完毕。这通常是写入时断开了连接，"
                    "也可能是 iPod 的磁盘有问题，建议检查一下磁盘（{check}）。", check=check)
                 if outcome == "rebuilt" else
                 tr("iPod 上的中断写入记录已损坏，而且和 iPod 上现在的曲库对不上，看不出上次写入了什么。"
                    "iPod 上现在的曲库是完整的，已按它继续，原记录保存在电脑的备份里。上次那次写入可能没有生效："
                    "如有歌曲没出现在 iPod 上，请重新传一次；封面不对可以用「补齐设备封面」。"
                    "建议检查一下 iPod 的磁盘（{check}）。", check=check)
                 if outcome == "set_aside" else None,
                 tr("上次中断的写入已撤销。撤销时发现 iPod 上的封面索引（ArtworkDB）已经变了，而 ClassicDrop 还没写过它。"
                    "已换回写入前保存在电脑上的那份，变了的那份也存进了电脑的备份。"
                    "iPod 上的文件自己发生变化，通常说明磁盘或文件系统有问题，建议检查一下 iPod 的磁盘（{check}）。", check=check)
                 if changed else None,
                 _retire_legacy_replace_journal(device, backups)]
        note = "\n\n".join(n for n in notes if n) or None
    # Resume any interrupted multi-phase duplicate replacement batch after low-level stages are settled.
    journal = inside(device.root, REPLACE_JOURNAL)
    if journal.is_file():
        guid_hex = device.guid.hex() if device.guid else None
        fresh = Device.open(device.root, guid_hex)
        _settle_replace_journal(fresh, backups, report)
    return note


def _prepare_commit(device, ready, stack, report, *, desired, removed, delete_playlist_id, playlist_id,
                    new_playlist_name, repair_covers, reviewed, ratings, cover_mode=DEFAULT_COVER_MODE,
                    custom_covers=None, reviewed_items=(), remove_music_only=True,
                    allow_duplicate_indices=frozenset(), playlist_order=(),
                    ordered_files=(), added_locations_out=None, failed_out=None, cancelled=None):
    """Build the target library snapshot, optional artwork/Genius/SQLite/iTunesSD updates and final DB."""
    counts = None
    if ratings:
        if any(type(value) is not int or not 0 <= value <= 100 for value in ratings.values()):
            raise ValueError(tr("评级必须在 0 到 100 之间。"))
        # Stars given on the iPod live in its Play Counts file and would override the library's,
        # so they are merged into the library here and the file is retired with the commit.
        device, counts = with_listening(device)
        if not set(ratings) <= {t.track_id for t in device.library.snapshot.tracks}:
            raise ValueError(tr("有曲目已不在当前曲库中。请刷新后再操作。"))
        desired = replace(device.library.snapshot, tracks=tuple(
            replace(t, rating=ratings[t.track_id]) if t.track_id in ratings else t for t in device.library.snapshot.tracks))
    elif ready or repair_covers or (custom_covers and desired is None):
        # New songs are appended to the library as the iPod itself shows it, so that stars and plays
        # recorded on the iPod survive the transfer. Records that cannot be read are left alone.
        try:
            device, counts = with_listening(device)
        except ValueError:
            pass
    before = device.library.snapshot
    if removed:
        desired = without_tracks(before, removed, music_only=remove_music_only)
    if delete_playlist_id is not None:
        desired = delete_playlist(before, delete_playlist_id)
    sel_kept = []
    additions, skipped, track_ids = (
        select_additions(device, ready, report, reviewed_items=reviewed_items,
                         allow_duplicate_indices=allow_duplicate_indices,
                         failed_out=failed_out, orig_keys=ordered_files,
                         surviving_indices_out=sel_kept, cancelled=cancelled)
        if ready else ([], 0, ())
    )
    if ready:
        ready = [ready[i] for i in sel_kept]
        ordered_files = tuple(ordered_files[i] for i in sel_kept) if ordered_files else ()
        reviewed_items = tuple(reviewed_items[i] for i in sel_kept) if reviewed_items else ()
    if failed_out is not None and additions:
        # Filter individual source changes or podcast/music album-name conflicts instead of aborting the batch.
        add_by_tid = {a.track.track_id: a for a in additions}
        non_pod_albums = {(t.album, t.album_artist or t.artist) for t in before.tracks if not is_podcast(t)}
        non_pod_albums.update(
            (a.track.album, a.track.album_artist or a.track.artist) for a in additions if not is_podcast(a.track)
        )
        dropped_tids = set()
        kept_pos = []
        for idx, tid in enumerate(track_ids):
            song = reviewed_items[idx] if idx < len(reviewed_items) else None
            orig_key = ordered_files[idx] if idx < len(ordered_files) else ready[idx]
            label = song.display_name if song else Path(ready[idx]).name
            err = None
            if song is not None:
                try:
                    song.check_source()
                except Exception as exc:
                    err = diagnostics.friendly_error(exc)
            if err is None and tid in add_by_tid and device.supports_podcasts and is_podcast(add_by_tid[tid].track):
                track = add_by_tid[tid].track
                if (track.album, track.album_artist or track.artist) in non_pod_albums:
                    err = tr("播客节目「{value}」与同作者的音乐专辑同名，请区分播客节目名称后再传入。", value=track.album or tr('未命名'))
            if err is not None:
                diagnostics.log.warning("跳过冲突或变动的媒体「%s」：%s", label, err)
                failed_out.append((orig_key, label, err))
                if tid in add_by_tid:
                    dropped_tids.add(tid)
                continue
            kept_pos.append(idx)
        if dropped_tids or len(kept_pos) != len(track_ids):
            additions = [a for a in additions if a.track.track_id not in dropped_tids]
            track_ids = [track_ids[i] for i in kept_pos]
            ready = [ready[i] for i in kept_pos]
            ordered_files = tuple(ordered_files[i] for i in kept_pos) if ordered_files else ()
            reviewed_items = tuple(reviewed_items[i] for i in kept_pos) if reviewed_items else ()
    elif reviewed_items:
        for song in reviewed_items:
            song.check_source()
    if added_locations_out is not None and additions:
        by_draft = {a.track.track_id: a.dependency.relative_path for a in additions}
        for orig_key, tid in zip(ordered_files, track_ids):
            if tid in by_draft:
                added_locations_out[orig_key] = by_draft[tid]
    if (failed_out is not None and not additions and not track_ids and not playlist_order
            and desired is None and not repair_covers and not custom_covers):
        return None, (0, skipped, None)
    if ready or repair_covers:
        desired = append_tracks(before, additions)
    elif (custom_covers or playlist_order) and desired is None:
        desired = before
    if playlist_id is not None or new_playlist_name is not None:
        playlist_targets = track_ids
        if playlist_order:
            # An active key may have failed preparation or validation. Never shift a neighbour into its slot.
            surviving = dict(zip(ordered_files, track_ids, strict=True))
            playlist_targets = [existing if existing is not None else surviving[key]
                                for key, existing in playlist_order if existing is not None or key in surviving]
        if playlist_targets:
            desired = playlist_edit(desired, playlist_targets, playlist_id=playlist_id, name=new_playlist_name)
    paths = ({t.track_id: inside(device.root, t.metadata.location) for t in before.tracks
              if is_managed_media(t) and t.metadata.location} if repair_covers
             else dict(zip(track_ids, ready, strict=True)))
    sqlite_sources = read_sqlite_sources(device)
    cover_kwargs = {"sqlite_sources": sqlite_sources} if sqlite_sources else {}
    if cover_mode != DEFAULT_COVER_MODE:
        cover_kwargs["cover_mode"] = cover_mode
    if custom_covers:
        cover_kwargs["custom_covers"] = custom_covers
    covers, missing = prepare_covers(device, additions, desired, paths, stack, report, **cover_kwargs)
    if not covers and not additions and (desired is None or desired == before):
        return None, (0, missing if (repair_covers or custom_covers) else skipped, None)
    report(tr("生成曲库并核对原有曲目、播放列表及设备校验值…"))
    genius = None
    sqlite_set = None
    after_snapshot = None
    if covers:
        database = covers.database
        sqlite_set = covers.sqlite
    else:
        source, on_device = genius_source(device, removed)
        res_kwargs = {}
        if source:
            res_kwargs["genius_source"] = source
        if sqlite_sources:
            res_kwargs["sqlite_sources"] = sqlite_sources
        prepared = prepared_database(device, additions, desired, removed=removed, delete_playlist_id=delete_playlist_id,
                                     resources=WriteResources(**res_kwargs) if res_kwargs else None, report=report)
        database = prepared.itunes
        sqlite_set = prepared.sqlite
        after_snapshot = prepared.snapshot
        if ratings and any((made.rating, made.play_count) != (wanted.rating, wanted.play_count)
                           for made, wanted in zip(prepared.snapshot.tracks, desired.tracks, strict=True)):
            raise ValueError(tr("新曲库的评级或播放次数与预期不一致。"))
        if on_device is not None and prepared.genius is not None:
            genius = on_device, prepared.genius
    extra_bytes = {}
    if sqlite_set is not None:
        for name, data in sqlite_set.artifacts():
            extra_bytes[f"{SQLITE_DIR}/{name}"] = data
    if device.shuffle_version:
        snap = after_snapshot or IPodLibrary(database).snapshot
        extra_bytes[SD] = shuffle_db.build_itunessd(snap, device.shuffle_version)
    return (device, counts, additions, skipped, covers, missing, database, genius, desired, extra_bytes), None


def _write_backups_and_plan(device, backups, database, new_hash, *, additions, covers, counts, removed, ratings,
                            desired, genius, extra_bytes, report):
    """Verify free space, write PC backups of everything about to change, and assemble the journal plan."""
    needed = (len(database) + sum(item.dependency.size for item in additions)
              + (len(genius[1]) if genius else 0) + sum(len(data) for data in extra_bytes.values()))
    if covers:
        growth = peak = 0
        for path, old_size, _, _ in covers.records:
            new_size = len(covers.files[path])
            peak = max(peak, growth + new_size)
            growth += new_size - old_size
        needed += peak
    if shutil.disk_usage(device.root).free < needed:
        raise space.NoSpaceError(space.ipod_full_message(
            device.root, needed=needed, done=tr("这一批没有写入。请先在 iPod 上删掉一些内容后重试。")))
    if Path(backups).resolve().is_relative_to(device.root):
        raise ValueError(tr("曲库备份必须存放在电脑上。"))
    backup_dir = Path(backups) / device.backup_key / device.version[:20]
    backup = backup_bytes(backup_dir / Path(device.db_relative).name, device.original, device.version)
    receipt = None
    old_counts = None
    if counts is not None:
        old_counts = hashlib.sha256(counts).hexdigest()
        backup_bytes(backup_dir / ("Play Counts-" + old_counts), counts, old_counts)
    extra_records = []
    for rel, new_data in extra_bytes.items():
        live = inside(device.root, rel)
        new_sha = hashlib.sha256(new_data).hexdigest()
        old_sha = backup_name = None
        if live.is_file():
            old_data = live.read_bytes()
            old_sha = hashlib.sha256(old_data).hexdigest()
            backup_name = f"{live.name}-{old_sha}"
            backup_bytes(backup_dir / backup_name, old_data, old_sha)
        extra_records.append([rel, old_sha, new_sha, backup_name])
    if removed or (counts is not None and ratings):
        if genius and genius[0] != genius[1]:
            old_genius = hashlib.sha256(genius[0]).hexdigest()
            backup_bytes(backup_dir / (GENIUS + "-" + old_genius), genius[0], old_genius)
        receipt = (removal_receipt(device, desired, new_hash, report, genius) if removed
                   else merge_receipt(device, new_hash, counts))
        for name, (old, new, _) in receipt["sidecars"].items():
            # Retired (None) or emptied (""): its records are dropped, so the PC keeps the original. Play Counts
            # retired by a merge was backed up above.
            if new in (None, "") and name.casefold() != "play counts":
                backup_bytes(backup_dir / f"{name}-{old}", inside(device.root, "iPod_Control/iTunes/" + name).read_bytes(), old)
        payload = json.dumps(receipt, ensure_ascii=False, separators=(",", ":")).encode("utf8")
        digest = hashlib.sha256(payload).hexdigest()
        backup_bytes(backup_dir / f"delete-{digest}.json", payload, digest)
        plan = dict(version=2, before=device.version, after=new_hash, receipt=digest)
    else:
        plan = dict(version=1, before=device.version, after=new_hash,
                    files=[(a.dependency.relative_path, a.dependency.size, a.dependency.sha256) for a in additions])
        if covers:
            if covers.old_index is not None:
                old_hash = hashlib.sha256(covers.old_index).hexdigest()
                backup_bytes(backup_dir / ("ArtworkDB-" + old_hash), covers.old_index, old_hash)
            cover_receipt = dict(before=device.version, after=new_hash, guid=device.backup_key,
                                 covers=covers.records, files=plan["files"])
            payload = json.dumps(cover_receipt, separators=(",", ":")).encode("utf8")
            digest = hashlib.sha256(payload).hexdigest()
            backup_bytes(backup_dir / f"covers-{digest}.json", payload, digest)
            plan.update(version=3, receipt=digest)
        if old_counts is not None:
            plan["counts"] = old_counts
    if device.db_relative != DB:
        plan["db"] = device.db_relative
    if device.synthesized_db:
        plan["synthesized"] = True
    if extra_records:
        plan["extras"] = extra_records
    return backup, plan, receipt, extra_records


def _copy_media(source, out, progress, chunk_size=1024 * 1024):
    """Copy source into out a megabyte at a time, calling progress(bytes written so far) after each piece."""
    written = 0
    while chunk := source.read(chunk_size):
        out.write(chunk)
        written += len(chunk)
        progress(written)
    return written


class _CommitPending(OSError):
    """The database has been verified on disk, but rolling the journal forward still needs recovery."""


def _commit_stage(device, backups, database, new_hash, backup, plan, receipt, additions, covers,
                  extra_records, extra_bytes, release_database, removed, report, cancelled=None):
    """Write journal, stage and verify media/covers/companions, atomically swap DB, then settle."""
    folder = inside(device.root, STAGE)
    folder.mkdir()
    try:
        write_file(_stage_file(device, "plan.tmp"), json.dumps(plan).encode())
        _stage_file(device, "plan.tmp").rename(_stage_file(device, "plan.json"))
        staged_db = _stage_file(device, "new.db")
        write_file(staged_db, database)
        if fingerprint(staged_db) != new_hash:
            raise OSError(tr("iPod 上的暂存曲库校验失败。"))
        if receipt is not None:
            quarantine(device, receipt, report)
        total_bytes = sum(item.dependency.size for item in additions)
        done_bytes = 0
        for idx, item in enumerate(additions, 1):
            check(cancelled)
            verb = (tr("正在写入视频") if is_video(item.track) else tr("正在写入播客") if is_podcast(item.track)
                    else tr("复制并校验"))
            text = f"{verb} {idx}/{len(additions)} · {item.track.title}"
            report(copied(text, idx, len(additions), done_bytes, total_bytes))
            temp = _stage_file(device, "media.part")
            shown = [time.monotonic(), done_bytes]

            def copying(written, text=text, idx=idx):
                if time.monotonic() - shown[0] >= 0.25:  # a line per chunk would flood the log
                    shown[0] = time.monotonic()
                    check(cancelled)
                    report(copied(text, idx, len(additions), shown[1] + written, total_bytes))

            with item.source.open("rb") as source, temp.open("xb") as out:
                done_bytes += _copy_media(source, out, copying)
                out.flush()
                system.flush_to_disk(out.fileno())
            if temp.stat().st_size != item.dependency.size or fingerprint(temp) != item.dependency.sha256:
                raise OSError(tr("源文件变动或写入不完整：{name}", name=item.source.name))
            destination = inside(device.root, item.dependency.relative_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            # On Windows rename refuses to replace an existing destination.
            temp.rename(destination)
        if covers:
            check(cancelled)
            report(tr("写入并核对原厂封面索引及缩略图…"))
            publish_covers(device, covers)
        if extra_records:
            check(cancelled)
            report(tr("写入并核对设备伴随曲库…"))
            if device.synthesized_db:
                # Release lock reference on iTunesSD before replacing it on Windows.
                device.assert_shuffle_baseline()
                release_database()
            _publish_extras(device, extra_records, extra_bytes)
        # The last chance to stop. Everything so far is undone by recover(); from here on the batch goes in.
        check(cancelled)
        report(committing(tr("提交曲库…")))
        live = inside(device.root, device.db_relative)
        if device.synthesized_db:
            device.assert_shuffle_baseline(check_sd=not extra_records)
            if extra_records:
                _settle_extras(device, extra_records, None, committed=True)
        elif fingerprint(live) != device.version:
            raise ValueError(tr("传输期间曲库发生变化。"))
        # Windows replace needs the destination closed; iTunesLock stays exclusive.
        release_database()
        os.replace(staged_db, live)
        if fingerprint(live) != new_hash:
            raise OSError(tr("写入后的曲库校验失败。电脑上的备份在：{backup}", backup=backup))
    except Exception as exc:
        try:
            recover(device, backups)
        except Exception as recovery_error:
            raise OSError(tr("{exc}\n恢复记录已保留。重新连接后点「恢复中断操作」。\n{recovery_error}",
                             exc=diagnostics.friendly_error(exc), recovery_error=recovery_error)) from exc
        raise
    if removed:
        report(tr("曲库已提交，正在更新播放记录并释放存储空间…"))
    try:
        recover(device, backups, verified_files=tuple(plan.get("files", ())), known_plan=plan)
    except (OSError, ValueError) as exc:
        raise _CommitPending(tr("曲库已写入，暂存记录尚未处理完。请刷新后点「恢复中断操作」。\n{exc}", exc=exc)) from exc


def transfer(device, files, backups, report=lambda _: None, *, desired=None, remove_ids=(),
             formats=None, playlist_id=None, new_playlist_name=None, delete_playlist_id=None, repair_covers=False, reviewed=None,
             ratings=None, cover_mode=DEFAULT_COVER_MODE, custom_covers=None, remove_music_only=True,
             allow_duplicate_files=frozenset(), extra_playlist_track_ids=(), added_locations_out=None,
             failed_out=None, lyrics_mode=DEFAULT_LYRICS_MODE, cancelled=None, protected_backups=frozenset(),
             _replacement=None, _playlist_order=()):
    """ratings maps track ids to a new rating from 0 to 100, in steps of 20 for whole stars.

    protected_backups names backup folders (see backup.parent.name) the automatic pruning must keep, such as
    the one taken before the first batch of a send split into several.

    A disk running out of room raises space.NoSpaceError, whose message names the disk: the computer's temp
    folder while files are converted and covers prepared, the backup disk, or the iPod during the commit.

    cancelled is a callable checked between files and while copying. When it returns True before the library
    is committed, the batch is undone and Cancelled is raised; the device is as it was. After the commit has
    begun (the line reported with committing=True) it is no longer looked at.
    """
    if cover_mode not in COVER_MODES:
        raise ValueError(tr("不支持的封面填充方式。"))
    if lyrics_mode not in LYRICS_MODES:
        raise ValueError(tr("不支持的歌词处理方式。"))
    removed = frozenset(remove_ids)
    library_edit = desired is not None or bool(custom_covers)
    if sum((bool(files) or bool(extra_playlist_track_ids) or bool(_playlist_order), library_edit, bool(removed),
            delete_playlist_id is not None, repair_covers, bool(ratings))) > 1:
        raise ValueError(tr("传歌、删除和其他编辑需要分别提交。"))
    if playlist_id is not None and new_playlist_name is not None:
        raise ValueError(tr("一次传输只能选择一个目标播放列表。"))
    if (playlist_id is not None or new_playlist_name is not None) and not (files or extra_playlist_track_ids or _playlist_order):
        raise ValueError(tr("请先选择要传入播放列表的歌曲。"))
    if not device.writable:
        raise ValueError(tr("设备处于只读状态。"))
    if device.synthesized_db and inside(device.root, STAGE).exists():
        # A shuffle without an iTunesDB is read from iTunesSD, possibly the one an unfinished batch published.
        # Settling that batch changes the file again, so writing on top of what was read could lose songs.
        raise ValueError(tr("这台 iPod 上有一批没有完成的写入。请先点「工具与备份 → 恢复中断操作」，再重新操作。"))
    if new_playlist_name is not None:
        validate_playlist_name(device.library.snapshot, new_playlist_name)
    ordered_files = tuple(files)
    if extra_playlist_track_ids:
        _playlist_order = (tuple((key, None) for key in ordered_files)
                           + tuple((None, tid) for tid in extra_playlist_track_ids))
    reviewed_items = tuple(reviewed[item] for item in ordered_files) if reviewed else ()
    allow_set = frozenset(allow_duplicate_files)
    allow_duplicate_indices = frozenset(i for i, item in enumerate(ordered_files) if item in allow_set)
    step = ["temp"]
    try:
        return _transfer(device, files, backups, report, step, desired=desired, removed=removed,
                         formats=formats, playlist_id=playlist_id, new_playlist_name=new_playlist_name,
                         delete_playlist_id=delete_playlist_id, repair_covers=repair_covers, reviewed=reviewed,
                         ratings=ratings, cover_mode=cover_mode, custom_covers=custom_covers,
                         remove_music_only=remove_music_only, ordered_files=ordered_files,
                         reviewed_items=reviewed_items, allow_duplicate_indices=allow_duplicate_indices,
                         playlist_order=_playlist_order,
                         added_locations_out=added_locations_out, failed_out=failed_out,
                         lyrics_mode=lyrics_mode, cancelled=cancelled, protected_backups=protected_backups, replacement=_replacement)
    except OSError as exc:
        explained = space.explain(exc, where=step[0], device_root=device.root, backups=backups)
        if explained is None:
            raise
        diagnostics.log.warning("磁盘空间不足（%s）：%s", step[0], exc)
        raise explained from exc


def _transfer(device, files, backups, report, step, *, desired, removed, formats, playlist_id, new_playlist_name,
              delete_playlist_id, repair_covers, reviewed, ratings, cover_mode, custom_covers, remove_music_only,
              ordered_files, reviewed_items, allow_duplicate_indices, playlist_order,
              added_locations_out, failed_out, lyrics_mode, cancelled, protected_backups, replacement):
    """The body of transfer(); step[0] says which disk is written to, for an out-of-space error."""
    prep_kept = []
    with prepared_files(ordered_files, formats, device.root, report, reviewed=reviewed,
                        allow_alac=device.supports_alac, video_profile=device.video_profile,
                        failed_out=failed_out, surviving_indices_out=prep_kept,
                        lyrics_mode=lyrics_mode, supports_lyrics=getattr(device, "supports_lyrics", True),
                        cancelled=cancelled) as ready:
        if ordered_files and not ready and not playlist_order:
            return 0, 0, None
        kept_files = tuple(ordered_files[i] for i in prep_kept) if ordered_files else ()
        kept_reviewed_items = tuple(reviewed_items[i] for i in prep_kept) if reviewed_items else ()
        kept_allow_dup = frozenset(new_i for new_i, old_i in enumerate(prep_kept) if old_i in allow_duplicate_indices)
        with device_lock(device) as release_database, ExitStack() as stack:
            recover(device, backups)
            recover_lyrics(device, backups)
            _check_replace_state(device, replacement)
            prepared, noop = _prepare_commit(
                device, ready, stack, report, desired=desired, removed=removed,
                delete_playlist_id=delete_playlist_id, playlist_id=playlist_id,
                new_playlist_name=new_playlist_name, repair_covers=repair_covers,
                reviewed=reviewed, ratings=ratings, cover_mode=cover_mode,
                custom_covers=custom_covers, reviewed_items=kept_reviewed_items,
                remove_music_only=remove_music_only,
                allow_duplicate_indices=kept_allow_dup,
                playlist_order=playlist_order,
                ordered_files=kept_files,
                added_locations_out=added_locations_out,
                failed_out=failed_out,
                cancelled=cancelled,
            )
            if noop is not None:
                return noop
            device, counts, additions, skipped, covers, missing, database, genius, desired, extra_bytes = prepared
            new_hash = hashlib.sha256(database).hexdigest()
            step[0] = "backup"
            backup, plan, receipt, extra_records = _write_backups_and_plan(
                device, backups, database, new_hash, additions=additions, covers=covers,
                counts=counts, removed=removed, ratings=ratings, desired=desired,
                genius=genius, extra_bytes=extra_bytes, report=report,
            )
            if replacement is not None:
                _replacement_plan(device, replacement, database, plan, additions, added_locations_out, removed)
            step[0] = "ipod"
            try:
                _commit_stage(device, backups, database, new_hash, backup, plan, receipt,
                              additions, covers, extra_records, extra_bytes, release_database, removed, report,
                              cancelled=cancelled)
            except _CommitPending as exc:
                raise PartialTransfer(exc, added=len(additions), skipped=skipped, replaced=0, backup=backup,
                                      done_keys=ordered_files, parts=1, done_parts=1, recovery_pending=True) from exc
            if replacement is not None:
                replacement.expected = new_hash
                replacement.journal = plan.get("replacement")
            step[0] = "done"
            try:
                prune_backups(backups, device=device, keep=DEFAULT_BACKUP_KEEP,
                              protected_keys=frozenset({backup.parent.name}) | frozenset(protected_backups))
            except OSError as exc:
                diagnostics.log.warning("自动清理旧曲库备份失败（不影响本次写入）：%s", exc)
            try:
                remember_guid(device)
            except (OSError, ValueError) as exc:
                diagnostics.log.warning("未能把 GUID 记到 iPod 的 SysInfo（不影响本次写入）：%s", exc)
            if repair_covers or custom_covers:
                return (covers.count if covers else 0), missing, backup
            return len(additions), skipped, backup


@dataclass
class _Replacement:
    """In-memory state of one send. Only 'journal' is persisted, by the same stage as the DB."""

    expected: str
    journal: dict | None = None
    targets: dict | None = None  # present during add batches, absent during settlement
    stats: dict | None = None
    playlist_id: int | None = None


def _retire_legacy_replace_journal(device, backups):
    """Set aside a replacement journal from 2.4.3 or earlier, under the device lock. Returns a note, or None.

    That journal names the songs only by track numbers, which can point at other songs once the library has
    changed, so the rest of the replacement is not done automatically: both versions stay on the iPod, and the
    journal is kept with the PC backup. Without backups it stays, and writes stay blocked until recovery runs.
    """
    path = inside(device.root, REPLACE_JOURNAL)
    if backups is None or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
        return None
    data = path.read_bytes()
    try:
        journal = json.loads(data)
    except ValueError:
        return None
    if not (isinstance(journal, dict) and journal.get("version") == 1):
        return None
    digest = hashlib.sha256(data).hexdigest()
    backup_bytes(Path(backups) / device.backup_key / device.version[:20] / f"ClassicDrop.replace-v1-{digest}.json",
                 data, digest)
    path.unlink()
    inside(device.root, REPLACE_JOURNAL + ".tmp").unlink(missing_ok=True)
    pairs = journal.get("pairs")
    diagnostics.log.warning("旧版替换记录（%d 对曲目）已备份到电脑并从 iPod 移除，新旧曲目都保留",
                            len(pairs) if isinstance(pairs, list) else 0)
    return tr("上次中断的「替换重复歌曲」来自旧版本，无法安全地自动完成：新旧两个版本都保留在 iPod 上，请手动删除不需要的那一首。旧记录已备份到电脑。")


def _read_replace_journal(device):
    path = inside(device.root, REPLACE_JOURNAL)
    if not path.is_file():
        return None
    if path.stat().st_size > 16 * 1024 * 1024:
        raise ValueError(tr("替换中断记录超出可读取范围。"))
    data = json.loads(path.read_text(encoding="utf8"))
    if isinstance(data, dict) and data.get("version") == 1:
        # v1 recorded only transient track numbers. Even db_track_id can be reused after deletion, so
        # recover_interrupted sets it aside (_retire_legacy_replace_journal) instead of finishing it.
        raise ValueError(tr("替换操作尚未完成。请先点「工具与备份 → 恢复中断操作」。"))
    if not isinstance(data, dict) or data.get("version") != 2 or not data.get("pairs"):
        raise ValueError(tr("替换中断记录格式无效，已保留现场。"))
    return data


def _check_replace_state(device, replacement):
    """Called under the database lock, after any stage has handed off its successor journal."""
    pending = _read_replace_journal(device)
    if replacement is None:
        if pending is not None:
            raise ValueError(tr("替换操作尚未完成。请先点「工具与备份 → 恢复中断操作」。"))
        return
    if (pending != replacement.journal or device.version != replacement.expected
            or (pending is not None and pending.get("database") != device.version)):
        raise ValueError(tr("曲库与替换记录不一致。已保留新旧曲目，请先核对。"))


def _check_replace_file(device, identity):
    rel, size, sha = identity
    path = inside(device.root, rel)
    if (not rel.casefold().startswith(MUSIC.casefold() + "/") or not path.is_file()
            or path.stat().st_size != size or fingerprint(path) != sha):
        raise ValueError(tr("替换曲目的音频已变化或丢失，已停止清理：{rel}", rel=rel))


def _replacement_plan(device, replacement, database, plan, additions, locations, removed):
    """Record the next journal in plan.json *before* committing the corresponding database.

    Recovery publishes it only when that DB is live. A failed/rolled-back batch therefore leaves
    the previous pairs intact, whereas a disconnect after a swap cannot strand the new songs.
    """
    previous = replacement.journal
    if replacement.targets is None:
        # Migration/removal: verify both identities under the same lock as the change.
        by_id = {t.track_id: t.metadata.location for t in device.library.snapshot.tracks}
        identities = previous["identities"]
        for old, new in previous["pairs"]:
            for tid in (old, new):
                identity = identities[str(tid)]
                if by_id.get(tid) != identity[0]:
                    raise ValueError(tr("曲库与替换记录不一致。已保留新旧曲目，请先核对。"))
                _check_replace_file(device, identity)
        if removed:
            # Retain the old audio in quarantine if the replacement goes missing during the swap.
            plan["replacement_keep"] = [identities[str(n)] for _, n in previous["pairs"]]
            plan["replacement"] = None
        else:
            plan["replacement"] = dict(previous, database=plan["after"], migrated=True)
        return

    pairs = list(previous["pairs"]) if previous else []
    identities = dict(previous["identities"]) if previous else {}
    stats = dict(previous["stats"]) if previous else {}
    deps = {a.dependency.relative_path: a.dependency for a in additions}
    targets = [(old, deps[loc]) for key, old in replacement.targets.items()
               if (loc := locations.get(key)) in deps]
    if targets:
        old_tracks = {t.track_id: t for t in device.library.snapshot.tracks}
        new_ids = {t.metadata.location: t.track_id for t in IPodLibrary(database).snapshot.tracks}
        for old, dep in targets:
            new = new_ids[dep.relative_path]
            rel = old_tracks[old].metadata.location
            path = inside(device.root, rel)
            identities[str(old)] = [rel, path.stat().st_size, fingerprint(path)]
            identities[str(new)] = [dep.relative_path, dep.size, dep.sha256]
            pairs.append([old, new])
            stats[str(new)] = list(replacement.stats[old])
    if pairs:
        journal = dict(version=2, database=plan["after"], pairs=pairs, identities=identities,
                       stats=stats, target_playlist_id=replacement.playlist_id, migrated=False)
        if len(json.dumps(journal, ensure_ascii=False).encode("utf8")) > 16 * 1024 * 1024:
            raise ValueError(tr("替换中断记录超出可读取范围。"))
        plan["replacement"] = journal


def _handoff_replacement(device, plan):
    """Idempotent: a crash may leave both the music stage and the new replacement journal."""
    successor = plan["replacement"]
    current = _read_replace_journal(device)
    if current == successor:
        return
    if current is not None and current.get("database") != plan["before"]:
        raise ValueError(tr("曲库与替换记录不一致。已保留新旧曲目，请先核对。"))
    if successor is None:
        inside(device.root, REPLACE_JOURNAL).unlink(missing_ok=True)
    else:
        if successor.get("database") != plan["after"]:
            raise ValueError(tr("曲库与替换记录不一致。已保留新旧曲目，请先核对。"))
        _write_replace_journal(device, successor)


def _write_replace_journal(device, payload):
    dest = inside(device.root, REPLACE_JOURNAL)
    tmp = inside(device.root, REPLACE_JOURNAL + ".tmp")
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf8")
    # A failed rename can leave a partial scratch file. The durable stage still owns the payload.
    tmp.unlink(missing_ok=True)
    write_file(tmp, raw)
    if fingerprint(tmp) != hashlib.sha256(raw).hexdigest():
        raise OSError(tr("替换中断记录格式无效，已保留现场。"))
    os.replace(tmp, dest)


def _apply_replace_migration(snap, old_to_new, new_to_stats, *, target_playlist_id=None):
    """Map old_id -> new_id in-place across all editable playlists preserving duplicate occurrences and order."""
    new_playlists = []
    for pl in snap.playlists:
        if editable_playlist(pl) and any(tid in old_to_new for tid in pl.track_ids):
            entries = list(pl.entries)
            if target_playlist_id is not None and pl.playlist_id == target_playlist_id:
                # Phase 1 appended each new_id once to the target playlist; drop only that single trailing
                # occurrence when its corresponding old_id already lives in this playlist so existing
                # duplicate occurrences like [A, old, B, old] map cleanly to [A, new, B, new].
                for old_id, new_id in old_to_new.items():
                    if any(e.track_id == old_id for e in entries):
                        for pos in range(len(entries) - 1, -1, -1):
                            if entries[pos].track_id == new_id:
                                entries.pop(pos)
                                break
            mapped_ids = tuple(old_to_new.get(e.track_id, e.track_id) for e in entries)
            new_playlists.append(replace(pl, entries=playlist_entries(mapped_ids, tuple(entries))))
        else:
            new_playlists.append(pl)

    new_tracks = tuple(
        replace(t, rating=new_to_stats[t.track_id][0], play_count=new_to_stats[t.track_id][1])
        if t.track_id in new_to_stats else t
        for t in snap.tracks
    )
    return replace(snap, tracks=new_tracks, playlists=tuple(new_playlists))


def _settle_replace_journal(device, backups, report=lambda _: None):
    """The add, migration and removal commits each advance the journal under the device lock."""
    data = _read_replace_journal(device)
    if data is None:
        return 0
    if data.get("database") != device.version:
        raise ValueError(tr("曲库与替换记录不一致。已保留新旧曲目，请先核对。"))
    pairs = data["pairs"]
    try:
        ids = [tid for pair in pairs for tid in pair]
        if (not isinstance(pairs, list) or any(len(pair) != 2 for pair in pairs)
                or not all(type(tid) is int and tid > 0 for tid in ids)
                or len(ids) != len(set(ids)) or not set(ids) <= {t.track_id for t in device.library.snapshot.tracks}
                or set(data["identities"]) != {str(tid) for tid in ids}
                or set(data["stats"]) != {str(n) for _, n in pairs}):
            raise ValueError
        new_to_stats = {int(k): (int(v[0]), int(v[1])) for k, v in data["stats"].items()}
    except (TypeError, KeyError, ValueError, IndexError, AttributeError) as exc:
        raise ValueError(tr("替换中断记录格式无效，已保留现场。")) from exc
    replacement = _Replacement(device.version, journal=data)
    if not data.get("migrated"):
        report(tr("正在将原曲歌单与评级迁移至新曲目（{n} 项）…", n=len(pairs)))
        snap = device.library.snapshot
        migrated = _apply_replace_migration(snap, dict(pairs), new_to_stats,
                                            target_playlist_id=data.get("target_playlist_id"))
        if migrated != snap:
            transfer(device, (), backups, report, desired=migrated, _replacement=replacement)
            device = Device.open(device.root, device.guid.hex() if device.guid else None)
    report(tr("正在清理被替换的原曲目（{n} 项）…", n=len(pairs)))
    transfer(device, (), backups, report, remove_ids=[o for o, _ in pairs], remove_music_only=False,
             _replacement=replacement)
    return len(pairs)


class PartialTransfer(OSError):
    """A send stopped after a confirmed commit, including a failure while settling replacements.

    done_keys are the reviewed keys now on the iPod or settled (skipped duplicates), cause the exception that
    stopped the rest. added, skipped, replaced and backup count what the committed batches did.
    """

    def __init__(self, cause, *, added, skipped, replaced, backup, done_keys, parts, done_parts,
                 recovery_pending=False):
        super().__init__(str(cause))
        self.cause = cause
        self.added, self.skipped, self.replaced, self.backup = added, skipped, replaced, backup
        self.done_keys = tuple(done_keys)
        self.parts, self.done_parts = parts, done_parts
        self.recovery_pending = recovery_pending or done_parts == parts

    @property
    def cancelled(self):
        return isinstance(self.cause, Cancelled)


def send_batches(device, keys, reviewed, formats, *, lyrics_mode=DEFAULT_LYRICS_MODE, report=lambda _: None,
                 cancelled=None, temp_free=None):
    """Indices into keys for each batch of a send, after checking there is room (raises space.NoSpaceError).

    A batch is staged in the temp folder, committed and cleared before the next one is staged, so a send of
    thousands of songs needs the temp room of one batch, not of all of them.
    """
    supports_lyrics = getattr(device, "supports_lyrics", True)
    sizes = []
    total = len(keys)
    for index, key in enumerate(keys, 1):
        check(cancelled)
        if total >= 50 and (index == 1 or index % 50 == 0 or index == total):
            report(counted(tr("正在估算所需空间 {index}/{total}", index=index, total=total), index, total))
        song = reviewed[key]
        mode = formats.get(key, song.mode)
        mode = supported_audio_mode(mode, device.supports_alac, copy_requires_alac=song.copy_requires_alac)
        staged = mode != "copy" or song.needs_copy_for(lyrics_mode, supports_lyrics)
        sizes.append(space.item_size(song, mode, staged=staged, video_profile=device.video_profile))
    return space.plan(sizes, device_root=device.root, cover_bytes=space.cover_reserve(device),
                      temp_free=temp_free).batches


def transfer_with_duplicates(device, reviewed, backups, report=lambda _: None, *,
                             decisions=None, match_existing=None, playlist_id=None, new_playlist_name=None,
                             cover_mode=DEFAULT_COVER_MODE, failed_out=None, lyrics_mode=DEFAULT_LYRICS_MODE,
                             cancelled=None):
    """Execute a reviewed import batch honoring per-item skip / replace / keep_both duplicate resolutions.

    cancelled stops the first phase (adding the new songs) like transfer() does. Once those are committed, the
    journalled migration and removal run to the end, so a replacement is never left half done.

    A send too large for the temp folder in one go (see send_batches) is added in batches, each committed on
    its own. When a later batch is cancelled or fails, the replacements of the committed ones still finish and
    PartialTransfer is raised; a failure in the first batch raises as it is.

    Every replacement phase stages its successor journal before swapping the database. The committed
    pairs survive a disconnect between batches or during playlist/rating migration and are resumed by
    recover_interrupted(). Returns (added_new, skipped_total, replaced_count, backup).
    """
    decisions = decisions or {}
    match_existing = match_existing or {}
    skipped_keys = {}
    to_playlist = playlist_id is not None or new_playlist_name is not None
    active_keys = []
    allow_dup_keys = set()
    replace_targets = {}  # song_key -> old_track_id (unique old_track_id per replacement)
    claimed_old_ids = set()

    for key in reviewed:
        action = decisions.get(key)
        old_id = match_existing.get(key)
        if action == "skip":
            skipped_keys[key] = old_id
        elif action == "replace" and old_id is not None:
            active_keys.append(key)
            allow_dup_keys.add(key)
            if old_id in claimed_old_ids:
                raise ValueError(tr("同一首原曲只能选一个替换版本，请调整重复项选择。"))
            claimed_old_ids.add(old_id)
            replace_targets[key] = old_id
        elif action == "keep_both":
            active_keys.append(key)
            allow_dup_keys.add(key)
        else:
            active_keys.append(key)

    if not active_keys and not (to_playlist and any(tid is not None for tid in skipped_keys.values())):
        return 0, len(skipped_keys), 0, None

    # Record ratings & play counts before Phase 1 so replaced tracks preserve user history.
    old_stats = {}
    if replace_targets:
        try:
            heard = listening(device)
        except Exception:
            heard = {}
        snap_before = device.library.snapshot
        by_id_before = {t.track_id: t for t in snap_before.tracks}
        for old_id in replace_targets.values():
            old_track = by_id_before.get(old_id)
            if old_track is None:
                raise ValueError(tr("有曲目已不在当前曲库中。请刷新后再操作。"))
            old_stats[old_id] = heard.get(old_id, (old_track.rating, old_track.play_count))

    active_reviewed = {k: reviewed[k] for k in active_keys}
    active_formats = {k: reviewed[k].mode for k in active_keys}
    replacement = (_Replacement(device.version, targets=replace_targets, stats=old_stats, playlist_id=playlist_id)
                   if replace_targets else None)
    batches = (send_batches(device, active_keys, active_reviewed, active_formats, lyrics_mode=lyrics_mode,
                            report=report, cancelled=cancelled) if active_keys else ((),))
    guid_hex = device.guid.hex() if device.guid else None
    added = skipped = 0
    backup = None
    stopped = None
    done_keys = []
    done_parts = 0
    target, new_name = playlist_id, new_playlist_name
    current = device
    queue = list(reviewed)
    positions = {key: i for i, key in enumerate(queue)}
    start = 0
    for part, batch in enumerate(batches, 1):
        keys = tuple(active_keys[i] for i in batch)
        # Batches partition active keys in order. Attach intervening skips to the preceding batch.
        end = positions[active_keys[batches[part][0]]] if part < len(batches) else len(queue)
        batch_keys = queue[start:end]
        start = end
        batch_skips = len(batch_keys) - len(keys)
        order = ()
        if to_playlist and batch_skips:
            order = tuple((key, skipped_keys.get(key)) for key in batch_keys
                          if key not in skipped_keys or skipped_keys[key] is not None)
        if len(batches) > 1:
            first = [True]

            def batch_report(line, part=part, first=first):
                report(in_batch(line, part, len(batches), first=first[0] and part > 1))
                first[0] = False
        else:
            batch_report = report
        try:
            if part > 1:
                current = Device.open(device.root, guid_hex)
                if new_name is not None:
                    made = next((pl for pl in current.library.snapshot.playlists
                                 if pl.name.casefold() == new_name.strip().casefold()), None)
                    if made is not None:
                        target, new_name = made.playlist_id, None
            batch_added, batch_skipped, batch_backup = transfer(
                current, keys, backups, batch_report,
                reviewed={k: active_reviewed[k] for k in keys}, formats={k: active_formats[k] for k in keys},
                playlist_id=target, new_playlist_name=new_name,
                cover_mode=cover_mode, allow_duplicate_files=frozenset(allow_dup_keys.intersection(keys)),
                _playlist_order=order,
                added_locations_out={}, _replacement=replacement,
                failed_out=failed_out,
                lyrics_mode=lyrics_mode,
                cancelled=cancelled,
                protected_backups=frozenset({backup.parent.name}) if backup is not None else frozenset(),
            )
        except PartialTransfer as partial:
            # The DB swap succeeded. Leave the pending stage untouched for explicit recovery.
            raise PartialTransfer(partial.cause, added=added + partial.added,
                                  skipped=skipped + batch_skips + partial.skipped, replaced=0,
                                  backup=backup or partial.backup, done_keys=(*done_keys, *batch_keys),
                                  parts=len(batches), done_parts=done_parts + 1, recovery_pending=True) from partial
        except Exception as exc:
            if done_parts == 0:
                raise
            diagnostics.log.warning("分批传输在第 %d/%d 批停止：%s", part, len(batches), exc)
            stopped = exc
            break
        added += batch_added
        skipped += batch_skips + batch_skipped
        done_keys.extend(batch_keys)
        done_parts += 1
        if batch_backup is not None and backup is None:
            backup = batch_backup  # the library as it was before the whole send
        if len(batches) > 1:
            diagnostics.log.info("分批传输：第 %d/%d 批已提交（%d 项）", part, len(batches), batch_added)

    replaced_count = 0
    recovery_pending = False
    if replacement is not None and replacement.journal is not None:
        try:
            fresh = Device.open(device.root, guid_hex)
            _check_replace_state(fresh, replacement)
            replaced_count = _settle_replace_journal(fresh, backups, report)
        except Exception as exc:
            recovery_pending = True
            stopped = OSError(
                tr("新曲目已安全写入 iPod，但替换收尾（迁移歌单或清理原曲）中断。重新连接后点「工具与备份 → 恢复中断操作」即可自动完成剩余替换。\n{exc}", exc=exc)
            )

    if stopped is not None:
        raise PartialTransfer(stopped, added=max(0, added - replaced_count), skipped=skipped,
                              replaced=replaced_count, backup=backup, done_keys=done_keys,
                              parts=len(batches), done_parts=done_parts, recovery_pending=recovery_pending)
    return max(0, added - replaced_count), skipped, replaced_count, backup


def update_library(device, desired, backups, report=lambda _: None):
    return transfer(device, (), backups, report, desired=desired)


def apply_device_covers(device, custom_covers, backups, report=lambda _: None, *, desired=None,
                        cover_mode=DEFAULT_COVER_MODE):
    return transfer(device, (), backups, report, desired=desired, custom_covers=custom_covers, cover_mode=cover_mode)


def clear_device_covers(device, track_ids, backups, report=lambda _: None):
    custom = {tid: None for tid in dict.fromkeys(track_ids)}
    return transfer(device, (), backups, report, custom_covers=custom)


@dataclass(frozen=True)
class LyricsScanSummary:
    scanned_tracks: int
    timestamp_updates: dict
    flag_fixes: dict
    v23_upgrades: dict
    stale_flags: dict

    @property
    def merged_updates(self):
        out = {}
        out.update(self.stale_flags)
        out.update(self.flag_fixes)
        out.update(self.v23_upgrades)
        out.update(self.timestamp_updates)
        return out


def scan_device_lyrics(device, report=lambda _: None):
    """Read-only scan of all iPod MP3/M4A tracks for timestamped lyrics, missing flags, or MP3 lyrics the iPod
    doesn't show (ID3v2.4 USLT or TXXX)."""
    tracks = [t for t in device.library.snapshot.tracks if not is_video(t) and t.metadata.location]
    ts_updates = {}
    flag_fixes = {}
    v23_upgrades = {}
    stale_flags = {}
    scanned = 0
    for idx, track in enumerate(tracks, 1):
        loc = track.metadata.location
        if not loc.casefold().startswith(MUSIC.casefold() + "/") or not supports_embedded_lyrics(loc):
            continue
        path = inside(device.root, loc)
        if not path.is_file():
            continue
        scanned += 1
        if idx == 1 or idx % 25 == 0 or idx == len(tracks):
            report(counted(tr("正在检查机内歌词 {idx}/{n} · {title}", idx=idx, n=len(tracks), title=track.title), idx, len(tracks)))
        raw = read_embedded_lyrics(path)
        norm = normalize_newlines(raw).strip("\n") if raw else ""
        if norm:
            if has_timestamps(norm):
                cleaned = clean_lyrics(norm)
                if cleaned != norm:
                    ts_updates[track.track_id] = cleaned
                    continue
            if mp3_needs_v23_lyrics(path):
                v23_upgrades[track.track_id] = norm
            elif not track.metadata.has_lyrics:
                flag_fixes[track.track_id] = norm
        elif track.metadata.has_lyrics:
            stale_flags[track.track_id] = ""
    return LyricsScanSummary(
        scanned_tracks=scanned,
        timestamp_updates=ts_updates,
        flag_fixes=flag_fixes,
        v23_upgrades=v23_upgrades,
        stale_flags=stale_flags,
    )


def update_device_lyrics(device, updates, backups, report=lambda _: None):
    """Atomically edit embedded lyrics and iPodDB flags/SQLite lyrics for existing tracks with crash rollback.

    `updates` maps track_id -> new_lyrics_text (empty string clears lyrics).
    Returns (rewritten_audio_count, flag_only_count, backup_path_or_None).
    """
    if not device.writable:
        raise ValueError(tr("设备处于只读状态，无法写入歌词。"))
    if not device.supports_lyrics:
        raise ValueError(tr("当前连接的 iPod 机型不支持原厂歌词显示。"))
    if not updates:
        return 0, 0, None
    temp_root = Path(tempfile.gettempdir()).resolve()
    if temp_root.is_relative_to(device.root):
        raise ValueError(tr("修改歌词需要电脑上的临时目录。"))
    if Path(backups).resolve().is_relative_to(device.root):
        raise ValueError(tr("曲库备份必须存放在电脑上。"))

    with device_lock(device) as release_database, tempfile.TemporaryDirectory(
        prefix="ClassicDrop-lyrics-", dir=temp_root
    ) as workdir:
        recover(device, backups)
        recover_lyrics(device, backups)
        _check_replace_state(device, None)
        snap = device.library.snapshot
        by_id = {t.track_id: t for t in snap.tracks}

        prepared_lyrics = []
        file_swaps = []  # (rel, tmp_path, old_size, old_sha, new_size, new_sha, backup_name)
        updated_tracks = {}  # track_id -> (new_text, new_size)
        rewritten = 0
        flag_only = 0
        total = len(updates)

        for idx, (tid, raw_text) in enumerate(updates.items(), 1):
            track = by_id.get(tid)
            if track is None:
                raise ValueError(tr("有曲目已不在当前曲库中，请刷新后再试。"))
            rel = track.metadata.location
            if not rel or not rel.casefold().startswith(MUSIC.casefold() + "/") or not supports_embedded_lyrics(rel):
                raise ValueError(tr("「{title}」的音频格式不支持写入 iPod 原厂歌词（仅支持 MP3 和 M4A）。", title=track.title))
            live = inside(device.root, rel)
            if not live.is_file():
                raise ValueError(tr("设备上找不到「{title}」的音频文件。", title=track.title))
            report(counted(tr("准备歌词 {idx}/{total} · {title}", idx=idx, total=total, title=track.title), idx, total))
            new_text = normalize_newlines(raw_text).strip("\n") if raw_text else ""
            cur_text = normalize_newlines(read_embedded_lyrics(live)).strip("\n")
            old_size = live.stat().st_size
            old_sha = fingerprint(live)
            needs_v23 = bool(new_text) and mp3_needs_v23_lyrics(live)

            if cur_text == new_text and not needs_v23:
                if track.metadata.has_lyrics == bool(new_text) and not device.uses_sqlite:
                    continue
                prepared_lyrics.append(PreparedLyrics(tid, new_text, FileDependency(rel, old_size, old_sha)))
                updated_tracks[tid] = (new_text, old_size)
                flag_only += 1
            else:
                tmp_copy = Path(workdir) / f"lyr-{idx}{live.suffix.lower()}"
                shutil.copyfile(live, tmp_copy)
                if not write_embedded_lyrics(tmp_copy, new_text):
                    raise ValueError(tr("「{title}」的音频格式不支持写入歌词。", title=track.title))
                verify_text = normalize_newlines(read_embedded_lyrics(tmp_copy)).strip("\n")
                if verify_text != new_text:
                    raise OSError(tr("写入歌词后复读校验不一致：{title}", title=track.title))
                new_size = tmp_copy.stat().st_size
                new_sha = fingerprint(tmp_copy)
                backup_name = f"old-{len(file_swaps) + 1}{live.suffix.lower()}"
                prepared_lyrics.append(PreparedLyrics(tid, new_text, FileDependency(rel, new_size, new_sha)))
                file_swaps.append((rel, tmp_copy, old_size, old_sha, new_size, new_sha, backup_name))
                updated_tracks[tid] = (new_text, new_size)
                rewritten += 1

        if not updated_tracks:
            return 0, 0, None

        desired = replace(
            snap,
            tracks=tuple(
                replace(
                    t,
                    metadata=replace(
                        t.metadata,
                        lyrics=updated_tracks[t.track_id][0],
                    ),
                )
                if t.track_id in updated_tracks else t
                for t in snap.tracks
            ),
        )
        sqlite_sources = read_sqlite_sources(device)
        res_kwargs = {"lyrics": tuple(prepared_lyrics)}
        if sqlite_sources:
            res_kwargs["sqlite_sources"] = sqlite_sources
        report(tr("核对曲库歌词标志与设备校验值…"))
        prepared = prepared_database(
            device, (), desired,
            lyrics_updates=tuple(updated_tracks),
            resources=WriteResources(**res_kwargs),
            report=report,
        )
        database = prepared.itunes
        new_hash = hashlib.sha256(database).hexdigest()
        extra_bytes = {}
        if prepared.sqlite is not None:
            for name, data in prepared.sqlite.artifacts():
                extra_bytes[f"{SQLITE_DIR}/{name}"] = data

        needed = (len(database) + sum(len(d) for d in extra_bytes.values())
                  + sum(old_sz + max(0, new_sz - old_sz) for _, _, old_sz, _, new_sz, _, _ in file_swaps)
                  + (max((new_sz for _, _, _, _, new_sz, _, _ in file_swaps), default=0)))
        if shutil.disk_usage(device.root).free < needed:
            raise OSError(tr("iPod 可用空间不足，无法安全暂存歌词修改。"))

        backup_dir = Path(backups) / device.backup_key / device.version[:20]
        backup = backup_bytes(backup_dir / Path(device.db_relative).name, device.original, device.version)
        extra_records = []
        for rel, new_data in extra_bytes.items():
            live_ex = inside(device.root, rel)
            new_ex_sha = hashlib.sha256(new_data).hexdigest()
            old_ex_sha = b_name = None
            if live_ex.is_file():
                old_ex = live_ex.read_bytes()
                old_ex_sha = hashlib.sha256(old_ex).hexdigest()
                b_name = f"{live_ex.name}-{old_ex_sha}"
                backup_bytes(backup_dir / b_name, old_ex, old_ex_sha)
            extra_records.append([rel, old_ex_sha, new_ex_sha, b_name])

        plan = {
            "version": 1,
            "before": device.version,
            "after": new_hash,
            "db": device.db_relative,
            "files": [[rel, old_sz, old_sh, new_sz, new_sh, bname]
                      for rel, _, old_sz, old_sh, new_sz, new_sh, bname in file_swaps],
        }
        if extra_records:
            plan["extras"] = extra_records

        folder = inside(device.root, LYRICS_STAGE)
        folder.mkdir()
        try:
            # 1. Stage verified originals on iPod first so pre-commit crash can always restore byte-for-byte.
            for idx, (rel, _, old_sz, old_sh, _, _, bname) in enumerate(file_swaps, 1):
                report(counted(tr("备份原音频 {idx}/{n}…", idx=idx, n=len(file_swaps)), idx, len(file_swaps)))
                src_live = inside(device.root, rel)
                dst_bak = _lyrics_stage_file(device, bname)
                with src_live.open("rb") as src, dst_bak.open("xb") as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
                    out.flush()
                    system.flush_to_disk(out.fileno())
                if dst_bak.stat().st_size != old_sz or fingerprint(dst_bak) != old_sh:
                    raise OSError(tr("暂存原音频副本校验失败：{rel}", rel=rel))

            write_file(_lyrics_stage_file(device, "plan.tmp"), json.dumps(plan, separators=(",", ":")).encode("utf8"))
            os.replace(_lyrics_stage_file(device, "plan.tmp"), _lyrics_stage_file(device, "plan.json"))
            staged_db = _lyrics_stage_file(device, "new.db")
            write_file(staged_db, database)
            if fingerprint(staged_db) != new_hash:
                raise OSError(tr("iPod 上的暂存曲库校验失败。"))

            # 2. Replace modified audio files via atomic stage part + SHA-256 verification.
            part = _lyrics_stage_file(device, "media.part")
            for idx, (rel, tmp_copy, _, _, new_sz, new_sh, _) in enumerate(file_swaps, 1):
                report(counted(tr("写入更新后的歌词音频 {idx}/{n}…", idx=idx, n=len(file_swaps)), idx, len(file_swaps)))
                part.unlink(missing_ok=True)
                with tmp_copy.open("rb") as src, part.open("xb") as out:
                    shutil.copyfileobj(src, out, 1024 * 1024)
                    out.flush()
                    system.flush_to_disk(out.fileno())
                if part.stat().st_size != new_sz or fingerprint(part) != new_sh:
                    raise OSError(tr("写入歌词音频校验失败：{rel}", rel=rel))
                os.replace(part, inside(device.root, rel))

            if extra_records:
                report(tr("更新设备伴随歌词库…"))
                ex_part = _lyrics_stage_file(device, "extra.part")
                for rel, _, new_ex_sha, _ in extra_records:
                    if rel not in ALLOWED_EXTRAS:
                        raise ValueError(tr("伴随曲库路径无效：{rel}", rel=rel))
                    target_ex = inside(device.root, rel)
                    target_ex.parent.mkdir(parents=True, exist_ok=True)
                    ex_part.unlink(missing_ok=True)
                    write_file(ex_part, extra_bytes[rel])
                    if fingerprint(ex_part) != new_ex_sha:
                        raise OSError(tr("伴随曲库写入校验失败：{name}", name=target_ex.name))
                    os.replace(ex_part, target_ex)

            report(tr("提交曲库…"))
            live_db = inside(device.root, device.db_relative)
            if fingerprint(live_db) != device.version:
                raise ValueError(tr("修改歌词期间曲库发生变化。"))
            release_database()
            if new_hash != device.version:
                os.replace(staged_db, live_db)
                if fingerprint(live_db) != new_hash:
                    raise OSError(tr("写入后的曲库校验失败。电脑上的备份在：{backup}", backup=backup))
            write_file(_lyrics_stage_file(device, "committed.ok"), b"ok")
        except Exception as exc:
            try:
                recover_lyrics(device, backups)
            except Exception as rec_err:
                raise OSError(tr("{exc}\n恢复记录已保留。重新连接后点「恢复中断操作」。\n{rec_err}", exc=exc, rec_err=rec_err)) from exc
            raise
        try:
            recover_lyrics(device, backups)
        except (OSError, ValueError) as exc:
            raise OSError(tr("歌词已写入，暂存记录尚未清理完。请刷新后点「恢复中断操作」。\n{exc}", exc=exc)) from exc
        try:
            prune_backups(backups, device=device, keep=DEFAULT_BACKUP_KEEP,
                          protected_keys=frozenset({backup.parent.name}))
        except OSError as exc:
            diagnostics.log.warning("自动清理旧曲库备份失败（不影响本次歌词更新）：%s", exc)
        return rewritten, flag_only, backup


def organize_device_lyrics(device, backups, report=lambda _: None):
    """Scan and batch-clean all timestamped lyrics and missing display flags across the iPod."""
    summary = scan_device_lyrics(device, report)
    updates = summary.merged_updates
    if not updates:
        return summary, 0, 0, None
    rewritten, flag_only, backup = update_device_lyrics(device, updates, backups, report)
    return summary, rewritten, flag_only, backup


def export_tracks(device, tracks, directory, report=lambda _: None):
    directory = Path(directory).resolve(strict=True)
    if directory.is_relative_to(device.root) or not directory.is_dir():
        raise ValueError(tr("请选择电脑上的导出文件夹。"))
    if not device.synthesized_db and fingerprint(inside(device.root, device.db_relative)) != device.version:
        raise ValueError(tr("曲库已改变。请刷新设备。"))
    written = 0
    for track in tracks:
        try:
            location = track.metadata.location
            if not location.casefold().startswith(MUSIC.casefold() + "/"):
                raise ValueError(tr("这首歌没有可导出的本地音乐路径。"))
            source = inside(device.root, location)
            suffix = source.suffix.lower()
            if not re.fullmatch(r"\.[a-z0-9]{1,5}", suffix):
                raise ValueError(tr("设备文件扩展名无效。"))
            title = " - ".join(s for s in (track.artist, track.title) if s)
            stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title)[:100].strip(" .") or str(track.track_id)
            if Path(stem + suffix).is_reserved():
                stem = "_" + stem
            if not source.is_file():
                raise ValueError(tr("设备上找不到这首歌的音频文件。"))
            actual_size = source.stat().st_size
            if actual_size != track.size_bytes:
                diagnostics.log.warning(
                    "导出音频大小与曲库记录不符，仍按实际文件导出：%s（曲库 %d 字节，磁盘 %d 字节）",
                    source.name, track.size_bytes, actual_size,
                )
            report(counted(tr("导出 {value}/{n} · {title}", value=written + 1, n=len(tracks), title=track.title), written + 1, len(tracks)))
            with tempfile.NamedTemporaryFile(dir=directory, prefix=".classicdrop-", delete=False) as staged:
                temp = Path(staged.name)
            try:
                with source.open("rb") as src, temp.open("wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                    dst.flush()
                    system.flush_to_disk(dst.fileno())
                digest = fingerprint(temp)
                if digest != fingerprint(source):
                    raise OSError(tr("导出文件校验失败。"))
                index = 1
                while True:
                    name = stem if index == 1 else f"{stem} ({index})"
                    destination = directory / (name + suffix)
                    if destination.exists() or destination.is_symlink():
                        # POSIX rename silently overwrites; the no-replace check must run first.
                        if destination.is_file() and not destination.is_symlink() and fingerprint(destination) == digest:
                            break
                        index += 1
                        continue
                    try:
                        temp.rename(destination)
                        written += 1
                        break
                    except FileExistsError:
                        index += 1
            finally:
                temp.unlink(missing_ok=True)
        except Exception as exc:
            raise OSError(tr("已新导出 {written} 首。处理「{title}」时出错：{value}", written=written, title=track.title, value=diagnostics.friendly_error(exc))) from exc
    return written
