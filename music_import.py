"""Read an import batch without writing to either the source library or the iPod."""

import hashlib
import io
import re
from shutil import rmtree
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import mkdtemp
from weakref import finalize

from PIL import Image, ImageOps
from mutagen import MutagenError
from mutagen.aiff import AIFF
from mutagen.id3 import APIC, ID3, TALB, TCON, TIT2, TPE1, TRCK
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.wave import WAVE

from cue import CueSlice, parse_cue
import diagnostics
from lyrics import (DEFAULT_LYRICS_MODE, find_sidecar_lyrics, mp3_needs_v23_lyrics, normalize_newlines,
                    read_embedded_lyrics, resolve_lyrics, supports_embedded_lyrics, write_embedded_lyrics)
import system
from audio_convert import (ASK_FORMAT, GENERIC_FOLDERS, READERS, _ape_pictures, exceeds_cd_alac, is_alac_mp4, is_native_playable,
                           lossless_profile, needs_48k_alac, repaired_id3, riff_tags, source_audio, source_tags,
                           tag_text, TAG_KEYS)
from video_convert import (DEFAULT_SUBTITLE_FONT, DEFAULT_SUBTITLE_SIZE, DEFAULT_VIDEO_FRAMING,
                           VIDEO_EXTENSIONS, PreconvertedVideo, VideoFraming, extract_video_frame,
                           find_sidecar_subtitle, is_native_ipod_video, is_video_file, probe_video, require_subtitle_file,
                           video_transcode_signature)
from i18n import tr

FIELDS = ("title", "artist", "album")


def parse_track_text(text):
    """(number, total) from what a user types as a track number: "", "3" or "3/12"; None when it is neither."""
    found = re.fullmatch(r"\s*(?:(\d{1,4})\s*(?:/\s*(\d{1,4}))?)?\s*", text)
    if found is None or (found[2] and not found[1]):
        return None
    return int(found[1] or 0), int(found[2] or 0)


def track_text(number, total):
    """The way a track number is shown and written in tags: "3", "3/12", or "" for none."""
    return (f"{number}/{total}" if total else str(number)) if number else (f"0/{total}" if total else "")
# Offered in the import preview's 音乐类型 box; anything else can be typed. Written as the file's genre tag,
# which the iPod lists under 音乐 → 风格.
COMMON_GENRES = ("流行", "摇滚", "民谣", "爵士", "古典", "电子", "说唱", "节奏布鲁斯", "布鲁斯", "乡村", "金属",
                 "朋克", "独立", "雷鬼", "拉丁", "世界音乐", "新世纪", "轻音乐", "原声带", "儿童", "华语流行",
                 "粤语流行", "日本流行", "韩国流行", "戏曲", "其他")
# Offered instead in the English interface: the genre is written to the file as typed.
COMMON_GENRES_EN = ("Pop", "Rock", "Folk", "Jazz", "Classical", "Electronic", "Hip-Hop/Rap", "R&B/Soul", "Blues",
                    "Country", "Metal", "Punk", "Alternative", "Indie", "Reggae", "Latin", "World", "New Age",
                    "Easy Listening", "Soundtrack", "Children's Music", "Singer/Songwriter", "Dance", "Mandopop",
                    "Cantopop", "J-Pop", "K-Pop", "Other")
PICTURES = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
DISC = re.compile(r"(?:cd|disc|disk|碟|碟片|光盘|光盤)[\s._-]*0*(?:\d+|[ivx]+)(?:\s*[-–—].*)?", re.I)
YEAR = re.compile(r"^(?:\[(?:19|20)\d{2}\]|【(?:19|20)\d{2}】|(?:19|20)\d{2}(?=\s|[._–—-]))[\s._–—-]*")


