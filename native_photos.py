"""Read, add, organize, export and delete native iPod Photos (Photos/Photo Database + Thumbs + Full Resolution)."""

from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import re
import time
from uuid import uuid4

from PIL import Image, ImageOps

import cpuarch
import diagnostics
import system
from progress import check, committing, counted
cpuarch.import_wasmtime()
from iPodDB.library import (
    FileDependency,
    IPodPhotoAlbumDetails,
    Photo,
    PhotoAlbum,
    PhotoAlbumKind,
    PhotoFileFormat,
    PhotoLibrary,
    PhotoPixelFormat,
    PhotoPixels,
    PhotoRepresentation,
    PhotoRepresentationKind,
    PhotoThumbnailFormat,
    PreparedPhoto,
    SourceFile,
    WriteResources,
    content_sha256,
    encode_photo_thumbnail,
    select_photo_thumbnail,
)
from library import MAX_DB, fingerprint, inside, write_file
from native_covers import CLASSIC
from transfer import backup_bytes, device_lock
from i18n import tr

PHOTO_DB = "Photos/Photo Database"
PHOTO_THUMBS = "Photos/Thumbs"
PHOTO_ORIGINALS = "Photos/Full Resolution"
PHOTO_STAGE = "Photos/ClassicDrop.photo-stage"
PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
PHOTO_FILETYPES = [("图片文件", "*.jpg *.jpeg *.png *.webp *.bmp")]
_OWNED_ORIGINAL = re.compile(r"Photos/Full Resolution/CD[0-9A-F]{12}\.jpg", re.I)
_OWNED_SHARD = re.compile(r"Photos/Thumbs/F\d+_[1-9][0-9]*\.ithmb", re.I)
_MAX_PHOTO_SHARD = 250 * 1024 * 1024


def photo_layout(device):
    """Artwork capability block containing photo_formats for this iPod, or None when unsupported."""
    if getattr(device, "shuffle_version", 0):
        return None
    player = device.profile
    if player is not None:
        art = player.capabilities.artwork
        return art if getattr(art, "photo_formats", ()) else None
    return CLASSIC


def photo_formats(artwork):
    if artwork is None:
        return ()
    return tuple(
        PhotoThumbnailFormat(f.format_id, f.width, f.height, f.row_bytes, PhotoPixelFormat(f.pixel_format.value))
        for f in artwork.photo_formats
    )


def load_photo_library(device):
    """Return (library_with_photos, PhotoLibrary). When no Photo Database exists yet, returns an empty PhotoLibrary."""
    db_path = inside(device.root, PHOTO_DB)
    if not db_path.is_file():
        return device.library, PhotoLibrary()
    size = db_path.stat().st_size
    if not 0 < size <= MAX_DB:
        raise ValueError(tr("现有 Photo Database 的大小无效。"))
    raw = db_path.read_bytes()
    lib = device.library.with_photos(raw)
    return lib, lib.snapshot.photos or PhotoLibrary()


def load_photo_thumbnail(root, photo, formats, target_px=160):
    """Decode one stored iPod photo thumbnail into a PIL RGB Image, or None if unreadable."""
    read = select_photo_thumbnail(photo, formats, target_px)
    if read is None:
        return None
    path = inside(root, read.relative_path)
    if not path.is_file():
        return None
    with path.open("rb") as stream:
        stream.seek(read.offset)
        payload = stream.read(read.length)
    if len(payload) != read.length:
        return None
    pixels = read.decode(payload)
    return Image.frombytes("RGB", (pixels.width, pixels.height), pixels.rgb888)


def _next_u32_id(used, start=1):
    """Allocate a unique unsigned 32-bit identity in [1, 0xFFFFFFFF], wrapping safely past 0xFFFFFFFF."""
    used_set = {int(i) for i in used}
    if used_set:
        cand = max(used_set) + 1
        if start <= cand <= 0xFFFFFFFF and cand not in used_set:
            return cand
    cand = max(1, int(start))
    while cand in used_set and cand <= 0xFFFFFFFF:
        cand += 1
    if cand > 0xFFFFFFFF:
        raise ValueError(tr("照片库编号空间已满，无法分配新编号。"))
    return cand


