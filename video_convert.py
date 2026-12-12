"""Probe, frame-capture and transcode local videos to stock-firmware-compatible iPod M4V files."""

from dataclasses import dataclass
import io
import math
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from threading import Event, Thread
import time
from uuid import uuid4

from imageio_ffmpeg import get_ffmpeg_exe
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image, ImageDraw, ImageFont

import diagnostics
import system
from i18n import tr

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

VIDEO_FIT_MODES = {
    "fit": "完整画面（留黑边）",
    "fill": "裁切铺满屏幕",
}
DEFAULT_VIDEO_FIT = "fit"
MIN_VIDEO_ZOOM = 1.0
MAX_VIDEO_ZOOM = 2.5


@dataclass(frozen=True)
class VideoFraming:
    """Normalized screen-adaptation, zoom, pan, rotation and black-bar trim settings for a video."""
    fit: str = DEFAULT_VIDEO_FIT
    zoom: float = 1.0
    pan_x: float = 0.0
    pan_y: float = 0.0
    rotate: int = 0
    trim: tuple[float, float, float, float] | None = None  # (left, top, right, bottom) ratios in [0, 1] after rotation

    def normalized(self):
        fit = self.fit if self.fit in VIDEO_FIT_MODES else DEFAULT_VIDEO_FIT
        zoom = round(max(MIN_VIDEO_ZOOM, min(MAX_VIDEO_ZOOM, float(self.zoom or 1.0))), 3)
        if abs(zoom - 1.0) < 0.005:
            zoom = 1.0
        pan_x = round(max(-1.0, min(1.0, float(self.pan_x or 0.0))), 4)
        pan_y = round(max(-1.0, min(1.0, float(self.pan_y or 0.0))), 4)
        if abs(pan_x) < 0.001:
            pan_x = 0.0
        if abs(pan_y) < 0.001:
            pan_y = 0.0
        rotate = int(self.rotate or 0) % 360
        if rotate not in (0, 90, 180, 270):
            rotate = 0
        trim = None
        if self.trim is not None and len(self.trim) == 4:
            tl, tt, tr, tb = (max(0.0, min(1.0, float(v))) for v in self.trim)
            if tr - tl >= 0.2 and tb - tt >= 0.2 and (tl > 0.002 or tt > 0.002 or tr < 0.998 or tb < 0.998):
                trim = (round(tl, 4), round(tt, 4), round(tr, 4), round(tb, 4))
        return VideoFraming(fit=fit, zoom=zoom, pan_x=pan_x, pan_y=pan_y, rotate=rotate, trim=trim)

    @property
    def is_default(self):
        norm = self.normalized()
        return norm.fit == DEFAULT_VIDEO_FIT and norm.zoom == 1.0 and norm.rotate == 0 and norm.trim is None

    @property
    def is_custom(self):
        norm = self.normalized()
        return (norm.zoom > 1.0 or norm.pan_x != 0.0 or norm.pan_y != 0.0
                or norm.rotate != 0 or norm.trim is not None)

    def summary(self):
        norm = self.normalized()
        parts = [VIDEO_FIT_MODES[norm.fit]]
        if norm.zoom > 1.0:
            parts.append(tr("放大 {value}%", value=round(norm.zoom * 100)))
        if norm.pan_x != 0.0 or norm.pan_y != 0.0:
            parts.append(tr("自定义焦点"))
        if norm.rotate:
            parts.append(tr("旋转 {rotate}°", rotate=norm.rotate))
        if norm.trim is not None:
            parts.append(tr("已去黑边"))
        return " · ".join(parts)


DEFAULT_VIDEO_FRAMING = VideoFraming()
VIDEO_CACHE_DIR = system.DATA / "VideoCache"


class VideoTranscodeCancelled(RuntimeError):
    """Raised when the user cancels an in-progress video transcode."""


@dataclass(frozen=True)
class PreconvertedVideo:
    """A ready-to-transfer iPod M4V file transcoded ahead of time inside the preview studio."""
    path: Path
    signature: tuple
    size_bytes: int
    width: int
    height: int
    duration: float
    has_subtitles: bool = False


