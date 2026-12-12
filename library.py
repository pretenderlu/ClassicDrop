"""Open the stock library of a non-iOS iPod and describe the edits to make to it.

Covers the signed iTunesDB of the classic and nano 3-4, the unsigned one of earlier models, the compressed
iTunesCDB with SQLite companions of nano 5-7, and the shuffle's iTunesSD. Writing is transfer.py's job.
"""

import base64
import hashlib
import plistlib
import re
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4
from xml.parsers.expat import ExpatError

from device_identity import device_secrets, identify, read_device_files
from device_registry.metadata import _extract_plist_bytes, _load_plist_mapping
from audio_convert import (ALAC_MODES, MAX_ALAC_RATE,
                           lossless_profile, needs_48k_alac, source_audio, source_tags, tag_text)

import cpuarch
import diagnostics
import shuffle_db
import system
from progress import check, counted
cpuarch.import_wasmtime()  # under ARM64 emulation platform.machine() reports the host, not the x64 process

from iPodDB.iTunesDB.builder.build_iTunesDB import new_itunes_chunk, new_string_mhod
from iPodDB.iTunesDB.cdb import is_iTunesCDB
from iPodDB.iTunesDB.parser.parse_iTunesDB import parse_iTunesDB
from iPodDB.iTunesDB.shared.chunk_defs.mhsd import MhsdHeader
from iPodDB.iTunesDB.shared.chunk_defs.mhyp import DEFINITION as MHYP, MhypHeader
from iPodDB.iTunesDB.shared.constants import MhodType
from iPodDB.iTunesDB.writer.signature import has_hash72_signature, verify_hash58, verify_hash72, verify_hashab
from iPodDB.iTunesDB.writer.write_iTunesDB import write_iTunesDB
from iPodDB.library._playlist_writing import playlist_preferences
from iPodDB.library.creation import create_empty_library
from iPodDB.library.genius import reconcile_genius_playlists
from iPodDB.library.signing import (
    parse_hash72_info, recover_hash72_checksum_book_material, recover_hash72_material,
)
from iPodDB.sidecars import MAX_SIDECAR_BYTES, PlaybackSidecar
from iPodDB.library import (
    AudioEncoding, FileDependency, IPodLibrary, MediaType, Playlist, PlaylistKind, PreparedLyrics,
    PreparedVideoMetadata, SQLiteSource, SubtitleSelection, Track, TrackMetadata, PlaylistSortOrder,
    VideoPlaybackMetadata, WriteChecksum, WriteResources, WriteTarget, is_video_track, playlist_entries,
    prepared_audio, prepared_video,
)
from lyrics import read_embedded_lyrics, supports_embedded_lyrics
from video_convert import CLASSIC_VIDEO, pack_iso639_2, probe_video
from i18n import tr

DB = "iPod_Control/iTunes/iTunesDB"
CDB = "iPod_Control/iTunes/iTunesCDB"
SD = shuffle_db.SD
SQLITE_DIR = "iPod_Control/iTunes/iTunes Library.itlp"
SQLITE_DB_NAMES = ("Library.itdb", "Locations.itdb", "Dynamic.itdb", "Extras.itdb", "Genius.itdb")
SQLITE_NAMES = (*SQLITE_DB_NAMES, "Locations.itdb.cbk")
HASH_INFO = "iPod_Control/Device/HashInfo"
SYSINFO = "iPod_Control/Device/SysInfo"
MUSIC = "iPod_Control/Music"
STAGE = "iPod_Control/iTunes/ClassicDrop.transfer"
PLAY_COUNTS = "iPod_Control/iTunes/Play Counts"
FORMATS = (".mp3", ".m4a", ".m4b", ".wav", ".m4v")
MUSIC_SUFFIXES = {".mp3", ".m4a", ".m4b", ".m4p", ".aac", ".mp4", ".wav", ".wave", ".aif", ".aiff", ".aifc"}
MEDIA_SUFFIXES = MUSIC_SUFFIXES | {".m4v"}
MAX_DB = 256 * 1024 * 1024
# Known Apple USB product IDs for non-iOS mass-storage iPods (1G-7G, mini, nano 1-7G, shuffle 1-4G).
IPOD_USB_PIDS = {
    "1201", "1202", "1203", "1204", "1205", "1206", "1207", "1208", "1209", "120A",
    "1220", "1223", "1224", "1225", "1231", "1232", "1234",
    "1240", "1241", "1242", "1243", "1245", "1246", "1247", "1248", "1249", "124A",
    "1255", "1260", "1261", "1262", "1263", "1265", "1266", "1267",
    "1300", "1301", "1302", "1303",
}


def inside(root, relative):
    """Only accept normal descendants; never follow a junction off the volume."""
    item = Path(relative)
    if item.anchor or ":" in str(item) or ".." in item.parts or not item.parts:
        raise ValueError(tr("设备中的文件路径无效。"))
    path = root / item
    resolved = path.resolve()
    if resolved != path or not resolved.is_relative_to(root):
        raise ValueError(tr("设备中的路径经过链接，已停止访问：{relative}", relative=relative))
    return path


