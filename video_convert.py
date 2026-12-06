"""Probe, frame-capture and transcode local videos to stock-firmware-compatible iPod M4V files."""

from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from imageio_ffmpeg import get_ffmpeg_exe
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image, ImageDraw, ImageFont

import diagnostics
import system

VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".flv", ".wmv", ".ts", ".m2ts"}
SUBTITLE_EXTENSIONS = {".srt"}
IPOD_LOW_COMPLEXITY_UUID = bytes.fromhex("6b6840f25f244fc5ba39a51bcf0323f3")

VIDEO_KINDS = {
    "movie": "电影",
    "music_video": "音乐视频",
    "tv_show": "电视节目",
    "video_podcast": "视频播客",
}
VIDEO_STIK = {
    "movie": 9,
    "music_video": 6,
    "tv_show": 10,
    "video_podcast": 2,
}
VIDEO_MODE_LABELS = {
    "video-fit": "iPod 视频（M4V）",
    "video-copy": "保留原视频（M4V）",
}

SUBTITLE_SIZES = {
    "small": ("小", 0.056),
    "medium": ("中（默认）", 0.068),
    "large": ("大", 0.082),
    "xlarge": ("特大", 0.096),
}
DEFAULT_SUBTITLE_SIZE = "medium"
DEFAULT_SUBTITLE_FONT = "auto"

