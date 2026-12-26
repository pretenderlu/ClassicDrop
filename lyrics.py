"""Read, pair, clean LRC timestamps, and write iPod-compatible embedded lyrics (USLT ID3v2.3 / MP4 ©lyr)."""

import json
import os
from pathlib import Path
import re

from mutagen import MutagenError
from mutagen.aiff import AIFF
from mutagen.dsf import DSF
from mutagen.id3 import USLT
from mutagen.monkeysaudio import MonkeysAudio
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.trueaudio import TrueAudio
from mutagen.wave import WAVE
from mutagen.wavpack import WavPack
from i18n import tr

LYRICS_MODES = {
    "clean": "自动清理时间戳（默认，适配 iPod）",
    "keep": "保留原样",
    "none": "不导入歌词",
}
DEFAULT_LYRICS_MODE = "clean"
LYRICS_FILETYPES = [("歌词文件", "*.lrc *.txt"), ("所有文件", "*.*")]
MAX_LYRICS_BYTES = 512 * 1024

_GENERIC_TXT_STEMS = {
    "readme", "read me", "info", "information", "changelog", "license", "copying",
    "tracklist", "tracks", "cue", "log", "eac", "accuraterip", "checksum", "md5", "sha256",
    "说明", "必读", "简介", "目录", "曲目", "曲目单",
}

# Standard LRC metadata headers like [ti:Title], [ar:Artist], [offset:0], [by:Author].
_LRC_META_RE = re.compile(
    r"^\s*\[(?:ti|ar|al|au|by|offset|re|ve|length|id|hash|sign|qq|total|kana|language)\s*:[^\]]*\]\s*$",
    re.I,
)
# Leading or inline timestamps: [01:23.45], [01:23:45], [1:02:03.456], <01:23.45>.
_TS_TOKEN = r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:[:.](\d{1,3}))?"
_LEADING_TS_RE = re.compile(r"^\s*(?:\[" + _TS_TOKEN + r"\]\s*)+")
_SINGLE_LEADING_TS_RE = re.compile(r"\[" + _TS_TOKEN + r"\]")
_INLINE_TS_RE = re.compile(r"[\[<]\s*" + _TS_TOKEN + r"\s*[\]>]")
_HAS_TS_RE = re.compile(r"[\[<]\s*" + _TS_TOKEN + r"\s*[\]>]")


def _ts_to_ms(hours, minutes, seconds, frac):
    h = int(hours) if hours else 0
    m = int(minutes)
    s = int(seconds)
    if not frac:
        ms = 0
    elif len(frac) == 1:
        ms = int(frac) * 100
    elif len(frac) == 2:
        ms = int(frac) * 10
    else:
        ms = int(frac[:3])
    return ((h * 60 + m) * 60 + s) * 1000 + ms


