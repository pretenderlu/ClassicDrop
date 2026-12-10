"""Prepare and publish the cover thumbnails used by the stock player of each supported iPod."""

import hashlib
import os
import re
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from PIL import Image
import system
from mutagen import MutagenError
from device_registry import DEFAULT_DEVICE_REGISTRY
import cpuarch
cpuarch.import_wasmtime()
from iPodDB.ArtworkDB.parser.parse_ArtworkDB import parse_ArtworkDB
from iPodDB.ArtworkDB.shared.chunk_defs.mhif import MhifHeader
from iPodDB.library import (ArtworkAsset, ArtworkPixels, CoverFormat, CoverPixelFormat, FileDependency, SourceFile,
                            WriteResources, content_chunks, content_sha256)
from library import MAX_DB, STAGE, fingerprint, inside, prepared_database, write_file
from music_import import picture_data, thumbnail
from i18n import tr

ART_DIR = "iPod_Control/Artwork"
ART_DB = ART_DIR + "/ArtworkDB"
SHARD = re.compile(r"iPod_Control/Artwork/F[0-9]+_[0-9]+\.ithmb", re.I)
COVER_MODES = {
    "white": "白底留白",
    "black": "黑底留白",
    "crop": "居中裁剪填满",
    "aspect": "保留原图比例",
}
DEFAULT_COVER_MODE = "white"


def cover_formats(artwork):
    return tuple(CoverFormat(f.format_id, f.width, f.height, f.row_bytes, CoverPixelFormat(f.pixel_format.value))
                 for f in artwork.cover_formats)


# Reference artwork layouts across every colour-screen iPod generation.
PHOTO_4 = DEFAULT_DEVICE_REGISTRY.profile_for_model_number("M9585").capabilities.artwork
VIDEO_5 = DEFAULT_DEVICE_REGISTRY.profile_for_model_number("MA002").capabilities.artwork
NANO_1 = DEFAULT_DEVICE_REGISTRY.profile_for_model_number("MA004").capabilities.artwork
CLASSIC = DEFAULT_DEVICE_REGISTRY.profile_for_model_number("MC293").capabilities.artwork
NANO_4 = DEFAULT_DEVICE_REGISTRY.profile_for_model_number("MB754").capabilities.artwork
NANO_5 = DEFAULT_DEVICE_REGISTRY.profile_for_model_number("MC027").capabilities.artwork
NANO_6 = DEFAULT_DEVICE_REGISTRY.profile_for_model_number("MC525").capabilities.artwork
NANO_7 = DEFAULT_DEVICE_REGISTRY.profile_for_model_number("MD475").capabilities.artwork
ALL_LAYOUTS = (CLASSIC, NANO_4, VIDEO_5, NANO_1, PHOTO_4, NANO_5, NANO_6, NANO_7)
FORMATS = cover_formats(CLASSIC)
# Format ID 1016 is 140x140 on 4G Photo and 57x57 on Nano 7G; _readable_formats picks per-device first.
KNOWN_FORMATS = tuple({f.format_id: f for layout in (CLASSIC, NANO_4, VIDEO_5, NANO_1, NANO_5, NANO_6, PHOTO_4, NANO_7)
                       for f in cover_formats(layout)}.values())


def _readable_formats(device):
    """Cover formats ordered for decoding thumbnails on this device without ID 1016 ambiguity."""
    by_id = {}
    player = device.profile
    if player and player.capabilities.artwork.cover_formats:
        for fmt in cover_formats(player.capabilities.artwork):
            by_id[fmt.format_id] = fmt
    order = ((CLASSIC, NANO_4, NANO_5, NANO_6, NANO_7, VIDEO_5, NANO_1, PHOTO_4)
             if getattr(device, "is_cdb", False)
             else (CLASSIC, NANO_4, VIDEO_5, NANO_1, PHOTO_4, NANO_5, NANO_6, NANO_7))
    for layout in order:
        for fmt in cover_formats(layout):
            by_id.setdefault(fmt.format_id, fmt)
    return tuple(by_id.values())