_WINDOWS_FONTS = (
    ("msyhbd", "微软雅黑（粗体）", r"C:\Windows\Fonts\msyhbd.ttc"),
    ("msyh", "微软雅黑（常规）", r"C:\Windows\Fonts\msyh.ttc"),
    ("simhei", "黑体", r"C:\Windows\Fonts\simhei.ttf"),
    ("dengb", "等线（粗体）", r"C:\Windows\Fonts\Dengb.ttf"),
    ("simkai", "楷体", r"C:\Windows\Fonts\simkai.ttf"),
    ("simsun", "宋体", r"C:\Windows\Fonts\simsun.ttc"),
    ("simfang", "仿宋", r"C:\Windows\Fonts\simfang.ttf"),
)
_MAC_FONTS = (
    ("pingfang", "苹方", "/System/Library/Fonts/PingFang.ttc"),
    ("heiti", "黑体-简", "/System/Library/Fonts/STHeiti Medium.ttc"),
    ("hiragino", "冬青黑体", "/System/Library/Fonts/Hiragino Sans GB.ttc"),
    ("songti", "宋体-简", "/System/Library/Fonts/Supplemental/Songti.ttc"),
    ("kaiti", "楷体-简", "/System/Library/Fonts/Supplemental/Kaiti.ttc"),
)
_LINUX_FONTS = (
    ("notocjk", "思源黑体", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    ("dejavu", "DejaVu Sans", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
)


def available_subtitle_fonts():
    """Return ordered list of (key, label) for installed system fonts suitable for iPod subtitles."""
    table = _WINDOWS_FONTS if system.WINDOWS else (_MAC_FONTS if system.MAC else _LINUX_FONTS)
    found = [("auto", "系统默认")]
    for key, label, path in table:
        if Path(path).is_file():
            found.append((key, label))
    return found


def resolve_subtitle_font_path(font_spec=DEFAULT_SUBTITLE_FONT):
    """Resolve a preset key or custom font file path to a readable font file path, or None."""
    spec = (font_spec or DEFAULT_SUBTITLE_FONT).strip()
    if spec and spec != "auto":
        p = Path(spec)
        if p.is_file():
            return str(p)
        for table in (_WINDOWS_FONTS, _MAC_FONTS, _LINUX_FONTS):
            for key, _, path in table:
                if key == spec and Path(path).is_file():
                    return path
    table = _WINDOWS_FONTS if system.WINDOWS else (_MAC_FONTS if system.MAC else _LINUX_FONTS)
    for _, _, path in table:
        if Path(path).is_file():
            return path
    return None


def subtitle_font_label(font_spec=DEFAULT_SUBTITLE_FONT):
    spec = (font_spec or DEFAULT_SUBTITLE_FONT).strip()
    if not spec or spec == "auto":
        return "系统默认"
    for key, label in available_subtitle_fonts():
        if key == spec:
            return label
    p = Path(spec)
    return p.stem if p.suffix else spec


@dataclass(frozen=True)
class VideoProfile:
    screen_width: int
    screen_height: int
    max_bitrate_kbps: int
    h264_level: str
    supports_subtitles: bool = True
    max_width: int = 0
    max_height: int = 0

    def __post_init__(self):
        if not self.max_width:
            object.__setattr__(self, "max_width", self.screen_width)
        if not self.max_height:
            object.__setattr__(self, "max_height", self.screen_height)

    @property
    def label(self):
        return f"{self.screen_width}×{self.screen_height} · H.264 Baseline L{self.h264_level}"

    @classmethod
    def from_capabilities(cls, video_cap, display_cap=None):
        if not video_cap or not getattr(video_cap, "supported", False):
            return None
        max_w = int(video_cap.max_width)
        max_h = int(video_cap.max_height)
        if display_cap and getattr(display_cap, "width", 0) and getattr(display_cap, "height", 0):
            # Landscape playback dimensions on the device's physical screen (e.g. 320x240, 376x240, 432x240).
            scr_w = min(max_w, max(int(display_cap.width), int(display_cap.height)))
            scr_h = min(max_h, min(int(display_cap.width), int(display_cap.height)))
        else:
            scr_w, scr_h = min(max_w, 320), min(max_h, 240)
        scr_w = max(16, (scr_w // 2) * 2)
        scr_h = max(16, (scr_h // 2) * 2)
        return cls(
            screen_width=scr_w,
            screen_height=scr_h,
            max_bitrate_kbps=int(video_cap.max_bitrate_kbps),
            h264_level=str(video_cap.h264_level or "3.0"),
            supports_subtitles=True,
            max_width=max_w,
            max_height=max_h,
        )


CLASSIC_VIDEO = VideoProfile(320, 240, 1500, "3.0", True, max_width=640, max_height=480)
VIDEO_5G = VideoProfile(320, 240, 768, "1.3", True, max_width=320, max_height=240)


@dataclass(frozen=True)
class VideoInfo:
    duration: float
    width: int
    height: int
    fps: float
    video_codec: str
    video_profile: str
    pix_fmt: str
    video_bitrate_kbps: int
    has_audio: bool
    audio_codec: str = ""
    audio_profile: str = ""
    sample_rate: int = 0
    channels: int = 0
    audio_bitrate_kbps: int = 0
    overall_bitrate_kbps: int = 0
    has_ipod_uuid: bool = False
    subtitle_track_id: int = 0
    subtitle_track_index: int = -1
    subtitle_language: str = ""
    title: str = ""
    artist: str = ""
    album: str = ""
    show: str = ""
    season_number: int = 0
    episode_number: int = 0
    date: str = ""
    description: str = ""


def is_video_file(path):
    return Path(path).suffix.lower() in VIDEO_EXTENSIONS


def pack_iso639_2(code="chi"):
    text = re.sub(r"[^a-z]", "", (code or "und").lower())
    if len(text) != 3:
        text = "und"
    return ((ord(text[0]) - 96) << 10) | ((ord(text[1]) - 96) << 5) | (ord(text[2]) - 96)


def _has_ipod_uuid(path):
    """Scan container metadata atoms (head + tail of MP4/M4V) for Apple's low-complexity H.264 UUID."""
    path = Path(path)
    if path.suffix.lower() not in (".mp4", ".m4v"):
        return False
    size = path.stat().st_size
    chunk = 2 * 1024 * 1024
    with path.open("rb") as stream:
        head = stream.read(min(size, chunk))
        if IPOD_LOW_COMPLEXITY_UUID in head:
            return True
        if size > chunk:
            stream.seek(max(0, size - chunk))
            if IPOD_LOW_COMPLEXITY_UUID in stream.read(chunk):
                return True
    return False


def _parse_duration(stderr):
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
    if not match:
        return 0.0
    return int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])


def _parse_channels(line):
    low = line.lower()
    if "mono" in low:
        return 1
    if "stereo" in low:
        return 2
    match = re.search(r",\s*(\d+)\s*channels\b", low)
    if match:
        return int(match[1])
    if any(tag in low for tag in ("5.1", "6 channels")):
        return 6
    if any(tag in low for tag in ("7.1", "8 channels")):
        return 8
    return 2


def probe_video(path):
    """Inspect a local video file with bundled FFmpeg (no ffprobe binary required)."""
    path = Path(path).resolve(strict=True)
    try:
        proc = subprocess.run(
            [get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-i", str(path)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=30, **system.NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"读取视频信息超时：{path.name}") from exc
    stderr = proc.stderr.decode("utf-8", "replace")
    duration = _parse_duration(stderr)
    overall_match = re.search(r"Duration:.*?bitrate:\s*(\d+)\s*kb/s", stderr)
    overall_kbps = int(overall_match[1]) if overall_match else 0

    v_codec = v_profile = pix_fmt = ""
    width = height = v_kbps = 0
    fps = 0.0
    has_audio = False
    a_codec = a_profile = ""
    sample_rate = channels = a_kbps = 0
    sub_id = 0
    sub_idx = -1
    sub_lang = ""
    meta = {}
    in_global_meta = False

    for raw_line in stderr.splitlines():
        line = raw_line.strip()
        if line.startswith("Metadata:") and not v_codec and not has_audio:
            in_global_meta = True
            continue
        if in_global_meta:
            if line.startswith("Duration:") or line.startswith("Stream #") or line.startswith("Chapter #"):
                in_global_meta = False
            elif ":" in line:
                k, v = line.split(":", 1)
                meta.setdefault(k.strip().lower(), v.strip())
                continue
        stream_match = re.match(r"Stream #0:(\d+)(?:\[0x([0-9a-fA-F]+)\])?(?:\(([^)]+)\))?.*?:\s*(Video|Audio|Subtitle):\s*(.*)", line)
        if not stream_match:
            continue
        idx = int(stream_match[1])
        tid = int(stream_match[2], 16) if stream_match[2] else idx + 1
        lang = (stream_match[3] or "").strip()
        kind = stream_match[4]
        desc = stream_match[5]

        if kind == "Video" and not v_codec:
            # Skip attached JPEG/PNG cover streams inside MP4/MKV.
            if "attached pic" in desc.lower() or desc.lower().startswith(("mjpeg", "png", "bmp", "webp")):
                continue
            codec_m = re.match(r"([a-zA-Z0-9_]+)(?:\s*\(([^)]+)\))?", desc)
            v_codec = codec_m[1].lower() if codec_m else ""
            v_profile = (codec_m[2] or "").strip() if codec_m else ""
            pix_m = re.search(r",\s*(yuv[a-z0-9_]+|rgb[a-z0-9_]+|gbr[a-z0-9_]+)", desc)
            pix_fmt = pix_m[1].lower() if pix_m else ""
            dim_m = re.search(r",\s*(\d{2,5})x(\d{2,5})\b", desc)
            if dim_m:
                width, height = int(dim_m[1]), int(dim_m[2])
            fps_m = re.search(r",\s*(\d+(?:\.\d+)?)\s*(?:fps|tbr)\b", desc)
            fps = float(fps_m[1]) if fps_m else 0.0
            br_m = re.search(r",\s*(\d+)\s*kb/s", desc)
            v_kbps = int(br_m[1]) if br_m else 0
        elif kind == "Audio" and not has_audio:
            has_audio = True
            codec_m = re.match(r"([a-zA-Z0-9_]+)(?:\s*\(([^)]+)\))?", desc)
            a_codec = codec_m[1].lower() if codec_m else ""
            a_profile = (codec_m[2] or "").strip() if codec_m else ""
            sr_m = re.search(r",\s*(\d+)\s*Hz\b", desc)
            sample_rate = int(sr_m[1]) if sr_m else 0
            channels = _parse_channels(desc)
            br_m = re.search(r",\s*(\d+)\s*kb/s", desc)
            a_kbps = int(br_m[1]) if br_m else 0
        elif kind == "Subtitle" and sub_idx < 0:
            if "mov_text" in desc.lower() or "tx3g" in desc.lower():
                sub_id = tid
                sub_idx = idx
                sub_lang = lang or "und"

    if not v_codec or width <= 0 or height <= 0 or duration <= 0:
        raise ValueError(f"无法读取视频画面或时长：{path.name}")

    title = meta.get("title", "")
    artist = meta.get("artist", "")
    album = meta.get("album", "")
    show = meta.get("show", "")
    season = 0
    episode = 0
    date = meta.get("date", "") or meta.get("creation_time", "")
    description = meta.get("description", "") or meta.get("synopsis", "") or meta.get("comment", "")

    if path.suffix.lower() in (".mp4", ".m4v"):
        try:
            mp4 = MP4(path)
            tags = mp4.tags or {}
            text_of = lambda key: str((tags.get(key) or [""])[0]).strip()
            title = text_of("©nam") or title
            artist = text_of("©ART") or artist
            album = text_of("©alb") or album
            show = text_of("tvsh") or show
            date = text_of("©day") or date
            description = text_of("desc") or text_of("ldes") or description
            if tags.get("tvsn"):
                season = int(tags["tvsn"][0])
            if tags.get("tves"):
                episode = int(tags["tves"][0])
        except Exception:
            pass

    return VideoInfo(
        duration=duration,
        width=width,
        height=height,
        fps=fps,
        video_codec=v_codec,
        video_profile=v_profile,
        pix_fmt=pix_fmt,
        video_bitrate_kbps=v_kbps or max(0, overall_kbps - a_kbps),
        has_audio=has_audio,
        audio_codec=a_codec,
        audio_profile=a_profile,
        sample_rate=sample_rate,
        channels=channels,
        audio_bitrate_kbps=a_kbps,
        overall_bitrate_kbps=overall_kbps,
        has_ipod_uuid=_has_ipod_uuid(path),
        subtitle_track_id=sub_id,
        subtitle_track_index=sub_idx,
        subtitle_language=sub_lang,
        title=title,
        artist=artist,
        album=album,
        show=show,
        season_number=season,
        episode_number=episode,
        date=date,
        description=description,
    )


def is_native_ipod_video(path, info, profile):
    """True when an MP4/M4V already matches the connected iPod's native screen size and hardware decoder profile."""
    if profile is None or Path(path).suffix.lower() not in (".mp4", ".m4v"):
        return False
    if info.video_codec != "h264" or "baseline" not in info.video_profile.lower():
        return False
    if info.pix_fmt != "yuv420p":
        return False
    if (info.width, info.height) != (profile.screen_width, profile.screen_height):
        return False
    if info.fps > 30.5:
        return False
    if info.video_bitrate_kbps > profile.max_bitrate_kbps:
        return False
    if info.has_audio:
        if info.audio_codec != "aac" or (info.audio_profile and info.audio_profile.upper() != "LC"):
            return False
        if not (0 < info.sample_rate <= 48000) or info.channels not in (1, 2) or info.audio_bitrate_kbps > 168:
            return False
    return True


def find_sidecar_subtitle(video_path):
    """Find a matching .srt subtitle sitting beside a video file."""
    path = Path(video_path)
    parent = path.parent
    stem = path.stem
    for suffix in (".srt", ".zh.srt", ".chs.srt", ".cn.srt", ".sc.srt"):
        candidate = parent / (stem + suffix)
        if candidate.is_file():
            return candidate
    return None


_SRT_TIME = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)
_SRT_HTML = re.compile(r"<[^>]+>")


def _read_srt_text(srt_path):
    raw = Path(srt_path).read_bytes()
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("字幕文件超过 8 MB。")
    text = None
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = raw.decode("utf-16")
        except UnicodeDecodeError:
            text = None
    if text is None:
        for enc in ("utf-8-sig", "gb18030", "big5", "shift_jis", "latin1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
    if text is None:
        raise ValueError(f"无法识别字幕编码：{Path(srt_path).name}")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _srt_seconds(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")[:3]) / 1000.0


def _parse_srt(srt_path):
    text = _read_srt_text(srt_path)
    cues = []
    for block in re.split(r"\n\s*\n", text.strip()):
        rows = [r.strip() for r in block.split("\n") if r.strip()]
        time_idx = next((i for i, r in enumerate(rows) if _SRT_TIME.search(r)), -1)
        if time_idx < 0 or time_idx + 1 >= len(rows):
            continue
        m = _SRT_TIME.search(rows[time_idx])
        start = _srt_seconds(m[1], m[2], m[3], m[4])
        end = _srt_seconds(m[5], m[6], m[7], m[8])
        if end <= start:
            continue
        body = [_SRT_HTML.sub("", r).strip() for r in rows[time_idx + 1:]]
        body = [r for r in body if r]
        if body:
            cues.append((start, end, body))
    if not cues:
        raise ValueError(f"字幕文件中未解析到有效时间轴：{Path(srt_path).name}")
    cues.sort(key=lambda c: c[0])
    return cues


def _subtitle_font(size, font_spec=DEFAULT_SUBTITLE_FONT):
    path = resolve_subtitle_font_path(font_spec)
    if path:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    return ImageFont.load_default()


def parse_srt(srt_path):
    """Public helper returning sorted list of (start_s, end_s, lines) cues from an SRT file."""
    return _parse_srt(srt_path)


def active_subtitle_lines(cues, timestamp):
    if not cues:
        return ()
    for start, end, lines in cues:
        if start <= timestamp <= end:
            return lines
        if start > timestamp:
            break
    return ()


def _wrap_subtitle_lines(draw, lines, font, max_width):
    wrapped = []
    for line in lines:
        current = ""
        for ch in line:
            trial = current + ch
            if current and draw.textlength(trial, font=font) > max_width:
                wrapped.append(current)
                current = ch.lstrip()
            else:
                current = trial
        if current:
            wrapped.append(current)
    return wrapped[-3:]


def render_subtitle_overlay(width, height, lines, *, subtitle_font=DEFAULT_SUBTITLE_FONT,
                            subtitle_size=DEFAULT_SUBTITLE_SIZE):
    """Render subtitle text lines onto a transparent (width, height) RGBA overlay."""
    scale = SUBTITLE_SIZES.get(subtitle_size, SUBTITLE_SIZES[DEFAULT_SUBTITLE_SIZE])[1]
    font_size = max(11, round(height * scale))
    font = _subtitle_font(font_size, subtitle_font)
    margin_h = max(8, round(width * 0.03))
    margin_bottom = max(6, round(height * 0.025))
    max_text_w = width - 2 * margin_h
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    if not lines:
        return img
    draw = ImageDraw.Draw(img)
    wrapped = _wrap_subtitle_lines(draw, lines, font, max_text_w)
    line_h = font_size + max(3, round(font_size * 0.22))
    total_h = len(wrapped) * line_h
    y = max(4, height - margin_bottom - total_h)
    stroke = max(1, round(font_size / 9))
    for text in wrapped:
        tw = draw.textlength(text, font=font)
        x = max(margin_h, (width - tw) / 2)
        draw.text((x, y), text, font=font, fill=(255, 255, 255, 255),
                  stroke_width=stroke, stroke_fill=(0, 0, 0, 235))
        y += line_h
    return img


def composite_subtitle(base_rgb, lines, *, subtitle_font=DEFAULT_SUBTITLE_FONT,
                       subtitle_size=DEFAULT_SUBTITLE_SIZE):
    """Composite subtitle lines directly onto a copy of a screen-sized RGB frame for live preview."""
    if not lines:
        return base_rgb.copy()
    overlay = render_subtitle_overlay(base_rgb.width, base_rgb.height, lines,
                                      subtitle_font=subtitle_font, subtitle_size=subtitle_size)
    return Image.alpha_composite(base_rgb.convert("RGBA"), overlay).convert("RGB")


def extract_screen_frame(path, profile, timestamp=0.0):
    """Capture one exact screen-sized letterboxed RGB frame matching the connected iPod's VideoProfile."""
    path = Path(path).resolve(strict=True)
    target_w = profile.screen_width if profile else CLASSIC_VIDEO.screen_width
    target_h = profile.screen_height if profile else CLASSIC_VIDEO.screen_height
    seek = max(0.0, float(timestamp or 0.0))
    vf = f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1"
    expected = target_w * target_h * 3

    def grab(pos):
        args = [get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error"]
        if pos > 0:
            args.extend(["-ss", f"{pos:.3f}"])
        args.extend(["-i", str(path), "-frames:v", "1", "-vf", vf,
                     "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, **system.NO_WINDOW)

    proc = grab(seek)
    if (proc.returncode or len(proc.stdout) < expected) and seek > 0:
        proc = grab(0.0)
    if proc.returncode or len(proc.stdout) < expected:
        raise ValueError("无法读取视频预览画面。")
    return Image.frombytes("RGB", (target_w, target_h), proc.stdout[:expected])


def _build_subtitle_concat(srt_path, work_dir, width, height, *, subtitle_font=DEFAULT_SUBTITLE_FONT,
                           subtitle_size=DEFAULT_SUBTITLE_SIZE):
    """Render SRT cues into crisp anti-aliased transparent PNGs and an FFmpeg concat manifest.

    Uses Pillow + FFmpeg's universal overlay filter so Chinese/English hardsubs work identically on
    Windows and macOS without requiring libass or fontconfig.
    """
    cues = _parse_srt(srt_path)
    work_dir = Path(work_dir)
    blank = work_dir / "blank.png"
    Image.new("RGBA", (width, height), (0, 0, 0, 0)).save(blank, format="PNG")

    manifest = ["ffconcat version 1.0"]
    cursor = 0.0
    for idx, (start, end, lines) in enumerate(cues):
        start = max(start, cursor)
        if end <= start + 0.02:
            continue
        if start > cursor + 0.01:
            manifest.append("file 'blank.png'")
            manifest.append(f"duration {start - cursor:.3f}")
        img = render_subtitle_overlay(width, height, lines, subtitle_font=subtitle_font, subtitle_size=subtitle_size)
        name = f"cue_{idx:04d}.png"
        img.save(work_dir / name, format="PNG")
        manifest.append(f"file '{name}'")
        manifest.append(f"duration {end - start:.3f}")
        cursor = end
    manifest.append("file 'blank.png'")
    manifest.append("duration 0.100")
    manifest.append("file 'blank.png'")
    concat_file = work_dir / "subs.ffconcat"
    concat_file.write_text("\n".join(manifest) + "\n", encoding="utf-8")
    return concat_file


def extract_video_frame(path, duration=0.0):
    """Capture one representative JPEG frame from a video for cover preview and ArtworkDB."""
    path = Path(path).resolve(strict=True)
    seek = min(max(duration * 0.15, 1.0), max(duration - 0.5, 0.0)) if duration > 1.5 else 0.0
    try:
        proc = subprocess.run(
            [get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error",
             "-ss", f"{seek:.3f}", "-i", str(path), "-frames:v", "1",
             "-vf", "scale=600:600:force_original_aspect_ratio=decrease",
             "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "3", "pipe:1"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=20, **system.NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("截取视频封面超时。") from exc
    if proc.returncode or not proc.stdout:
        # Retry at t=0 for ultra-short or single-keyframe clips.
        proc = subprocess.run(
            [get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error",
             "-i", str(path), "-frames:v", "1",
             "-vf", "scale=600:600:force_original_aspect_ratio=decrease",
             "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "3", "pipe:1"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=20, **system.NO_WINDOW,
        )
    if proc.returncode or not proc.stdout:
        raise ValueError("无法从该视频中截取封面帧。")
    return proc.stdout


def _write_video_tags(dest, *, song=None, info=None):
    mp4 = MP4(dest)
    if mp4.tags is None:
        mp4.add_tags()
    title = (song.title if song else (info.title if info else "")) or Path(dest).stem
    artist = song.artist if song else (info.artist if info else "")
    album = song.album if song else (info.album if info else "")
    show = (getattr(song, "show", "") if song else "") or (info.show if info else "")
    season = getattr(song, "season_number", 0) if song else (info.season_number if info else 0)
    episode = getattr(song, "episode_number", 0) if song else (info.episode_number if info else 0)
    description = (getattr(song, "description", "") if song else "") or (info.description if info else "")
    kind = getattr(song, "media_kind", "movie") if song else "movie"

    mp4["©nam"] = [title]
    if artist:
        mp4["©ART"] = [artist]
    else:
        mp4.tags.pop("©ART", None)
    if album:
        mp4["©alb"] = [album]
    else:
        mp4.tags.pop("©alb", None)
    if show:
        mp4["tvsh"] = [show]
    if season > 0:
        mp4["tvsn"] = [int(season)]
    if episode > 0:
        mp4["tves"] = [int(episode)]
    if description:
        mp4["desc"] = [description[:255]]
    mp4["stik"] = [VIDEO_STIK.get(kind, 9)]
    if kind == "video_podcast":
        mp4["pcst"] = True
    if song and song.cover is not None:
        cover_data, mime = song.cover.for_tag()
        fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
        mp4["covr"] = [MP4Cover(cover_data, imageformat=fmt)]
    mp4.save()


def convert_video(source, destination, profile, *, mode="video-fit", song=None, subtitle_path=None,
                  subtitle_font=DEFAULT_SUBTITLE_FONT, subtitle_size=DEFAULT_SUBTITLE_SIZE, report=None):
    """Prepare a native-screen-resolution iPod M4V file matching the connected iPod's VideoProfile."""
    source = Path(source).resolve(strict=True)
    destination = Path(destination).resolve()
    if profile is None:
        raise ValueError("当前连接的 iPod 机型不支持播放视频。")
    info = probe_video(source)
    if mode == "video-copy" and not subtitle_path and is_native_ipod_video(source, info, profile):
        shutil.copyfile(source, destination)
        _write_video_tags(destination, song=song, info=info)
        return probe_video(destination)

    target_w, target_h = profile.screen_width, profile.screen_height
    filters = [
        f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease",
        f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black",
        "setsar=1",
    ]
    if info.fps > 30.1:
        filters.append("fps=30")
    max_v = min(profile.max_bitrate_kbps, 1200 if target_w >= 400 else 768)
    buf_v = max_v * 2

    with tempfile.TemporaryDirectory(prefix="ClassicDrop-sub-") as sub_tmp:
        use_sub = bool(subtitle_path and Path(subtitle_path).is_file())
        args = [get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source)]
        if use_sub:
            _build_subtitle_concat(subtitle_path, sub_tmp, target_w, target_h,
                                   subtitle_font=subtitle_font, subtitle_size=subtitle_size)
            args.extend(["-f", "concat", "-safe", "0", "-i", "subs.ffconcat"])
            vf_base = ",".join(filters)
            args.extend([
                "-filter_complex", f"[0:v:0]{vf_base}[bg];[bg][1:v:0]overlay=0:0:eof_action=pass[v]",
                "-map", "[v]",
            ])
        else:
            args.extend(["-map", "0:v:0", "-vf", ",".join(filters)])
        if info.has_audio:
            args.extend(["-map", "0:a:0"])
        args.extend([
            "-c:v", "libx264",
            "-profile:v", "baseline",
            "-level:v", profile.h264_level,
            "-pix_fmt", "yuv420p",
            "-preset", "medium",
            "-crf", "20",
            "-maxrate", f"{max_v}k",
            "-bufsize", f"{buf_v}k",
            "-x264-params", "bframes=0:cabac=0:ref=1:keyint=300:min-keyint=30",
        ])
        if info.has_audio:
            ch = 1 if info.channels == 1 else 2
            a_rate = 44100 if info.sample_rate in (22050, 44100) else 48000
            a_kbps = 128 if ch == 1 else 160
            args.extend(["-c:a", "aac", "-profile:a", "aac_low", "-b:a", f"{a_kbps}k",
                         "-ar", str(a_rate), "-ac", str(ch)])
        else:
            args.append("-an")
        args.extend(["-sn", "-dn", "-map_chapters", "-1", "-movflags", "+faststart", "-f", "ipod", str(destination)])

        diagnostics.log.info("转码 iPod 视频（%s%s）：%s", profile.label, " + 烧录字幕" if use_sub else "", source.name)
        err_log = Path(sub_tmp) / "ffmpeg.err"
        if report is not None and info.duration > 0.5:
            prog_args = [*args[:-1], "-progress", "pipe:1", "-nostats", args[-1]]
            last_pct = -1
            last_emit = 0.0
            deadline = time.monotonic() + 3600
            with err_log.open("wb") as err_fh:
                with subprocess.Popen(prog_args, cwd=sub_tmp, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=err_fh, **system.NO_WINDOW) as proc:
                    for raw_line in proc.stdout:
                        if time.monotonic() > deadline:
                            proc.kill()
                            raise ValueError("视频转码超时。")
                        line = raw_line.decode("ascii", "ignore").strip()
                        if line.startswith("out_time="):
                            cur_s = _parse_duration(line[9:])
                            if cur_s > 0:
                                pct = max(1, min(99, int(round(cur_s / info.duration * 100))))
                                now = time.monotonic()
                                if pct != last_pct and (now - last_emit >= 0.15 or pct >= 99):
                                    last_pct, last_emit = pct, now
                                    report(pct)
                    returncode = proc.wait(timeout=30)
            if returncode:
                detail = err_log.read_text("utf-8", "replace").strip()[-900:]
                raise ValueError(f"视频转码失败。\n{detail}")
        else:
            try:
                proc = subprocess.run(args, cwd=sub_tmp, stdin=subprocess.DEVNULL,
                                      capture_output=True, timeout=3600, **system.NO_WINDOW)
            except subprocess.TimeoutExpired as exc:
                raise ValueError("视频转码超时。") from exc
            if proc.returncode:
                detail = proc.stderr.decode("utf-8", "replace").strip()[-900:]
                raise ValueError(f"视频转码失败。\n{detail}")

    _write_video_tags(destination, song=song, info=info)
    out = probe_video(destination)
    if (out.video_codec != "h264" or "baseline" not in out.video_profile.lower()
            or (out.width, out.height) != (target_w, target_h) or out.duration <= 0):
        raise ValueError(f"转码后的视频未通过 iPod 规格校验（{out.video_codec} {out.width}×{out.height}）。")
    if info.duration > 1.0 and abs(out.duration - info.duration) > max(1.5, info.duration * 0.03):
        raise ValueError(f"视频时长未通过校验。原片 {info.duration:.1f} 秒，转码后为 {out.duration:.1f} 秒。")
    return out