def normalize_newlines(text):
    if not text:
        return ""
    return text.replace("\ufeff", "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


def decode_lyrics_bytes(raw):
    """Decode raw .lrc/.txt bytes across UTF-8, UTF-16, GB18030/GBK, Big5 and Shift-JIS."""
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return normalize_newlines(raw.decode("utf-16"))
        except UnicodeDecodeError:
            pass
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return normalize_newlines(raw.decode("utf-8-sig"))
        except UnicodeDecodeError:
            pass
    # Heuristic for BOM-less UTF-16.
    sample = raw[:256]
    if b"\x00" in sample and sample.count(b"\x00") > len(sample) // 4:
        for codec in ("utf-16-le", "utf-16-be"):
            try:
                return normalize_newlines(raw.decode(codec))
            except UnicodeDecodeError:
                continue
    for codec in ("utf-8", "gb18030", "big5", "shift_jis", "latin1"):
        try:
            return normalize_newlines(raw.decode(codec))
        except UnicodeDecodeError:
            continue
    return normalize_newlines(raw.decode("utf-8", errors="replace"))


def read_lyrics_file(path):
    """Read and decode a local .lrc or .txt lyrics file (up to 512 KB)."""
    p = Path(path).resolve(strict=True)
    size = p.stat().st_size
    if size > MAX_LYRICS_BYTES:
        raise ValueError(tr("歌词文件过大（超过 {value} KB）：{name}", value=MAX_LYRICS_BYTES // 1024, name=p.name))
    if size == 0:
        return ""
    return decode_lyrics_bytes(p.read_bytes())


def _parse_json_credit_line(line):
    """Convert NetEase Cloud Music JSON credit lines like {"t":0,"c":[{"tx":"作词: "},{"tx":"方文山"}]} to text."""
    stripped = line.strip()
    if not (stripped.startswith("{") and stripped.endswith("}") and '"tx"' in stripped):
        return None
    try:
        obj = json.loads(stripped)
    except ValueError:
        return None
    if isinstance(obj, dict) and isinstance(obj.get("c"), list):
        parts = [item.get("tx", "") for item in obj["c"] if isinstance(item, dict) and isinstance(item.get("tx"), str)]
        text = "".join(parts).strip()
        ts = obj.get("t") if isinstance(obj.get("t"), (int, float)) else None
        return ts, text
    return None


def has_timestamps(text):
    """Return True if text contains LRC/karaoke timestamps, LRC metadata headers, or JSON timed credit lines."""
    if not text:
        return False
    norm = normalize_newlines(text)
    if _HAS_TS_RE.search(norm):
        return True
    for line in norm.split("\n"):
        if _LRC_META_RE.match(line):
            return True
        if _parse_json_credit_line(line) is not None:
            return True
    return False


def clean_lyrics(text):
    """Strip LRC/karaoke timestamps and control headers while expanding multi-timestamp chorus lines cleanly.

    Preserves body credit lines (e.g. 作词/作曲), keeps bilingual lines at identical timestamps in order,
    and normalizes blank lines and whitespace for clean iPod plain-text display.
    """
    if not text:
        return ""
    norm = normalize_newlines(text)
    preamble = []  # untimed lines appearing before the first timestamped entry
    timed = []     # (ms, orig_idx, text)
    trailing = []  # untimed lines appearing after timed entries (if file is mostly untimed)
    saw_timed = False

    for idx, raw_line in enumerate(norm.split("\n")):
        if _LRC_META_RE.match(raw_line):
            continue
        parsed_json = _parse_json_credit_line(raw_line)
        if parsed_json is not None:
            ts_ms, body = parsed_json
            if body:
                if ts_ms is not None:
                    saw_timed = True
                    timed.append((int(ts_ms), idx, body))
                elif not saw_timed:
                    preamble.append(body)
                else:
                    trailing.append(body)
            continue
        match = _LEADING_TS_RE.match(raw_line)
        if match:
            saw_timed = True
            prefix = match.group(0)
            body = _INLINE_TS_RE.sub("", raw_line[match.end():]).strip()
            stamps = list(_SINGLE_LEADING_TS_RE.finditer(prefix))
            for st in stamps:
                ms = _ts_to_ms(st.group(1), st.group(2), st.group(3), st.group(4))
                timed.append((ms, idx, body))
        else:
            cleaned = _INLINE_TS_RE.sub("", raw_line).strip()
            if not saw_timed:
                preamble.append(cleaned)
            else:
                trailing.append(cleaned)

    lines = list(preamble)
    if timed:
        # Stable sort chronologically so multi-timestamp choruses land in sung order and
        # same-timestamp bilingual translations remain paired in their original order.
        timed.sort(key=lambda item: (item[0], item[1]))
        lines.extend(body for _, _, body in timed)
    lines.extend(trailing)

    # Collapse consecutive blank lines to at most one, and strip outer blank lines.
    out = []
    prev_blank = True
    for line in lines:
        if not line:
            if not prev_blank:
                out.append("")
                prev_blank = True
        else:
            out.append(line)
            prev_blank = False
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


def resolve_lyrics(raw_text, mode=DEFAULT_LYRICS_MODE):
    """Apply the selected lyrics policy ('clean', 'keep', or 'none') to raw lyrics text."""
    if mode == "none" or not raw_text:
        return ""
    norm = normalize_newlines(raw_text).strip("\n")
    if not norm.strip():
        return ""
    if mode == "clean":
        return clean_lyrics(norm)
    return norm


def _safe_filename(name):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (name or "").strip()).strip(" .")


def _sidecar_index(folder):
    """The .lrc and .txt files in folder and its Lyrics subfolder, by (stem.casefold(), extension).

    Matching by casefolded stem works the same on Windows and on case-sensitive volumes. Only names that end
    like a lyrics file are looked at more closely, so the songs in the folder cost one listing and nothing else.
    """
    dirs = [folder]
    lyrics_sub = folder / "Lyrics"
    if lyrics_sub.is_dir() and not lyrics_sub.is_symlink():
        dirs.append(lyrics_sub)

    by_key = {}
    for d in dirs:
        try:
            with os.scandir(d) as entries:
                for entry in entries:
                    if not entry.name.lower().endswith((".lrc", ".txt")):
                        continue
                    if entry.is_symlink() or not entry.is_file():
                        continue
                    path = d / entry.name
                    ext = path.suffix.lower()
                    if ext in (".lrc", ".txt"):
                        by_key.setdefault((path.stem.casefold(), ext), path)
        except OSError:
            continue
    return by_key


def find_sidecar_lyrics(audio_path, *, cue=None, index=None):
    """Locate a matching .lrc (preferred) or .txt sidecar lyrics file beside audio_path (or CUE track).

    index is a dict the caller keeps for one batch. A folder listed for one song is not listed again for the
    next, which matters when hundreds of songs share a folder.

    Returns (raw_text, filename) or ("", "").
    """
    audio_path = Path(audio_path)
    folder = cue.cue_path.parent if cue is not None else audio_path.parent
    by_key = index.get(folder) if index is not None else None
    if by_key is None:
        by_key = _sidecar_index(folder) if folder.is_dir() else {}
        if index is not None:
            index[folder] = by_key
    if not by_key:
        return "", ""

    stems = []
    if cue is not None:
        title = _safe_filename(cue.title)
        num = cue.track_number
        if title:
            stems.extend([
                f"{num:02d} - {title}",
                f"{num:02d}. {title}",
                f"{num:02d} {title}",
                f"{num} - {title}",
                title,
            ])
    else:
        stems.append(audio_path.stem)

    for ext in (".lrc", ".txt"):
        for stem in stems:
            key = stem.casefold()
            if ext == ".txt" and key in _GENERIC_TXT_STEMS:
                continue
            cand = by_key.get((key, ext))
            if cand is None:
                continue
            try:
                text = read_lyrics_file(cand)
            except (OSError, ValueError):
                continue
            if text.strip():
                return text, cand.name
    return "", ""


def _txxx_lyrics(tags):
    """TXXX frames some taggers store lyrics in; the iPod only reads USLT."""
    return [frame for frame in tags.getall("TXXX")
            if (getattr(frame, "desc", "") or "").strip().casefold() in ("lyrics", "unsyncedlyrics",
                                                                          "unsynced lyrics", "lyric")]


def _read_id3_lyrics(tags):
    if not tags:
        return ""
    for frame in tags.getall("USLT"):
        text = getattr(frame, "text", "") or ""
        if text.strip():
            return normalize_newlines(text)
    for frame in _txxx_lyrics(tags):
        text = "\n".join(str(x) for x in (frame.text or ()))
        if text.strip():
            return normalize_newlines(text)
    return ""


def read_embedded_lyrics(path):
    """Read embedded lyrics from MP3, M4A/MP4, FLAC, APE, WavPack, AIFF, DSF, TTA or WAV."""
    p = Path(path)
    suffix = p.suffix.lower()
    try:
        if suffix in (".m4a", ".mp4", ".m4b"):
            tags = MP4(p).tags
            if tags:
                vals = tags.get("©lyr") or tags.get("----:com.apple.iTunes:LYRICS") or ()
                for v in vals:
                    text = v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)
                    if text.strip():
                        return normalize_newlines(text)
            return ""
        if suffix == ".flac":
            from audio_convert import _SourceFLAC
            tags = _SourceFLAC(p).tags
            if tags:
                for key in ("lyrics", "unsyncedlyrics", "unsynced lyrics", "syncedlyrics"):
                    vals = tags.get(key)
                    if vals:
                        text = "\n".join(str(v) for v in vals)
                        if text.strip():
                            return normalize_newlines(text)
            return ""
        if suffix in (".ape", ".wv"):
            audio = (MonkeysAudio if suffix == ".ape" else WavPack)(p)
            tags = audio.tags
            if tags:
                lower_map = {k.casefold(): v for k, v in tags.items()}
                for key in ("lyrics", "unsyncedlyrics", "unsynced lyrics"):
                    val = lower_map.get(key)
                    if val is not None:
                        text = str(val)
                        if text.strip():
                            return normalize_newlines(text)
            return ""
        if suffix == ".mp3":
            return _read_id3_lyrics(MP3(p).tags)
        if suffix in (".aif", ".aiff", ".aifc"):
            return _read_id3_lyrics(AIFF(p).tags)
        if suffix == ".dsf":
            return _read_id3_lyrics(DSF(p).tags)
        if suffix == ".tta":
            return _read_id3_lyrics(TrueAudio(p).tags)
        if suffix in (".wav", ".wave"):
            return _read_id3_lyrics(WAVE(p).tags)
    except (OSError, ValueError, MutagenError):
        return ""
    return ""


def supports_embedded_lyrics(path):
    """Return True if the target iPod audio container supports native iPod embedded lyrics."""
    return Path(path).suffix.lower() in (".mp3", ".m4a", ".m4b", ".mp4")


def mp3_needs_v23_lyrics(path):
    """Return True if an MP3's lyrics are where older iPod firmware doesn't show them.

    That is a USLT frame stored in ID3v2.4 or UTF-8, or lyrics only in a TXXX frame. Rewriting them with
    `write_embedded_lyrics` fixes both.
    """
    p = Path(path)
    if p.suffix.lower() != ".mp3":
        return False
    try:
        tags = MP3(p).tags
    except (OSError, ValueError, MutagenError):
        return False
    if not tags:
        return False
    frames = tags.getall("USLT")
    if not any((getattr(f, "text", "") or "").strip() for f in frames):
        return bool(_read_id3_lyrics(tags))  # lyrics only in TXXX
    version = getattr(tags, "version", (3, 0, 0))
    return (version and version[0] >= 4) or any(getattr(f, "encoding", 1) == 3 for f in frames)


def write_embedded_lyrics(dest, text):
    """Write or clear iPod-compatible embedded lyrics on a local PC copy (`dest`).

    MP3 writes UTF-16 USLT in ID3v2.3 (required by iPod classic/video/nano firmware).
    M4A writes the standard MP4 ©lyr atom. Returns True if container supports lyrics, else False.
    """
    p = Path(dest)
    suffix = p.suffix.lower()
    cleaned = normalize_newlines(text).strip("\n") if text else ""
    if suffix in (".m4a", ".mp4", ".m4b"):
        audio = MP4(p)
        if audio.tags is None:
            audio.add_tags()
        if cleaned:
            audio["©lyr"] = [cleaned]
        else:
            audio.tags.pop("©lyr", None)
        audio.save()
        return True
    if suffix == ".mp3":
        audio = MP3(p)
        if audio.tags is None:
            audio.add_tags()
        audio.tags.delall("USLT")
        for frame in _txxx_lyrics(audio.tags):  # else they would still be read back, e.g. after clearing
            del audio.tags[frame.HashKey]
        if cleaned:
            # encoding=1 (UTF-16 with BOM) + ID3v2.3 maximizes iPod classic/video/nano compatibility.
            audio.tags.add(USLT(encoding=1, lang="eng", desc="", text=cleaned))
        audio.tags.update_to_v23()
        audio.save(v2_version=3)
        return True
    return False