def _friendly_photo_issues(issues):
    """Deduplicate and translate low-level PhotosDB write validation issues into clear Chinese."""
    diagnostics.log.warning("PhotosDB 写入检查未通过：%s", "; ".join(f"{i.code}: {i.message}" for i in issues))
    lines = []
    seen = set()
    for issue in issues:
        raw = (issue.message or "").strip()
        code = (getattr(issue, "code", "") or "").strip()
        if not raw or raw in seen:
            continue
        seen.add(raw)
        low = raw.lower()
        if code == "photos.empty_creation" or "create a photo database by adding" in low:
            msg = tr("当前 iPod 还没有初始化照片库，请先添加至少一张照片，再新建相册。")
        elif code == "photo_album.master_required" or "master album" in low:
            msg = tr("设备原有照片库缺少主相册结构，已中止写入以保护原有数据。")
        elif code == "photo_album.invalid_creation_policy" or "unique u32 identity" in low:
            msg = tr("照片相册编号或机型相册类型校验未通过，已中止写入以保护原有照片库。")
        elif code == "photos.read_only_formats" or "file formats are retained" in low:
            msg = tr("设备现有照片库的缩略图格式声明与当前机型不一致，已中止写入。")
        elif code == "photos.read_only_order" or "cannot be rearranged" in low:
            msg = tr("原厂照片库不支持重排照片顺序。")
        elif "unsupported" in low or "not supported" in low:
            msg = tr("当前设备照片库包含暂不支持改写的扩展结构，已中止写入。")
        else:
            msg = raw
        if msg not in lines:
            lines.append(msg)
        if len(lines) >= 4:
            break
    return tr("照片库未通过写入检查。\n") + ("\n".join(lines) if lines else tr("请点右下角「反馈」查看详细日志。"))


def _photo_target(device, artwork):
    formats = photo_formats(artwork)
    return replace(
        device.write_target(),
        photo_formats=formats,
        photos_root_value=getattr(artwork, "photos_root_value", 6) or 6,
        include_auxiliary_image_records=getattr(artwork, "include_auxiliary_image_records", True),
    )


def _prepare_rgb_and_jpeg(path):
    """Open, EXIF-orient and convert a local image to RGB + verified JPEG bytes."""
    path = Path(path).resolve(strict=True)
    if path.suffix.lower() not in PHOTO_EXTENSIONS:
        raise ValueError(tr("不支持的照片格式：{name}", name=path.name))
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError(tr("照片文件超过 64 MB：{name}", name=path.name))
    with Image.open(path) as raw_img:
        if raw_img.width * raw_img.height > 32 * 1024 * 1024:
            raise ValueError(tr("照片超过 3200 万像素：{name}", name=path.name))
        img = ImageOps.exif_transpose(raw_img)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb = Image.alpha_composite(bg, rgba).convert("RGB")
        else:
            rgb = img.convert("RGB")
    # Fit huge originals within 4096px max edge so JPEG fits iPod Full Resolution cleanly and fast.
    if max(rgb.width, rgb.height) > 4096:
        rgb.thumbnail((4096, 4096), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=92, optimize=True)
    jpeg = buf.getvalue()
    return rgb, jpeg


def _fit_thumbnail_pixels(rgb, fmt):
    """Scale RGB image to fit fmt.width x fmt.height preserving aspect ratio, returning (PhotoPixels, hp, vp)."""
    scale = min(fmt.width / rgb.width, fmt.height / rgb.height)
    vis_w = max(1, min(fmt.width, round(rgb.width * scale)))
    vis_h = max(1, min(fmt.height, round(rgb.height * scale)))
    # Symmetric padding requires (fmt.width - vis_w) and (fmt.height - vis_h) to be even so
    # fmt.width - 2 * hp == vis_w exactly!
    if (fmt.width - vis_w) % 2:
        vis_w = vis_w - 1 if vis_w > 1 else min(fmt.width, vis_w + 1)
    if (fmt.height - vis_h) % 2:
        vis_h = vis_h - 1 if vis_h > 1 else min(fmt.height, vis_h + 1)
    hp = (fmt.width - vis_w) // 2
    vp = (fmt.height - vis_h) // 2
    resized = rgb.resize((vis_w, vis_h), Image.Resampling.LANCZOS)
    return PhotoPixels(vis_w, vis_h, resized.tobytes()), hp, vp