def cover_layout(device, declared=frozenset()):
    """The artwork rules for writing covers to this iPod, or None for monochrome/screenless models.

    The identified model decides. For an unidentified one, declared, the thumbnail numbers its own index
    already lists, matches against known layouts.
    """
    if getattr(device, "shuffle_version", 0):
        return None
    player = device.profile
    if player is not None:
        return player.capabilities.artwork if player.capabilities.artwork.cover_formats else None
    if declared:
        # Prefer exact subset match (checking CLASSIC first preserves existing unnamed-device rules).
        candidates = (NANO_5, NANO_6, NANO_7) if getattr(device, "is_cdb", False) else ALL_LAYOUTS
        for layout in candidates:
            ids = {f.format_id for f in layout.cover_formats}
            if declared <= ids:
                return layout
    if getattr(device, "is_cdb", False):
        return NANO_5
    return CLASSIC


def load_cover(root, read):
    """Decode one stored thumbnail from its planned location on the device."""
    with inside(root, read.relative_path).open("rb") as stream:
        stream.seek(read.offset)
        pixels = read.decode(stream.read(read.length))
    if not (0 < pixels.width <= 1024 and 0 < pixels.height <= 1024):
        raise ValueError(tr("封面缩略图尺寸异常：{width}×{height}", width=pixels.width, height=pixels.height))
    return Image.frombytes("RGB", (pixels.width, pixels.height), pixels.rgb888)


def device_covers(device):
    """Covers already stored on the device, keyed by artwork id. Read-only and best effort.

    Returns the small pictures, read now, and the locations of the large ones for reading on demand.
    """
    small, large, shards = {}, {}, {}
    formats = _readable_formats(device)
    try:
        index = inside(device.root, ART_DB)
        if not index.is_file() or not 0 < index.stat().st_size <= MAX_DB:
            return small, large
        library = device.library.with_artwork(index.read_bytes())
        for artwork_id in {t.artwork_id for t in library.snapshot.tracks}:
            read = library.artwork_read(artwork_id, formats, 128)
            if not read:
                continue
            try:
                if read.relative_path not in shards:
                    shards[read.relative_path] = inside(device.root, read.relative_path).open("rb")
                stream = shards[read.relative_path]
                stream.seek(read.offset)
                pixels = read.decode(stream.read(read.length))
                if not (0 < pixels.width <= 1024 and 0 < pixels.height <= 1024):
                    continue
                small[artwork_id] = Image.frombytes("RGB", (pixels.width, pixels.height), pixels.rgb888)
            except (OSError, ValueError):
                continue
            sharp = library.artwork_read(artwork_id, formats, 320)
            if sharp and sharp != read:
                large[artwork_id] = sharp
    except Exception:
        pass
    finally:
        for stream in shards.values():
            stream.close()
    return small, large