def fingerprint(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_file(path, data):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        system.flush_to_disk(stream.fileno())


def _guid(value):
    if isinstance(value, (bytes, bytearray)):
        if len(value) == 8 and int.from_bytes(value, "big"):
            return bytes(value)
        return None
    if isinstance(value, int) and not isinstance(value, bool) and -(1 << 63) <= value < (1 << 64):
        value = f"{value & ((1 << 64) - 1):016x}"
    if isinstance(value, str):
        cleaned = re.sub(r"[\s:\-]", "", value.strip())
        match = re.fullmatch(r"(?:0x)?([0-9a-f]{16})", cleaned, re.I)
        if match and int(match[1], 16):
            return bytes.fromhex(match[1])
    return None


def _guid_candidates(value, *, allow_short_hex=False):
    """Yield candidate 8-byte GUIDs from int, bytes, or hex strings (optionally padding short hex)."""
    exact = _guid(value)
    if exact is not None:
        yield exact
        return
    if not allow_short_hex:
        return
    if isinstance(value, (bytes, bytearray)):
        if 1 <= len(value) < 8 and int.from_bytes(value, "big"):
            yield bytes(value).rjust(8, b"\x00")
            yield bytes(value).ljust(8, b"\x00")
        return
    if isinstance(value, str):
        cleaned = re.sub(r"[\s:\-]", "", value.strip())
        cleaned = cleaned.removeprefix("0x").removeprefix("0X")
        if 1 <= len(cleaned) < 16 and re.fullmatch(r"[0-9a-f]+", cleaned, re.I) and int(cleaned, 16):
            left = bytes.fromhex(cleaned.zfill(16))
            right = bytes.fromhex(cleaned.ljust(16, "0"))
            yield left
            if right != left:
                yield right


_PLIST_GUID_KEYS = frozenset({"firewireguid", "firewireid", "guid", "usb_serial"})
_PLIST_DATA_GUID_RE = re.compile(
    r"<key>\s*(?:FireWireGUID|FirewireGuid|FireWireGuid|FireWireID|GUID)\s*</key>\s*<data>(.*?)</data>",
    re.I | re.DOTALL,
)


def _walk_plist_guids(mapping):
    for key, value in mapping.items():
        if isinstance(value, dict):
            yield from _walk_plist_guids(value)
        elif str(key).strip().lower() in _PLIST_GUID_KEYS:
            yield from _guid_candidates(value, allow_short_hex=True)


def _plist_guids(data):
    """Extract candidate 8-byte FireWire GUIDs from XML/binary plists, tolerating SCSI transport wrappers."""
    if not data:
        return
    extracted = _extract_plist_bytes(data)
    parsed = _load_plist_mapping(extracted)
    if parsed:
        yield from _walk_plist_guids(parsed)
    # Regex fallback for <data> GUID blocks inside truncated/non-strict SCSI XML payloads.
    if b"<data>" in extracted:
        text = extracted.decode("utf-8", errors="replace")
        for match in _PLIST_DATA_GUID_RE.finditer(text):
            try:
                raw = base64.b64decode(match.group(1), validate=False)
            except ValueError:
                continue
            yield from _guid_candidates(raw, allow_short_hex=True)


def _short_disk_guids(disk_ids):
    """Yield zero-padded 8-byte candidates for devices reporting a truncated 8..15-hex USB serial."""
    for value in disk_ids:
        tail = value.split("\\")[-1].split("&")[0].strip()
        if 8 <= len(tail) < 16 and re.fullmatch(r"[0-9a-f]+", tail, re.I) and int(tail, 16):
            yield from _guid_candidates(tail, allow_short_hex=True)


def _mac_ipod_plist_path():
    return Path.home() / "Library/Preferences/com.apple.iPod.plist"


def _mac_ipod_plist_guids():
    """Read previously synced 16-hex iPod GUIDs from macOS's com.apple.iPod.plist.

    Some iPod classic units report a truncated 12-char USB serial over macOS USB while Finder stores
    their real 16-hex FireWireGUID here. Every candidate is still cryptographically verified against iTunesDB.
    """
    if not system.MAC:
        return
    path = _mac_ipod_plist_path()
    try:
        if not path.is_file() or not 0 < path.stat().st_size <= 4 * 1024 * 1024:
            return
        parsed = plistlib.loads(path.read_bytes())
    except (OSError, ValueError, TypeError, ExpatError, plistlib.InvalidFileException):
        return
    devices = parsed.get("Devices") if isinstance(parsed, dict) else None
    if not isinstance(devices, dict):
        return
    # Try the most recently connected iPod first.
    def sort_key(pair):
        info = pair[1] if isinstance(pair[1], dict) else {}
        connected = info.get("Connected")
        return getattr(connected, "timestamp", lambda: 0.0)()
    for key, info in sorted(devices.items(), key=sort_key, reverse=True):
        if isinstance(info, dict):
            yield from _guid_candidates(info.get("ID"), allow_short_hex=True)
            yield from _guid_candidates(info.get("FireWireGUID"), allow_short_hex=True)
            yield from _guid_candidates(info.get("FireWireID"), allow_short_hex=True)
        yield from _guid_candidates(key, allow_short_hex=True)


def _mac_online_ipod_usb_candidates():
    """Return list of (guid_bytes, usb_instance) from online Apple iPod USB devices on macOS.

    Used only as a fallback when macOS IORegistry / system_profiler did not link a BSD disk name under the
    USB device subtree (e.g. USB4/dock storage bridges on newer macOS). Every candidate is still verified
    cryptographically against the 160-bit iTunesDB signature before acceptance.
    """
    if not system.MAC:
        return (), 0, ()
    devices = system.mac_usb_apple_devices()
    ipods = [item for item in devices if item[0].upper() in IPOD_USB_PIDS]
    out = []
    seen = set()
    for pid_hex, serial, _bsds in ipods:
        inst = f"USB\\VID_05AC&PID_{pid_hex.upper()}\\{serial}"
        for cand in _guid_candidates(serial, allow_short_hex=True):
            if cand not in seen:
                seen.add(cand)
                out.append((cand, inst))
    return tuple(out), len(ipods), tuple(serial_shape(serial) for _, serial, _ in ipods)


def serial_shape(serial):
    """Length and kind of a USB serial for the run log, never the value: "16hex", "11alnum", "0"."""
    text = str(serial or "").strip()
    if not text:
        return "0"
    if re.fullmatch(r"[0-9a-fA-F]+", text):
        kind = "hex"
    elif text.isascii() and text.isalnum():
        kind = "alnum"
    else:
        kind = "other"
    return f"{len(text)}{kind}"


def _usb_serial(usb_instance):
    """The serial at the end of an instance path such as USB\\VID_05AC&PID_1261\\000A2700…"""
    return str(usb_instance or "").split("\\")[-1].split("&")[0].strip()


def _scsi_guids(root, usb_instance):
    if not (system.WINDOWS and usb_instance and system.is_volume_root(root)):
        return
    try:
        data = system.scsi_sysinfo(root.drive)
    except OSError:
        return
    yield from _plist_guids(data)


def _device_guids(root, disk_ids, files=None):
    raw_files = read_device_files(root, inside) if files is None else files
    for name in ("SysInfoExtended", "SysInfo"):
        data = raw_files.get(name)
        if not data:
            continue
        if name == "SysInfoExtended":
            yield from _plist_guids(data)
        else:
            for line in data.decode("utf-8", "replace").splitlines():
                if ":" in line:
                    key, value = line.split(":", 1)
                    if key.strip().lower() in ("firewireguid", "firewireid"):
                        yield _guid(value)

    for value in disk_ids:
        yield _guid(value.split("\\")[-1].split("&")[0])


def _ipod_usb_instance(disk_ids):
    ipod_disk = any(re.match(r"(USBSTOR|SCSI)\\DISK&VEN_APPLE&PROD_IPOD", v, re.I) for v in disk_ids)
    for node in disk_ids:
        apple = re.fullmatch(r"USB\\VID_05AC&PID_([0-9A-F]{4})\\[^\\]+", node, re.I)
        if apple and (ipod_disk or apple[1].upper() in IPOD_USB_PIDS):
            return node
    return None


def _read_database_bytes(path, *, allow_cdb=False):
    if not 108 <= path.stat().st_size <= MAX_DB:
        raise ValueError(tr("曲库为空、文件过大或不完整，无法读取。"))
    original = path.read_bytes()
    if original[:4] != b"mhbd":
        raise ValueError(tr("曲库文件头不正确。"))
    declared = int.from_bytes(original[8:12], "little")
    if allow_cdb and is_iTunesCDB(original):
        if not 108 <= declared <= len(original):
            raise ValueError(tr("iTunesCDB 文件头或长度不正确。"))
        return original, True
    if declared != len(original):
        raise ValueError(tr("iTunesDB 文件头或长度不正确。"))
    return original, False


def _seed_shuffle_playlists(empty, playlists):
    """Create empty native playlists with the original iTunesSD/VoiceOver IDs.

    The ordinary writer assigns new IDs to new playlists. Seed the synthetic
    database first so it will keep the IDs already referenced by the shuffle.
    """
    document = parse_iTunesDB(empty)
    datasets = list(document.children)
    index = next(i for i, chunk in enumerate(datasets)
                 if isinstance(chunk.header, MhsdHeader) and chunk.header.dataset_type == 2)
    dataset = datasets[index]
    table, = dataset.children
    master, = table.children
    ids = {playlist.playlist_id for playlist in playlists}
    if master.header.playlist_id in ids:
        # The seed's master ID is random; never let it collide with a recovered ID.
        master_id = next(i for i in range(1, len(ids) + 2) if i not in ids)
        master = replace(master, header=replace(master.header, playlist_id=master_id, playlist_id_2=master_id))
    rows = tuple(
        new_itunes_chunk(
            MHYP,
            MhypHeader(playlist_id=row.playlist_id, playlist_id_2=row.playlist_id,
                       db_id_2=master.header.db_id_2, sort_order=PlaylistSortOrder.MANUAL),
            children=(new_string_mhod(MhodType.TITLE, tr("恢复的歌单 {n}", n=i)), playlist_preferences()),
        )
        for i, row in enumerate(playlists, 1)
    )
    datasets[index] = replace(dataset, children=(replace(table, children=(master, *rows)),))
    return write_iTunesDB(replace(document, children=tuple(datasets)))


EMPTY_SD_DIGEST = hashlib.sha256(b"").hexdigest()  # baseline of a shuffle that has no iTunesSD yet


def _blank_shuffle_library():
    target = WriteTarget(checksum=WriteChecksum.NONE, database_version=0x30)
    return create_empty_library("iPod shuffle", target, supports_podcasts=False).prepared.itunes


def _synthesize_shuffle_library(root, sd_bytes, version):
    """Build a browseable library from iTunesSD: (database, library, issues, rebuildable).

    issues names what the library leaves out, as (kind, detail) pairs: "missing" or "unreadable" with the
    song's path, "special_playlists" with a count, "playlists" or "sd" with None. A write rewrites iTunesSD
    from the library and would drop them, so a device with issues opens read-only until the user agrees
    (Device.accept_shuffle_rebuild). That is offered only when rebuildable, not when the track table itself
    can't be read. No iTunesSD at all is a blank shuffle, with nothing to lose.
    """
    target = WriteTarget(checksum=WriteChecksum.NONE, database_version=0x30)
    empty = _blank_shuffle_library()
    if not sd_bytes:
        return empty, IPodLibrary(empty), (), True
    if shuffle_db.sd_version_from_bytes(sd_bytes) != version:
        return empty, IPodLibrary(empty), (("sd", None),), False
    try:
        paths = shuffle_db.parse_itunessd(sd_bytes)
    except ValueError:
        return empty, IPodLibrary(empty), (("sd", None),), False
    issues = []
    try:
        playlists, special = shuffle_db.read_itunessd_playlists(sd_bytes, len(paths))
        if special:
            issues.append(("special_playlists", special))
    except ValueError:
        # Still show readable media, but a lost/unsupported playlist record must
        # never be silently replaced by a new database with no playlists.
        playlists = ()
        issues.append(("playlists", None))
    if playlists:
        empty = _seed_shuffle_playlists(empty, playlists)
    lib = IPodLibrary(empty)
    additions, track_ids = [], {}
    for idx, rel in enumerate(paths):
        try:
            candidate = inside(root, rel)
            if not candidate.is_file():
                issues.append(("missing", rel))
                continue
            size = candidate.stat().st_size
            track, enc = audio_track(candidate, -idx - 1, rel, size, allow_alac=version == 2)
            additions.append(Addition(candidate, track, FileDependency(rel, size, fingerprint(candidate)), enc))
            track_ids[idx] = track.track_id
        except Exception:
            # One missing file, unsupported encoding, or I/O error makes the
            # source incomplete even if the other tracks remain available.
            issues.append(("unreadable", rel))
    if not additions:
        return empty, lib, tuple(issues), True
    snap = lib.snapshot
    by_id = {playlist.playlist_id: playlist for playlist in playlists}
    desired = replace(snap, tracks=tuple(a.track for a in additions), playlists=tuple(
        replace(playlist, entries=playlist_entries(
            track_ids[index] for index in by_id[playlist.playlist_id].indices if index in track_ids
        ))
        for playlist in snap.playlists
    ))
    draft = lib.begin_draft(desired)
    plan = lib.analyze(draft, target)
    media = tuple(
        prepared_audio(a.track.track_id, a.dependency, a.encoding, audiobook=is_audiobook(a.track))
        for a in additions
    )
    result = lib.prepare(plan, WriteResources(media=media, pending_playback_sidecars=False))
    if result.prepared is None:
        return empty, lib, (*issues, ("sd", None)), False
    return result.prepared.itunes, IPodLibrary(result.prepared.itunes), tuple(issues), True


def _open_database_file(root, shuf):
    """Return the native database, or an iTunesSD reconstruction and baseline."""
    cdb_path = inside(root, CDB)
    if cdb_path.is_file() and cdb_path.stat().st_size:
        original, is_cdb = _read_database_bytes(cdb_path, allow_cdb=True)
        return CDB, original, IPodLibrary(original), is_cdb, False, None, "", (), False
    db_path = inside(root, DB)
    if db_path.is_file():
        original, is_cdb = _read_database_bytes(db_path, allow_cdb=False)
        return DB, original, IPodLibrary(original), is_cdb, False, None, "", (), False
    if shuf is not None:
        sd_path = inside(root, SD)
        sd_bytes, unreadable = b"", False
        try:
            if sd_path.exists():
                if not sd_path.is_file() or sd_path.stat().st_size > shuffle_db.MAX_SD:
                    unreadable = True
                else:
                    with sd_path.open("rb") as source:
                        sd_bytes = source.read(shuffle_db.MAX_SD + 1)
        except OSError:
            unreadable = True
        if not sd_bytes and inside(root, STAGE).exists():
            unreadable = True  # gone in the middle of a write: recovery puts it back, it is not a blank shuffle
        if unreadable or len(sd_bytes) > shuffle_db.MAX_SD:
            blank = _blank_shuffle_library()
            original, lib, issues, rebuildable, digest = blank, IPodLibrary(blank), (("sd", None),), False, None
        else:
            # A missing or empty iTunesSD is a blank shuffle; its baseline is the empty file.
            original, lib, issues, rebuildable = _synthesize_shuffle_library(root, sd_bytes, shuf[1])
            digest = hashlib.sha256(sd_bytes).hexdigest()
        if db_path.exists() or cdb_path.exists():  # something unreadable where the master database would be
            rebuildable = False
        reason = "" if not issues and rebuildable else "shuffle_incomplete"
        return DB, original, lib, False, True, digest, reason, issues, rebuildable
    raise ValueError(tr("未找到原厂曲库。请选择包含 iPod_Control 的 iPod 根目录。"))


def _recover_hash72(root, original, guid, scheme):
    """Find valid HASH72 signing material from HashInfo, the current CDB, or Locations.itdb.cbk."""
    def matches(material):
        if material is None:
            return False
        if verify_hash72(original, material.iv, material.random_part, hashing_scheme=scheme or 1):
            return True
        return guid is not None and material.belongs_to_guid(guid)

    try:
        info = inside(root, HASH_INFO)
        if info.is_file() and info.stat().st_size == 54:
            mat = parse_hash72_info(info.read_bytes())
            if matches(mat):
                return mat
    except (OSError, ValueError):
        pass
    try:
        if has_hash72_signature(original):
            mat = recover_hash72_material(original)
            if matches(mat):
                return mat
    except ValueError:
        pass
    try:
        loc = inside(root, f"{SQLITE_DIR}/Locations.itdb")
        cbk = inside(root, f"{SQLITE_DIR}/Locations.itdb.cbk")
        if loc.is_file() and cbk.is_file() and loc.stat().st_size <= MAX_DB and cbk.stat().st_size <= MAX_DB:
            mat = recover_hash72_checksum_book_material(loc.read_bytes(), cbk.read_bytes())
            if matches(mat):
                return mat
    except (OSError, ValueError):
        pass
    return None


def read_sqlite_sources(device):
    """Read existing SQLite companion files under iTunes Library.itlp for lossless round-trip writes."""
    if not device.uses_sqlite:
        return ()
    folder = inside(device.root, SQLITE_DIR)
    if not folder.is_dir():
        return ()
    sources = []
    for name in SQLITE_DB_NAMES:
        file = inside(device.root, f"{SQLITE_DIR}/{name}")
        if file.is_file() and 0 < file.stat().st_size <= MAX_DB:
            sources.append(SQLiteSource(name, file.read_bytes()))
    return tuple(sources)


def _verify_signature(checksum, data, guid, hash72_material=None):
    if checksum is WriteChecksum.NONE:
        return data[:4] == b"mhbd"
    if not guid:
        return False
    if checksum is WriteChecksum.HASH58:
        return verify_hash58(data, guid)
    if checksum is WriteChecksum.HASHAB:
        return verify_hashab(data, guid)
    if checksum is WriteChecksum.HASH72:
        if hash72_material is None:
            return False
        scheme = int.from_bytes(data[48:50], "little") or 1
        return verify_hash58(data, guid) and verify_hash72(
            data, hash72_material.iv, hash72_material.random_part, hashing_scheme=scheme
        )
    return False


UNSIGNABLE_REASONS = ("unsigned", "unsupported_signature", "missing_hash72", "shuffle_incomplete")


@dataclass
class Device:
    root: Path
    original: bytes
    version: str
    library: IPodLibrary
    guid: bytes | None
    usb_instance: str | None = None
    profile: object = None
    disk_ids: tuple = ()
    secrets: tuple = ()
    readonly_reason: str = ""
    signature_scheme: int = 1
    guid_candidates: int = 0
    sysinfo_files: int = 0
    db_relative: str = DB
    checksum: WriteChecksum = WriteChecksum.HASH58
    is_cdb: bool = False
    uses_sqlite: bool = False
    hash72_material: object = None
    shuffle_version: int = 0
    synthesized_db: bool = False
    scsi_bytes: int = 0
    scsi_guids: int = 0
    mac_usb_count: int = 0
    mac_usb_shapes: tuple = ()  # serial_shape() of every Apple iPod on USB, for the log
    # False when the GUID that verified the library came from somewhere another computer may not have: SCSI
    # (Windows only), this Mac's iPod records, or the user typing it in. remember_guid() then notes it on the iPod.
    guid_on_device: bool = True
    shuffle_sd_digest: str | None = None
    # What an iTunesSD-only shuffle's library leaves out (see _synthesize_shuffle_library) and whether the user
    # may still choose to rewrite iTunesSD from what could be read.
    shuffle_issues: tuple = ()
    shuffle_rebuildable: bool = False

    @property
    def writable(self):
        if self.readonly_reason:
            return False
        if self.shuffle_version in (1, 2):
            return True
        if self.checksum is WriteChecksum.NONE:
            return True
        if self.checksum is WriteChecksum.HASH72:
            return bool(self.guid and self.hash72_material)
        return bool(self.guid)

    @property
    def supports_alac(self):
        if self.profile is not None:
            return self.profile.supports_alac
        return self.shuffle_version == 0

    @property
    def supports_covers(self):
        if self.shuffle_version:
            return False
        if self.profile is not None:
            return self.profile.supports_covers
        return True

    @property
    def supports_photos(self):
        if self.shuffle_version:
            return False
        if self.profile is not None:
            return self.profile.supports_photos
        return True

    @property
    def supports_podcasts(self):
        if self.profile is not None:
            return self.profile.supports_podcasts
        return True

    @property
    def supports_video(self):
        if self.shuffle_version:
            return False
        if self.profile is not None:
            return self.profile.supports_video
        return not self.is_cdb

    @property
    def supports_lyrics(self):
        if self.shuffle_version:
            return False
        if self.profile is not None:
            return bool(getattr(getattr(self.profile.capabilities, "audio", None), "supports_lyrics", True))
        return True

    @property
    def video_profile(self):
        if not self.supports_video:
            return None
        if self.profile is not None:
            return self.profile.video_profile
        return CLASSIC_VIDEO

    @property
    def backup_key(self):
        if self.guid:
            return self.guid.hex()
        if self.usb_instance:
            return "usb-" + hashlib.sha256(self.usb_instance.casefold().encode("utf-8")).hexdigest()[:16]
        if self.profile and self.profile.model_number:
            return self.profile.model_number.lower()
        if self.shuffle_version:
            return f"shuffle-v{self.shuffle_version}"
        return "unsigned"

    @property
    def lock_target_relative(self):
        return SD if self.synthesized_db else self.db_relative

    def assert_shuffle_baseline(self, *, check_sd=True):
        """Validate an iTunesSD-only snapshot under the write lock.

        After we publish this operation's own iTunesSD, the master database
        must still be absent but the old SD digest is no longer expected.
        """
        if not self.synthesized_db:
            return
        unchanged = False
        try:
            for relative in (DB, CDB):
                try:
                    inside(self.root, relative).stat()
                except FileNotFoundError:
                    continue
                break
            else:
                if not check_sd:
                    unchanged = True
                elif self.shuffle_sd_digest == EMPTY_SD_DIGEST:  # a blank shuffle: still none, or the empty file
                    path = inside(self.root, SD)
                    unchanged = not path.exists() or (path.is_file() and path.stat().st_size == 0)
                elif self.shuffle_sd_digest is not None:
                    path = inside(self.root, SD)
                    unchanged = (path.is_file() and 0 < path.stat().st_size <= shuffle_db.MAX_SD
                                 and fingerprint(path) == self.shuffle_sd_digest)
        except (OSError, ValueError):
            pass
        if not unchanged:
            raise ValueError(tr("仅有 iTunesSD 的 Shuffle 曲库已改变。请刷新设备再试。"))

    def accept_shuffle_rebuild(self):
        """This device, writable: the next write rewrites iTunesSD from what could be read, dropping shuffle_issues."""
        if self.readonly_reason != "shuffle_incomplete" or not self.shuffle_rebuildable:
            raise ValueError(tr("这台 Shuffle 的曲库无法按可读取的内容重建。"))
        return replace(self, readonly_reason="")

    def write_target(self, *, cover_formats=(), artwork=None, preserve_artwork_aspect=False):
        return WriteTarget(
            checksum=self.checksum,
            firewire_guid=self.guid or b"",
            compressed_database=self.is_cdb,
            sqlite_database=self.uses_sqlite,
            sqlite_checksum=self.checksum if self.uses_sqlite else WriteChecksum.NONE,
            hash72_material=self.hash72_material if self.checksum is WriteChecksum.HASH72 else None,
            cover_formats=cover_formats,
            artwork_root_value=artwork.artwork_root_value if artwork is not None else None,
            supports_sparse_artwork=artwork.supports_sparse_artwork if artwork is not None else True,
            preserve_artwork_aspect=preserve_artwork_aspect,
            supports_lyrics=self.supports_lyrics,
            include_auxiliary_image_records=getattr(artwork, "include_auxiliary_image_records", True) if artwork is not None else True,
        )

    @classmethod
    def open(cls, directory, manual_guid=None):
        root = Path(directory).resolve(strict=True)
        disk_ids = system.volume_ids(root)
        usb_instance = _ipod_usb_instance(disk_ids)
        files = read_device_files(root, inside)
        shuf = shuffle_db.detect_shuffle(root, usb_instance)
        scsi_data = b""
        scsi_bytes = 0
        if system.WINDOWS and usb_instance and system.is_volume_root(root):
            try:
                scsi_data = system.scsi_sysinfo(root.drive) or b""
                scsi_bytes = len(scsi_data)
            except OSError:
                scsi_bytes = -1
        profile = identify(root, usb_instance, files=files, scsi_data=scsi_data)
        (db_relative, original, library, is_cdb, synthesized_db, shuffle_sd_digest,
         shuffle_readonly, shuffle_issues, shuffle_rebuildable) = _open_database_file(root, shuf)
        scheme = int.from_bytes(original[48:50], "little")
        direct_raw = (_guid(manual_guid),) if manual_guid else _device_guids(root, disk_ids, files)
        direct_candidates = tuple(dict.fromkeys(g for g in direct_raw if g))
        # What any computer can work out from the iPod itself: its files and its USB serial, padded or not.
        on_device = set(g for g in _device_guids(root, disk_ids, files) if g) if manual_guid else set(direct_candidates)
        on_device.update(g for g in _short_disk_guids(disk_ids) if g)
        scsi_candidates = tuple(dict.fromkeys(g for g in _plist_guids(scsi_data) if g)) if scsi_data else ()

        def all_candidates():
            yield from direct_candidates
            if manual_guid:
                return
            seen = set(direct_candidates)
            for source in (scsi_candidates, _mac_ipod_plist_guids(), _short_disk_guids(disk_ids)):
                for candidate in source:
                    if candidate and candidate not in seen:
                        seen.add(candidate)
                        yield candidate

        shuffle_version = shuf[1] if shuf is not None else 0
        uses_sqlite = is_cdb
        hash72_material = None
        guid = None
        reason = shuffle_readonly

        # Choose expected signing mode based on device tier and database header.
        if shuffle_version:
            checksum = WriteChecksum.NONE
            uses_sqlite = False
        elif is_cdb:
            prof_chk = profile.capabilities.database.checksum.value if profile else ""
            if prof_chk == "hashab" or scheme in (3, 4):
                checksum = WriteChecksum.HASHAB
            elif prof_chk == "hash72" or has_hash72_signature(original) or inside(root, HASH_INFO).is_file():
                checksum = WriteChecksum.HASH72
            else:
                checksum = WriteChecksum.HASHAB
        elif scheme == 1:
            checksum = WriteChecksum.HASH58
        elif scheme == 0:
            prof_chk = profile.capabilities.database.checksum.value if profile else "none"
            if prof_chk != "none":
                checksum = WriteChecksum(prof_chk)
                reason = "unsigned"
            else:
                checksum = WriteChecksum.NONE
        elif scheme in (3, 4):
            checksum = WriteChecksum.HASHAB
        else:
            checksum = WriteChecksum.HASH58
            reason = "unsupported_signature"

        # Verify GUID & signing material for signed models.
        mac_usb_count, mac_usb_shapes = 0, ()
        if checksum is WriteChecksum.NONE:
            guid = direct_candidates[0] if direct_candidates else None
        elif not reason:
            verifier = (verify_hashab if checksum is WriteChecksum.HASHAB else verify_hash58)
            guid = next((g for g in all_candidates() if verifier(original, g)), None)
            if guid is None and not manual_guid and system.MAC and system.is_volume_root(root):
                mac_pairs, mac_usb_count, mac_usb_shapes = _mac_online_ipod_usb_candidates()
                for cand, inst in mac_pairs:
                    if verifier(original, cand):
                        guid = cand
                        on_device.add(cand)  # from the USB serial, which every Mac sees
                        if not usb_instance:
                            usb_instance = inst
                            profile = identify(root, usb_instance, files=files, scsi_data=scsi_data)
                        break
            if guid is not None and checksum is WriteChecksum.HASH72:
                hash72_material = _recover_hash72(root, original, guid, scheme)
                if hash72_material is None:
                    reason = "missing_hash72"
            if manual_guid and not guid:
                if not direct_candidates:
                    raise ValueError(tr("请输入 16 位十六进制 FireWire GUID。"))
                raise ValueError(tr("这个 GUID 与当前曲库校验不匹配。"))
            if not guid and not reason:
                if direct_candidates:
                    reason = "guid_mismatch"
                elif not system.is_volume_root(root):
                    reason = "not_volume"
                elif not disk_ids:
                    reason = "no_hardware_id"
                elif usb_instance:
                    reason = "invalid_usb_serial"
                else:
                    reason = "no_apple_usb"
        elif manual_guid:
            if not direct_candidates:
                raise ValueError(tr("请输入 16 位十六进制 FireWire GUID。"))
            raise ValueError(tr("当前曲库的签名状态不支持通过填写 GUID 解锁写入。"))

        version = hashlib.sha256(original).hexdigest()
        return cls(
            root, original, version, library, guid, usb_instance, profile, disk_ids, device_secrets(files),
            reason, scheme, len(direct_candidates), len(files), db_relative, checksum, is_cdb, uses_sqlite,
            hash72_material, shuffle_version, synthesized_db, scsi_bytes, len(scsi_candidates), mac_usb_count,
            mac_usb_shapes, guid is None or guid in on_device, shuffle_sd_digest=shuffle_sd_digest,
            shuffle_issues=shuffle_issues, shuffle_rebuildable=shuffle_rebuildable,
        )

    def reload(self):
        """Reload the database from disk while reusing already-probed hardware identity and secrets."""
        path = inside(self.root, self.db_relative)
        if not path.is_file():
            return Device.open(self.root)
        original, is_cdb = _read_database_bytes(path, allow_cdb=self.is_cdb)
        if self.checksum is not WriteChecksum.NONE and not _verify_signature(
                self.checksum, original, self.guid, self.hash72_material):
            return Device.open(self.root)
        return replace(self, original=original, version=hashlib.sha256(original).hexdigest(),
                       library=IPodLibrary(original), is_cdb=is_cdb, synthesized_db=False, shuffle_sd_digest=None,
                       shuffle_issues=(), shuffle_rebuildable=False,
                       readonly_reason="" if self.readonly_reason == "shuffle_incomplete" else self.readonly_reason)

    def eject(self):
        if not self.usb_instance or not system.is_volume_root(self.root):
            raise ValueError(tr("弹出需要通过 USB 连接的 iPod 卷。"))
        current_ids = system.volume_ids(self.root)
        current = _ipod_usb_instance(current_ids)
        if current and current.casefold() == self.usb_instance.casefold():
            system.eject_device(current, current_ids)
            return
        if system.MAC and not current:
            prev_disk = next((i for i in self.disk_ids if i.startswith("DISK:")), None)
            cur_disk = next((i for i in current_ids if i.startswith("DISK:")), None)
            if prev_disk and cur_disk == prev_disk:
                system.eject_device(self.usb_instance, current_ids)
                return
        raise OSError(tr("设备对应的 iPod 已断开或改变，请刷新设备。"))


def remember_guid(device):
    """Note the verified GUID in the iPod's SysInfo when the iPod cannot report it by itself.

    Some iPods report a short or zeroed USB serial. Windows still reads the GUID over SCSI, but a Mac cannot, so
    there the library stays read-only. A FirewireGuid line in SysInfo is read on every computer. Every candidate
    is still checked against the library signature, so a stale line is only ever ignored. A FirewireGuid line
    that no longer verifies is replaced. Returns True when SysInfo was written.
    """
    if (device.guid_on_device or not device.guid or device.checksum is WriteChecksum.NONE
            or not system.is_volume_root(device.root)):
        return False
    path = inside(device.root, SYSINFO)
    if not path.parent.is_dir() or (path.exists() and not path.is_file()):
        return False
    old = path.read_bytes() if path.is_file() else b""
    if len(old) > 2 * 1024 * 1024:
        return False
    try:
        text = old.decode("utf-8")
    except UnicodeDecodeError:
        return False  # not plain text; better left alone
    lines = text.splitlines()
    noted = [_guid(line.partition(":")[2]) for line in lines if line.partition(":")[0].strip().lower() == "firewireguid"]
    if device.guid in noted:
        return False
    newline = "\r\n" if "\r\n" in text else "\n"
    kept = [line for line in lines if line.partition(":")[0].strip().lower() != "firewireguid"]
    data = newline.join([*kept, f"FirewireGuid: 0x{device.guid.hex().upper()}", ""]).encode("utf-8")
    temporary = path.with_name("SysInfo.classicdrop")
    try:
        with temporary.open("wb") as output:
            output.write(data)
            output.flush()
            system.flush_to_disk(output.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    diagnostics.log.info("这台 iPod 报不出自己的 GUID，已把校验通过的 GUID 记到 iPod 的 SysInfo，换电脑（包括 Mac）也能识别。")
    return True


def shuffle_issue_lines(device, limit=10):
    """What an iTunesSD-only shuffle's library leaves out, one line each, for the rebuild prompt."""
    issues = getattr(device, "shuffle_issues", ())
    lines = []
    for kind, detail in issues[:limit]:
        if kind == "missing":
            lines.append(tr("找不到文件：{path}", path=detail))
        elif kind == "unreadable":
            lines.append(tr("无法读取：{path}", path=detail))
        elif kind == "special_playlists":
            lines.append(tr("{n} 个播客或有声书歌单（本软件不能重写这类歌单）", n=detail))
        elif kind == "playlists":
            lines.append(tr("歌单记录无法读取（重建后不保留任何歌单）"))
        else:
            lines.append(tr("iTunesSD 曲目表无法识别"))
    if len(issues) > limit:
        lines.append(tr("……另有 {n} 处", n=len(issues) - limit))
    return lines


def _shuffle_incomplete_text(device):
    if getattr(device, "shuffle_rebuildable", False):
        return tr("当前为只读：这台 Shuffle 的曲库有 {n} 处无法完整读取。可以在「工具与备份 → 按可读内容重建 Shuffle 曲库…」查看并继续。",
                  n=len(getattr(device, "shuffle_issues", ())))
    return tr("当前为只读：这台 Shuffle 的 iTunesSD 无法识别，只能浏览和导出。")


def readonly_message(device):
    """One-line status bar message explaining why a device is read-only and what to do next."""
    reason = getattr(device, "readonly_reason", "")
    root_word = tr("盘符根目录") if system.WINDOWS else tr("宗卷根目录")
    messages = {
        "shuffle_incomplete": _shuffle_incomplete_text(device),
        "unsigned": tr("当前为只读：该机型需要签名校验，但当前曲库不含签名，请先用 iTunes 同步一次。"),
        "unsupported_signature": tr("当前为只读：该曲库使用不支持的签名格式，仅支持浏览和导出。"),
        "missing_hash72": tr("当前为只读：未找到 nano 第 5 代所需的 HASH72 校验信息（HashInfo / 原曲库签名），请先用 iTunes 同步一次。"),
        "guid_mismatch": tr("当前为只读：读到的设备标识与曲库校验不匹配。可用 iTunes 同步重签，或在「工具与备份」填写正确 GUID。"),
        "not_volume": tr("当前为只读：当前打开的是本地文件夹，且缺少设备标识。真机请选择{root_word}，或在「工具与备份」填写 GUID。", root_word=root_word),
        "no_hardware_id": tr("当前为只读：未能向系统读取 iPod 的 USB 硬件标识。请直连电脑 USB 后刷新，或在「工具与备份」填写 GUID。"),
        "invalid_usb_serial": tr("当前为只读：已连上 iPod，但设备上报的 USB 序列号不是 16 位 GUID（常见于 Rockbox 模式或部分批次）。请在「工具与备份」填写 GUID。"),
        "no_apple_usb": tr("当前为只读：未检测到直连的 Apple iPod USB 标识（读卡器或部分扩展坞无法读取）。请用数据线直连电脑，或在「工具与备份」填写 GUID。"),
    }
    return messages.get(reason, tr("当前为只读。可以浏览、导出，或在「工具与备份」填写设备 GUID。"))


def readonly_explanation(device):
    """Detailed troubleshooting text shown when the user clicks the 只读 badge."""
    reason = getattr(device, "readonly_reason", "")
    root_word = tr("盘符根目录（例如 H:\\）") if system.WINDOWS else tr("宗卷根目录（例如 /Volumes/IPOD）")
    mac_plist_tip = (
        tr("· 按住键盘 Option (⌥) 键点屏幕左上角  菜单 →「系统信息」→「USB」找到「iPod」，"
        "复制其中的 16 位十六进制「序列号」（不是机身背面的 11 位序列号），填入「工具与备份 → 填写设备 GUID」；\n"
        "· 也可在 Mac 访达（Finder）中连接同步一次再点「刷新」，或在终端运行 "
        "plutil -p ~/Library/Preferences/com.apple.iPod.plist 查看 ID 后的 16 位字符。")
        if system.MAC else
        tr("· 可先用官方 iTunes 连接同步一次，或在「工具与备份 → 填写设备 GUID」手动填入这台 iPod 的 16 位十六进制 FireWire GUID。")
    )
    guide = {
        "shuffle_incomplete": "\n".join((_shuffle_incomplete_text(device), "", *shuffle_issue_lines(device))),
        "unsigned": (
            tr("该机型（如 iPod classic 或 nano 第 3、4 代）需要 Hash58 签名，但当前曲库缺少签名标记。\n\n"
            "请先用 iTunes 连接并同步一次重新生成签名曲库；当前仍可浏览曲库和导出音频。")
        ),
        "unsupported_signature": (
            tr("该曲库使用不支持的签名方案（方案 {value}），ClassicDrop 暂不支持写入此类曲库。\n\n当前仍可浏览曲库和导出音频。", value=getattr(device, 'signature_scheme', tr('未知')))
        ),
        "missing_hash72": (
            tr("iPod nano 第 5 代使用 HASH72 签名，需要从设备现有的有效 iTunesCDB、HashInfo 或 Locations.itdb.cbk 提取签名参数。\n\n"
            "请先用 iTunes 连接这台 nano 同步一次以生成完整签名文件，再重新打开 ClassicDrop。")
        ),
        "guid_mismatch": (
            tr("程序读到了设备的 FireWire GUID，但用它校验当前曲库签名未通过。\n\n"
            "常见原因：\n"
            "· 从另一台 iPod 直接拷贝了整个 iPod_Control 文件夹，或更换过主板；\n"
            "· 曲库曾被其他工具改写且未使用本机 GUID 重新签名。\n\n"
            "解决方法：用 iTunes 连接这台 iPod 同步一次以重新签名，或在「工具与备份 → 填写设备 GUID」"
            "手动输入与当前曲库匹配的 16 位十六进制 GUID。")
        ),
        "not_volume": (
            tr("当前打开的是电脑本地文件夹或子目录，且目录中的 SysInfo 未包含可用 GUID。\n\n如果你已用数据线连接 iPod，请点「选择设备」选择完整的{root_word}；如果只打算编辑本地副本，可在「工具与备份 → 填写设备 GUID」手动输入 16 位十六进制 GUID。", root_word=root_word)
        ),
        "no_hardware_id": (
            tr("程序未能从操作系统获取到这个磁盘的 USB 硬件标识（Windows 上可能是安全软件拦截了 PowerShell/WMI 查询或查询超时）。\n\n"
            "解决方法：\n"
            "· 将数据线直连电脑主板 USB 口后点「刷新」；\n"
            "· 或点「工具与备份 → 填写设备 GUID」，手动填入这台 iPod 的 16 位十六进制 FireWire GUID。")
        ),
        "invalid_usb_serial": (
            tr("程序已识别到直连的 Apple iPod，但设备通过 USB 上报的序列号不是标准的 16 位 FireWire GUID。\n\n"
            "常见原因：\n"
            "· 双系统机器当前处于 Rockbox 模式（请拔线切回苹果原厂系统后再连接）；\n"
            "· 部分批次或改机主板的 USB 描述符上报了截断的短序列号。\n\n"
            "解决方法：\n")
            + mac_plist_tip
        ),
        "no_apple_usb": (
            tr("程序读取到了磁盘信息，但没有检测到直连的 Apple iPod USB 设备标识。\n\n"
            "常见原因：拆出硬盘/SD 卡通过读卡器连接电脑，或经过了会遮蔽 USB 设备树的扩展坞/虚拟机。\n\n"
            "解决方法：\n"
            "· 将 iPod 用数据线直连电脑（或更换直通数据的 USB 转接头）后点「刷新」；\n")
            + mac_plist_tip
        ),
    }
    return guide.get(reason, tr("当前处于只读模式，可以浏览曲库和导出音频，或在「工具与备份」手动填写设备 GUID。"))


def readonly_log_detail(device):
    """Privacy-safe diagnostic summary for the run log (counts and flags only, never serials or GUIDs)."""
    reason = getattr(device, "readonly_reason", "") or "unknown"
    # A serial is logged as its length and kind (serial=16hex): enough to tell a short or non-hex USB serial
    # from a GUID that does not match the library, without the value.
    usb = getattr(device, "usb_instance", None)
    extra = tr("，serial={value}", value=serial_shape(_usb_serial(usb))) if usb else ""
    if system.MAC:
        extra += tr("，mac_usb={value}", value=getattr(device, 'mac_usb_count', 0))
        shapes = getattr(device, "mac_usb_shapes", ())
        if shapes:
            extra += tr("（{value}）", value='/'.join(shapes))
    issues = getattr(device, "shuffle_issues", ())
    if issues:  # counts by kind only, never the song paths
        kinds = {}
        for kind, _ in issues:
            kinds[kind] = kinds.get(kind, 0) + 1
        extra += "，shuffle=" + "/".join(f"{k}:{v}" for k, v in kinds.items())
        extra += "，rebuildable=" + str(bool(getattr(device, "shuffle_rebuildable", False)))
    return (tr("原因={reason}，scheme={value}，cdb={value2}，volume={value3}，sysinfo={value4}，disk_ids={n}，apple_usb={value5}，candidates={value6}，scsi_bytes={value7}，scsi_guids={value8}{extra}", reason=reason, value=getattr(device, 'signature_scheme', '?'), value2=getattr(device, 'is_cdb', False), value3=system.is_volume_root(device.root), value4=getattr(device, 'sysinfo_files', 0), n=len(getattr(device, 'disk_ids', ())), value5=bool(getattr(device, 'usb_instance', None)), value6=getattr(device, 'guid_candidates', 0), value7=getattr(device, 'scsi_bytes', 0), value8=getattr(device, 'scsi_guids', 0), extra=extra))


def _merge_play_counts(device, *, strict):
    file = inside(device.root, PLAY_COUNTS)
    if not file.is_file():
        return device.library, None
    size = file.stat().st_size
    if size > MAX_SIDECAR_BYTES or (not strict and size == 0):
        if strict:
            raise ValueError(tr("文件过大。"))
        return device.library, None
    data = file.read_bytes()
    merged = device.library.with_sidecars((PlaybackSidecar("Play Counts", data),))
    if merged.sidecar_issues:
        if strict:
            raise ValueError(merged.sidecar_issues[0].message)
        return device.library, None
    if not strict and len(merged.snapshot.tracks) != len(device.library.snapshot.tracks):
        return device.library, None
    return merged, data


def listening(device):
    """Rating, from 0 to 100, and play count of every track as the iPod itself shows them, by track id.

    Stars given and songs played on the iPod stay in its Play Counts file until a sync merges them into the
    library. This lays that file over the library without changing either. Without a usable file, the
    library's own values are returned.
    """
    library = device.library
    try:
        library, _ = _merge_play_counts(device, strict=False)
    except Exception:
        pass
    return {t.track_id: (t.rating, t.play_count) for t in library.snapshot.tracks}


def with_listening(device):
    """The device with its Play Counts laid over the library, and that file's bytes; (device, None) without one.

    A library written from this state contains the stars and plays recorded on the iPod, so the file must be
    retired in the same operation or they would be counted again.
    """
    try:
        merged, data = _merge_play_counts(device, strict=True)
    except ValueError as error:
        raise ValueError(tr("无法合并 iPod 上的播放记录（Play Counts），已停止保存。\n{error}", error=error)) from error
    if data is None:
        return device, None
    return replace(device, library=merged), data


@dataclass
class Addition:
    source: Path
    track: Track
    dependency: FileDependency
    encoding: AudioEncoding | None
    is_video: bool = False
    has_audio: bool = True
    video_metadata: VideoPlaybackMetadata | None = None


def _numbers(value):
    result = re.fullmatch(r"(\d{1,4})(?:/(\d{1,4}))?", value)
    return (int(result[1]), int(result[2] or 0)) if result else (0, 0)


def audio_track(source, track_id, destination, size, *, allow_alac=True, song=None, supports_lyrics=True):
    suffix = source.suffix.lower()
    audio = source_audio(source)
    if needs_48k_alac(audio):
        raise ValueError(tr("请重新预览此音源，传入前须转为 24 位 / 48 kHz ALAC。"))
    if suffix == ".mp3":
        if audio.info.layer != 3:
            raise ValueError(tr("需要 MPEG Layer III 音频。"))
        encoding, label = AudioEncoding.MP3, "MPEG audio file"
    elif suffix in (".m4a", ".m4b"):
        codec = audio.info.codec.lower()
        if codec == "alac":
            if not allow_alac:
                raise ValueError(tr("此机型不支持 Apple Lossless（ALAC），请在待传列表中选择 AAC-LC。"))
            encoding, label = AudioEncoding.ALAC, "Apple Lossless audio file"
        elif codec == "mp4a.40.2":
            encoding, label = AudioEncoding.AAC, "AAC audio file"
        else:
            raise ValueError(tr("不支持的 M4A/M4B 编码：{value}，请使用 AAC-LC 或 ALAC。", value=codec or tr('未知')))
    elif suffix == ".wav" and lossless_profile(source, audio):
        encoding, label = AudioEncoding.WAV, "WAV audio file"
    else:
        raise ValueError(tr("此音源需要转换。请在待传列表中选择传输格式。"))
    info = audio.info
    opted_in = (getattr(song, "preserve_channels", False)
                and getattr(song, "mode", None) in ("aac", *ALAC_MODES)
                and suffix == ".m4a" and source != song.path
                and info.channels == song.source_channels > 2)
    if not (0 < info.length and 0 < info.sample_rate <= MAX_ALAC_RATE and (info.channels in (1, 2) or opted_in)):
        raise ValueError(tr("请使用单声道或立体声、采样率不超过 48 kHz 的音频。"))
    if size >= 2**32 or info.length * 1000 >= 2**32:
        raise ValueError(tr("文件大小或时长超过 iPod 单曲上限。"))
    tags = source_tags(audio)
    number, total = _numbers(tag_text(tags, "tracknumber"))
    if getattr(song, "track_changed", False):  # set in the import preview
        number, total = song.track_number, song.total_tracks
    disc, discs = _numbers(tag_text(tags, "discnumber"))
    year = re.match(r"\d{4}", tag_text(tags, "date"))
    now = int(time.time())
    kind = getattr(song, "media_kind", "music") if song is not None else ("audiobook" if suffix == ".m4b" else "music")
    is_pod = kind == "podcast"
    is_book = kind == "audiobook"
    media_types = (MediaType.PODCAST,) if is_pod else (MediaType.AUDIOBOOK,) if is_book else (MediaType.AUDIO,)
    release_date = (getattr(song, "release_date", 0) or now) if is_pod else 0
    embedded_lyrics = (read_embedded_lyrics(source).strip("\n")
                       if (supports_lyrics and supports_embedded_lyrics(source)) else "")
    meta = TrackMetadata(
        location=destination, file_format=label, sample_rate_hz=info.sample_rate,
        total_tracks=total, disc_number=disc, total_discs=discs,
        date_added=now, last_modified=int(source.stat().st_mtime),
        podcast=is_pod,
        remember_position=is_pod or is_book,
        skip_shuffle=is_pod or is_book,
        release_date=release_date,
        podcast_rss_url=getattr(song, "podcast_rss_url", "") if is_pod else "",
        podcast_guid=getattr(song, "podcast_guid", "") if is_pod else "",
        description=getattr(song, "description", "") if is_pod else "",
        lyrics=embedded_lyrics,
    )
    title = (song.title if song and song.title else tag_text(tags, "title")) or source.stem
    artist = song.artist if song is not None else tag_text(tags, "artist")
    album = song.album if song is not None else tag_text(tags, "album")
    raw_genre = ((song.genre.strip() if getattr(song, "genre", None) is not None and not song.is_video else "")
                 or tag_text(tags, "genre"))
    genre = ("Podcast" if is_pod and not raw_genre
             else "Audiobook" if is_book and not raw_genre
             else raw_genre)
    track = Track(track_id, title, artist, album, max(1, round(info.length * 1000)),
                  genre=genre,
                  year=int(year[0]) if year else 0,
                  album_artist=tag_text(tags, "albumartist"), track_number=number, size_bytes=size,
                  bitrate_kbps=round(getattr(info, "bitrate", 0) / 1000),
                  media_types=media_types, metadata=meta)
    return track, encoding


def video_track(source, track_id, destination, size, *, song=None):
    info = probe_video(source)
    if size >= 2**32 or info.duration * 1000 >= 2**32:
        raise ValueError(tr("视频文件大小或时长超过 iPod 上限。"))
    kind = getattr(song, "media_kind", "movie") if song is not None else "movie"
    media_map = {
        "movie": (MediaType.VIDEO,),
        "music_video": (MediaType.MUSIC_VIDEO,),
        "tv_show": (MediaType.TV_SHOW,),
        "video_podcast": (MediaType.VIDEO_PODCAST,),
    }
    media_types = media_map.get(kind, (MediaType.VIDEO,))
    is_pod = kind == "video_podcast"
    now = int(time.time())
    year_match = re.match(r"\d{4}", info.date)
    title = (song.title if song and song.title else info.title) or source.stem
    artist = song.artist if song is not None else info.artist
    album = song.album if song is not None else info.album
    show = (getattr(song, "show", "") if song is not None else "") or info.show or (album if kind == "tv_show" else "")
    season = getattr(song, "season_number", 0) if song is not None else info.season_number
    episode = getattr(song, "episode_number", 0) if song is not None else info.episode_number
    description = (getattr(song, "description", "") if song is not None else "") or info.description
    meta = TrackMetadata(
        location=destination,
        file_format="MPEG-4 video file",
        sample_rate_hz=info.sample_rate if info.has_audio and info.sample_rate else 48000,
        date_added=now,
        last_modified=int(source.stat().st_mtime),
        podcast=is_pod,
        remember_position=kind != "music_video",
        skip_shuffle=kind != "music_video",
        release_date=(getattr(song, "release_date", 0) or now) if is_pod else 0,
        podcast_rss_url=getattr(song, "podcast_rss_url", "") if is_pod else "",
        podcast_guid=getattr(song, "podcast_guid", "") if is_pod else "",
        description=description,
    )
    track = Track(
        track_id, title, artist, album, max(1, round(info.duration * 1000)),
        year=int(year_match[0]) if year_match else 0,
        size_bytes=size,
        bitrate_kbps=info.overall_bitrate_kbps or (info.video_bitrate_kbps + info.audio_bitrate_kbps),
        media_types=media_types,
        show=show,
        season_number=int(season or 0),
        episode_number=int(episode or 0),
        metadata=meta,
    )
    subtitle = None
    if info.subtitle_track_id > 0 and info.subtitle_track_index >= 0:
        subtitle = SubtitleSelection(info.subtitle_track_id, info.subtitle_track_index,
                                     pack_iso639_2(info.subtitle_language or "chi"))
    return track, info.has_audio, VideoPlaybackMetadata(subtitle=subtitle, has_closed_captions=False)


def select_additions(device, files, report, *, reviewed_items=(), allow_duplicate_indices=frozenset(),
                     failed_out=None, orig_keys=(), surviving_indices_out=None, cancelled=None):
    music = inside(device.root, MUSIC)
    folders = sorted(p.name for p in music.iterdir() if re.fullmatch(r"F\d\d", p.name, re.I) and p.is_dir()) if music.is_dir() else []
    folders = folders or ["F00"]
    by_size = defaultdict(list)
    for track in device.library.snapshot.tracks:
        location = track.metadata.location
        if location.lower().startswith(MUSIC.lower() + "/"):
            by_size[track.size_bytes].append((track.track_id, location))
    seen = {}
    additions, track_ids, kept_indices = [], [], []
    skipped = 0
    for idx, file in enumerate(files, 1):
        check(cancelled)
        song = reviewed_items[idx - 1] if idx - 1 < len(reviewed_items) else None
        orig_key = orig_keys[idx - 1] if idx - 1 < len(orig_keys) else file
        allow_dup = (idx - 1) in allow_duplicate_indices
        fallback_name = Path(file).name
        label = song.display_name if song else fallback_name
        report(counted(tr("检查媒体 {idx}/{n} · {label}", idx=idx, n=len(files), label=label), idx, len(files)))
        try:
            source = Path(file).resolve(strict=True)
            if source.suffix.lower() not in FORMATS or not source.is_file():
                raise ValueError(tr("请选择受支持的音频（MP3/M4A/M4B/WAV）或已转码的 iPod 视频（M4V）文件。"))
            size = source.stat().st_size
            digest = fingerprint(source)
            # Read each matching-size device file at most once, even in large batches.
            for existing_id, rel in by_size.pop(size, ()):
                candidate = inside(device.root, rel)
                if candidate.is_file():
                    seen.setdefault(fingerprint(candidate), existing_id)
            if digest in seen and not allow_dup:
                skipped += 1
                track_ids.append(seen[digest])
                kept_indices.append(idx - 1)
                continue
            folder = folders[(len(device.library.snapshot.tracks) + len(additions)) % len(folders)]
            dest = f"{MUSIC}/{folder}/CD{uuid4().hex[:12].upper()}{source.suffix.lower()}"
            if inside(device.root, dest).exists():
                raise ValueError(tr("文件名冲突，请重试。"))
            if source.suffix.lower() == ".m4v":
                if not device.supports_video:
                    raise ValueError(tr("当前连接的 iPod 机型不支持播放视频。"))
                track, has_audio, vmeta = video_track(source, -1 - len(additions), dest, size, song=song)
                additions.append(Addition(source, track, FileDependency(dest, size, digest), None,
                                          is_video=True, has_audio=has_audio, video_metadata=vmeta))
            else:
                if song and getattr(song, "media_kind", "music") == "podcast" and not device.supports_podcasts:
                    raise ValueError(tr("当前连接的 iPod 机型不支持播客。"))
                track, enc = audio_track(source, -1 - len(additions), dest, size, allow_alac=device.supports_alac,
                                         song=song, supports_lyrics=device.supports_lyrics)
                cur_suffix = source.suffix.lower()
                if is_audiobook(track) and enc is AudioEncoding.AAC and cur_suffix != ".m4b":
                    dest = f"{MUSIC}/{folder}/CD{uuid4().hex[:12].upper()}.m4b"
                    if inside(device.root, dest).exists():
                        raise ValueError(tr("文件名冲突，请重试。"))
                    track = replace(track, metadata=replace(track.metadata, location=dest))
                elif not is_audiobook(track) and cur_suffix == ".m4b":
                    dest = f"{MUSIC}/{folder}/CD{uuid4().hex[:12].upper()}.m4a"
                    if inside(device.root, dest).exists():
                        raise ValueError(tr("文件名冲突，请重试。"))
                    track = replace(track, metadata=replace(track.metadata, location=dest))
                additions.append(Addition(source, track, FileDependency(dest, size, digest), enc))
            seen.setdefault(digest, track.track_id)
            track_ids.append(track.track_id)
            kept_indices.append(idx - 1)
        except Exception as exc:
            reason = diagnostics.friendly_error(exc)
            if failed_out is None:
                raise ValueError(f"{fallback_name}\n{reason}") from exc
            diagnostics.log.warning("跳过校验失败的媒体「%s」：%s", label, exc)
            failed_out.append((orig_key, label, reason))
    if surviving_indices_out is not None:
        surviving_indices_out[:] = kept_indices
    return additions, skipped, track_ids


def editable_playlist(playlist):
    return playlist.kind == PlaylistKind.PLAYLIST and not playlist.system_managed and not playlist.is_phase


def validate_playlist_name(snapshot, value, playlist_id=None):
    name = (value or "").strip()
    if not name or len(name) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError(tr("请输入 1 至 128 个字符的歌单名称。"))
    if snapshot and any(p.playlist_id != playlist_id and p.name.casefold() == name.casefold() for p in snapshot.playlists):
        raise ValueError(tr("同名歌单已存在，请选择其他名称。"))
    return name


def _ordinary_playlist(snapshot, playlist_id):
    original = next((p for p in snapshot.playlists if p.playlist_id == playlist_id), None)
    if original is None or not editable_playlist(original):
        raise ValueError(tr("请选择当前曲库中的普通播放列表。"))
    return original


def _with_playlist(snapshot, edited):
    return replace(snapshot, playlists=tuple(edited if p.playlist_id == edited.playlist_id else p for p in snapshot.playlists))


def playlist_edit(snapshot, track_ids, *, playlist_id=None, name=None, remove=False, entry_ids=None):
    selected = tuple(dict.fromkeys(track_ids))
    if not set(selected) <= {t.track_id for t in snapshot.tracks}:
        raise ValueError(tr("有曲目已不在当前曲库中。请刷新后再操作。"))
    if playlist_id is None:
        entry = Playlist(-1, validate_playlist_name(snapshot, name), entries=playlist_entries(selected))
        return replace(snapshot, playlists=(*snapshot.playlists, entry))
    original = _ordinary_playlist(snapshot, playlist_id)
    if remove:
        chosen = set(entry_ids if entry_ids is not None else selected)
        retained = (e for e in original.entries if (e.entry_id if entry_ids is not None else e.track_id) not in chosen)
        entries = tuple(replace(e, position=n) for n, e in enumerate(retained))
    else:
        existing = set(original.track_ids)
        members = original.track_ids + tuple(i for i in selected if i not in existing)
        entries = playlist_entries(members, original.entries)
    if tuple(e.track_id for e in entries) == original.track_ids:
        return snapshot
    return _with_playlist(snapshot, replace(original, entries=entries))


def rename_playlist(snapshot, playlist_id, name):
    original = _ordinary_playlist(snapshot, playlist_id)
    return _with_playlist(snapshot, replace(original, name=validate_playlist_name(snapshot, name, playlist_id)))


def delete_playlist(snapshot, playlist_id):
    _ordinary_playlist(snapshot, playlist_id)
    return replace(snapshot, playlists=tuple(p for p in snapshot.playlists if p.playlist_id != playlist_id))


def move_playlist_entries(snapshot, playlist_id, entry_ids, step):
    original = _ordinary_playlist(snapshot, playlist_id)
    entries = list(original.entries)
    chosen = set(entry_ids)
    if step not in (-1, 1) or not chosen <= {e.entry_id for e in entries}:
        raise ValueError(tr("请刷新后重新选择要移动的条目。"))
    indices = range(1, len(entries)) if step == -1 else range(len(entries) - 2, -1, -1)
    for i in indices:
        j = i + step
        if entries[i].entry_id in chosen and entries[j].entry_id not in chosen:
            entries[i], entries[j] = entries[j], entries[i]
    if tuple(entries) == original.entries:
        return snapshot
    ordered = tuple(replace(e, position=i) for i, e in enumerate(entries))
    return _with_playlist(snapshot, replace(original, entries=ordered, sort_order=PlaylistSortOrder.MANUAL))


def is_music(track):
    location = track.metadata.location
    return (track.media_types in ((), (MediaType.AUDIO,)) and not track.metadata.podcast
            and not track.metadata.podcast_guid and not track.metadata.podcast_rss_url
            and not (track.ipod and (track.ipod.unknown_media_type_bits or track.ipod.movie_flag))
            and (not location or (location.replace("\\", "/").casefold().startswith(MUSIC.casefold() + "/")
                                  and Path(location).suffix.lower() in MUSIC_SUFFIXES)))


def is_podcast(track):
    return (MediaType.PODCAST in track.media_types
            or MediaType.VIDEO_PODCAST in track.media_types
            or bool(track.metadata.podcast))


def is_audiobook(track):
    return MediaType.AUDIOBOOK in track.media_types


def is_video(track):
    return is_video_track(track) or bool(track.ipod and track.ipod.movie_flag)


def is_managed_media(track):
    return is_music(track) or is_podcast(track) or is_audiobook(track) or is_video(track)


def reclassify_tracks(snapshot, track_ids, target_kind, *, now=None):
    """Switch existing non-video audio tracks between 'music', 'audiobook' and 'podcast'."""
    if target_kind not in ("music", "audiobook", "podcast"):
        raise ValueError(tr("不支持的目标内容分类。"))
    ids = set(track_ids)
    if not ids:
        return snapshot
    ts = int(time.time()) if now is None else int(now)
    edited = []
    changed = False
    for track in snapshot.tracks:
        if track.track_id not in ids:
            edited.append(track)
            continue
        if is_video(track):
            raise ValueError(tr("视频曲目不能切换为纯音频分类。"))
        is_pod = target_kind == "podcast"
        is_book = target_kind == "audiobook"
        new_types = (MediaType.PODCAST,) if is_pod else (MediaType.AUDIOBOOK,) if is_book else (MediaType.AUDIO,)
        new_meta = replace(
            track.metadata,
            podcast=is_pod,
            remember_position=is_pod or is_book,
            skip_shuffle=is_pod or is_book,
            release_date=(track.metadata.release_date or ts) if is_pod else 0,
        )
        updated = replace(track, media_types=new_types, metadata=new_meta)
        if updated != track:
            changed = True
        edited.append(updated)
    return replace(snapshot, tracks=tuple(edited)) if changed else snapshot


def without_tracks(snapshot, removed, *, music_only=True):
    allowed = {t.track_id for t in snapshot.tracks if (is_music(t) if music_only else is_managed_media(t))}
    if not removed or not removed <= allowed:
        msg = tr("只能删除当前曲库中的音乐曲目。请刷新后重新选择。") if music_only else tr("只能删除当前曲库中的音乐、播客、有声书或视频。请刷新后重新选择。")
        raise ValueError(msg)
    tracks = tuple(t for t in snapshot.tracks if t.track_id not in removed)
    playlists = []
    for playlist in snapshot.playlists:
        entries = tuple(e for e in playlist.entries if e.track_id not in removed)
        if len(entries) != len(playlist.entries):
            entries = tuple(replace(e, position=n) for n, e in enumerate(entries))
            playlist = replace(playlist, entries=entries)
        playlists.append(playlist)
    desired = replace(snapshot, tracks=tracks, playlists=tuple(playlists))
    return reconcile_genius_playlists(snapshot, desired)


def rename_device(snapshot, name):
    name = name.strip()
    if not name or len(name) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError(tr("请输入 1 至 128 个字符的设备名称，名称须在一行内。"))
    return replace(snapshot, device_name=name)


def _friendly_write_issues(issues):
    """Deduplicate and translate low-level iPodDB write validation messages into clear Chinese."""
    lines = []
    seen = set()
    for issue in issues:
        raw = (issue.message or "").strip()
        code = (getattr(issue, "code", "") or "").strip()
        if not raw or raw in seen:
            continue
        seen.add(raw)
        low = raw.lower()
        if "sort 36" in low or "library index" in low:
            msg = tr("设备原有曲库排序索引结构异常，已中止写入以保护原有数据。")
        elif "references the deleted playlist" in low:
            msg = tr("设备上有智能播放列表引用了这个歌单，请先在 iTunes 中解除引用后再删除。")
        elif code == "playlist.podcast_capability" or "podcast-aware dataset" in low:
            msg = tr("设备现有曲库缺少播客专用分区结构，无法写入播客。")
        elif "conflicting source identities" in low:
            msg = tr("播客节目与同作者的音乐专辑名称冲突，请区分名称后再试。")
        elif "podcast" in low and ("ambiguous" in low or "conflicting" in low or "must remain together" in low):
            msg = tr("设备原有播客分组结构存在异常，已中止写入以保护原有数据。")
        elif "artwork" in low and ("exhausted" in low or "unsupported" in low or "malformed" in low or "stale" in low):
            msg = tr("设备原有封面库索引存在异常或不兼容格式，已中止写入以保护原有数据。")
        elif "video metadata" in low:
            msg = tr("视频播放信息校验未通过，请重新选择视频文件后再试。")
        elif code == "library.identity_exhausted" or "identities are exhausted" in low or "no unused" in low:
            msg = tr("设备曲库编号空间已满，无法分配新编号。")
        elif "genius" in low:
            msg = tr("设备包含原厂 Genius 播放列表限制，已中止写入以保护原有数据。")
        elif "not understood" in low or "unsupported" in low:
            msg = tr("设备曲库包含暂不支持改写的扩展索引，已中止写入以保护原有数据。")
        else:
            msg = raw
        if msg not in lines:
            lines.append(msg)
        if len(lines) >= 4:
            break
    return tr("曲库未通过写入检查。\n") + ("\n".join(lines) if lines else tr("请点右下角「反馈」查看详细日志。"))


# What the engine is doing at each checkpoint of building a library, for the status bar.
WRITE_PHASE_TEXT = {
    "validation": "核对改动",
    "resources": "整理媒体与歌词信息",
    "reconciliation": "合并到原有曲库",
    "artwork": "整理封面索引",
    "serialization": "生成新曲库",
    "signing": "为新曲库签名",
    "verification": "重新读取并核对新曲库",
}
# From about here a save takes long enough to say so: about 10 s at 2,500 songs on a fast PC, 45 s at 10,000.
LARGE_LIBRARY = 2000


def _phase_reporter(report, track_count):
    """A progress callback for the engine that names each checkpoint through report, or None without one."""
    if report is None:
        return None
    note = (tr("（曲库共 {track_count:,} 首，这一步可能要几十秒）", track_count=track_count) if track_count >= LARGE_LIBRARY else "")

    def progress(phase):
        text = WRITE_PHASE_TEXT.get(str(phase))
        if text:
            report(tr("生成曲库 · {text}…{note}", text=tr(text), note=note))
    return progress


def prepared_database(device, additions, desired=None, *, removed=frozenset(), delete_playlist_id=None,
                      target=None, resources=None, lyrics_updates=(), report=None):
    before = device.library.snapshot
    if desired is None:
        desired = replace(before, tracks=before.tracks + tuple(item.track for item in additions))
    target = target or device.write_target()
    before_podcasts = tuple(t.track_id for t in before.tracks if is_podcast(t))
    desired_podcasts = tuple(t.track_id for t in desired.tracks if is_podcast(t))
    touched_podcasts = (before_podcasts != desired_podcasts
                        or any(is_podcast(a.track) for a in additions)
                        or any(is_podcast(t) for t in before.tracks if t.track_id in removed))
    normalize_podcasts = bool(touched_podcasts and device.supports_podcasts)
    if normalize_podcasts:
        non_pod_albums = {(t.album, t.album_artist or t.artist) for t in desired.tracks if not is_podcast(t)}
        for track in desired.tracks:
            if is_podcast(track) and (track.album, track.album_artist or track.artist) in non_pod_albums:
                raise ValueError(tr("播客节目「{value}」与同作者的音乐专辑同名，请区分播客节目名称后再传入。", value=track.album or tr('未命名')))
    draft = device.library.begin_draft(
        desired,
        delete_omissions=bool(removed) or delete_playlist_id is not None,
        normalize_podcasts=normalize_podcasts,
        lyrics_updates=tuple(lyrics_updates),
    )
    plan = device.library.analyze(draft, target)
    media = tuple(
        prepared_video(a.track.track_id, a.dependency, has_audio=a.has_audio)
        if a.is_video else prepared_audio(a.track.track_id, a.dependency, a.encoding, audiobook=is_audiobook(a.track))
        for a in additions
    )
    res_updates = {"media": media, "pending_playback_sidecars": False}
    existing_lyrics = tuple(resources.lyrics) if resources and resources.lyrics else ()
    added_lyrics = tuple(
        PreparedLyrics(a.track.track_id, a.track.metadata.lyrics, a.dependency)
        for a in additions if target.supports_lyrics and not a.is_video and a.track.metadata.lyrics
    )
    if existing_lyrics or added_lyrics:
        res_updates["lyrics"] = existing_lyrics + added_lyrics
    if target.sqlite_database:
        vmeta = tuple(
            PreparedVideoMetadata(a.track.track_id, a.dependency, a.video_metadata)
            for a in additions if a.is_video and a.video_metadata is not None
        )
        if vmeta:
            res_updates["video_metadata"] = vmeta
    # Appending preserves positional sidecars. Deletion remaps them in the transaction.
    result = device.library.prepare(plan, replace(resources or WriteResources(), **res_updates),
                                    progress=_phase_reporter(report, len(desired.tracks)))
    if result.prepared is None:
        diagnostics.log.warning("iPodDB 写入检查未通过：%s", "; ".join(i.message for i in result.issues))
        raise ValueError(_friendly_write_issues(result.issues))
    prepared = result.prepared
    after = prepared.snapshot
    retained = [t for t in before.tracks if t.track_id not in removed]
    prefix = after.tracks[:len(retained)]
    ids = {m.draft_id: m.output_id for m in prepared.identities if m.subject == "playlist"}
    track_ids = {m.draft_id: m.output_id for m in prepared.identities if m.subject == "track"}
    # System-managed Podcasts playlists are normalized automatically by iPodDB when podcasts change.
    skip_pod = normalize_podcasts
    expected_lists = {(ids.get(p.playlist_id, p.playlist_id), p.name, p.kind, p.parent_id, p.sort_order,
                       tuple(track_ids.get(t, t) for t in p.track_ids))
                      for p in desired.playlists if not (skip_pod and p.system_managed)}
    actual_lists = {(p.playlist_id, p.name, p.kind, p.parent_id, p.sort_order, p.track_ids)
                    for p in after.playlists if not (skip_pod and p.system_managed)}
    if (len(after.tracks) != len(desired.tracks) or len(prefix) != len(retained)
            or after.device_name != desired.device_name or actual_lists != expected_lists
            or any((a.track_id, a.metadata.location, a.ipod.db_track_id)
                   != (b.track_id, b.metadata.location, b.ipod.db_track_id)
                   for a, b in zip(retained, prefix, strict=True))
            or [t.metadata.location for t in after.tracks[len(prefix):]]
            != [a.dependency.relative_path for a in additions]
            or any((a.title, a.artist, a.album) != (b.title, b.artist, b.album)
                   for a, b in zip(desired.tracks, after.tracks, strict=True))
            or not _verify_signature(target.checksum, prepared.itunes, target.firewire_guid, target.hash72_material)):
        raise ValueError(tr("新曲库的曲目、歌单或设备校验不一致。"))
    return prepared