def _validate_album_name(photo_lib, name, *, album_id=None):
    cleaned = (name or "").strip()
    if not cleaned or len(cleaned) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise ValueError(tr("请输入 1 至 128 个字符的相册名称。"))
    if any(a.album_id != album_id and a.kind is PhotoAlbumKind.ALBUM and a.name.casefold() == cleaned.casefold()
           for a in photo_lib.albums):
        raise ValueError(tr("同名相册已存在，请选择其他名称。"))
    return cleaned


def _existing_shard(root, format_id):
    """Return the highest-numbered existing Photos/Thumbs/F<fid>_<n>.ithmb relative path and bytes, or None."""
    thumbs = inside(root, PHOTO_THUMBS)
    if not thumbs.is_dir():
        return None, 0, b""
    pattern = re.compile(rf"F{format_id}_([1-9][0-9]*)\.ithmb$", re.I)
    best_num = 0
    best_path = None
    for entry in thumbs.iterdir():
        if not entry.is_file() or system.junk_file(entry.name):
            continue
        match = pattern.fullmatch(entry.name)
        if match:
            num = int(match[1])
            if num > best_num:
                best_num = num
                best_path = entry
    if best_path is None:
        return None, 0, b""
    rel = f"{PHOTO_THUMBS}/{best_path.name}"
    return rel, best_num, best_path.read_bytes()


def _photo_stage_file(device, name):
    return inside(device.root, f"{PHOTO_STAGE}/{name}")


def _sha256_prefix(path, length):
    digest = hashlib.sha256()
    remaining = length
    with path.open("rb") as stream:
        while remaining > 0:
            chunk = stream.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest() if remaining == 0 else None


def _finish_photo_swap(device, backups, db_dest, before, after):
    """The Photo Database went missing in the middle of being swapped. Returns the hash now in place, or None.

    FAT drops the old directory entry before the new one arrives. The database is the last file of a batch,
    so the staged copy completes the batch; without it the PC backup undoes it.
    """
    part = _photo_stage_file(device, "photo.part")
    if part.is_file() and fingerprint(part) == after:
        os.replace(part, db_dest)
        return fingerprint(db_dest)
    if backups is None or not re.fullmatch(r"[0-9a-f]{64}", str(before)):
        return None
    source = Path(backups) / device.backup_key / "Photos" / f"Photo Database-{before}"
    if not source.is_file() or fingerprint(source) != before:
        return None
    part.unlink(missing_ok=True)
    write_file(part, source.read_bytes())
    if fingerprint(part) != before:
        raise OSError(tr("从电脑备份还原 Photo Database 时校验失败。"))
    os.replace(part, db_dest)
    return before


def recover_photos(device, backups=None):
    """Under the device lock, settle an interrupted photo write against the actual Photo Database."""
    folder = inside(device.root, PHOTO_STAGE)
    if not folder.exists():
        return
    allowed = {"plan.json", "plan.tmp", "photo.part"}
    if {p.name for p in folder.iterdir() if not system.junk_file(p.name)} - allowed:
        raise ValueError(tr("照片暂存目录内含有无法识别的文件，请检查：{folder}", folder=folder))
    journal = _photo_stage_file(device, "plan.json")
    plan = None
    if journal.exists():
        if journal.stat().st_size > 16 * 1024 * 1024:
            raise ValueError(tr("照片中断记录超出可读取范围。"))
        plan = json.loads(journal.read_text(encoding="utf8"))
    if plan is not None:
        if plan.get("version") != 1:
            raise ValueError(tr("无法识别的照片中断记录版本。已保留暂存文件：{folder}", folder=folder))
        db_dest = inside(device.root, PHOTO_DB)
        current = fingerprint(db_dest) if db_dest.is_file() else None
        before = plan.get("before")
        after = plan.get("after")
        if current is None and before is not None:
            current = _finish_photo_swap(device, backups, db_dest, before, after)
        committed = (current == after)
        rolled_back = (current == before)
        if not (committed or rolled_back):
            raise ValueError(tr("照片库与中断记录不一致。已保留暂存文件：{folder}", folder=folder))
        if rolled_back:
            for rel, size, sha in plan.get("originals", ()):
                if not _OWNED_ORIGINAL.fullmatch(rel):
                    raise ValueError(tr("照片中断记录中有非本次可清理的原图路径。"))
                cand = inside(device.root, rel)
                if cand.is_file():
                    if cand.stat().st_size != size or fingerprint(cand) != sha:
                        raise ValueError(tr("暂存的照片原图已被改动，已保留：{rel}", rel=rel))
                    cand.unlink()
            for rel, old_size, old_sha, new_size, new_sha in plan.get("shards", ()):
                if not _OWNED_SHARD.fullmatch(rel):
                    raise ValueError(tr("照片中断记录中有无效缩略图分片路径。"))
                cand = inside(device.root, rel)
                if not cand.is_file():
                    continue
                actual_size = cand.stat().st_size
                if old_size == 0:
                    if actual_size != new_size or fingerprint(cand) != new_sha:
                        raise ValueError(tr("新建的照片缩略图分片已被改动，已保留：{rel}", rel=rel))
                    cand.unlink()
                elif actual_size == old_size and fingerprint(cand) == old_sha:
                    continue
                elif actual_size == new_size and fingerprint(cand) == new_sha and _sha256_prefix(cand, old_size) == old_sha:
                    with cand.open("r+b") as stream:
                        stream.truncate(old_size)
                        stream.flush()
                        system.flush_to_disk(stream.fileno())
                    if fingerprint(cand) != old_sha:
                        raise OSError(tr("回滚照片缩略图分片后校验失败：{rel}", rel=rel))
                else:
                    raise ValueError(tr("照片缩略图分片状态与中断记录不符，已保留：{rel}", rel=rel))
        else:
            for rel in plan.get("orphans", ()):
                if _OWNED_ORIGINAL.fullmatch(rel):
                    try:
                        inside(device.root, rel).unlink(missing_ok=True)
                    except OSError:
                        pass
    elif _photo_stage_file(device, "photo.part").exists():
        raise ValueError(tr("缺少照片传输记录，已保留暂存文件：{folder}", folder=folder))
    for name in ("photo.part", "plan.tmp", "plan.json"):
        _photo_stage_file(device, name).unlink(missing_ok=True)
    folder.rmdir()