def video_transcode_signature(source, profile, *, framing=None, subtitle_path=None,
                              subtitle_font=None, subtitle_size=None):
    """Fingerprint inputs that affect encoded video pixels/audio (excluding mutable tags/cover)."""
    src = Path(source).resolve()
    try:
        st = src.stat()
        src_stamp = (st.st_size, st.st_mtime_ns)
    except OSError:
        src_stamp = None
    prof_sig = (
        (profile.screen_width, profile.screen_height, profile.max_bitrate_kbps, profile.h264_level)
        if profile is not None else None
    )
    norm = normalize_video_framing(framing)
    sub_sig = None
    if subtitle_path:
        sp = Path(subtitle_path).resolve()
        try:
            sst = sp.stat()
            sub_sig = (str(sp), sst.st_size, sst.st_mtime_ns, subtitle_font or DEFAULT_SUBTITLE_FONT,
                       subtitle_size or DEFAULT_SUBTITLE_SIZE)
        except OSError:
            sub_sig = (str(sp), None, None, subtitle_font or DEFAULT_SUBTITLE_FONT,
                       subtitle_size or DEFAULT_SUBTITLE_SIZE)
    return (str(src), src_stamp, prof_sig, norm, sub_sig)


def new_video_cache_path(cache_dir=None):
    root = Path(cache_dir) if cache_dir is not None else VIDEO_CACHE_DIR
    root.mkdir(parents=True, exist_ok=True)
    return root / f"pre_{uuid4().hex[:12]}.m4v"


def cleanup_video_cache(keep_paths=(), *, cache_dir=None):
    """Remove unused preconverted M4V files from the managed video cache without raising."""
    root = Path(cache_dir) if cache_dir is not None else VIDEO_CACHE_DIR
    if not root.is_dir():
        return
    keep = set()
    for p in keep_paths:
        if p:
            try:
                keep.add(Path(p).resolve())
            except OSError:
                keep.add(Path(p))
    for item in root.glob("pre_*.m4v"):
        try:
            resolved = item.resolve()
        except OSError:
            resolved = item
        if resolved not in keep:
            try:
                item.unlink(missing_ok=True)
            except OSError:
                pass


def normalize_video_framing(framing):
    if isinstance(framing, VideoFraming):
        return framing.normalized()
    return DEFAULT_VIDEO_FRAMING