def _stamp(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns


def picture_data(path, audio=None):
    suffix = path.suffix.lower()
    if suffix in (".m4a", ".m4b", ".m4p", ".mp4", ".m4v"):
        yield from MP4(path).get("covr", ())
    elif suffix == ".flac":
        pictures = (audio if audio is not None else source_audio(path)).pictures
        yield from (p.data for p in sorted(pictures, key=lambda p: p.type != 3))
    elif suffix in (".ape", ".wv"):
        tags = (audio if audio is not None else source_audio(path)).tags
        yield from _ape_pictures(tags)
    elif suffix in (".mp3", ".dsf", ".dff", ".wav", ".wave", ".aif", ".aiff", ".aifc", ".tta"):
        if suffix == ".mp3":
            tags = ID3(path)
        elif suffix in (".dsf", ".dff", ".tta"):
            tags = (audio if audio is not None else source_audio(path)).tags
        else:
            audio = audio if audio is not None else (WAVE if suffix in (".wav", ".wave") else AIFF)(path)
            tags = audio.tags
        if tags:
            yield from (p.data for p in sorted(tags.getall("APIC"), key=lambda p: p.type != 3))


def _open_image(data):
    image = Image.open(io.BytesIO(data))
    if image.width * image.height > 32 * 1024 * 1024:
        image.close()
        raise ValueError(tr("封面超过 3200 万像素。"))
    return image


def _to_rgb(image, background=(255, 255, 255)):
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        canvas = Image.new("RGBA", rgba.size, (*background, 255))
        return Image.alpha_composite(canvas, rgba).convert("RGB")
    return image.convert("RGB")


def thumbnail(data, side, *, background=(255, 255, 255)):
    with _open_image(data) as image:
        rgb = _to_rgb(image, background)
        rgb.thumbnail((side, side), Image.Resampling.LANCZOS)
        return rgb


def cover_size(data):
    """Return the EXIF-oriented pixel dimensions of an image without decoding all pixels."""
    with _open_image(data) as image:
        width, height = image.size
        if image.getexif().get(274) in (5, 6, 7, 8):
            return height, width
        return width, height


@dataclass(frozen=True)
class Cover:
    path: Path | None
    index: int  # -2 for an online fetched image, -1 for an external file, >=0 for embedded
    stamp: tuple
    data: bytes | None = None
    source_label: str = ""

    @property
    def label(self):
        if self.index == -2:
            return self.source_label or tr("在线封面")
        return tr("内嵌封面") if self.index >= 0 else self.path.name

    def read(self):
        if self.index == -2 and self.data is not None:
            return self.data
        if _stamp(self.path) != self.stamp:
            raise ValueError(tr("封面来源已变化，请重新选择：{name}", name=self.path.name))
        if self.index == -1:
            if self.stamp[0] > 64 * 1024 * 1024:
                raise ValueError(tr("封面文件超过 64 MB。"))
            return self.path.read_bytes()
        for index, data in enumerate(picture_data(self.path)):
            if index == self.index:
                return data
        raise ValueError(tr("无法再读取这张内嵌封面：{name}", name=self.path.name))

    @classmethod
    def from_file(cls, path):
        path = Path(path).resolve(strict=True)
        cover = cls(path, -1, _stamp(path))
        thumbnail(cover.read(), 100)
        return cover

    @classmethod
    def from_bytes(cls, data, label=None):
        label = label or tr("在线封面")
        raw = bytes(data)
        if len(raw) > 64 * 1024 * 1024:
            raise ValueError(tr("封面文件超过 64 MB。"))
        thumbnail(raw, 100)
        return cls(None, -2, (len(raw), hashlib.sha256(raw).digest()), data=raw, source_label=label)

    def for_tag(self):
        data = self.read()
        with _open_image(data) as image:
            if image.format in ("JPEG", "PNG"):
                return bytes(data), "image/jpeg" if image.format == "JPEG" else "image/png"
            output = io.BytesIO()
            _to_rgb(image).save(output, format="PNG")
            return output.getvalue(), "image/png"


def _embedded(path, audio, stamp):
    try:
        for index, data in enumerate(picture_data(path, audio)):
            try:
                thumbnail(data, 100)
                return Cover(path, index, stamp)
            except (OSError, ValueError, Image.DecompressionBombError):
                continue
    except MutagenError:
        pass
    return None


def _folder_tags(path):
    directory = path.parent
    while directory != directory.parent and (DISC.fullmatch(directory.name.strip())
                                             or directory.name.casefold() == directory.parent.name.casefold()):
        directory = directory.parent
    name = YEAR.sub("", directory.name).strip()
    artist, album = directory.parent.name, name
    parts = re.split(r"\s+[-–—]\s+|\s*—\s*|(?<=[\u3400-\u9fff])[-–](?=[\u3400-\u9fff])", name, maxsplit=1)
    artist_level = (artist.casefold() not in GENERIC_FOLDERS
                    and (directory.parent.parent.name.casefold() in GENERIC_FOLDERS or name != directory.name.strip()))
    if len(parts) == 2 and all(parts) and (not artist_level or parts[0].casefold() == artist.casefold()):
        artist, album = parts[0], YEAR.sub("", parts[1])
    elif not artist or artist.casefold() in GENERIC_FOLDERS or directory.parent == Path.home():
        artist = ""
    if not album or album.casefold() in GENERIC_FOLDERS or directory == Path.home():
        return directory, "", ""
    return directory, artist.strip(), album.strip()


def _folder_cover(folder):
    back = r"(?:^|[\W_])(?:back|rear|disc|cd)(?:$|[\W_\d])|封底"
    images = sorted((p for p in folder.iterdir() if p.suffix.lower() in PICTURES and p.is_file()
                     and not system.junk_file(p.name)
                     and not re.search(back, p.stem, re.I)),
                    key=lambda p: (p.name.casefold(), p.name))
    names = ("cover", "folder", "front", "封面", "专辑封面", "專輯封面", "albumart", "album", folder.name.casefold())
    def rank(path):
        name = path.stem.casefold()
        if name in names:
            return names.index(name)
        if re.search(r"(?:^|[\W_])(?:front|cover)(?:$|[\W_])", name) or "封面" in name or name.startswith("albumart"):
            return len(names)
        return len(names) + 1
    ranked = sorted(((rank(path), path) for path in images), key=lambda item: item[0])
    for score, path in ranked:
        if score > len(names) and len(images) != 1:
            continue
        try:
            return Cover.from_file(path)
        except (OSError, ValueError, Image.DecompressionBombError):
            continue
    return None


class DownloadedSource:
    """Own one temporary download until the last preview/queue reader lets it go."""

    def __init__(self, root):
        root.mkdir(parents=True, exist_ok=True)
        self.path = Path(mkdtemp(dir=root, prefix="episode-"))
        self._cleanup = finalize(self, rmtree, self.path, ignore_errors=True)

    def cleanup(self):
        self._cleanup()


@dataclass(frozen=True)
class ImportSong:
    path: Path
    stamp: tuple
    title: str
    artist: str
    album: str
    cover: Cover | None
    mode: str
    choices: tuple
    original_text: tuple
    original_cover: Cover | None
    cue: CueSlice | None = None
    media_kind: str = "music"
    show: str = ""
    season_number: int = 0
    episode_number: int = 0
    release_date: int = 0
    podcast_rss_url: str = ""
    podcast_guid: str = ""
    description: str = ""
    subtitle: Path | None = None
    subtitle_font: str = DEFAULT_SUBTITLE_FONT
    subtitle_size: str = DEFAULT_SUBTITLE_SIZE
    video_framing: VideoFraming = DEFAULT_VIDEO_FRAMING
    preconverted: PreconvertedVideo | None = None
    video_info: object = None
    lyrics: str = ""
    original_lyrics: str = ""
    lyrics_source: str = ""
    lyrics_edited: bool = False
    genre: str = ""
    original_genre: str = ""
    track_number: int = 0
    total_tracks: int = 0
    original_track: tuple = (0, 0)
    copy_requires_alac: bool = False
    source_channels: int = 0
    preserve_channels: bool = False
    # Downloaded media is temporary; every preview/queue reference keeps its source alive.
    source_cache: DownloadedSource | None = field(default=None, repr=False, compare=False)

    @property
    def track_changed(self):
        return not self.is_video and (self.track_number, self.total_tracks) != tuple(self.original_track)

    @property
    def is_video(self):
        return self.media_kind in ("movie", "music_video", "tv_show", "video_podcast") or is_video_file(self.path)

    @property
    def is_podcast(self):
        return self.media_kind in ("podcast", "video_podcast")

    @property
    def is_audiobook(self):
        return self.media_kind == "audiobook"

    def valid_preconverted(self, video_profile):
        """Return the preconverted M4V only when it still matches the source, profile, framing and subtitle."""
        pre = self.preconverted
        if not self.is_video or pre is None or video_profile is None:
            return None
        if not pre.path.is_file():
            return None
        expected = video_transcode_signature(
            self.path, video_profile, framing=self.video_framing,
            subtitle_path=self.subtitle, subtitle_font=self.subtitle_font,
            subtitle_size=self.subtitle_size,
        )
        return pre if pre.signature == expected else None

    @property
    def key(self):
        return self.cue.key if self.cue is not None else self.path

    @property
    def display_name(self):
        return tr("{name} · 第 {track_number} 轨", name=self.cue.cue_path.name, track_number=self.cue.track_number) if self.cue is not None else self.path.name

    @property
    def text_changes(self):
        return {key: getattr(self, key) for key, old in zip(FIELDS, self.original_text)
                if getattr(self, key) != old}

    def effective_lyrics(self, lyrics_mode=DEFAULT_LYRICS_MODE):
        if self.is_video:
            return ""
        if self.lyrics_edited:
            return normalize_newlines(self.lyrics).strip("\n")
        return resolve_lyrics(self.lyrics, lyrics_mode)

    def lyrics_need_write(self, lyrics_mode=DEFAULT_LYRICS_MODE, supports_lyrics=True):
        if not supports_lyrics or self.is_video or not supports_embedded_lyrics(self.path):
            return False
        target = self.effective_lyrics(lyrics_mode)
        orig = normalize_newlines(self.original_lyrics).strip("\n")
        if target != orig:
            return True
        return bool(target) and mp3_needs_v23_lyrics(self.path)

    @property
    def genre_changed(self):
        return not self.is_video and self.genre.strip() != self.original_genre

    def needs_copy_for(self, lyrics_mode=DEFAULT_LYRICS_MODE, supports_lyrics=True):
        return (self.cue is not None or bool(self.text_changes) or self.genre_changed or self.track_changed
                or self.cover != self.original_cover
                or self.lyrics_need_write(lyrics_mode, supports_lyrics))

    @property
    def needs_copy(self):
        return self.needs_copy_for()

    def check_source(self):
        if _stamp(self.path) != self.stamp:
            raise ValueError(tr("预览后歌曲已变化，请重新添加：{name}", name=self.path.name))
        if self.cue is not None and _stamp(self.cue.cue_path) != self.cue.cue_stamp:
            raise ValueError(tr("预览后 CUE 文件已变化，请重新添加：{name}", name=self.cue.cue_path.name))
        if self.subtitle is not None:
            require_subtitle_file(self.subtitle)

    def write_tags(self, dest, converted, *, lyrics_mode=DEFAULT_LYRICS_MODE, supports_lyrics=True):
        """Only called for a prepared PC copy, never an original."""
        changes = dict(zip(FIELDS, (self.title, self.artist, self.album))) if converted else self.text_changes
        if not self.is_video and (self.genre_changed or (converted and self.genre.strip())):
            changes = {**changes, "genre": self.genre.strip()}
        if self.track_changed:
            changes = {**changes, "tracknumber": (self.track_number, self.total_tracks)}
        change_cover = self.cover != self.original_cover or (converted and self.cover is not None)
        cover_data, mime = self.cover.for_tag() if change_cover and self.cover else (None, "")
        write_lyrics = (supports_lyrics and not self.is_video and supports_embedded_lyrics(dest)
                        and (converted or self.lyrics_need_write(lyrics_mode, supports_lyrics)
                             # saving this MP3 copy below moves its tag to ID3v2.4, where the iPod skips the lyrics
                             or (dest.suffix.lower() == ".mp3" and bool(self.effective_lyrics(lyrics_mode)))))
        final_lyrics = self.effective_lyrics(lyrics_mode) if write_lyrics else None
        if dest.suffix.lower() in (".m4a", ".m4b"):
            audio = MP4(dest)
            if audio.tags is None:
                audio.add_tags()
            keys = {"title": "©nam", "artist": "©ART", "album": "©alb", "genre": "©gen", "tracknumber": "trkn"}
            dirty = False
            for key, value in changes.items():
                atom = keys[key]
                if key == "tracknumber":
                    value = value if any(value) else ""
                if (audio.get(atom) or [""])[0] == value:
                    continue
                if value:
                    audio[atom] = [value]
                else:
                    audio.tags.pop(atom, None)
                dirty = True
            if change_cover and (audio.get("covr") or [None])[0] != cover_data:
                if cover_data is None:
                    audio.tags.pop("covr", None)
                else:
                    fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
                    audio["covr"] = [MP4Cover(cover_data, imageformat=fmt)]
                dirty = True
            if write_lyrics and (audio.get("©lyr") or [""])[0] != (final_lyrics or ""):
                if final_lyrics:
                    audio["©lyr"] = [final_lyrics]
                else:
                    audio.tags.pop("©lyr", None)
                dirty = True
            if dirty:
                audio.save()
        else:
            audio = (WAVE if dest.suffix.lower() == ".wav" else MP3)(dest)
            if audio.tags is None:
                audio.add_tags()
            for key, text in repaired_id3(audio.tags).items():  # the rest of an old GBK tag, e.g. album artist
                frame = audio.tags[TAG_KEYS[key]]
                frame.encoding, frame.text = 3, text
            for key, value in changes.items():
                frame = {"title": TIT2, "artist": TPE1, "album": TALB, "genre": TCON, "tracknumber": TRCK}[key]
                if key == "tracknumber":
                    value = track_text(*value)
                audio.tags.delall(frame.__name__)
                if value:
                    audio.tags.add(frame(encoding=3, text=[value]))
            if change_cover:
                audio.tags.delall("APIC")
                if cover_data:
                    audio.tags.add(APIC(encoding=3, mime=mime, type=3, desc="Front cover", data=cover_data))
            if write_lyrics and dest.suffix.lower() == ".mp3":
                audio.save()
                write_embedded_lyrics(dest, final_lyrics)
            else:
                audio.save()
            if dest.suffix.lower() == ".wav" and changes:
                riff_tags(dest, {key: track_text(*value) if key == "tracknumber" else value
                                 for key, value in changes.items()})


def _find_cover(path, embedded, album_folder, folder_covers):
    cover = embedded
    directory = path.parent
    while cover is None:
        if directory not in folder_covers:
            try:
                folder_covers[directory] = _folder_cover(directory)
            except PermissionError:
                folder_covers[directory] = None
        cover = folder_covers[directory]
        if directory == album_folder:
            break
        directory = directory.parent
    return cover


def _song_choices(path, audio, *, for_cue=False):
    suffix = path.suffix.lower()
    alac_m4a = is_alac_mp4(path, audio)
    cd_option = ("alac-cd",) if exceeds_cd_alac(audio) else ()
    if needs_48k_alac(audio):
        return ("alac-48", "alac-cd")
    if for_cue:
        if suffix in ASK_FORMAT or alac_m4a:
            exact = lossless_profile(path, audio, allow_alac_m4a=alac_m4a)
            return (("alac" if exact else "alac-fit"), *cd_option, "aac")
        return ("aac",)
    if suffix in ASK_FORMAT:
        exact = lossless_profile(path, audio)
        if exact and suffix == ".wav":
            return ("alac", *cd_option, "copy", "aac")
        return (("alac" if exact else "alac-fit"), *cd_option, "aac")
    if alac_m4a and audio.info.channels > 2:
        return ("aac", "alac-fit", *cd_option)
    if is_native_playable(suffix, audio.info):
        return ("copy", *cd_option, "aac") if alac_m4a else ("copy", "aac")
    return ("aac",)


DRM_AUDIO_MESSAGE = "不支持受 Apple DRM 保护的 .m4p 文件，请使用无 DRM 的音频文件"


def _track_numbers(tags):
    """(number, total) as the iPod library would get them from the file's tags."""
    found = parse_track_text(tag_text(tags, "tracknumber")) or (0, 0)
    if found[0] and not found[1]:
        total = tag_text(tags, "tracktotal") or tag_text(tags, "totaltracks")
        if total.isdecimal() and len(total) <= 4:
            found = (found[0], int(total))
    return found


def _read_song(path, folder_covers, *, default_kind="music", folder_lyrics=None):
    stamp = _stamp(path)
    audio = source_audio(path)
    if (getattr(audio.info, "codec", "") or "").lower().startswith("drm"):
        raise ValueError(tr(DRM_AUDIO_MESSAGE))
    tags = source_tags(audio)
    # original_* hold the text as stored, so fields decoded from a GBK tag count as changed and the copy gets UTF-8.
    stored = source_tags(audio, repair=False)
    shown = tuple(tag_text(tags, k) for k in FIELDS)
    original = tuple(tag_text(stored, k) for k in FIELDS)
    folder, artist, album = _folder_tags(path)
    embedded = _embedded(path, audio, stamp)
    cover = _find_cover(path, embedded, folder, folder_covers)
    choices = _song_choices(path, audio)
    if path.suffix.lower() == ".m4b":
        kind = "audiobook"
    elif default_kind in ("podcast", "audiobook"):
        kind = default_kind
    else:
        kind = "music"
    release_date = int(path.stat().st_mtime) if kind == "podcast" else 0
    emb_lyrics = read_embedded_lyrics(path)
    sidecar_lyrics, sidecar_name = find_sidecar_lyrics(path, index=folder_lyrics)
    if sidecar_lyrics:
        lyr_text, lyr_src = sidecar_lyrics, sidecar_name
    elif emb_lyrics:
        lyr_text, lyr_src = emb_lyrics, tr("内嵌歌词")
    else:
        lyr_text, lyr_src = "", ""
    genre = tag_text(tags, "genre")
    number = _track_numbers(tags)
    return ImportSong(path, stamp, shown[0] or path.stem, shown[1] or tag_text(tags, "albumartist") or artist,
                      shown[2] or album, cover, choices[0], choices, original, embedded,
                      media_kind=kind, release_date=release_date,
                      lyrics=lyr_text, original_lyrics=emb_lyrics, lyrics_source=lyr_src,
                      genre=genre, original_genre=tag_text(stored, "genre"),
                      track_number=number[0], total_tracks=number[1], original_track=number,
                      copy_requires_alac=is_alac_mp4(path, audio), source_channels=audio.info.channels)


def _read_video(path, folder_covers, *, default_kind="movie", video_profile=None):
    stamp = _stamp(path)
    info = probe_video(path)
    folder, folder_artist, folder_album = _folder_tags(path)
    embedded = None
    if path.suffix.lower() in (".mp4", ".m4v"):
        try:
            embedded = _embedded(path, MP4(path), stamp)
        except Exception:
            embedded = None
    cover = _find_cover(path, embedded, folder, folder_covers)
    if cover is None:
        try:
            cover = Cover.from_bytes(extract_video_frame(path, info.duration), tr("视频截帧"))
        except Exception:
            cover = None
    subtitle = find_sidecar_subtitle(path)
    native = is_native_ipod_video(path, info, video_profile) and subtitle is None
    choices = ("video-copy", "video-fit") if native else ("video-fit",)
    kind = "tv_show" if info.show else "movie"
    title = info.title or path.stem
    artist = info.artist or folder_artist
    album = info.album or info.show or folder_album
    original = (info.title, info.artist, info.album)
    return ImportSong(
        path, stamp, title, artist, album, cover, choices[0], choices, original, embedded,
        media_kind=kind, show=info.show, season_number=info.season_number, episode_number=info.episode_number,
        release_date=int(path.stat().st_mtime) if kind == "video_podcast" else 0,
        description=info.description, subtitle=subtitle, video_info=info,
    )


def _read_cue(cue_path, known, folder_covers, *, default_kind="music", folder_lyrics=None):
    slices = parse_cue(cue_path, READERS)
    audio_cache = {}
    songs = []
    consumed = set()
    for item in slices:
        audio_path = item.audio_path
        if audio_path not in audio_cache:
            stamp = _stamp(audio_path)
            audio = source_audio(audio_path)
            info = audio.info
            if info.sample_rate <= 0 or info.channels <= 0 or info.length <= 0:
                raise ValueError(tr("无法读取整轨音频参数：{name}", name=audio_path.name))
            tags = source_tags(audio)
            folder, folder_artist, folder_album = _folder_tags(audio_path)
            embedded = _embedded(audio_path, audio, stamp)
            cover = _find_cover(audio_path, embedded, folder, folder_covers)
            choices = _song_choices(audio_path, audio, for_cue=True)
            audio_cache[audio_path] = (stamp, info, tags, folder_artist, folder_album, embedded, cover, choices)
        stamp, info, tags, folder_artist, folder_album, embedded, cover, choices = audio_cache[audio_path]
        if item.start_seconds >= info.length or (item.end_frames is not None and item.end_frames / 75.0 > info.length + 0.5):
            raise ValueError(tr("第 {track_number} 轨的时间点超过整轨音频长度。", track_number=item.track_number))
        previous = known.get(item.key)
        if (previous and previous.path == audio_path and previous.stamp == stamp
                and previous.cue is not None and previous.cue.cue_stamp == item.cue_stamp):
            songs.append(previous)
        else:
            original = (item.title, item.artist, item.album)
            title = item.title or f"{audio_path.stem} - {item.track_number:02d}"
            artist = item.artist or tag_text(tags, "artist") or tag_text(tags, "albumartist") or folder_artist
            album = item.album or tag_text(tags, "album") or folder_album
            sidecar_lyrics, sidecar_name = find_sidecar_lyrics(audio_path, cue=item, index=folder_lyrics)
            cue_kind = default_kind if default_kind in ("podcast", "audiobook") else "music"
            cue_release = int(audio_path.stat().st_mtime) if cue_kind == "podcast" else 0
            genre = item.genre or tag_text(tags, "genre")
            songs.append(ImportSong(audio_path, stamp, title, artist, album, cover, choices[0], choices,
                                    original, embedded, cue=item, media_kind=cue_kind, release_date=cue_release,
                                    lyrics=sidecar_lyrics, original_lyrics="", lyrics_source=sidecar_name,
                                    genre=genre, original_genre=genre, track_number=item.track_number,
                                    total_tracks=item.total_tracks,
                                    original_track=(item.track_number, item.total_tracks),
                                    source_channels=info.channels))
        consumed.add(audio_path)
    return songs, consumed


def scan_inputs(inputs, known, report, cancelled, *, default_kind="music", video_profile=None, allow_video=True):
    songs, errors, seen, folder_covers = [], [], set(), {}
    folder_lyrics = {}  # one listing of sidecar lyrics per folder, shared by every song in it
    natural = lambda s: [int(v) if v.isdecimal() else v.casefold() for v in re.split(r"(\d+)", s)]

    def read_cue(cue_path):
        try:
            cue_path = cue_path.resolve(strict=True)
            if cue_path in seen:
                return
            seen.add(cue_path)
            report(tr("正在解析 CUE · {name}", name=cue_path.name))
            expanded, consumed = _read_cue(cue_path, known, folder_covers, default_kind=default_kind,
                                           folder_lyrics=folder_lyrics)
            songs.extend(expanded)
            seen.update(consumed)
        except (OSError, ValueError, MutagenError, Image.DecompressionBombError) as exc:
            errors.append(tr("{cue_path}　{value}", cue_path=cue_path, value=diagnostics.friendly_error(exc)))

    def read(path):
        try:
            path = path.resolve(strict=True)
            if path in seen:
                return
            seen.add(path)
            if len(seen) == 1 or len(seen) % 10 == 0:
                report(tr("正在读取第 {n} 项 · {name}", n=len(seen), name=path.name))
            previous = known.get(path)
            if is_video_file(path):
                if not allow_video:
                    errors.append(tr("{path}　当前机型不支持视频，已跳过。", path=path))
                    return
                songs.append(previous if previous and previous.stamp == _stamp(path)
                             else _read_video(path, folder_covers, default_kind=default_kind, video_profile=video_profile))
            else:
                songs.append(previous if previous and previous.stamp == _stamp(path)
                             else _read_song(path, folder_covers, default_kind=default_kind,
                                             folder_lyrics=folder_lyrics))
        except (OSError, ValueError, MutagenError, Image.DecompressionBombError) as exc:
            errors.append(tr("{path}　{value}", path=path, value=diagnostics.friendly_error(exc)))

    def walk_error(exc):
        errors.append(diagnostics.friendly_error(exc))

    items = [Path(p) for p in inputs]
    # Parse any directly dropped .cue files first so their paired image audio files are not duplicated.
    for path in items:
        if cancelled():
            return songs, errors
        if not path.is_dir() and path.suffix.lower() == ".cue":
            read_cue(path)

    for path in items:
        if cancelled():
            break
        if path.is_dir():
            for directory, subdirs, files in path.walk(on_error=walk_error):
                if cancelled():
                    return songs, errors
                subdirs[:] = sorted((d for d in subdirs if d.casefold() != "ipod_control"
                                     and d not in system.JUNK_DIRS
                                     and not (directory / d).is_junction()), key=str.casefold)
                ordered = sorted(files, key=natural)
                for name in ordered:
                    if cancelled():
                        return songs, errors
                    if system.junk_file(name):
                        continue
                    file = directory / name
                    if file.suffix.lower() == ".cue" and file.is_file():
                        read_cue(file)
                for name in ordered:
                    if cancelled():
                        return songs, errors
                    if system.junk_file(name):
                        continue
                    file = directory / name
                    if (file.suffix.lower() in READERS or file.suffix.lower() in VIDEO_EXTENSIONS) and file.is_file():
                        read(file)
                    elif file.suffix.lower() == ".m4p" and file.is_file():
                        errors.append(f"{file}　{tr(DRM_AUDIO_MESSAGE)}")
        elif path.suffix.lower() == ".cue":
            continue
        elif path.suffix.lower() in READERS or path.suffix.lower() in VIDEO_EXTENSIONS:
            read(path)
        elif path.suffix.lower() == ".m4p":
            errors.append(f"{path}　{tr(DRM_AUDIO_MESSAGE)}")
        else:
            errors.append(tr("{path}　不支持的文件格式", path=path))
    return songs, errors