def _publish_photo_files(device, backups, old_db_bytes, new_db_bytes, file_writes, *,
                         shard_prefixes=None, orphan_originals=()):
    """Back up existing Photo Database to PC, write versioned photo journal, then atomically commit."""
    if Path(backups).resolve().is_relative_to(device.root):
        raise ValueError(tr("照片库备份必须存放在电脑上。"))
    shard_prefixes = shard_prefixes or {}
    old_sha = content_sha256(old_db_bytes) if old_db_bytes is not None else None
    new_sha = content_sha256(new_db_bytes)
    if old_db_bytes is not None:
        backup_dir = Path(backups) / device.backup_key / "Photos"
        backup_bytes(backup_dir / f"Photo Database-{old_sha}", old_db_bytes, old_sha)

    originals_plan = []
    shards_plan = []
    for rel, data in file_writes.items():
        data_sha = content_sha256(data)
        if _OWNED_ORIGINAL.fullmatch(rel):
            originals_plan.append([rel, len(data), data_sha])
        elif _OWNED_SHARD.fullmatch(rel):
            pref = shard_prefixes.get(rel)
            old_sz, old_sh = (pref.size, pref.sha256) if pref is not None else (0, None)
            shards_plan.append([rel, old_sz, old_sh, len(data), data_sha])

    plan = {
        "version": 1,
        "before": old_sha,
        "after": new_sha,
        "originals": originals_plan,
        "shards": shards_plan,
        "orphans": [rel for rel in orphan_originals if _OWNED_ORIGINAL.fullmatch(rel)],
    }

    stage_dir = inside(device.root, PHOTO_STAGE)
    stage_dir.mkdir(parents=True, exist_ok=True)
    part = _photo_stage_file(device, "photo.part")
    try:
        write_file(_photo_stage_file(device, "plan.tmp"), json.dumps(plan, separators=(",", ":")).encode("utf8"))
        os.replace(_photo_stage_file(device, "plan.tmp"), _photo_stage_file(device, "plan.json"))
        for rel, data in file_writes.items():
            dest = inside(device.root, rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            part.unlink(missing_ok=True)
            write_file(part, data)
            if fingerprint(part) != content_sha256(data):
                raise OSError(tr("照片文件写入前未通过校验：{name}", name=dest.name))
            os.replace(part, dest)
        db_dest = inside(device.root, PHOTO_DB)
        db_dest.parent.mkdir(parents=True, exist_ok=True)
        part.unlink(missing_ok=True)
        write_file(part, new_db_bytes)
        if fingerprint(part) != new_sha:
            raise OSError(tr("Photo Database 写入前未通过校验。"))
        os.replace(part, db_dest)
    except Exception:
        part.unlink(missing_ok=True)
        raise
    recover_photos(device, backups)
    try:
        from transfer import DEFAULT_BACKUP_KEEP, prune_backups
        prune_backups(
            backups, device=device, keep=DEFAULT_BACKUP_KEEP,
            protected_photo_shas=frozenset({old_sha}) if old_sha else frozenset(),
        )
    except OSError as exc:
        diagnostics.log.warning("自动清理旧照片库备份失败（不影响本次写入）：%s", exc)


def add_photos(device, paths, backups, report=lambda _: None, *, album_id=None, new_album_name=None,
               failed_out=None, cancelled=None):
    """Import local image files into the iPod's native Photo Database + Thumbs + Full Resolution.

    When `failed_out` is a list, unreadable/invalid photos are recorded as `(path, name, reason)` and skipped
    instead of aborting the entire batch. `cancelled()` is checked before each photo and raises
    progress.Cancelled: the photos are decoded and the thumbnails built in memory, so the iPod is untouched
    until the write step, which is reported as committing and is not cancelled.
    """
    artwork = photo_layout(device)
    if artwork is None:
        raise ValueError(tr("当前连接的 iPod 机型不支持照片功能。"))
    formats = photo_formats(artwork)
    if not formats:
        raise ValueError(tr("当前机型未声明受支持的照片缩略图格式。"))
    raw_paths = list(paths)
    if not raw_paths:
        return 0
    if album_id is not None and new_album_name is not None:
        raise ValueError(tr("请只选择一个目标相册或新建一个相册。"))

    # Decode and validate all source images before locking or touching the device.
    decoded = []
    for idx, raw_path in enumerate(raw_paths, 1):
        check(cancelled)
        p_raw = Path(raw_path)
        report(counted(tr("处理照片 {idx}/{n} · {name}", idx=idx, n=len(raw_paths), name=p_raw.name), idx, len(raw_paths)))
        try:
            path = p_raw.resolve(strict=True)
            rgb, jpeg = _prepare_rgb_and_jpeg(path)
            mtime = int(path.stat().st_mtime)
            decoded.append((path, rgb, jpeg, mtime))
        except Exception as exc:
            if failed_out is None:
                raise
            reason = diagnostics.friendly_error(exc)
            diagnostics.log.warning("跳过异常照片「%s」：%s", p_raw.name, exc)
            failed_out.append((p_raw, p_raw.name, reason))
    if not decoded:
        return 0

    with device_lock(device):
        recover_photos(device, backups)
        db_path = inside(device.root, PHOTO_DB)
        old_db = db_path.read_bytes() if db_path.is_file() else None
        lib, existing = load_photo_library(device)
        if new_album_name is not None:
            new_album_name = _validate_album_name(existing, new_album_name)
        elif album_id is not None and not any(a.album_id == album_id and a.kind is PhotoAlbumKind.ALBUM for a in existing.albums):
            raise ValueError(tr("所选相册不存在，请刷新后重试。"))

        # Load current shard tails per thumbnail format so new thumbnails append cleanly.
        shards = {}  # format_id -> [rel_path, shard_num, bytearray, prefix_dep_or_None]
        for fmt in formats:
            rel, num, raw = _existing_shard(device.root, fmt.format_id)
            if rel is not None and raw and len(raw) < _MAX_PHOTO_SHARD:
                prefix_dep = FileDependency(rel, len(raw), content_sha256(raw))
                shards[fmt.format_id] = [rel, num, bytearray(raw), prefix_dep]
            else:
                next_num = num + 1
                new_rel = f"{PHOTO_THUMBS}/F{fmt.format_id}_{next_num}.ithmb"
                shards[fmt.format_id] = [new_rel, next_num, bytearray(), None]

        used_photo_ids = {p.photo_id for p in existing.photos}
        now = int(time.time())
        new_photos = []
        raw_originals = {}  # rel_path -> bytes
        declared_formats = {f.format_id: f for f in existing.formats}
        pending_records = []  # (photo, orig_rel, used_shard_rels)

        for idx, (path, rgb, jpeg, mtime) in enumerate(decoded, 1):
            check(cancelled)
            report(counted(tr("生成照片缩略图 {idx}/{n} · {name}", idx=idx, n=len(decoded), name=path.name), idx, len(decoded)))
            shard_snapshot = {fid: (st[0], st[1], len(st[2]), st[3]) for fid, st in shards.items()}
            orig_rel = f"{PHOTO_ORIGINALS}/CD{uuid4().hex[:12].upper()}.jpg"
            try:
                reps = [
                    PhotoRepresentation(
                        kind=PhotoRepresentationKind.FULL_RESOLUTION,
                        format_id=1,
                        relative_path=orig_rel,
                        offset=0,
                        size_bytes=len(jpeg),
                        width=rgb.width,
                        height=rgb.height,
                    )
                ]
                used_shard_fids = []
                new_format_entries = {}
                for fmt in formats:
                    pixels, hp, vp = _fit_thumbnail_pixels(rgb, fmt)
                    encoded = encode_photo_thumbnail(pixels, fmt, horizontal_padding=hp, vertical_padding=vp)
                    state = shards[fmt.format_id]
                    if len(state[2]) + len(encoded) > _MAX_PHOTO_SHARD and len(state[2]) > 0:
                        # Roll to a new shard if current shard would exceed limit.
                        next_num = state[1] + 1
                        new_rel = f"{PHOTO_THUMBS}/F{fmt.format_id}_{next_num}.ithmb"
                        shards[fmt.format_id] = state = [new_rel, next_num, bytearray(), None]
                    offset = len(state[2])
                    state[2].extend(encoded)
                    used_shard_fids.append((fmt.format_id, state[0]))
                    reps.append(
                        PhotoRepresentation(
                            kind=PhotoRepresentationKind.THUMBNAIL,
                            format_id=fmt.format_id,
                            relative_path=state[0],
                            offset=offset,
                            size_bytes=len(encoded),
                            width=fmt.width - hp,
                            height=fmt.height - vp,
                            horizontal_padding=hp,
                            vertical_padding=vp,
                        )
                    )
                    if fmt.format_id not in declared_formats:
                        new_format_entries[fmt.format_id] = PhotoFileFormat(fmt.format_id, len(encoded))
                photo_id = _next_u32_id(used_photo_ids, 100)
                used_photo_ids.add(photo_id)
                declared_formats.update(new_format_entries)
                raw_originals[orig_rel] = jpeg
                photo = Photo(
                    photo_id=photo_id,
                    original_date=mtime or now,
                    taken_date=mtime or now,
                    source_size_bytes=len(jpeg),
                    representations=tuple(reps),
                )
                new_photos.append(photo)
                pending_records.append((photo, orig_rel, used_shard_fids))
            except Exception as exc:
                for fid, (s_rel, s_num, s_len, s_pref) in shard_snapshot.items():
                    if shards[fid][0] == s_rel:
                        del shards[fid][2][s_len:]
                    else:
                        # Rolled to a brand-new shard during this failed photo; revert to previous shard snapshot.
                        _, _, prev_raw = _existing_shard(device.root, fid)
                        shards[fid] = [s_rel, s_num, bytearray(prev_raw[:s_len]) if s_len else bytearray(), s_pref]
                if failed_out is None:
                    raise
                reason = diagnostics.friendly_error(exc)
                diagnostics.log.warning("跳过缩略图生成失败的照片「%s」：%s", path.name, exc)
                failed_out.append((path, path.name, reason))
        if not new_photos:
            return 0

        # Build shared SourceFile objects for final thumbnail shard contents.
        shard_sources = {}  # rel_path -> (SourceFile, prefix_dep_or_None)
        file_writes = dict(raw_originals)
        for fid, (rel, _, buf, prefix_dep) in shards.items():
            data = bytes(buf)
            if not data:
                continue
            dep = FileDependency(rel, len(data), content_sha256(data))
            shard_sources[rel] = (SourceFile(dep, data), prefix_dep)
            file_writes[rel] = data

        prepared_assets = []
        for photo, orig_rel, used_fids in pending_records:
            orig_bytes = raw_originals[orig_rel]
            orig_dep = FileDependency(orig_rel, len(orig_bytes), content_sha256(orig_bytes))
            files = [SourceFile(orig_dep, orig_bytes)]
            prefixes = []
            seen_rels = {orig_rel}
            for _, srel in used_fids:
                if srel in seen_rels:
                    continue
                seen_rels.add(srel)
                sf, pref = shard_sources[srel]
                files.append(sf)
                if pref is not None:
                    prefixes.append(pref)
            prepared_assets.append(PreparedPhoto(photo, tuple(files), file_prefixes=tuple(prefixes)))

        # Update Master album + optional target/new PhotoAlbum.
        all_photos = existing.photos + tuple(new_photos)
        new_ids = tuple(p.photo_id for p in new_photos)
        albums = list(existing.albums)
        master_idx = next((i for i, a in enumerate(albums) if a.kind is PhotoAlbumKind.MASTER), None)
        if master_idx is None:
            master_id = _next_u32_id((a.album_id for a in albums), 1)
            albums.insert(0, PhotoAlbum(
                album_id=master_id, name="Photo Library", photo_ids=tuple(p.photo_id for p in all_photos),
                kind=PhotoAlbumKind.MASTER, ipod=IPodPhotoAlbumDetails(album_type=1),
            ))
        else:
            m = albums[master_idx]
            albums[master_idx] = replace(m, photo_ids=m.photo_ids + new_ids)

        if new_album_name is not None:
            next_alb_id = _next_u32_id((a.album_id for a in albums), 2)
            creation_type = getattr(artwork, "photo_album_creation_type", 2) or 2
            albums.append(PhotoAlbum(
                album_id=next_alb_id, name=new_album_name, photo_ids=new_ids,
                kind=PhotoAlbumKind.ALBUM, ipod=IPodPhotoAlbumDetails(album_type=creation_type),
            ))
        elif album_id is not None:
            albums = [replace(a, photo_ids=a.photo_ids + new_ids) if a.album_id == album_id else a for a in albums]

        desired_photos = PhotoLibrary(
            photos=all_photos,
            albums=tuple(albums),
            formats=tuple(declared_formats.values()),
        )
        check(cancelled)
        report(committing(tr("核对并写入 iPod 照片库…"), tr("正在写入 iPod 照片库，这一步不能取消。")))
        target = _photo_target(device, artwork)
        desired_snap = replace(lib.snapshot, photos=desired_photos)
        draft = lib.begin_draft(desired_snap)
        plan = lib.analyze(draft, target)
        result = lib.prepare(plan, WriteResources(photos=tuple(prepared_assets), pending_playback_sidecars=False))
        if result.prepared is None or result.prepared.photos is None:
            raise ValueError(_friendly_photo_issues(result.issues))

        shard_prefixes = {rel: pref for rel, (_, pref) in shard_sources.items() if pref is not None}
        _publish_photo_files(device, backups, old_db, result.prepared.photos, file_writes,
                             shard_prefixes=shard_prefixes)
        return len(new_photos)


def _commit_photo_edit(device, backups, mutator, *, delete_omissions=False, orphan_originals=()):
    artwork = photo_layout(device)
    if artwork is None:
        raise ValueError(tr("当前连接的 iPod 机型不支持照片功能。"))
    with device_lock(device):
        recover_photos(device, backups)
        db_path = inside(device.root, PHOTO_DB)
        old_db = db_path.read_bytes() if db_path.is_file() else None
        lib, existing = load_photo_library(device)
        desired_photos, orphans = mutator(existing, artwork)
        target = _photo_target(device, artwork)
        desired_snap = replace(lib.snapshot, photos=desired_photos)
        draft = lib.begin_draft(desired_snap, delete_omissions=delete_omissions)
        plan = lib.analyze(draft, target)
        result = lib.prepare(plan, WriteResources(pending_playback_sidecars=False))
        if result.prepared is None or result.prepared.photos is None:
            raise ValueError(_friendly_photo_issues(result.issues))
        _publish_photo_files(device, backups, old_db, result.prepared.photos, {}, orphan_originals=(*orphan_originals, *orphans))


def create_photo_album(device, name, backups, *, photo_ids=()):
    def edit(existing, artwork):
        if not existing.photos and not inside(device.root, PHOTO_DB).is_file():
            raise ValueError(tr("当前 iPod 还没有初始化照片库，请先添加至少一张照片，再新建相册。"))
        cleaned = _validate_album_name(existing, name)
        albums = list(existing.albums)
        if not any(a.kind is PhotoAlbumKind.MASTER for a in albums):
            master_id = _next_u32_id((a.album_id for a in albums), 1)
            albums.insert(0, PhotoAlbum(
                album_id=master_id, name="Photo Library", photo_ids=tuple(p.photo_id for p in existing.photos),
                kind=PhotoAlbumKind.MASTER, ipod=IPodPhotoAlbumDetails(album_type=1),
            ))
        valid = {p.photo_id for p in existing.photos}
        members = tuple(dict.fromkeys(pid for pid in photo_ids if pid in valid))
        next_id = _next_u32_id((a.album_id for a in albums), 2)
        creation_type = getattr(artwork, "photo_album_creation_type", 2) or 2
        albums.append(PhotoAlbum(
            album_id=next_id, name=cleaned, photo_ids=members,
            kind=PhotoAlbumKind.ALBUM, ipod=IPodPhotoAlbumDetails(album_type=creation_type),
        ))
        return replace(existing, albums=tuple(albums)), ()
    _commit_photo_edit(device, backups, edit)


def rename_photo_album(device, album_id, name, backups):
    def edit(existing, _):
        target_alb = next((a for a in existing.albums if a.album_id == album_id and a.kind is PhotoAlbumKind.ALBUM), None)
        if target_alb is None:
            raise ValueError(tr("请选择可重命名的照片相册。"))
        cleaned = _validate_album_name(existing, name, album_id=album_id)
        albums = tuple(replace(a, name=cleaned) if a.album_id == album_id else a for a in existing.albums)
        return replace(existing, albums=albums), ()
    _commit_photo_edit(device, backups, edit)


def delete_photo_album(device, album_id, backups):
    def edit(existing, _):
        target_alb = next((a for a in existing.albums if a.album_id == album_id and a.kind is PhotoAlbumKind.ALBUM), None)
        if target_alb is None:
            raise ValueError(tr("无法删除照片总库，请选择普通相册。"))
        albums = tuple(a for a in existing.albums if a.album_id != album_id)
        return replace(existing, albums=albums), ()
    _commit_photo_edit(device, backups, edit, delete_omissions=True)


def delete_photos(device, photo_ids, backups):
    remove_set = set(photo_ids)
    if not remove_set:
        return
    def edit(existing, _):
        if not remove_set <= {p.photo_id for p in existing.photos}:
            raise ValueError(tr("选中的部分照片已不在当前照片库中，请刷新后重试。"))
        kept = tuple(p for p in existing.photos if p.photo_id not in remove_set)
        kept_paths = {rep.relative_path.casefold() for p in kept for rep in p.representations}
        orphans = [
            rep.relative_path
            for p in existing.photos if p.photo_id in remove_set
            for rep in p.representations
            if rep.kind is PhotoRepresentationKind.FULL_RESOLUTION and rep.relative_path.casefold() not in kept_paths
        ]
        albums = tuple(
            replace(a, photo_ids=tuple(pid for pid in a.photo_ids if pid not in remove_set))
            for a in existing.albums
        )
        return replace(existing, photos=kept, albums=albums), orphans
    _commit_photo_edit(device, backups, edit, delete_omissions=True)


def export_photos(device, photos, directory, report=lambda _: None):
    """Export selected iPod photos (original Full Resolution JPEG if present, else largest thumbnail PNG)."""
    directory = Path(directory).resolve(strict=True)
    if directory.is_relative_to(device.root) or not directory.is_dir():
        raise ValueError(tr("请选择电脑上的导出文件夹。"))
    artwork = photo_layout(device)
    formats = photo_formats(artwork)
    exported = 0
    for idx, photo in enumerate(photos, 1):
        report(counted(tr("导出照片 {idx}/{n} · #{photo_id}", idx=idx, n=len(photos), photo_id=photo.photo_id), idx, len(photos)))
        orig = next((r for r in photo.representations if r.kind is PhotoRepresentationKind.FULL_RESOLUTION), None)
        if orig is not None:
            src = inside(device.root, orig.relative_path)
            if src.is_file():
                dest = directory / f"iPod_Photo_{photo.photo_id}{src.suffix.lower() or '.jpg'}"
                if not dest.exists():
                    dest.write_bytes(src.read_bytes())
                    exported += 1
                continue
        img = load_photo_thumbnail(device.root, photo, formats, target_px=2048)
        if img is not None:
            dest = directory / f"iPod_Photo_{photo.photo_id}.png"
            if not dest.exists():
                img.save(dest, format="PNG")
                exported += 1
    return exported