def _even_floor(val, minimum=2):
    return max(minimum, (int(val) // 2) * 2)


def _even_round(val, minimum=2, maximum=None):
    out = max(minimum, int(round(val / 2.0)) * 2)
    if maximum is not None:
        out = min(maximum, out)
    return max(minimum, out)


def rotate_pil_image(img, degrees):
    deg = int(degrees or 0) % 360
    if deg == 90:
        return img.transpose(Image.Transpose.ROTATE_270)
    if deg == 180:
        return img.transpose(Image.Transpose.ROTATE_180)
    if deg == 270:
        return img.transpose(Image.Transpose.ROTATE_90)
    return img


def compute_framing_geometry(src_w, src_h, target_w, target_h, framing=None):
    """Compute exact source crop rectangle and target placement on an iPod screen.

    (src_w, src_h) are square-pixel dimensions AFTER rotation. Returns a dict describing:
    - base_box: (x0, y0, x1, y1) effective area after optional black-bar trim
    - crop_box: (x0, y0, x1, y1) exact source rectangle shown on the iPod screen
    - out_size: (out_w, out_h) size inside (target_w, target_h)
    - pad_pos: (pad_x, pad_y) top-left offset inside (target_w, target_h)
    - slack: (slack_x, slack_y) pannable pixels inside base_box
    """
    norm = normalize_video_framing(framing)
    sw = max(2, int(src_w))
    sh = max(2, int(src_h))
    tw = max(2, int(target_w))
    th = max(2, int(target_h))

    if norm.trim is not None:
        tl, tt, tr, tb = norm.trim
        base_l = max(0.0, min(sw - 2.0, tl * sw))
        base_t = max(0.0, min(sh - 2.0, tt * sh))
        base_r = max(base_l + 2.0, min(float(sw), tr * sw))
        base_b = max(base_t + 2.0, min(float(sh), tb * sh))
    else:
        base_l, base_t, base_r, base_b = 0.0, 0.0, float(sw), float(sh)

    base_w = max(2.0, base_r - base_l)
    base_h = max(2.0, base_b - base_t)
    base_scale = max(tw / base_w, th / base_h) if norm.fit == "fill" else min(tw / base_w, th / base_h)
    scale = base_scale * norm.zoom

    win_w = tw / scale
    win_h = th / scale
    crop_w = min(base_w, win_w)
    crop_h = min(base_h, win_h)
    slack_x = max(0.0, base_w - crop_w)
    slack_y = max(0.0, base_h - crop_h)

    crop_l = base_l + slack_x * (norm.pan_x + 1.0) / 2.0
    crop_t = base_t + slack_y * (norm.pan_y + 1.0) / 2.0
    crop_r = min(float(sw), crop_l + crop_w)
    crop_b = min(float(sh), crop_t + crop_h)

    scaled_w = _even_floor(base_w * scale)
    scaled_h = _even_floor(base_h * scale)
    out_w = min(tw, scaled_w)
    out_h = min(th, scaled_h)
    pad_x = (tw - out_w) // 2
    pad_y = (th - out_h) // 2
    return {
        "base_box": (base_l, base_t, base_r, base_b),
        "crop_box": (crop_l, crop_t, crop_r, crop_b),
        "out_size": (out_w, out_h),
        "pad_pos": (pad_x, pad_y),
        "slack": (slack_x, slack_y),
        "scale": scale,
    }


def build_video_filter_chain(profile, framing=None, *, width=None, height=None, fps=None):
    """Build an FFmpeg -vf filter list matching compute_framing_geometry() for any input resolution/SAR."""
    target_w = int(width or (profile.screen_width if profile else CLASSIC_VIDEO.screen_width))
    target_h = int(height or (profile.screen_height if profile else CLASSIC_VIDEO.screen_height))
    norm = normalize_video_framing(framing)

    filters = ["scale=trunc(iw*sar/2)*2:ih", "setsar=1"]
    if norm.rotate == 90:
        filters.append("transpose=1")
    elif norm.rotate == 180:
        filters.extend(["hflip", "vflip"])
    elif norm.rotate == 270:
        filters.append("transpose=2")

    if norm.trim is not None:
        tl, tt, tr, tb = norm.trim
        tw_r = round(tr - tl, 4)
        th_r = round(tb - tt, 4)
        filters.append(
            f"crop=w='max(2,trunc(iw*{tw_r:.4f}/2)*2)':h='max(2,trunc(ih*{th_r:.4f}/2)*2)'"
            f":x='trunc(iw*{tl:.4f})':y='trunc(ih*{tt:.4f})'"
        )

    if norm.fit == "fit" and norm.zoom <= 1.0:
        filters.extend([
            f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease",
            f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black",
        ])
    else:
        fn = "max" if norm.fit == "fill" else "min"
        z = norm.zoom
        px_f = (norm.pan_x + 1.0) / 2.0
        py_f = (norm.pan_y + 1.0) / 2.0
        ratio = f"{fn}({target_w}/iw,{target_h}/ih)*{z:.4f}"
        filters.append(
            f"scale=w='max(2,trunc(iw*{ratio}/2)*2)':h='max(2,trunc(ih*{ratio}/2)*2)'"
        )
        filters.append(
            f"crop=w='min(iw,{target_w})':h='min(ih,{target_h})'"
            f":x='floor(max(0,iw-{target_w})*{px_f:.4f})':y='floor(max(0,ih-{target_h})*{py_f:.4f})'"
        )
        filters.append(f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black")

    filters.append("setsar=1")
    if fps is not None:
        filters.append(f"fps={fps}")
    return filters


def render_framed_image(source_rgb, target_w, target_h, framing=None, *, resampling=Image.Resampling.LANCZOS):
    """Render an already-SAR-normalized source frame into exact iPod screen pixels using VideoFraming."""
    norm = normalize_video_framing(framing)
    rot = rotate_pil_image(source_rgb, norm.rotate)
    geom = compute_framing_geometry(rot.width, rot.height, target_w, target_h, norm)
    cl, ct, cr, cb = geom["crop_box"]
    ix0 = max(0, min(rot.width - 1, int(math.floor(cl))))
    iy0 = max(0, min(rot.height - 1, int(math.floor(ct))))
    ix1 = max(ix0 + 1, min(rot.width, int(math.ceil(cr))))
    iy1 = max(iy0 + 1, min(rot.height, int(math.ceil(cb))))
    out_w, out_h = geom["out_size"]
    pad_x, pad_y = geom["pad_pos"]
    cropped = rot.crop((ix0, iy0, ix1, iy1))
    if cropped.size != (out_w, out_h):
        cropped = cropped.resize((out_w, out_h), resampling)
    canvas = Image.new("RGB", (int(target_w), int(target_h)), (0, 0, 0))
    canvas.paste(cropped, (pad_x, pad_y))
    return canvas


def render_crop_overlay(source_rgb, canvas_w, canvas_h, target_w, target_h, framing=None):
    """Render full rotated source frame inside (canvas_w, canvas_h) with darkened outside-crop mask & guide box.

    Returns (pil_rgb_image, meta_dict) where meta_dict exposes disp_scale and geometry for interactive mouse drag.
    """
    norm = normalize_video_framing(framing)
    rot = rotate_pil_image(source_rgb, norm.rotate)
    cw, ch = max(40, int(canvas_w)), max(40, int(canvas_h))
    pad_margin = 10
    avail_w = max(20, cw - pad_margin * 2)
    avail_h = max(20, ch - pad_margin * 2)
    disp_scale = min(avail_w / max(1, rot.width), avail_h / max(1, rot.height))
    dw = max(2, round(rot.width * disp_scale))
    dh = max(2, round(rot.height * disp_scale))
    ox = (cw - dw) // 2
    oy = (ch - dh) // 2

    resized = rot.resize((dw, dh), Image.Resampling.LANCZOS)
    geom = compute_framing_geometry(rot.width, rot.height, target_w, target_h, norm)
    cl, ct, cr, cb = geom["crop_box"]
    bx0 = ox + round(cl * disp_scale)
    by0 = oy + round(ct * disp_scale)
    bx1 = ox + round(cr * disp_scale)
    by1 = oy + round(cb * disp_scale)
    bx0 = max(ox, min(ox + dw - 2, bx0))
    by0 = max(oy, min(oy + dh - 2, by0))
    bx1 = max(bx0 + 2, min(ox + dw, bx1))
    by1 = max(by0 + 2, min(oy + dh, by1))

    stage = Image.new("RGBA", (cw, ch), (14, 16, 20, 255))
    stage.paste(resized.convert("RGBA"), (ox, oy))

    # Dim regions outside the active iPod crop frame so the user immediately sees what is kept vs cropped away.
    mask = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    mdraw = ImageDraw.Draw(mask)
    shade = (0, 0, 0, 152)
    if by0 > oy:
        mdraw.rectangle((ox, oy, ox + dw, by0), fill=shade)
    if by1 < oy + dh:
        mdraw.rectangle((ox, by1, ox + dw, oy + dh), fill=shade)
    if bx0 > ox:
        mdraw.rectangle((ox, by0, bx0, by1), fill=shade)
    if bx1 < ox + dw:
        mdraw.rectangle((bx1, by0, ox + dw, by1), fill=shade)
    stage = Image.alpha_composite(stage, mask)

    draw = ImageDraw.Draw(stage)
    # Subtle rule-of-thirds guides inside crop box.
    w_box = bx1 - bx0
    h_box = by1 - by0
    if w_box >= 48 and h_box >= 36:
        grid_col = (255, 255, 255, 72)
        for frac in (1 / 3, 2 / 3):
            gx = bx0 + round(w_box * frac)
            gy = by0 + round(h_box * frac)
            draw.line((gx, by0 + 1, gx, by1 - 1), fill=grid_col, width=1)
            draw.line((bx0 + 1, gy, bx1 - 1, gy), fill=grid_col, width=1)

    # Highlighted frame border and corner brackets.
    accent = (74, 158, 255, 255)
    draw.rectangle((bx0, by0, bx1 - 1, by1 - 1), outline=(255, 255, 255, 220), width=1)
    arm = min(14, max(6, min(w_box, h_box) // 5))
    for (cx, cy, dx, dy) in (
        (bx0, by0, 1, 1),
        (bx1 - 1, by0, -1, 1),
        (bx0, by1 - 1, 1, -1),
        (bx1 - 1, by1 - 1, -1, -1),
    ):
        draw.line((cx, cy, cx + dx * arm, cy), fill=accent, width=3)
        draw.line((cx, cy, cx, cy + dy * arm), fill=accent, width=3)

    meta = {
        "rot_size": (rot.width, rot.height),
        "disp_rect": (ox, oy, dw, dh),
        "crop_rect": (bx0, by0, bx1, by1),
        "disp_scale": disp_scale,
        "geometry": geom,
    }
    return stage.convert("RGB"), meta


def render_framed_cover_jpeg(source_rgb, profile, framing=None, *, max_side=600):
    """Render a crisp cover JPEG matching the active VideoFraming without subtitles."""
    scr_w = profile.screen_width if profile else CLASSIC_VIDEO.screen_width
    scr_h = profile.screen_height if profile else CLASSIC_VIDEO.screen_height
    scale = max_side / max(scr_w, scr_h, 1)
    out_w = _even_round(scr_w * scale)
    out_h = _even_round(scr_h * scale)
    framed = render_framed_image(source_rgb, out_w, out_h, framing)
    buf = io.BytesIO()
    framed.save(buf, format="JPEG", quality=92)
    return buf.getvalue()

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
    found = [("auto", tr("系统默认"))]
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
        return tr("系统默认")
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
        raise ValueError(tr("读取视频信息超时：{name}", name=path.name)) from exc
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
        raise ValueError(tr("无法读取视频画面或时长：{name}", name=path.name))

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
        raise ValueError(tr("字幕文件超过 8 MB。"))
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
        raise ValueError(tr("无法识别字幕编码：{name}", name=Path(srt_path).name))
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
        raise ValueError(tr("字幕文件中未解析到有效时间轴：{name}", name=Path(srt_path).name))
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


def extract_source_frame(path, timestamp=0.0, *, max_side=720):
    """Capture one SAR-normalized RGB source frame (unrotated, uncropped) for interactive framing preview."""
    path = Path(path).resolve(strict=True)
    seek = max(0.0, float(timestamp or 0.0))
    vf = f"scale=trunc(iw*sar/2)*2:ih,setsar=1,scale='min(iw,{int(max_side)})':'min(ih,{int(max_side)})':force_original_aspect_ratio=decrease"

    def grab(pos):
        args = [get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "error"]
        if pos > 0:
            args.extend(["-ss", f"{pos:.3f}"])
        args.extend(["-i", str(path), "-frames:v", "1", "-vf", vf,
                     "-f", "image2pipe", "-vcodec", "png", "pipe:1"])
        return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, **system.NO_WINDOW)

    proc = grab(seek)
    if (proc.returncode or not proc.stdout) and seek > 0:
        proc = grab(0.0)
    if proc.returncode or not proc.stdout:
        raise ValueError(tr("无法读取视频源画面。"))
    with Image.open(io.BytesIO(proc.stdout)) as opened:
        return opened.convert("RGB")


def extract_screen_frame(path, profile, timestamp=0.0, framing=None):
    """Capture one exact screen-sized RGB frame matching the connected iPod's VideoProfile and VideoFraming."""
    path = Path(path).resolve(strict=True)
    target_w = profile.screen_width if profile else CLASSIC_VIDEO.screen_width
    target_h = profile.screen_height if profile else CLASSIC_VIDEO.screen_height
    seek = max(0.0, float(timestamp or 0.0))
    vf = ",".join(build_video_filter_chain(profile, framing, width=target_w, height=target_h))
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
        raise ValueError(tr("无法读取视频预览画面。"))
    return Image.frombytes("RGB", (target_w, target_h), proc.stdout[:expected])


_CROPDETECT_RE = re.compile(r"crop=(\d+):(\d+):(\d+):(\d+)")
_CROP_AREA_RE = re.compile(r"x1:(\d+)\s+x2:(\d+)\s+y1:(\d+)\s+y2:(\d+)")


def detect_video_black_bars(path, *, rotate=0, duration=0.0):
    """Sample representative frames with FFmpeg cropdetect to detect baked-in source black bars.

    Returns a normalized (left, top, right, bottom) ratio tuple in [0, 1] after rotation, or None if no
    meaningful black bars were detected.
    """
    path = Path(path).resolve(strict=True)
    deg = int(rotate or 0) % 360
    rot_filters = ["scale=trunc(iw*sar/2)*2:ih", "setsar=1"]
    if deg == 90:
        rot_filters.append("transpose=1")
    elif deg == 180:
        rot_filters.extend(["hflip", "vflip"])
    elif deg == 270:
        rot_filters.append("transpose=2")
    vf = ",".join([*rot_filters, "cropdetect=limit=24:round=2:reset=0"])

    # Determine rotated SAR-normalized frame dimensions via a lightweight single-frame probe.
    dur = float(duration or 0.0)
    if dur <= 0:
        try:
            dur = probe_video(path).duration
        except Exception:
            dur = 0.0
    sample_ts = [dur * f for f in (0.15, 0.50, 0.80)] if dur > 3.0 else [0.0]

    # Read actual source dimensions after SAR normalization & rotation from one frame.
    try:
        ref = extract_source_frame(path, sample_ts[0], max_side=4096)
        ref = rotate_pil_image(ref, deg)
        full_w, full_h = ref.width, ref.height
    except Exception:
        return None
    if full_w < 16 or full_h < 16:
        return None

    boxes = []
    for ts in sample_ts:
        args = [get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-loglevel", "info"]
        if ts > 0:
            args.extend(["-ss", f"{ts:.3f}"])
        args.extend(["-i", str(path), "-frames:v", "3", "-vf", vf, "-f", "null", "-"])
        try:
            proc = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=20, **system.NO_WINDOW)
        except subprocess.TimeoutExpired:
            continue
        stderr = proc.stderr.decode("utf-8", "replace")
        for m in _CROPDETECT_RE.finditer(stderr):
            cw, ch, cx, cy = int(m[1]), int(m[2]), int(m[3]), int(m[4])
            if cw >= 16 and ch >= 16 and cx + cw <= full_w + 4 and cy + ch <= full_h + 4:
                boxes.append((cx, cy, min(full_w, cx + cw), min(full_h, cy + ch)))

    if not boxes:
        return None
    # Union across samples prevents a single dark fade/night shot from over-cropping the movie.
    ux0 = min(b[0] for b in boxes)
    uy0 = min(b[1] for b in boxes)
    ux1 = max(b[2] for b in boxes)
    uy1 = max(b[3] for b in boxes)
    tl, tt, tr, tb = ux0 / full_w, uy0 / full_h, ux1 / full_w, uy1 / full_h
    if tr - tl < 0.25 or tb - tt < 0.25:
        return None
    # Ignore negligible 1-2% borders.
    if tl < 0.02 and tt < 0.02 and tr > 0.98 and tb > 0.98:
        return None
    return (round(tl, 4), round(tt, 4), round(tr, 4), round(tb, 4))


def _build_subtitle_concat(srt_path, work_dir, width, height, *, subtitle_font=DEFAULT_SUBTITLE_FONT,
                           subtitle_size=DEFAULT_SUBTITLE_SIZE):
    """Render SRT cues into crisp anti-aliased transparent PNGs and an FFmpeg concat manifest.

    Uses Pillow + FFmpeg's universal overlay filter so Chinese/English hardsubs work identically on
    Windows and macOS without requiring libass or fontconfig.
    """
    try:
        cues = _parse_srt(srt_path)
    except OSError as exc:
        raise ValueError(tr("字幕文件不存在或无法读取，请重新选择：{name}",
                            name=Path(srt_path).name)) from exc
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
        raise ValueError(tr("截取视频封面超时。")) from exc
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
        raise ValueError(tr("无法从该视频中截取封面帧。"))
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


def write_video_tags(dest, *, song=None, info=None):
    """Write title, artist, album, TV/podcast metadata and cover art into an already-encoded M4V."""
    _write_video_tags(dest, song=song, info=info)


def _parse_speed(text):
    m = re.search(r"(\d+(?:\.\d+)?)x", text or "")
    return float(m[1]) if m else 0.0


def require_subtitle_file(subtitle_path):
    """Do not silently drop an SRT the user saw or selected in the preview."""
    subtitle = Path(subtitle_path)
    try:
        if subtitle.is_file():
            return subtitle
    except OSError as exc:
        raise ValueError(tr("字幕文件不存在或无法读取，请重新选择：{name}", name=subtitle.name)) from exc
    raise ValueError(tr("字幕文件不存在或无法读取，请重新选择：{name}", name=subtitle.name))


def convert_video(source, destination, profile, *, mode="video-fit", song=None, subtitle_path=None,
                  subtitle_font=DEFAULT_SUBTITLE_FONT, subtitle_size=DEFAULT_SUBTITLE_SIZE,
                  framing=None, report=None, progress=None, cancelled=None):
    """Prepare a native-screen-resolution iPod M4V file matching the connected iPod's VideoProfile."""
    source = Path(source).resolve(strict=True)
    destination = Path(destination).resolve()
    if profile is None:
        raise ValueError(tr("当前连接的 iPod 机型不支持播放视频。"))
    if subtitle_path is not None:
        subtitle_path = require_subtitle_file(subtitle_path)
    norm_framing = normalize_video_framing(framing)
    info = probe_video(source)
    if mode == "video-copy" and subtitle_path is None and norm_framing.is_default and is_native_ipod_video(source, info, profile):
        shutil.copyfile(source, destination)
        _write_video_tags(destination, song=song, info=info)
        return probe_video(destination)

    target_w, target_h = profile.screen_width, profile.screen_height
    fps_cap = 30 if info.fps > 30.1 else None
    filters = build_video_filter_chain(profile, norm_framing, width=target_w, height=target_h, fps=fps_cap)
    max_v = min(profile.max_bitrate_kbps, 1200 if target_w >= 400 else 768)
    buf_v = max_v * 2

    with tempfile.TemporaryDirectory(prefix="ClassicDrop-sub-") as sub_tmp:
        use_sub = subtitle_path is not None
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

        frame_note = f" · {norm_framing.summary()}" if not norm_framing.is_default else ""
        diagnostics.log.info("转码 iPod 视频（%s%s%s）：%s", profile.label, frame_note, " + 烧录字幕" if use_sub else "", source.name)
        err_log = Path(sub_tmp) / "ffmpeg.err"
        streaming = (progress is not None) or (cancelled is not None) or (report is not None and info.duration > 0.5)
        if streaming:
            prog_args = [*args[:-1], "-progress", "pipe:1", "-nostats", args[-1]]
            last_pct = -1
            last_emit = 0.0
            start_wall = time.monotonic()
            deadline = start_wall + 3600
            done_evt = Event()
            was_cancelled = False
            cur_s = 0.0
            cur_bytes = 0
            inst_speed = 0.0
            if progress is not None:
                progress({
                    "pct": 0, "out_s": 0.0, "duration": info.duration,
                    "elapsed": 0.0, "eta_s": None, "speed": 0.0, "bytes": 0,
                })
            with err_log.open("wb") as err_fh:
                with subprocess.Popen(prog_args, cwd=sub_tmp, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=err_fh, **system.NO_WINDOW) as proc:
                    def _watch_cancel():
                        nonlocal was_cancelled
                        while not done_evt.wait(0.1):
                            if cancelled is not None and cancelled():
                                was_cancelled = True
                                try:
                                    proc.terminate()
                                    proc.wait(timeout=2)
                                except Exception:
                                    try:
                                        proc.kill()
                                    except Exception:
                                        pass
                                return

                    watcher = Thread(target=_watch_cancel, daemon=True) if cancelled is not None else None
                    if watcher is not None:
                        watcher.start()
                    try:
                        for raw_line in proc.stdout:
                            now = time.monotonic()
                            if cancelled is not None and cancelled():
                                was_cancelled = True
                                proc.terminate()
                                break
                            if now > deadline:
                                proc.kill()
                                raise ValueError(tr("视频转码超时。"))
                            line = raw_line.decode("ascii", "ignore").strip()
                            if line.startswith("out_time_us="):
                                try:
                                    us = int(line[12:])
                                    if us > 0:
                                        cur_s = us / 1_000_000.0
                                except ValueError:
                                    pass
                            elif line.startswith("out_time="):
                                parsed = _parse_duration(line[9:])
                                if parsed > 0:
                                    cur_s = parsed
                            elif line.startswith("total_size="):
                                try:
                                    sz = int(line[11:])
                                    if sz >= 0:
                                        cur_bytes = sz
                                except ValueError:
                                    pass
                            elif line.startswith("speed="):
                                sp = _parse_speed(line[6:])
                                if sp > 0:
                                    inst_speed = sp
                            elif line.startswith("progress="):
                                elapsed = max(0.001, now - start_wall)
                                pct = (max(1, min(99, int(round(cur_s / info.duration * 100))))
                                       if info.duration > 0.2 and cur_s > 0 else 0)
                                eff_speed = (cur_s / elapsed) if (cur_s > 0.1 and elapsed >= 0.35) else inst_speed
                                eta_s = (max(0.0, (info.duration - cur_s) / eff_speed)
                                         if (info.duration > 0.2 and eff_speed > 0.02 and cur_s > 0.05) else None)
                                is_end = line == "progress=end"
                                if is_end:
                                    pct = 100
                                    eta_s = 0.0
                                if report is not None and pct != last_pct and (now - last_emit >= 0.15 or pct >= 99):
                                    last_pct = pct
                                    last_emit = now
                                    report(min(99, pct))
                                if progress is not None and (is_end or now - last_emit >= 0.12 or pct != last_pct):
                                    last_pct = pct
                                    last_emit = now
                                    progress({
                                        "pct": pct, "out_s": cur_s, "duration": info.duration,
                                        "elapsed": elapsed, "eta_s": eta_s,
                                        "speed": eff_speed, "bytes": cur_bytes,
                                    })
                    finally:
                        done_evt.set()
                        if watcher is not None:
                            watcher.join(timeout=1.0)
                    returncode = proc.wait(timeout=30)
            if was_cancelled or (cancelled is not None and cancelled()):
                try:
                    destination.unlink(missing_ok=True)
                except OSError:
                    pass
                raise VideoTranscodeCancelled(tr("已取消视频转码。"))
            if returncode:
                try:
                    destination.unlink(missing_ok=True)
                except OSError:
                    pass
                detail = err_log.read_text("utf-8", "replace").strip()[-900:]
                raise ValueError(tr("视频转码失败。\n{detail}", detail=detail))
        else:
            try:
                proc = subprocess.run(args, cwd=sub_tmp, stdin=subprocess.DEVNULL,
                                      capture_output=True, timeout=3600, **system.NO_WINDOW)
            except subprocess.TimeoutExpired as exc:
                raise ValueError(tr("视频转码超时。")) from exc
            if proc.returncode:
                detail = proc.stderr.decode("utf-8", "replace").strip()[-900:]
                raise ValueError(tr("视频转码失败。\n{detail}", detail=detail))

    _write_video_tags(destination, song=song, info=info)
    out = probe_video(destination)
    if (out.video_codec != "h264" or "baseline" not in out.video_profile.lower()
            or (out.width, out.height) != (target_w, target_h) or out.duration <= 0):
        raise ValueError(tr("转码后的视频未通过 iPod 规格校验（{video_codec} {width}×{height}）。", video_codec=out.video_codec, width=out.width, height=out.height))
    if info.duration > 1.0 and abs(out.duration - info.duration) > max(1.5, info.duration * 0.03):
        raise ValueError(tr("视频时长未通过校验。原片 {duration:.1f} 秒，转码后为 {duration2:.1f} 秒。", duration=info.duration, duration2=out.duration))
    return out


def preconvert_video(source, profile, *, song=None, subtitle_path=None,
                     subtitle_font=DEFAULT_SUBTITLE_FONT, subtitle_size=DEFAULT_SUBTITLE_SIZE,
                     framing=None, progress=None, cancelled=None, cache_dir=None):
    """Transcode a video into the managed preview cache for direct review and zero-reencode transfer."""
    src = Path(source).resolve(strict=True)
    dest = new_video_cache_path(cache_dir=cache_dir)
    sig = video_transcode_signature(
        src, profile, framing=framing, subtitle_path=subtitle_path,
        subtitle_font=subtitle_font, subtitle_size=subtitle_size,
    )
    try:
        out = convert_video(
            src, dest, profile, mode="video-fit", song=song,
            subtitle_path=subtitle_path, subtitle_font=subtitle_font, subtitle_size=subtitle_size,
            framing=framing, progress=progress, cancelled=cancelled,
        )
    except Exception:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    size_bytes = dest.stat().st_size
    return PreconvertedVideo(
        path=dest,
        signature=sig,
        size_bytes=size_bytes,
        width=out.width,
        height=out.height,
        duration=out.duration,
        has_subtitles=subtitle_path is not None,
    )