def square_cover(data, side=320, mode=DEFAULT_COVER_MODE):
    """Prepare an RGB cover for iPod iTHMB slots according to the chosen non-square policy."""
    if mode not in COVER_MODES:
        mode = DEFAULT_COVER_MODE
    background = (0, 0, 0) if mode == "black" else (255, 255, 255)
    rgb = thumbnail(data, side, background=background)
    if rgb.width == rgb.height or mode == "aspect":
        return rgb
    if mode == "crop":
        # Crop from the original aspect ratio before resizing to avoid magnifying thin strips.
        from music_import import _open_image, _to_rgb
        with _open_image(data) as image:
            full = _to_rgb(image, background)
            span = min(full.width, full.height)
            left = (full.width - span) // 2
            top = (full.height - span) // 2
            cropped = full.crop((left, top, left + span, top + span))
            cropped.thumbnail((side, side), Image.Resampling.LANCZOS)
            return cropped
    edge = max(rgb.width, rgb.height)
    canvas = Image.new("RGB", (edge, edge), background)
    canvas.paste(rgb, ((edge - rgb.width) // 2, (edge - rgb.height) // 2))
    return canvas


def embedded_pixels(path, cover_mode=DEFAULT_COVER_MODE):
    """Use the front picture when tagged, and prepare it for the largest native display size."""
    try:
        for data in picture_data(path):
            try:
                rgb = square_cover(data, 320, cover_mode)
                return ArtworkPixels(rgb.width, rgb.height, rgb.tobytes())
            except (OSError, ValueError, Image.DecompressionBombError):
                continue
    except (MutagenError, OSError, ValueError):
        pass
    return None


class _Buffer:
    """The engine can read verified thumbnail prefixes without holding whole shards in RAM."""

    def __init__(self, stack):
        self.stream = stack.enter_context(tempfile.TemporaryFile())
        self.size = 0
        self.digest = hashlib.sha256()

    def __len__(self):
        return self.size

    @property
    def sha256(self):
        return self.digest.hexdigest()

    def read_at(self, offset, length):
        self.stream.seek(offset)
        return self.stream.read(length)

    def append(self, data):
        self.stream.seek(self.size)
        self.stream.write(data)
        self.digest.update(data)
        self.size += len(data)

    def finish(self):
        return self


@dataclass
class CoverWrite:
    database: bytes
    old_index: bytes | None
    files: dict
    records: list
    count: int
    sqlite: object = None


def prepare_covers(device, additions, desired, paths, stack, report, *, sqlite_sources=(),
                   cover_mode=DEFAULT_COVER_MODE, custom_covers=None):
    if (not paths and not custom_covers) or cover_layout(device) is None:
        return None, 0
    prefetched = {}
    if additions and not custom_covers:
        # A coverless import can proceed even when an unrelated artwork index is unreadable.
        for key, path in paths.items():
            prefetched[key] = embedded_pixels(path, cover_mode)
            if prefetched[key] is not None:
                break
        else:
            return None, len(paths)
    index = inside(device.root, ART_DB)
    original = None
    library = device.library
    if index.exists():
        if not 0 < index.stat().st_size <= MAX_DB:
            raise ValueError(tr("现有 ArtworkDB 的大小无效。"))
        original = index.read_bytes()
        library = library.with_artwork(original)
    existing = {t.track_id: t.artwork_id for t in library.snapshot.tracks}
    tracks, assets, ids = [], {}, {}
    updated = missing = 0
    for track in desired.tracks:
        artwork_id = existing.get(track.track_id, 0)
        pixels = None
        should_set = False
        if custom_covers and track.track_id in custom_covers:
            raw = custom_covers[track.track_id]
            if raw is None:
                if artwork_id:
                    artwork_id = 0
                    updated += 1
            else:
                should_set = True
                report(tr("处理封面 · {title}", title=track.title))
                try:
                    rgb = square_cover(raw, 320, cover_mode)
                    pixels = ArtworkPixels(rgb.width, rgb.height, rgb.tobytes())
                except (OSError, ValueError, Image.DecompressionBombError):
                    pixels = None
        elif track.track_id in paths and (original is None or not artwork_id):
            should_set = True
            report(tr("读取内嵌封面 · {title}", title=track.title))
            pixels = (prefetched[track.track_id] if track.track_id in prefetched
                      else embedded_pixels(paths[track.track_id], cover_mode))
        if should_set:
            if pixels is None:
                missing += 1
            else:
                if pixels not in ids:
                    key = -(len(ids) + 1)
                    ids[pixels] = key
                    assets[key] = ArtworkAsset(key, pixels)
                artwork_id = ids[pixels]
                updated += 1
        tracks.append(replace(track, artwork_id=artwork_id) if track.artwork_id != artwork_id else track)
    if not updated:
        return None, missing

    report(tr("正在更新 {updated} 项内容的原厂封面…", updated=updated) if assets else tr("正在清除 {updated} 项内容的原厂封面…", updated=updated))
    declared = ({row.chunk.header.format_id for row in parse_ArtworkDB(original).find_chunks(MhifHeader)}
                if original else set())
    layout = cover_layout(device, declared)
    if layout is None:
        return None, 0
    formats = cover_formats(layout)
    if declared:
        formats = tuple(f for f in formats if f.format_id in declared)
        if not formats:
            raise ValueError(tr("设备封面库使用的格式与这台 iPod 不匹配。"))
    target = device.write_target(cover_formats=formats, artwork=layout,
                                 preserve_artwork_aspect=(cover_mode == "aspect"))
    if Path(tempfile.gettempdir()).resolve().is_relative_to(device.root):
        raise ValueError(tr("处理封面需要电脑上的临时目录。"))
    names = {name.casefold(): name for name in library.artwork_file_paths()}
    if index.parent.exists():
        for path in index.parent.glob("*.ithmb"):
            if system.junk_file(path.name):
                continue
            name = path.relative_to(device.root).as_posix()
            names.setdefault(name.casefold(), name)
    inventory = {}
    sources = []
    for name in sorted(names.values()):
        file = inside(device.root, name)
        if not file.is_file():
            if file.exists():
                raise ValueError(tr("封面路径与已有目录冲突：{name}", name=name))
            continue
        buf = _Buffer(stack)
        with file.open("rb") as reader:
            while chunk := reader.read(1024 * 1024):
                buf.append(chunk)
        dep = FileDependency(name, len(buf), buf.sha256)
        inventory[name.casefold()] = dep
        sources.append(SourceFile(dep, buf))
    resources = WriteResources(artwork=tuple(assets.values()), files=tuple(sources),
                               file_inventory=tuple(inventory.values()), create_file_buffer=lambda: _Buffer(stack),
                               sqlite_sources=tuple(sqlite_sources))
    result = prepared_database(replace(device, library=library), additions, replace(desired, tracks=tuple(tracks)),
                               target=target, resources=resources, report=report)
    if ((result.artwork is None and any(t.artwork_id for t in tracks))
            or any(t.artwork_id and out.artwork_id <= 0
                   for t, out in zip(tracks, result.snapshot.tracks, strict=True))):
        raise ValueError(tr("设备曲库没有关联生成的封面。"))
    files = {f.relative_path: f.data for f in result.artwork_files}
    if any(not SHARD.fullmatch(path) for path in files):
        raise ValueError(tr("曲库引擎返回了无效的封面文件名。"))
    if result.artwork is not None:
        files[ART_DB] = result.artwork  # Publish the index after all of its thumbnails.
    if original is not None:
        inventory[ART_DB.casefold()] = FileDependency(ART_DB, len(original), content_sha256(original))
    records = []
    for path, data in files.items():
        old = inventory.get(path.casefold())
        records.append([path, old.size if old else 0, old.sha256 if old else None, content_sha256(data)])
    return CoverWrite(result.itunes, original, files, records, updated, sqlite=result.sqlite), missing


def publish_covers(device, covers):
    part = inside(device.root, STAGE + "/cover.part")
    inside(device.root, ART_DIR).mkdir(exist_ok=True)
    for name, _, old, new in covers.records:
        path = inside(device.root, name)
        with part.open("xb") as out:
            for chunk in content_chunks(covers.files[name]):
                out.write(chunk)
            out.flush()
            system.flush_to_disk(out.fileno())
        if fingerprint(part) != new or (fingerprint(path) if path.exists() else None) != old:
            raise OSError(tr("封面文件在写入前未通过校验：{name}", name=path.name))
        if old is None:
            part.rename(path)
        else:
            os.replace(part, path)


def settle_covers(device, records, backup_dir, committed):
    part = inside(device.root, STAGE + "/cover.part")
    # On rollback restore the old index before retiring any of its successor's thumbnails.
    for name, size, old, new in reversed(records):
        if name != ART_DB and not SHARD.fullmatch(name):
            raise ValueError(tr("封面恢复记录包含无效路径。"))
        path = inside(device.root, name)
        actual = fingerprint(path) if path.is_file() else None
        if actual == (new if committed else old):
            continue
        if committed or actual != new:
            raise OSError(tr("封面文件已变化，保留恢复记录：{name}", name=path.name))
        if old is None:
            path.unlink()
        elif name == ART_DB:
            data = (backup_dir / ("ArtworkDB-" + old)).read_bytes()
            if content_sha256(data) != old:
                raise OSError(tr("电脑上的原封面索引备份未通过校验。"))
            part.unlink(missing_ok=True)
            write_file(part, data)
            if fingerprint(part) != old:
                raise OSError(tr("恢复封面索引时校验失败。"))
            os.replace(part, path)
        else:
            # The library engine verifies that every changed existing shard retains its exact prefix.
            digest = hashlib.sha256()
            with path.open("r+b") as stream:
                remaining = size
                while remaining:
                    chunk = stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise OSError(tr("原有封面数据长度不足。"))
                    digest.update(chunk)
                    remaining -= len(chunk)
                if digest.hexdigest() != old:
                    raise OSError(tr("原有封面数据已变化，已保留。"))
                stream.truncate(size)
                stream.flush()
                system.flush_to_disk(stream.fileno())
        if (fingerprint(path) if path.exists() else None) != old:
            raise OSError(tr("封面恢复后校验失败：{name}", name=path.name))
