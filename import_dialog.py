"""Review local tracks, artwork and encoding together before a transfer."""

from dataclasses import dataclass, replace
from pathlib import Path
from queue import Empty, Queue
import tempfile
from threading import Event, Thread
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from mutagen import MutagenError
from PIL import Image, ImageTk
from audio_convert import (ALAC_MODES, DEFAULT_LOSSLESS_MODE, DSD_FILES, LABELS, LOSSLESS_MODES, READERS,
                           supported_audio_mode)
from cover_dialog import BatchCoverDialog, CoverSearchDialog
import dialogs
import diagnostics
from library import editable_playlist, validate_playlist_name
from lyrics import (DEFAULT_LYRICS_MODE, LYRICS_FILETYPES, LYRICS_MODES, has_timestamps,
                    read_lyrics_file)
from media_player import (AudioPlayer, ChunkedPlayback, VideoFrameStreamer, VideoPreviewDialog,
                          decode_audio_wav, format_clock, format_size)
from music_import import (COMMON_GENRES, COMMON_GENRES_EN, Cover, FIELDS, cover_size, parse_track_text, scan_inputs,
                          track_text)
from native_covers import COVER_MODES, DEFAULT_COVER_MODE, square_cover
from online_covers import AlbumTarget, DEFAULT_COVER_REGION, normalize_region
import system
import i18n
from i18n import tr, tr_types
import theme
from video_convert import (CLASSIC_VIDEO, DEFAULT_SUBTITLE_FONT, DEFAULT_SUBTITLE_SIZE, DEFAULT_VIDEO_FIT,
                           DEFAULT_VIDEO_FRAMING, SUBTITLE_SIZES, VIDEO_EXTENSIONS, VIDEO_FIT_MODES, VIDEO_KINDS,
                           VideoFraming, active_subtitle_lines, available_subtitle_fonts, composite_subtitle,
                           extract_screen_frame, is_native_ipod_video, normalize_video_framing, parse_srt,
                           subtitle_font_label)

MODE_NAMES = {"copy": "保留原格式", "alac": "Apple Lossless（ALAC）", "alac-fit": "ALAC 兼容转换", "alac-48": LABELS["alac-48"],
              "alac-cd": "ALAC 16 位 / 44.1 kHz（CD 品质）", "aac": "AAC-LC（有损）",
              "video-fit": "转为 iPod 视频（M4V）", "video-copy": "保留原视频（M4V）"}
MEDIA_KIND_NAMES = {"music": "音乐", "audiobook": "有声书", "podcast": "播客", **VIDEO_KINDS}
AUDIO_TYPES = [("音频与 CUE", " ".join("*" + suffix for suffix in (*READERS, ".cue")))]
VIDEO_TYPES = [("视频文件", " ".join("*" + suffix for suffix in sorted(VIDEO_EXTENSIONS)))]
ALL_MEDIA_TYPES = [("音频、视频与 CUE", " ".join("*" + suffix for suffix in (*READERS, ".cue", *sorted(VIDEO_EXTENSIONS)))),
                   *AUDIO_TYPES, *VIDEO_TYPES]


@dataclass(frozen=True)
class NewPlaylist:
    name: str


def _batch_kind(songs):
    items = list(songs)
    if not items:
        return "music"
    if all(s.is_video for s in items):
        return "video"
    if all(s.is_podcast and not s.is_video for s in items):
        return "podcast"
    if all(s.is_audiobook for s in items):
        return "audiobook"
    if any(s.is_video or s.is_podcast or s.is_audiobook for s in items):
        return "mixed"
    return "music"


def _paths_hint_kind(paths, default_kind="music"):
    items = [Path(p) for p in paths]
    if items and all(p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS for p in items):
        return "video"
    if items and all(p.is_file() and p.suffix.lower() == ".m4b" for p in items):
        return "audiobook"
    if default_kind in ("podcast", "audiobook"):
        return default_kind
    return "music"


def playlist_targets(snapshot, selected=None):
    options = [(None, tr("仅传入曲库"))]
    if snapshot:
        options.extend((p.playlist_id, p.name) for p in snapshot.playlists if editable_playlist(p))
    if isinstance(selected, NewPlaylist):
        options.append((selected, tr("{name}（新建）", name=selected.name)))
    return options


class ImportDialog(tk.Toplevel):
    def __init__(self, parent, *, on_close, paths=(), initial=(), known=None, device_name="", snapshot=None,
                 target=None, new_playlist=False, allow_alac=True, cover_mode=DEFAULT_COVER_MODE,
                 supports_covers=True, lossless_mode=DEFAULT_LOSSLESS_MODE,
                 allow_podcasts=True, allow_video=True, video_profile=None,
                 default_kind="music", subtitle_font=DEFAULT_SUBTITLE_FONT,
                 subtitle_size=DEFAULT_SUBTITLE_SIZE, on_subtitle_style=None,
                 video_fit=DEFAULT_VIDEO_FIT, on_video_fit=None,
                 lyrics_mode=DEFAULT_LYRICS_MODE, supports_lyrics=True,
                 cover_region=DEFAULT_COVER_REGION, on_cover_region=None, on_open_settings=None):
        """on_open_settings(dialog) opens the 设置 window over this one; without it the link is not shown."""
        super().__init__(parent)
        self.withdraw()
        self.title(tr("导入预览"))
        if parent.winfo_viewable():
            self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.px = theme.scaler(parent)
        self.known = known or {}
        self.allow_alac = allow_alac
        self.allow_podcasts = allow_podcasts
        self.allow_video = allow_video
        self.video_profile = video_profile or (CLASSIC_VIDEO if allow_video else None)
        self.default_kind = default_kind if default_kind in ("music", "audiobook", "podcast") else "music"
        self.cover_mode = cover_mode if cover_mode in COVER_MODES else DEFAULT_COVER_MODE
        self.supports_covers = supports_covers
        self.lossless_mode = lossless_mode if lossless_mode in LOSSLESS_MODES else DEFAULT_LOSSLESS_MODE
        self.lyrics_mode = lyrics_mode if lyrics_mode in LYRICS_MODES else DEFAULT_LYRICS_MODE
        self.on_open_settings = on_open_settings
        self.supports_lyrics = supports_lyrics
        self.cover_region = normalize_region(cover_region)
        self.on_cover_region = on_cover_region
        self.subtitle_font = subtitle_font or DEFAULT_SUBTITLE_FONT
        self.subtitle_size = subtitle_size if subtitle_size in SUBTITLE_SIZES else DEFAULT_SUBTITLE_SIZE
        self.on_subtitle_style = on_subtitle_style
        self.video_fit = video_fit if video_fit in VIDEO_FIT_MODES else DEFAULT_VIDEO_FIT
        self.on_video_fit = on_video_fit
        self.font_choices = available_subtitle_fonts()
        self.preview_image = None
        self.video_preview_image = None
        self._video_base_frame = None
        self._video_cues = ()
        self._video_key = None
        self._video_framing_shown = None
        self._video_ts = 0.0
        self._video_duration = 0.0
        self._video_dragging = False
        self._video_photo = None
        self._cover_size = None
        self._player = AudioPlayer()
        self._audition = None  # the ChunkedPlayback of the song being auditioned
        self._play_cancel = Event()
        self._play_queue = Queue()
        self._play_timer = None
        self._play_gen = 0
        self._playing_key = None
        self._playing_video = False
        self._video_streamer = None
        self._video_pending_frame = None
        self._video_play_wall = 0.0
        self._video_play_start = 0.0
        self._video_wav = None
        self._video_wav_key = None
        self.rows = {s.key: self._fit_song(s, apply_default=False) for s in initial}
        self.key_by_iid = {str(s.key): s.key for s in initial}
        self.editing = bool(self.rows)
        self.selected_paths = ()
        self.snapshot = snapshot
        self.targets = playlist_targets(snapshot if device_name else None)
        self.device_name = device_name
        self.on_close = on_close
        self.result = None
        self.scanning = self.loading = False
        self.cancelled = Event()
        self.messages = Queue()
        self.timer = None
        self.errors = []
        self.status = tk.StringVar(self)
        self.values = {key: tk.StringVar(self) for key in FIELDS}
        self.genre_value = tk.StringVar(self)
        self.track_value = tk.StringVar(self)
        self.entries = {}
        self._table_kind = _batch_kind(initial) if initial else _paths_hint_kind(paths, self.default_kind)
        self._inspector_video = (self._table_kind == "video")
        self._target_width = min(self.px(980), self.winfo_screenwidth() - self.px(24))
        self._target_height = min(self.px(772), self.winfo_screenheight() - self.px(68))
        self._layout(target, new_playlist)
        self._value_traces = [
            (value, value.trace_add("write", lambda *_, field=key: self.change_text(field)))
            for key, value in self.values.items()
        ] + [(self.genre_value, self.genre_value.trace_add("write", lambda *_: self.change_genre())),
             (self.track_value, self.track_value.trace_add("write", lambda *_: self.change_track()))]
        for song in self.rows.values():
            self._row(song)
        self._first()
        self._ready()
        self.bind("<Escape>", lambda _: self.cancel())
        self.bind(f"<{system.MOD}-Return>", lambda _: self.finish(bool(self.device_name)))
        theme.enable_file_drop((self, self.tree), self._drop)
        self.update_idletasks()
        width = self._target_width
        height = self._target_height
        self.minsize(min(width, self.px(820)), min(height, self.px(560)))
        x = max(0, min(parent.winfo_rootx() + (parent.winfo_width() - width) // 2, self.winfo_screenwidth() - width))
        y = max(0, min(parent.winfo_rooty() + (parent.winfo_height() - height) // 2, self.winfo_screenheight() - height - 40))
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.deiconify()
        if system.MAC:
            # The parent's "-disabled" modality does not exist on macOS; take the grab instead.
            self.grab_set()
        theme.title_bar(self)
        (self.playlist_entry if self.creating_playlist else self.tree).focus_set()
        if paths:
            self.scan(paths)

    def _layout(self, selected_target, new_playlist):
        px = self.px
        style = ttk.Style(self)
        style.configure("Import.TFrame", background=theme.SURFACE)
        style.configure("Import.TLabel", background=theme.SURFACE, foreground=theme.NAVY)
        style.configure("ImportBar.TFrame", background=theme.BAR)
        style.configure("ImportBar.TLabel", background=theme.BAR, foreground=theme.MUTED)
        self.configure(background=theme.SURFACE)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)
        top = ttk.Frame(self, padding=px(12, 10, 12, 8), style="ImportBar.TFrame")
        top.grid(row=0, sticky="ew")
        self.add_files = ttk.Button(top, text=tr("添加文件"), command=self.pick_files)
        self.add_folder = ttk.Button(top, text=tr("添加文件夹"), command=self.pick_folder)
        self.add_files.pack(side="left")
        self.add_folder.pack(side="left", padx=px(5, 12))
        ttk.Button(top, text=tr("全选"), command=self.select_all).pack(side="left")
        ttk.Button(top, text=tr("移出本次"), command=self.remove_selected).pack(side="left", padx=px(5))
        self.fetch_missing_button = ttk.Button(top, text=tr("抓取缺失封面"), command=self.fetch_missing_covers)
        self.fetch_missing_button.pack(side="left", padx=px(0, 5))
        self.skipped = ttk.Button(top, command=self.show_errors)
        ttk.Label(top, textvariable=self.status, style="ImportBar.TLabel").pack(side="left", padx=px(10, 0))
        content = ttk.Frame(self, padding=px(12, 10), style="Import.TFrame")
        content.grid(row=1, sticky="nsew")
        content.columnconfigure(0, weight=1)
        content.rowconfigure(0, weight=1)
        table = ttk.Frame(content, style="Import.TFrame")
        table.grid(row=0, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(table, columns=(*FIELDS, "mode"), show="headings", selectmode="extended", height=8)
        for key, label, width in zip((*FIELDS, "mode"), (tr("歌名"), tr("歌手"), tr("专辑"), tr("格式")), (145, 92, 105, 130)):
            self.tree.heading(key, text=label, anchor="w")
            self.tree.column(key, width=self.px(width), minwidth=self.px(120 if key == "mode" else 44), anchor="w", stretch=True)
        self._update_table_headings(self._table_kind)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._selection)
        self.tree.bind(f"<{system.MOD}-a>", self.select_all)
        self.tree.bind("<Delete>", self.remove_selected)
        self.tree.bind("<space>", self._space_preview)
        theme.cell_tips(self.tree, px)

        edit = self.edit = ttk.Frame(content, padding=px(16, 0, 4, 0), style="Import.TFrame")
        edit.grid(row=0, column=1, sticky="ns")
        edit.columnconfigure(0, minsize=px(440 if self._inspector_video else 320))
        self.cover_head = cover_head = ttk.Frame(edit, style="Import.TFrame")
        cover_head.grid(row=0, sticky="ew", pady=px(1, 6))
        cover_head.columnconfigure(1, weight=1, minsize=px(172))
        self.cover_side = px(120)
        self.canvas = tk.Canvas(cover_head, width=self.cover_side, height=self.cover_side, bd=0, highlightthickness=1,
                                highlightbackground=theme.LINE, bg=theme.SIDE)
        self.canvas.grid(row=0, column=0, rowspan=4, sticky="nw", padx=px(0, 12))
        self.search_cover_button = ttk.Button(cover_head, text=tr("在线搜索封面"), command=self.search_cover)
        self.search_cover_button.grid(row=4, column=0, sticky="ew", padx=px(0, 12), pady=px(5, 0))
        audition_row = ttk.Frame(cover_head, style="Import.TFrame")
        audition_row.grid(row=4, column=1, sticky="ew", pady=px(5, 0))
        self.audition_button = ttk.Button(audition_row, text=tr("▶ 试听"), command=self.toggle_audition)
        self.audition_button.pack(side="left")
        self.audition_clock = ttk.Label(audition_row, text="", style="Import.TLabel", foreground=theme.MUTED,
                                        font=(theme.FONT, 8))
        self.audition_clock.pack(side="left", padx=px(6, 0))
        self.cover_name = ttk.Label(cover_head, anchor="w", wraplength=px(170), style="Import.TLabel",
                                    foreground=theme.MUTED, font=(theme.FONT, 9))
        self.cover_name.grid(row=0, column=1, sticky="ew", pady=px(0, 4))
        art = ttk.Frame(cover_head, style="Import.TFrame")
        art.grid(row=1, column=1, sticky="w", pady=px(0, 6))
        self.replace_button = ttk.Button(art, text=tr("更换封面"), command=self.pick_cover)
        self.replace_button.pack(side="left", padx=px(0, 6))
        self.clear_button = ttk.Button(art, text=tr("移除封面"), command=lambda: self.set_cover(None))
        self.clear_button.pack(side="left")
        # The default is changed in 设置; here it only says what the preview on the left follows.
        self.cover_mode_note = ttk.Label(cover_head, style="Import.TLabel", foreground=theme.MUTED,
                                         font=(theme.FONT, 9), wraplength=px(170))
        self.cover_mode_note.grid(row=2, column=1, rowspan=2, sticky="nw", pady=px(2, 2))
        self._show_cover_mode_note()

        # Dedicated live iPod-screen video preview header (shown instead of cover_head when a video is selected).
        self.video_head = ttk.Frame(edit, style="Import.TFrame")
        self.video_head.grid(row=0, sticky="ew", pady=px(0, 2))
        self.video_head.columnconfigure(0, weight=1)
        scr_w = self.video_profile.screen_width if self.video_profile else CLASSIC_VIDEO.screen_width
        scr_h = self.video_profile.screen_height if self.video_profile else CLASSIC_VIDEO.screen_height
        # Native 1:1 320x240 on 1080p+ screens; proportionally scales down on 720p/768p screens so nothing clips.
        max_vw = px(360 if scr_w / max(scr_h, 1) > 1.45 else 320)
        max_vh = max(px(120), min(px(240), self._target_height - px(524)))
        vscale = min(max_vw / max(scr_w, 1), max_vh / max(scr_h, 1))
        self.video_box_w = max(px(160), round(scr_w * vscale))
        self.video_box_h = max(px(108), round(scr_h * vscale))
        self.video_canvas = tk.Canvas(self.video_head, width=self.video_box_w, height=self.video_box_h,
                                      bg="#000000", bd=0, highlightthickness=1, highlightbackground=theme.LINE)
        self.video_canvas.grid(row=0, pady=px(0, 3))
        vctrl = ttk.Frame(self.video_head, style="Import.TFrame")
        vctrl.grid(row=1, sticky="ew")
        vctrl.columnconfigure(1, weight=1)
        self.video_play_btn = ttk.Button(vctrl, text=tr("▶ 试看"), width=7, command=self.toggle_video_preview)
        self.video_play_btn.grid(row=0, column=0, padx=px(0, 6))
        self.video_pos_var = tk.DoubleVar(self, 0.0)
        self.video_slider = ttk.Scale(vctrl, from_=0.0, to=1.0, variable=self.video_pos_var,
                                      orient="horizontal", command=self._on_video_slide)
        self.video_slider.grid(row=0, column=1, sticky="ew")
        self.video_slider.bind("<ButtonPress-1>", self._video_drag_start)
        self.video_slider.bind("<ButtonRelease-1>", self._video_drag_end)
        self.video_time_lbl = ttk.Label(vctrl, text="0:00", style="Import.TLabel", foreground=theme.MUTED,
                                        font=(theme.FONT, 8))
        self.video_time_lbl.grid(row=0, column=2, padx=px(6, 5))
        self.video_popout_btn = ttk.Button(vctrl, text=tr("大窗"), width=5, command=self.open_video_popout)
        self.video_popout_btn.grid(row=0, column=3)
        vfit = ttk.Frame(self.video_head, style="Import.TFrame")
        vfit.grid(row=2, sticky="ew", pady=px(3, 0))
        vfit.columnconfigure(1, weight=1)
        ttk.Label(vfit, text=tr("画面适配"), style="Import.TLabel", foreground=theme.MUTED,
                  font=(theme.FONT, 8)).grid(row=0, column=0, sticky="w", padx=px(0, 6))
        self.video_fit_box = ttk.Combobox(vfit, state="readonly", values=[tr(v) for v in VIDEO_FIT_MODES.values()])
        self.video_fit_box.grid(row=0, column=1, sticky="ew", padx=px(0, 6))
        self.video_fit_box.set(tr(VIDEO_FIT_MODES[self.video_fit]))
        self.video_fit_box.bind("<<ComboboxSelected>>", self.change_video_fit)
        self.video_crop_btn = ttk.Button(vfit, text=tr("裁切与预转码…"), command=lambda: self.open_video_popout(start_view="crop"))
        self.video_crop_btn.grid(row=0, column=2)
        self.video_head.grid_remove()
        self.field_labels = {}
        title_lbl = ttk.Label(edit, text=tr("视频标题") if self._inspector_video else tr("歌名"),
                              style="Import.TLabel", foreground=theme.MUTED, font=(theme.FONT, 9))
        title_lbl.grid(row=1, sticky="w", pady=px(3, 1))
        self.field_labels["title"] = title_lbl
        self.entries["title"] = ttk.Entry(edit, textvariable=self.values["title"])
        self.entries["title"].grid(row=2, sticky="ew")

        self.meta_fields = ttk.Frame(edit, style="Import.TFrame")
        self.meta_fields.grid(row=3, sticky="ew")
        self.field_labels["artist"] = ttk.Label(self.meta_fields, text=tr("歌手"), style="Import.TLabel",
                                                foreground=theme.MUTED, font=(theme.FONT, 9))
        self.entries["artist"] = ttk.Entry(self.meta_fields, textvariable=self.values["artist"])
        self.field_labels["album"] = ttk.Label(self.meta_fields, text=tr("专辑"), style="Import.TLabel",
                                               foreground=theme.MUTED, font=(theme.FONT, 9))
        self.entries["album"] = ttk.Entry(self.meta_fields, textvariable=self.values["album"])
        # 音乐类型: pick a common genre or type any other. Music only; videos, podcasts and audiobooks keep theirs.
        self.genre_label = ttk.Label(self.meta_fields, text=tr("音乐类型"), style="Import.TLabel",
                                     foreground=theme.MUTED, font=(theme.FONT, 9))
        self.genre_box = ttk.Combobox(self.meta_fields, textvariable=self.genre_value, values=COMMON_GENRES_EN if i18n.english() else COMMON_GENRES,
                                      height=12)
        # 音轨号 sets the album order on the iPod: "3", or "3/12" with the album's track count.
        self.track_label = ttk.Label(self.meta_fields, text=tr("音轨号"), style="Import.TLabel",
                                     foreground=theme.MUTED, font=(theme.FONT, 9))
        self.track_entry = ttk.Entry(self.meta_fields, textvariable=self.track_value, width=9)
        self._arrange_meta_fields(self._inspector_video)

        kind_fmt = ttk.Frame(edit, style="Import.TFrame")
        kind_fmt.grid(row=4, sticky="ew", pady=px(3, 0))
        kind_fmt.columnconfigure(0, weight=2)
        kind_fmt.columnconfigure(1, weight=3)
        ttk.Label(kind_fmt, text=tr("内容分类"), style="Import.TLabel", foreground=theme.MUTED, font=(theme.FONT, 9)).grid(
            row=0, column=0, sticky="w", padx=px(0, 8), pady=px(0, 1))
        ttk.Label(kind_fmt, text=tr("传输格式"), style="Import.TLabel", foreground=theme.MUTED, font=(theme.FONT, 9)).grid(
            row=0, column=1, sticky="w", pady=px(0, 1))
        self.kind_box = ttk.Combobox(kind_fmt, width=9, state="readonly")
        self.kind_box.grid(row=1, column=0, sticky="ew", padx=px(0, 8))
        self.kind_box.bind("<<ComboboxSelected>>", self.change_kind)
        self.mode = ttk.Combobox(kind_fmt, state="readonly")
        self.mode.grid(row=1, column=1, sticky="ew")
        self.mode.bind("<<ComboboxSelected>>", self.change_mode)
        self.preserve_channels = tk.BooleanVar(self, False)
        self.preserve_channels_check = ttk.Checkbutton(
            kind_fmt, text=tr("保留多声道（实验性）"), variable=self.preserve_channels,
            command=self.change_preserve_channels)
        self.preserve_channels_check.grid(row=2, column=1, sticky="w", pady=px(3, 0))
        self.preserve_channels_check.grid_remove()
        self.sub_row = ttk.Frame(edit, style="Import.TFrame")
        self.sub_row.grid(row=5, sticky="ew", pady=px(2, 0))
        self.sub_row.columnconfigure(0, weight=1)
        sub_top = ttk.Frame(self.sub_row, style="Import.TFrame")
        sub_top.grid(row=0, sticky="ew")
        sub_top.columnconfigure(0, weight=1)
        self.sub_label = ttk.Label(sub_top, text=tr("字幕：无"), style="Import.TLabel", foreground=theme.MUTED,
                                   font=(theme.FONT, 9))
        self.sub_label.grid(row=0, column=0, sticky="w")
        self.sub_pick_btn = ttk.Button(sub_top, text=tr("选字幕"), command=self.pick_subtitle)
        self.sub_pick_btn.grid(row=0, column=1, padx=px(6, 4))
        self.sub_clear_btn = ttk.Button(sub_top, text=tr("清除"), command=lambda: self.set_subtitle(None))
        self.sub_clear_btn.grid(row=0, column=2)
        sub_style = ttk.Frame(self.sub_row, style="Import.TFrame")
        sub_style.grid(row=1, sticky="ew", pady=px(3, 0))
        sub_style.columnconfigure(1, weight=3)
        sub_style.columnconfigure(3, weight=2)
        ttk.Label(sub_style, text=tr("字体"), style="Import.TLabel", foreground=theme.MUTED, font=(theme.FONT, 8)).grid(
            row=0, column=0, sticky="w", padx=px(0, 4))
        font_labels = [tr(lbl) for _, lbl in self.font_choices] + [tr("自定义字体…")]
        self.sub_font_box = ttk.Combobox(sub_style, state="readonly", width=12, values=font_labels)
        self.sub_font_box.grid(row=0, column=1, sticky="ew", padx=px(0, 8))
        self.sub_font_box.set(tr(subtitle_font_label(self.subtitle_font)))
        self.sub_font_box.bind("<<ComboboxSelected>>", self.change_subtitle_font)
        ttk.Label(sub_style, text=tr("字号"), style="Import.TLabel", foreground=theme.MUTED, font=(theme.FONT, 8)).grid(
            row=0, column=2, sticky="w", padx=px(0, 4))
        self.sub_size_box = ttk.Combobox(sub_style, state="readonly", width=8,
                                         values=[tr(lbl) for lbl, _ in SUBTITLE_SIZES.values()])
        self.sub_size_box.grid(row=0, column=3, sticky="ew")
        self.sub_size_box.set(tr(SUBTITLE_SIZES[self.subtitle_size][0]))
        self.sub_size_box.bind("<<ComboboxSelected>>", self.change_subtitle_size)
        self.sub_row.grid_remove()
        self.lyrics_row = ttk.Frame(edit, style="Import.TFrame")
        self.lyrics_row.grid(row=5, sticky="ew", pady=px(4, 0))
        self.lyrics_row.columnconfigure(0, weight=1)
        lyr_top = ttk.Frame(self.lyrics_row, style="Import.TFrame")
        lyr_top.grid(row=0, sticky="ew")
        lyr_top.columnconfigure(0, weight=1)
        self.lyrics_label = ttk.Label(lyr_top, text=tr("歌词：无"), style="Import.TLabel", foreground=theme.MUTED,
                                      font=(theme.FONT, 9))
        self.lyrics_label.grid(row=0, column=0, sticky="w")
        self.lyrics_edit_btn = ttk.Button(lyr_top, text=tr("编辑歌词"), command=self.edit_lyrics)
        self.lyrics_edit_btn.grid(row=0, column=1, padx=px(6, 4))
        self.lyrics_import_btn = ttk.Button(lyr_top, text=tr("导入 .lrc"), command=self.pick_lyrics_file)
        self.lyrics_import_btn.grid(row=0, column=2)
        self.settings_link = tk.Label(edit, text=tr("默认规格、封面方式和歌词处理在「设置」里更改"), bg=theme.SURFACE,
                                      fg=theme.BLUE, cursor="hand2", font=(theme.FONT, 9), anchor="w")
        self.settings_link.bind("<Button-1>", lambda _: self.open_settings())
        if self.on_open_settings is not None:
            self.settings_link.grid(row=6, sticky="w", pady=px(6, 0))
        self.hint_box = tk.Frame(edit, bg=theme.BAR, padx=px(10), pady=px(6))
        self.hint_box.grid(row=8, sticky="ew", pady=px(6, 0))
        self.hint = tk.Label(self.hint_box, wraplength=px(416 if self._inspector_video else 296),
                             justify="left", anchor="w", bg=theme.BAR, fg=theme.MUTED,
                             font=(theme.FONT, 9))
        self.hint.pack(fill="x")

        ttk.Separator(self).grid(row=2, sticky="ew")
        footer = ttk.Frame(self, padding=px(12, 9, 12, 10), style="ImportBar.TFrame")
        footer.grid(row=3, sticky="ew")
        footer.columnconfigure(0, weight=1)
        left = ttk.Frame(footer, style="ImportBar.TFrame")
        left.grid(row=0, column=0, sticky="w")
        self.target_label = ttk.Label(left, style="ImportBar.TLabel")
        self.target_label.grid(row=0, column=0, padx=px(0, 5))
        self.target = ttk.Combobox(left, state="readonly", width=15, values=[label for _, label in self.targets])
        self.target.current(next((i for i, (key, _) in enumerate(self.targets) if key == selected_target), 0))
        self.playlist_entry = ttk.Entry(left, width=17)
        if isinstance(selected_target, NewPlaylist):
            self.playlist_entry.insert(0, selected_target.name)
        self.new_list_button = ttk.Button(left, command=lambda: self.set_new_playlist(not self.creating_playlist))
        self.new_list_button.grid(row=0, column=2, padx=px(5, 0))
        self.set_new_playlist(new_playlist or isinstance(selected_target, NewPlaylist))
        buttons = ttk.Frame(footer, style="ImportBar.TFrame")
        buttons.grid(row=0, column=1, sticky="e")
        ttk.Button(buttons, text=tr("取消"), command=self.cancel).pack(side="left", padx=px(4))
        self.queue_button = ttk.Button(buttons, text=tr("保存到待传") if self.editing else tr("加入待传"),
                                      command=lambda: self.finish(False),
                                      style="TButton" if self.device_name else "Accent.TButton")
        self.queue_button.pack(side="left", padx=px(4))
        self.send_button = ttk.Button(buttons, text=tr("确认传入 iPod"), style="Accent.TButton", command=lambda: self.finish(True))
        if self.device_name:
            self.send_button.pack(side="left", padx=px(4, 0))

    def _update_table_headings(self, kind):
        self._table_kind = kind
        labels = {
            "video": (tr("视频标题"), tr("作者"), tr("专辑/剧集"), tr("格式")),
            "podcast": (tr("单集标题"), tr("主播"), tr("播客节目"), tr("格式")),
            "audiobook": (tr("章节标题"), tr("作者"), tr("书名"), tr("格式")),
            "mixed": (tr("标题"), tr("作者/歌手"), tr("专辑/书名/节目"), tr("格式")),
        }.get(kind, (tr("歌名"), tr("歌手"), tr("专辑"), tr("格式")))
        for col, text in zip((*FIELDS, "mode"), labels):
            self.tree.heading(col, text=text, anchor="w")

    def _arrange_meta_fields(self, two_col):
        px = self.px
        self.meta_fields.columnconfigure(0, weight=1)
        self.meta_fields.columnconfigure(1, weight=1 if two_col else 0)
        if two_col:
            self.field_labels["artist"].grid(row=0, column=0, columnspan=1, sticky="w", padx=px(0, 8), pady=px(3, 1))
            self.entries["artist"].grid(row=1, column=0, columnspan=1, sticky="ew", padx=px(0, 8))
            self.field_labels["album"].grid(row=0, column=1, columnspan=1, sticky="w", padx=0, pady=px(3, 1))
            self.entries["album"].grid(row=1, column=1, columnspan=1, sticky="ew", padx=0)
        else:
            self.field_labels["artist"].grid(row=0, column=0, columnspan=2, sticky="w", padx=0, pady=px(3, 1))
            self.entries["artist"].grid(row=1, column=0, columnspan=2, sticky="ew", padx=0)
            self.field_labels["album"].grid(row=2, column=0, columnspan=2, sticky="w", padx=0, pady=px(3, 1))
            self.entries["album"].grid(row=3, column=0, columnspan=2, sticky="ew", padx=0)
        # Placed here, shown by _selection only when every selected item is music.
        self.genre_label.grid(row=4, column=0, columnspan=1, sticky="w", padx=px(0, 8), pady=px(3, 1))
        self.genre_box.grid(row=5, column=0, columnspan=1, sticky="ew", padx=px(0, 8))
        self.track_label.grid(row=4, column=1, sticky="w", padx=0, pady=px(3, 1))
        self.track_entry.grid(row=5, column=1, sticky="ew", padx=0)
        for widget in (self.genre_label, self.genre_box, self.track_label, self.track_entry):
            widget.grid_remove()

    def _apply_inspector_layout(self, video_mode):
        if video_mode == self._inspector_video:
            return
        self._inspector_video = video_mode
        px = self.px
        self.edit.columnconfigure(0, minsize=px(440 if video_mode else 320))
        self._arrange_meta_fields(video_mode)
        self.hint.configure(wraplength=px(416 if video_mode else 296))

    def set_new_playlist(self, active):
        self.creating_playlist = active
        self.target_label.configure(text=tr("列表名称") if active else tr("传入位置"))
        self.new_list_button.configure(text=tr("取消新建") if active else tr("新建播放列表"))
        if active:
            self.target.grid_remove()
            self.playlist_entry.grid(row=0, column=1, sticky="ew")
            albums = {song.album.strip() for song in self.rows.values()}
            if not self.playlist_entry.get() and len(albums) == 1:
                self.playlist_entry.insert(0, albums.pop())
            self.playlist_entry.focus_set()
            self.playlist_entry.selection_range(0, "end")
        else:
            self.playlist_entry.grid_remove()
            self.target.grid(row=0, column=1, sticky="ew")

    def pick_files(self):
        types = tr_types(ALL_MEDIA_TYPES if self.allow_video else AUDIO_TYPES)
        title = tr("选择音乐、有声书、播客或视频文件") if self.allow_video else tr("选择音乐、有声书或播客文件")
        self.scan(filedialog.askopenfilenames(parent=self, title=title, filetypes=types))

    def pick_folder(self):
        folder = filedialog.askdirectory(parent=self, title=tr("选择媒体文件夹（包含子文件夹）"), mustexist=True)
        if folder:
            self.scan([folder])

    def _drop(self, event):
        if self.scanning:
            return "refuse_drop"
        self.scan(self.tk.splitlist(event.data))
        return "copy"

    def scan(self, paths):
        if self.scanning or not paths:
            return
        self.scanning = True
        self._ready()
        scan_hint = _paths_hint_kind(paths, self.default_kind)
        if not self.rows:
            self._update_table_headings(scan_hint)
            self._apply_inspector_layout(scan_hint == "video")
        self.status.set(tr("正在读取视频信息…") if scan_hint == "video" else tr("正在扫描文件夹和媒体信息…"))
        known = {**self.known, **self.rows}
        messages, cancelled = self.messages, self.cancelled
        default_kind = "music" if (self.default_kind == "podcast" and not self.allow_podcasts) else self.default_kind
        allow_video, video_profile = self.allow_video, self.video_profile
        def worker():
            try:
                result = scan_inputs(paths, known, lambda s: messages.put(("progress", s)), cancelled.is_set,
                                     default_kind=default_kind, video_profile=video_profile, allow_video=allow_video)
            except Exception as exc:
                diagnostics.log.warning("扫描待导入文件失败：%s", exc)
                result = [], [diagnostics.friendly_error(exc)]
            messages.put(("done", result))
        Thread(target=worker, daemon=True).start()
        self.timer = self.after(45, self._poll)

    def _video_mode_for(self, song, *, subtitle, framing):
        norm = normalize_video_framing(framing)
        if subtitle is not None or not norm.is_default:
            return "video-fit", ("video-fit",)
        if song.video_info and self.video_profile and is_native_ipod_video(song.path, song.video_info, self.video_profile):
            mode = song.mode if song.mode in ("video-copy", "video-fit") else "video-copy"
            return mode, ("video-copy", "video-fit")
        return "video-fit", ("video-fit",)

    def _fit_song(self, song, *, apply_default=True):
        """Drop unsupported ALAC/podcast options and apply the default lossless/video presets."""
        updated = song
        if not self.allow_podcasts and updated.media_kind == "podcast":
            updated = replace(updated, media_kind="music", release_date=0)
        if not self.allow_podcasts and updated.media_kind == "video_podcast":
            updated = replace(updated, media_kind="movie", release_date=0)
        if updated.is_video:
            if apply_default:
                framing = VideoFraming(fit=self.video_fit)
                mode, choices = self._video_mode_for(updated, subtitle=updated.subtitle, framing=framing)
                updated = replace(updated, subtitle_font=self.subtitle_font, subtitle_size=self.subtitle_size,
                                  video_framing=framing, mode=mode, choices=choices)
            return updated
        if not self.allow_alac:
            choices = tuple(c for c in updated.choices
                            if supported_audio_mode(c, False, copy_requires_alac=updated.copy_requires_alac) == c) or ("aac",)
            mode = updated.mode if updated.mode in choices else choices[0]
            if (mode, choices) != (updated.mode, updated.choices):
                updated = replace(updated, mode=mode, choices=choices)
            return updated
        if apply_default and self.lossless_mode == "cd" and "alac-cd" in updated.choices and updated.mode != "aac":
            return replace(updated, mode="alac-cd")
        return updated

    def _poll(self):
        self.timer = None
        try:
            while True:
                kind, data = self.messages.get_nowait()
                if kind == "progress":
                    self.status.set(data)
                    continue
                songs, errors = data
                self.errors.extend(errors)
                for song in songs:
                    from_known = song.key in self.known and self.known[song.key] == song
                    song = self._fit_song(song, apply_default=not from_known)
                    key = song.key
                    existing = self.rows.get(key)
                    changed = (existing is None or song.stamp != existing.stamp
                               or (song.cue is not None and (existing.cue is None or song.cue.cue_stamp != existing.cue.cue_stamp)))
                    if changed:
                        self.rows[key] = song
                        self._row(song)
                self.scanning = False
                self._first()
                self._ready()
                if not songs:
                    self.status.set(tr("本次未找到可读取的音频、视频或 CUE 分轨表。") if self.allow_video
                                    else tr("本次未找到可读取的音频文件或 CUE 分轨表。"))
                return
        except Empty:
            self.timer = self.after(55, self._poll)

    def show_errors(self):
        messagebox.showinfo(tr("已跳过的文件"), "\n\n".join(self.errors[:12]) +
                            (tr("\n\n另有 {value} 项。", value=len(self.errors) - 12) if len(self.errors) > 12 else ""), parent=self)

    def _row(self, song):
        if song.is_video and song.valid_preconverted(self.video_profile) is not None:
            mode_text = tr("已预转码 M4V")
        else:
            mode_text = tr(LABELS[song.mode])
        if song.media_kind != "music":
            mode_text = f"{tr(MEDIA_KIND_NAMES.get(song.media_kind, song.media_kind))} · {mode_text}"
        values = (song.title, song.artist, song.album, mode_text)
        iid = str(song.key)
        self.key_by_iid[iid] = song.key
        if self.tree.exists(iid):
            self.tree.item(iid, values=values)
        else:
            self.tree.insert("", "end", iid=iid, values=values)

    def _first(self):
        if self.rows and not self.tree.selection():
            first = str(next(iter(self.rows)))
            self.tree.selection_set(first)
            self.tree.focus(first)
        self._selection()

    def _ready(self):
        theme.stripe(self.tree)
        kind = _batch_kind(self.rows.values()) if self.rows else self._table_kind
        self._update_table_headings(kind)
        count_label = {
            "video": tr("本次共 {n} 部视频", n=len(self.rows)),
            "podcast": tr("本次共 {n} 期播客", n=len(self.rows)),
            "audiobook": tr("本次共 {n} 条有声书", n=len(self.rows)),
            "mixed": tr("本次共 {n} 个项目", n=len(self.rows)),
        }.get(kind, tr("本次共 {n} 首", n=len(self.rows)))
        self.status.set(tr("{count_label}　·　", count_label=count_label) +
                        (tr("设备「{device_name}」", device_name=self.device_name) if self.device_name else tr("可先加入待传，连接可写 iPod 后传入。")))
        for widget in (self.add_files, self.add_folder):
            widget.configure(state="disabled" if self.scanning else "normal")
        self.queue_button.configure(state="normal" if not self.scanning and (self.rows or self.editing) else "disabled")
        self.send_button.configure(state="normal" if self.device_name and self.rows and not self.scanning else "disabled")
        has_missing = any(s.cover is None and not s.is_video for s in self.rows.values())
        self.fetch_missing_button.configure(state="normal" if has_missing and not self.scanning else "disabled")
        if self.errors:
            self.skipped.configure(text=tr("已跳过 {n} 项", n=len(self.errors)))
            self.skipped.pack(side="right")

    def _selection(self, _=None):
        self.selected_paths = tuple(self.key_by_iid[i] for i in self.tree.selection() if i in self.key_by_iid)
        songs = [self.rows[p] for p in self.selected_paths]
        self.loading = True
        try:
            for key in FIELDS:
                values = {getattr(s, key) for s in songs}
                self.values[key].set(values.pop() if len(values) == 1 else "")
                self.entries[key].configure(state="normal" if songs and (key != "title" or len(songs) == 1) else "disabled")
            choices = [k for k in MODE_NAMES if songs and all(k in s.choices for s in songs)]
            if songs and any("alac-fit" in s.choices for s in songs) and all("alac" in s.choices or "alac-fit" in s.choices for s in songs):
                if "alac-fit" not in choices:
                    choices.insert(0, "alac-fit")
            if (songs and any("alac-cd" in s.choices for s in songs)
                    and all(any(m in s.choices for m in ("alac-cd", "alac", "copy")) for s in songs)):
                if "alac-cd" not in choices:
                    choices.append("alac-cd")
            modes = {s.mode for s in songs}
            editable = choices and (len(choices) > 1 or modes != {choices[0]})
            self.mode.configure(values=[tr(MODE_NAMES[k]) for k in choices], state="readonly" if editable else "disabled")
            self.mode.set(tr(MODE_NAMES[modes.pop()]) if len(modes) == 1 else tr("保留各曲设置") if songs else "")

            self._show_preserve_channels(songs)
            all_video = bool(songs) and all(s.is_video for s in songs)
            all_audio = bool(songs) and all(not s.is_video for s in songs)
            if all_video:
                kind_keys = [k for k in VIDEO_KINDS if self.allow_podcasts or k != "video_podcast"]
            elif all_audio:
                kind_keys = ["music", "audiobook", "podcast"] if self.allow_podcasts else ["music", "audiobook"]
            else:
                kind_keys = []
            kinds = {s.media_kind for s in songs}
            kind_editable = len(kind_keys) > 1
            self.kind_box.configure(values=[tr(MEDIA_KIND_NAMES[k]) for k in kind_keys],
                                    state="readonly" if kind_editable else "disabled")
            self.kind_box.set(tr(MEDIA_KIND_NAMES.get(next(iter(kinds)), "")) if len(kinds) == 1 else tr("多项混合") if songs else "")

            # Adapt inspector labels and show optional .srt subtitle bar only for videos.
            if all_video:
                is_tv = kinds == {"tv_show"}
                labels = (tr("剧集标题"), tr("作者/导演"), tr("剧集名称")) if is_tv else (tr("视频标题"), tr("作者/艺人"), tr("专辑/合集"))
            elif kinds == {"podcast"}:
                labels = (tr("单集标题"), tr("主播/作者"), tr("播客节目"))
            elif kinds == {"audiobook"}:
                labels = (tr("章节标题"), tr("作者/朗读者"), tr("书名"))
            else:
                labels = (tr("歌名"), tr("歌手"), tr("专辑"))
            for key, text in zip(FIELDS, labels):
                self.field_labels[key].configure(text=text)
            self._apply_inspector_layout(all_video)
            music = bool(songs) and kinds == {"music"} and all_audio
            genres = {s.genre for s in songs}
            self.genre_value.set(genres.pop() if music and len(genres) == 1 else "")
            one = len(songs) == 1
            self.track_value.set(track_text(songs[0].track_number, songs[0].total_tracks) if music and one else "")
            self.track_entry.configure(state="normal" if one else "disabled")  # each song has its own number
            for widget in (self.genre_label, self.genre_box, self.track_label, self.track_entry):
                widget.grid() if music else widget.grid_remove()
            if all_video:
                self.cover_head.grid_remove()
                self.video_head.grid()
                self.lyrics_row.grid_remove()
                self.settings_link.grid_remove()  # a video's framing and subtitles are set right here
            else:
                self.video_head.grid_remove()
                self.cover_head.grid()
                self.lyrics_row.grid()
                if self.on_open_settings is not None:
                    self.settings_link.grid()
                if self._playing_video:
                    self._stop_playback()
                self._show_lyrics_status(songs)
            if all_video and self.video_profile:
                subs = {s.subtitle for s in songs}
                common_sub = next(iter(subs)) if len(subs) == 1 else None
                sub_text = common_sub.name if common_sub else (tr("多项字幕") if len(subs) > 1 else tr("无"))
                self.sub_label.configure(text=tr("内嵌字幕：{sub_text}", sub_text=sub_text))
                has_sub = any(s.subtitle for s in songs)
                self.sub_clear_btn.configure(state="normal" if has_sub else "disabled")
                self.sub_font_box.configure(state="readonly" if has_sub else "disabled")
                self.sub_size_box.configure(state="readonly" if has_sub else "disabled")
                fonts = {s.subtitle_font for s in songs}
                sizes = {s.subtitle_size for s in songs}
                self.sub_font_box.set(tr(subtitle_font_label(next(iter(fonts)))) if len(fonts) == 1 else tr("多项混合"))
                self.sub_size_box.set(tr(SUBTITLE_SIZES.get(next(iter(sizes)), SUBTITLE_SIZES[DEFAULT_SUBTITLE_SIZE])[0])
                                      if len(sizes) == 1 else tr("多项混合"))
                framings = {normalize_video_framing(s.video_framing) for s in songs}
                if len(framings) == 1:
                    fr = next(iter(framings))
                    self.video_fit_box.set(tr("自定义裁切") if fr.is_custom else tr(VIDEO_FIT_MODES[fr.fit]))
                else:
                    self.video_fit_box.set(tr("多项混合"))
                self.video_fit_box.configure(state="readonly")
                self.video_crop_btn.configure(state="normal" if len(songs) == 1 else "disabled")
                self.sub_row.grid()
                self._show_video_preview(songs)
            else:
                self.sub_row.grid_remove()
                self._show_cover(songs)
                if len(songs) == 1 and not songs[0].is_video:
                    self.audition_button.configure(state="normal")
                    if self._playing_key != songs[0].key:
                        self.audition_button.configure(text=tr("▶ 试听"))
                        self.audition_clock.configure(text="")
                else:
                    self.audition_button.configure(state="disabled", text=tr("▶ 试听"))
                    self.audition_clock.configure(text="")
            self._hint(songs)
        finally:
            self.loading = False

    def _hint(self, songs):
        lines = []
        if len(songs) == 1:
            s = songs[0]
            lines.append(s.display_name)
            missing = [label for i, label in ((1, tr("歌手")), (2, tr("专辑"))) if not s.original_text[i] and getattr(s, FIELDS[i])]
            if missing:
                lines.append(tr("已补全") + tr("、").join(missing))
        elif songs:
            sk = _batch_kind(songs)
            sel_msg = {
                "video": tr("已选 {n} 部视频，修改将应用到所选视频。", n=len(songs)),
                "podcast": tr("已选 {n} 期播客，修改将应用到所选播客。", n=len(songs)),
                "mixed": tr("已选 {n} 项，修改将应用到所选项目。", n=len(songs)),
            }.get(sk, tr("已选 {n} 首，修改将应用到所选歌曲。", n=len(songs)))
            lines.append(sel_msg)
        if not self.allow_alac and songs:
            lines.append(tr("当前机型不支持 ALAC。"))
        if any(s.cue is not None for s in songs):
            lines.append(tr("将按 CUE 自动分轨并转为独立曲目。"))
        if any(s.path.suffix.lower() in DSD_FILES for s in songs):
            lines.append(tr("DSF、DFF 的 DSD 音频会先转换为 PCM。"))
        standard = [s for s in songs if not s.preserve_channels]
        if any(s.mode == "alac-48" for s in standard):
            lines.append(tr("高规格音源统一转为 {value}，最多双声道。", value=tr(LABELS['alac-48'])))
        if any(s.mode == "alac-cd" for s in standard):
            lines.append(tr("将转为 {value}（CD 品质），最多双声道。", value=tr(LABELS['alac-cd'])))
        if any(s.mode == "alac-fit" for s in standard):
            lines.append(tr("兼容转换保留采样率，最多输出双声道。"))
        elif any(s.mode == "aac" for s in standard):
            lines.append(tr("AAC-LC 使用立体声 256 / 单声道 128 kbps。"))
        if any(self._can_preserve_channels(s) and s.preserve_channels for s in songs):
            lines.append(tr("已选保留源声道布局；iPod 原厂固件不保证能播放。"))
        if any(s.is_video for s in songs):
            vinfo = songs[0].video_info if len(songs) == 1 else None
            sub_note = tr("，烧录内嵌字幕") if any(s.subtitle for s in songs) else ""
            fr = normalize_video_framing(songs[0].video_framing) if len(songs) == 1 else None
            frame_note = tr("，{value}", value=fr.summary()) if (fr is not None and not fr.is_default) else ""
            ready_one = songs[0].valid_preconverted(self.video_profile) if len(songs) == 1 else None
            if ready_one is not None:
                lines.append(
                    tr("✓ 已预转码实机成片（{width}×{height} M4V · {value}），导入时将直接写入 iPod 无需重转。", width=ready_one.width, height=ready_one.height, value=format_size(ready_one.size_bytes))
                )
            elif vinfo and self.video_profile:
                action = tr("直传") if songs[0].mode == "video-copy" else tr("适配屏幕 {screen_width}×{screen_height} M4V", screen_width=self.video_profile.screen_width, screen_height=self.video_profile.screen_height)
                lines.append(tr("视频 {width}×{height}（{action}{frame_note}{sub_note}）。", width=vinfo.width, height=vinfo.height, action=action, frame_note=frame_note, sub_note=sub_note))
            elif self.video_profile:
                ready_n = sum(1 for s in songs if s.is_video and s.valid_preconverted(self.video_profile) is not None)
                if ready_n:
                    lines.append(tr("已选视频中有 {ready_n} 部已预转码成片，其余将适配屏幕 {screen_width}×{screen_height} M4V{sub_note}。", ready_n=ready_n, screen_width=self.video_profile.screen_width, screen_height=self.video_profile.screen_height, sub_note=sub_note))
                else:
                    lines.append(tr("视频将适配屏幕 {screen_width}×{screen_height} M4V{frame_note}{sub_note}。", screen_width=self.video_profile.screen_width, screen_height=self.video_profile.screen_height, frame_note=frame_note, sub_note=sub_note))
        if any(s.is_podcast for s in songs):
            lines.append(tr("作为播客导入：开启断点续播、随机播歌自动跳过，并进入原厂「播客」菜单。"))
        if any(s.is_audiobook for s in songs):
            lines.append(tr("作为有声书导入：开启断点续播、随机播歌自动跳过，并进入原厂「有声书」菜单。"))
        if not self.supports_covers and any(s.cover for s in songs):
            lines.append(tr("这台设备不显示封面，封面仍会写进歌曲文件，以后导出到别处时还在。"))
        elif self.supports_covers and self._cover_size and self._cover_size[0] != self._cover_size[1]:
            width, height = self._cover_size
            lines.append(tr("原图 {width}×{height}，将按「{value}」生成设备封面。", width=width, height=height, value=tr(COVER_MODES[self.cover_mode])))
        if not self.supports_lyrics and any(s.lyrics for s in songs if not s.is_video):
            lines.append(tr("当前机型不支持原厂歌词显示。"))
        self.hint.configure(text="\n".join(lines))
        if lines:
            self.hint_box.grid()
        else:
            self.hint_box.grid_remove()

    def _show_cover(self, songs):
        covers = {s.cover for s in songs}
        common = next(iter(covers)) if len(covers) == 1 else None
        note = tr("多张封面") if len(covers) > 1 else tr("无封面")
        self.photo = None
        self.preview_image = None
        self._cover_size = None
        if common:
            try:
                data = common.read()
                self._cover_size = cover_size(data)
                preview = square_cover(data, self.cover_side - self.px(4), self.cover_mode)
                self.preview_image = preview
                self.photo = ImageTk.PhotoImage(preview, master=self)
                note = common.label
            except (OSError, ValueError, MutagenError, Image.DecompressionBombError):
                note = tr("封面无法读取")
        self.canvas.delete("all")
        center = self.cover_side // 2 + 1
        if self.photo:
            item = self.canvas.create_image(center, center, image=self.photo)
            if self.preview_image.width != self.preview_image.height:
                x0, y0, x1, y1 = self.canvas.bbox(item)
                self.canvas.create_rectangle(x0 - 1, y0 - 1, x1, y1, outline=theme.LINE)
        else:
            self.canvas.create_text(center, center, text=tr("多张封面") if len(covers) > 1 else tr("无预览"), fill=theme.MUTED)
        self.cover_name.configure(text=note)
        self.replace_button.configure(state="normal" if songs else "disabled")
        self.clear_button.configure(state="normal" if any(s.cover for s in songs) else "disabled")
        self.search_cover_button.configure(state="normal" if songs else "disabled")

    def change_text(self, field):
        if self.loading or (field == "title" and len(self.selected_paths) != 1):
            return
        value = self.values[field].get()
        for p in self.selected_paths:
            song = self.rows[p]
            updates = {field: value}
            if field == "album" and song.media_kind == "tv_show":
                updates["show"] = value
            self.rows[p] = replace(song, **updates)
            self._row(self.rows[p])

    def change_genre(self):
        if self.loading:
            return
        value = self.genre_value.get()
        for p in self.selected_paths:
            song = self.rows[p]
            if song.media_kind == "music" and not song.is_video and song.genre != value:
                self.rows[p] = replace(song, genre=value)

    def change_track(self):
        if self.loading or len(self.selected_paths) != 1:
            return
        key = self.selected_paths[0]
        song = self.rows[key]
        found = parse_track_text(self.track_value.get())
        if found is None:
            self.status.set(tr("音轨号请填数字，如 3，或带上专辑总轨数，如 3/12。"))
            return
        if song.media_kind == "music" and not song.is_video and found != (song.track_number, song.total_tracks):
            self.rows[key] = replace(song, track_number=found[0], total_tracks=found[1])

    def change_kind(self, _=None):
        selected = next((k for k, v in MEDIA_KIND_NAMES.items() if tr(v) == self.kind_box.get()), None)
        if not selected:
            return
        import time as _time
        now = int(_time.time())
        for p in self.selected_paths:
            song = self.rows[p]
            if song.is_video and selected not in VIDEO_KINDS:
                continue
            if not song.is_video and selected not in ("music", "audiobook", "podcast"):
                continue
            updates = {"media_kind": selected}
            if selected in ("podcast", "video_podcast") and not song.release_date:
                updates["release_date"] = now
            if selected == "tv_show" and not song.show and song.album:
                updates["show"] = song.album
            self.rows[p] = replace(song, **updates)
            self._row(self.rows[p])
        self._ready()
        self._selection()

    def pick_subtitle(self):
        path = filedialog.askopenfilename(parent=self, title=tr("选择外挂字幕（SRT）"), filetypes=[(tr("SRT 字幕"), "*.srt")])
        if path:
            self.set_subtitle(Path(path).resolve())

    def set_subtitle(self, subtitle_path):
        for p in self.selected_paths:
            song = self.rows[p]
            if not song.is_video:
                continue
            mode, choices = self._video_mode_for(song, subtitle=subtitle_path, framing=song.video_framing)
            self.rows[p] = replace(song, subtitle=subtitle_path, mode=mode, choices=choices,
                                   subtitle_font=self.subtitle_font, subtitle_size=self.subtitle_size,
                                   preconverted=None)
            self._row(self.rows[p])
        self._video_key = None
        self._selection()

    def change_video_fit(self, _=None):
        chosen = next((k for k, v in VIDEO_FIT_MODES.items() if tr(v) == self.video_fit_box.get()), None)
        if not chosen:
            return
        self.video_fit = chosen
        if self.on_video_fit is not None:
            self.on_video_fit(chosen)
        new_framing = VideoFraming(fit=chosen)
        for p in self.selected_paths:
            song = self.rows[p]
            if not song.is_video:
                continue
            mode, choices = self._video_mode_for(song, subtitle=song.subtitle, framing=new_framing)
            self.rows[p] = replace(song, video_framing=new_framing, mode=mode, choices=choices, preconverted=None)
            self._row(self.rows[p])
        if self._playing_video and self._video_key in self.rows:
            self._start_inline_video(self.rows[self._video_key], self._video_ts)
        self._video_framing_shown = None
        self._selection()

    def change_subtitle_font(self, _=None):
        chosen = self.sub_font_box.get()
        if chosen == tr("自定义字体…"):
            path = filedialog.askopenfilename(parent=self, title=tr("选择字幕字体文件"),
                                              filetypes=[(tr("字体文件"), "*.ttf *.otf *.ttc")])
            if not path:
                self.sub_font_box.set(tr(subtitle_font_label(self.subtitle_font)))
                return
            key = str(Path(path).resolve())
            self.sub_font_box.set(subtitle_font_label(key))
        else:
            key = next((k for k, lbl in self.font_choices if tr(lbl) == chosen), None)
            if not key:
                return
        self.subtitle_font = key
        for p in self.selected_paths:
            if self.rows[p].is_video:
                self.rows[p] = replace(self.rows[p], subtitle_font=key, preconverted=None)
                self._row(self.rows[p])
        if self.on_subtitle_style:
            self.on_subtitle_style(self.subtitle_font, self.subtitle_size)
        self._video_framing_shown = None
        self._ensure_subtitle_visible_on_preview()
        self._hint([self.rows[p] for p in self.selected_paths])

    def change_subtitle_size(self, _=None):
        chosen = self.sub_size_box.get()
        key = next((k for k, (lbl, _) in SUBTITLE_SIZES.items() if tr(lbl) == chosen), None)
        if not key:
            return
        self.subtitle_size = key
        for p in self.selected_paths:
            if self.rows[p].is_video:
                self.rows[p] = replace(self.rows[p], subtitle_size=key, preconverted=None)
                self._row(self.rows[p])
        if self.on_subtitle_style:
            self.on_subtitle_style(self.subtitle_font, self.subtitle_size)
        self._video_framing_shown = None
        self._ensure_subtitle_visible_on_preview()
        self._hint([self.rows[p] for p in self.selected_paths])

    def _inline_video_source(self, song):
        ready = song.valid_preconverted(self.video_profile) if song is not None else None
        if ready is not None:
            return ready.path, DEFAULT_VIDEO_FRAMING, False
        return song.path, normalize_video_framing(song.video_framing), True

    def _ensure_subtitle_visible_on_preview(self):
        if self._video_cues and not self._playing_video and not active_subtitle_lines(self._video_cues, self._video_ts):
            ts = min(self._video_duration, (self._video_cues[0][0] + self._video_cues[0][1]) / 2.0)
            song = self.rows.get(self._video_key)
            if song is not None:
                self._video_ts = ts
                self.video_pos_var.set(ts)
                self.video_time_lbl.configure(text=f"{format_clock(ts)} / {format_clock(self._video_duration)}")
                src_path, eff_fr, _ = self._inline_video_source(song)
                self._load_video_frame_at(src_path, ts, eff_fr)
                return
        self._redraw_video_frame()

    def _space_preview(self, _=None):
        if len(self.selected_paths) != 1:
            return "break"
        song = self.rows.get(self.selected_paths[0])
        if song is None:
            return "break"
        if song.is_video:
            self.toggle_video_preview()
        else:
            self.toggle_audition()
        return "break"

    def _show_video_preview(self, songs):
        if len(songs) != 1:
            self._stop_playback()
            self._video_key = None
            self._video_framing_shown = None
            self._video_base_frame = None
            self._video_cues = ()
            self.video_preview_image = None
            self.video_canvas.delete("all")
            self.video_canvas.create_text(self.video_box_w // 2, self.video_box_h // 2,
                                          text=tr("已选 {n} 部视频", n=len(songs)), fill=theme.MUTED)
            self.video_play_btn.configure(state="disabled", text=tr("▶ 试看"))
            self.video_popout_btn.configure(state="disabled")
            self.video_slider.configure(state="disabled")
            self.video_time_lbl.configure(text="")
            return
        song = songs[0]
        self.video_play_btn.configure(state="normal")
        self.video_popout_btn.configure(state="normal")
        self.video_slider.configure(state="normal")
        cues = ()
        if song.subtitle and Path(song.subtitle).is_file():
            try:
                cues = parse_srt(song.subtitle)
            except Exception:
                cues = ()
        self._video_cues = cues
        duration = song.video_info.duration if song.video_info else 0.0
        self._video_duration = duration
        self.video_slider.configure(to=max(0.1, duration))

        src_path, eff_fr, _ = self._inline_video_source(song)
        shown_sig = (src_path, eff_fr)
        if self._video_key != song.key:
            self._stop_playback()
            self._video_key = song.key
            self._video_framing_shown = shown_sig
            # Jump to the first subtitle cue midpoint when present so the user sees subtitle styling immediately!
            if cues:
                initial_ts = min(duration, (cues[0][0] + cues[0][1]) / 2.0)
            else:
                initial_ts = min(max(duration * 0.15, 0.5), max(duration - 0.5, 0.0)) if duration > 1.0 else 0.0
            self._video_ts = initial_ts
            self.video_pos_var.set(initial_ts)
            self.video_time_lbl.configure(text=f"{format_clock(initial_ts)} / {format_clock(duration)}")
            self._load_video_frame_at(src_path, initial_ts, eff_fr)
        elif self._video_framing_shown != shown_sig:
            self._video_framing_shown = shown_sig
            if not self._playing_video:
                self._load_video_frame_at(src_path, self._video_ts, eff_fr)
        else:
            self._redraw_video_frame()

    def _load_video_frame_at(self, path, ts, framing=None):
        try:
            self._video_base_frame = extract_screen_frame(path, self.video_profile, ts, framing=framing)
        except Exception:
            self._video_base_frame = None
        self._redraw_video_frame()

    def _redraw_video_frame(self, base_img=None, ts=None):
        img = base_img if base_img is not None else self._video_base_frame
        pos = self._video_ts if ts is None else ts
        self.video_canvas.delete("all")
        if img is None:
            self.video_preview_image = None
            self.video_canvas.create_text(self.video_box_w // 2, self.video_box_h // 2,
                                          text=tr("无法读取画面"), fill=theme.MUTED)
            return
        song = self.rows.get(self._video_key)
        s_font = song.subtitle_font if song else self.subtitle_font
        s_size = song.subtitle_size if song else self.subtitle_size
        overlay_sub = True if song is None else (song.valid_preconverted(self.video_profile) is None)
        lines = active_subtitle_lines(self._video_cues, pos) if overlay_sub else ()
        composed = composite_subtitle(img, lines, subtitle_font=s_font, subtitle_size=s_size) if lines else img.copy()
        self.video_preview_image = composed
        if (composed.width, composed.height) == (self.video_box_w, self.video_box_h):
            disp = composed
        else:
            resamp = Image.Resampling.BILINEAR if self._playing_video else Image.Resampling.LANCZOS
            disp = composed.resize((self.video_box_w, self.video_box_h), resamp)
        self._video_photo = ImageTk.PhotoImage(disp, master=self)
        self.video_canvas.create_image(self.video_box_w // 2, self.video_box_h // 2, image=self._video_photo)

    def _video_drag_start(self, _):
        self._video_dragging = True

    def _on_video_slide(self, val):
        if self._video_dragging:
            ts = float(val)
            self.video_time_lbl.configure(text=f"{format_clock(ts)} / {format_clock(self._video_duration)}")

    def _video_drag_end(self, _):
        self._video_dragging = False
        ts = float(self.video_pos_var.get())
        self._video_ts = ts
        song = self.rows.get(self._video_key)
        if song is None:
            return
        self.video_time_lbl.configure(text=f"{format_clock(ts)} / {format_clock(self._video_duration)}")
        if self._playing_video:
            self._start_inline_video(song, ts)
        else:
            src_path, eff_fr, _ = self._inline_video_source(song)
            self._load_video_frame_at(src_path, ts, eff_fr)

    def open_video_popout(self, *, start_view="screen"):
        key = self._video_key
        song = self.rows.get(key)
        if song is None or not song.is_video:
            return
        self._stop_playback(keep_video_wav=True)
        self.video_play_btn.configure(text=tr("▶ 试看"))

        def apply_framing(new_framing, new_preconverted=None):
            cur = self.rows.get(key)
            if cur is None:
                return
            norm = normalize_video_framing(new_framing)
            mode, choices = self._video_mode_for(cur, subtitle=cur.subtitle, framing=norm)
            self.rows[key] = replace(cur, video_framing=norm, preconverted=new_preconverted,
                                     mode=mode, choices=choices)
            self._row(self.rows[key])
            self._video_framing_shown = None
            self._selection()

        def set_frame_cover(jpeg_bytes, ts):
            cur = self.rows.get(key)
            if cur is None:
                return
            try:
                cover = Cover.from_bytes(jpeg_bytes, tr("视频截帧 · {value}", value=format_clock(ts)))
            except (OSError, ValueError, Image.DecompressionBombError):
                return
            self.rows[key] = replace(cur, cover=cover)
            self._ready()

        VideoPreviewDialog(
            self, path=song.path, title=song.title, profile=self.video_profile,
            subtitle_path=song.subtitle, subtitle_font=song.subtitle_font, subtitle_size=song.subtitle_size,
            framing=song.video_framing, preconverted=song.valid_preconverted(self.video_profile),
            initial_pos=self._video_ts,
            on_apply=apply_framing, on_set_cover=set_frame_cover, start_view=start_view,
        )

    def toggle_video_preview(self):
        song = self.rows.get(self._video_key)
        if song is None or not song.is_video:
            return
        if self._playing_video:
            self._stop_playback(keep_video_wav=True)
            self.video_play_btn.configure(text=tr("▶ 试看"))
            src_path, eff_fr, _ = self._inline_video_source(song)
            self._load_video_frame_at(src_path, self._video_ts, eff_fr)
            return
        start = 0.0 if (self._video_duration > 0 and self._video_ts >= self._video_duration - 0.25) else self._video_ts
        self._start_inline_video(song, start)

    def _start_inline_video(self, song, start_s):
        src_path, eff_fr, _ = self._inline_video_source(song)
        wav_key = (song.key, src_path)
        self._stop_playback(keep_video_wav=(self._video_wav_key == wav_key))
        self._playing_key = song.key
        self._playing_video = True
        self._video_ts = start_s
        self._video_play_start = start_s
        self._video_play_wall = time.monotonic()
        self.video_play_btn.configure(text=tr("⏸ 暂停"))
        scr_w = self.video_profile.screen_width if self.video_profile else CLASSIC_VIDEO.screen_width
        scr_h = self.video_profile.screen_height if self.video_profile else CLASSIC_VIDEO.screen_height
        has_audio = bool(song.video_info and song.video_info.has_audio)
        if has_audio and self._video_wav_key == wav_key and self._video_wav and self._video_wav.is_file():
            self._video_streamer = VideoFrameStreamer(src_path, scr_w, scr_h, start_s=start_s, fps=15,
                                                      framing=eff_fr)
            try:
                self._player.load_wav(self._video_wav, duration_ms=int(self._video_duration * 1000),
                                      start_ms=int(start_s * 1000), autoplay=True)
            except Exception:
                pass
        elif has_audio:
            self._play_gen += 1
            gen = self._play_gen
            self._play_cancel = Event()
            cancel, q = self._play_cancel, self._play_queue
            tmp = tempfile.TemporaryDirectory(prefix="ClassicDrop-vprev-")
            self._player.set_temp_dir(tmp)
            wav_path = Path(tmp.name) / "v.wav"
            def worker():
                try:
                    if decode_audio_wav(src_path, wav_path, cancelled=cancel.is_set) and not cancel.is_set():
                        q.put(("video_wav", gen, song.key, src_path, wav_path, start_s))
                except Exception:
                    if not cancel.is_set():
                        q.put(("video_wav_fail", gen, song.key, src_path, start_s))
            Thread(target=worker, daemon=True).start()
        else:
            self._video_streamer = VideoFrameStreamer(src_path, scr_w, scr_h, start_s=start_s, fps=15,
                                                      framing=eff_fr)
        self._ensure_play_timer()

    def toggle_audition(self):
        if len(self.selected_paths) != 1:
            return
        song = self.rows[self.selected_paths[0]]
        if song.is_video:
            return
        audition = self._audition
        if self._playing_key == song.key and not self._playing_video and audition is not None:
            if audition.state == "playing":
                audition.pause()
                self.audition_button.configure(text=tr("▶ 继续"))
                return
            if audition.state == "paused":
                audition.resume()
                self.audition_button.configure(text=tr("⏸ 暂停"))
                return
        self._stop_playback()
        self._playing_key = song.key
        self._playing_video = False
        self.audition_button.configure(text=tr("准备中…"), state="disabled")
        self.audition_clock.configure(text="")
        dur_s = None
        if song.cue:
            dur_s = (max(0.5, song.cue.end_frames / 75.0 - song.cue.start_seconds)
                     if song.cue.end_frames is not None else None)
        # A few minutes at a time, so a long audiobook or podcast starts at once instead of after a full decode.
        self._audition = ChunkedPlayback(self._player, song.path, start_s=song.cue.start_seconds if song.cue else 0.0,
                                         duration_s=dur_s)
        self._audition.start(0)
        self._ensure_play_timer()

    def _ensure_play_timer(self):
        if self._play_timer is None and self.winfo_exists():
            self._play_timer = self.after(35, self._play_tick)

    def _play_tick(self):
        self._play_timer = None
        if not self.winfo_exists():
            return
        try:
            while True:
                msg = self._play_queue.get_nowait()
                kind, gen = msg[0], msg[1]
                if gen != self._play_gen:
                    continue
                if kind == "video_wav":
                    _, _, key, media_path, wav_path, start_s = msg
                    song = self.rows.get(key)
                    if self._playing_video and self._playing_key == key and song is not None:
                        src_path, eff_fr, _ = self._inline_video_source(song)
                        self._video_wav = wav_path
                        self._video_wav_key = (key, media_path)
                        scr_w = self.video_profile.screen_width if self.video_profile else CLASSIC_VIDEO.screen_width
                        scr_h = self.video_profile.screen_height if self.video_profile else CLASSIC_VIDEO.screen_height
                        self._video_play_start = start_s
                        self._video_play_wall = time.monotonic()
                        self._video_streamer = VideoFrameStreamer(src_path, scr_w, scr_h, start_s=start_s, fps=15,
                                                                  framing=eff_fr)
                        try:
                            self._player.load_wav(wav_path, duration_ms=int(self._video_duration * 1000),
                                                  start_ms=int(start_s * 1000), autoplay=True)
                        except Exception:
                            pass
                elif kind == "video_wav_fail":
                    _, _, key, _media_path, start_s = msg
                    song = self.rows.get(key)
                    if self._playing_video and self._playing_key == key and song is not None:
                        src_path, eff_fr, _ = self._inline_video_source(song)
                        scr_w = self.video_profile.screen_width if self.video_profile else CLASSIC_VIDEO.screen_width
                        scr_h = self.video_profile.screen_height if self.video_profile else CLASSIC_VIDEO.screen_height
                        self._video_play_start = start_s
                        self._video_play_wall = time.monotonic()
                        self._video_streamer = VideoFrameStreamer(src_path, scr_w, scr_h, start_s=start_s, fps=15,
                                                                  framing=eff_fr)
        except Empty:
            pass

        active = False
        if self._playing_video:
            active = True
            if self._video_streamer is not None:
                now_s = (self._player.position_ms / 1000.0 if self._player.state == "playing"
                         else self._video_play_start + (time.monotonic() - self._video_play_wall))
                self._video_ts = now_s
                if not self._video_dragging:
                    self.video_pos_var.set(min(now_s, self._video_duration))
                    self.video_time_lbl.configure(text=f"{format_clock(now_s)} / {format_clock(self._video_duration)}")
                latest = None
                if self._video_pending_frame is not None and self._video_pending_frame[0] <= now_s + 0.03:
                    latest = self._video_pending_frame
                    self._video_pending_frame = None
                while self._video_pending_frame is None:
                    try:
                        cand = self._video_streamer.frames.get_nowait()
                    except Empty:
                        break
                    if cand[0] <= now_s + 0.03:
                        latest = cand
                    else:
                        self._video_pending_frame = cand
                        break
                if latest is not None:
                    self._video_base_frame = latest[1]
                    self._redraw_video_frame(latest[1], latest[0])
                elif self._video_streamer.eof.is_set() and self._video_pending_frame is None and (
                        self._video_duration <= 0 or now_s >= self._video_duration - 0.15):
                    self._stop_playback(keep_video_wav=True)
                    self.video_play_btn.configure(text=tr("▶ 试看"))
                    active = False
        elif self._playing_key is not None and self._audition is not None:
            audition = self._audition
            audition.tick()
            st = audition.state
            if st == "error":
                self.status.set(audition.error)
                self._stop_playback()
                self.audition_button.configure(state="normal", text=tr("▶ 试听"))
                self.audition_clock.configure(text="")
            elif st == "ended":
                self._stop_playback()
                self.audition_button.configure(state="normal", text=tr("▶ 试听"))
                self.audition_clock.configure(text="")
            else:
                active = True
                if audition.ready:
                    if str(self.audition_button["state"]) == "disabled":
                        self.audition_button.configure(state="normal", text=tr("⏸ 暂停"))
                    total = audition.duration_ms / 1000
                    self.audition_clock.configure(
                        text=f"{format_clock(audition.position_ms / 1000)} / "
                             + (format_clock(total) if total else "--:--"))

        if active and self.winfo_exists():
            self._play_timer = self.after(35, self._play_tick)

    def _stop_playback(self, *, keep_video_wav=False):
        self._play_cancel.set()
        if self._audition is not None:
            self._audition.close()
            self._audition = None
        if self._video_streamer is not None:
            self._video_streamer.close()
            self._video_streamer = None
        self._video_pending_frame = None
        self._playing_video = False
        self._playing_key = None
        self._player.stop(keep_temp=keep_video_wav)
        if not keep_video_wav:
            self._video_wav = None
            self._video_wav_key = None

    def change_mode(self, _=None):
        selected = next((k for k, v in MODE_NAMES.items() if tr(v) == self.mode.get()), None)
        if not selected:
            return
        for p in self.selected_paths:
            song = self.rows[p]
            if selected == "alac-fit" and "alac-fit" not in song.choices:
                mode = "alac"
            elif selected == "alac-cd" and "alac-cd" not in song.choices:
                mode = "alac" if "alac" in song.choices else "copy"
            else:
                mode = selected
            if mode in song.choices:
                self.rows[p] = replace(song, mode=mode,
                                       preserve_channels=song.preserve_channels and mode != "copy")
                self._row(self.rows[p])
        songs = [self.rows[p] for p in self.selected_paths]
        self._show_preserve_channels(songs)
        self._hint(songs)

    @staticmethod
    def _can_preserve_channels(song):
        return song.source_channels > 2 and not song.is_video and song.mode in ("aac", *ALAC_MODES)

    def _show_preserve_channels(self, songs):
        eligible = [s for s in songs if self._can_preserve_channels(s)]
        values = {s.preserve_channels for s in eligible}
        self.preserve_channels.set(values == {True})
        self.preserve_channels_check.state(["alternate" if len(values) == 2 else "!alternate"])
        if eligible:
            self.preserve_channels_check.grid()
        else:
            self.preserve_channels_check.grid_remove()

    def change_preserve_channels(self):
        enabled = self.preserve_channels.get()
        if enabled and not messagebox.askokcancel(
                tr("iPod 多声道兼容性"),
                tr("源文件的 5.1 等声道将尽量原样保留，不会自动降为双声道。iPod 原厂固件不保证能播放，多声道文件也不代表 iPod 能输出环绕声。建议先传一首试听；若不能播放，请关闭此选项再转换。\n\n仍要为所选曲目开启吗？"),
                default=messagebox.CANCEL, parent=self):
            self._show_preserve_channels([self.rows[p] for p in self.selected_paths])
            return
        for key in self.selected_paths:
            song = self.rows[key]
            if self._can_preserve_channels(song):
                self.rows[key] = replace(song, preserve_channels=enabled)
        songs = [self.rows[p] for p in self.selected_paths]
        self._show_preserve_channels(songs)
        self._hint(songs)

    def _show_lyrics_status(self, songs):
        audio_songs = [s for s in songs if not s.is_video]
        if len(audio_songs) == 1:
            song = audio_songs[0]
            eff = song.effective_lyrics(self.lyrics_mode)
            if not eff:
                if song.lyrics and self.lyrics_mode == "none" and not song.lyrics_edited:
                    text = tr("歌词：已忽略（当前设为不导入）")
                else:
                    text = tr("歌词：无")
            elif song.lyrics_edited:
                text = tr("歌词：已手动编辑（含时间戳）") if has_timestamps(eff) else tr("歌词：已手动编辑（纯文本）")
            else:
                src = song.lyrics_source or tr("已有歌词")
                if len(src) > 16:
                    src = src[:14] + "…"
                if has_timestamps(song.lyrics):
                    note = tr("将自动清理时间戳") if self.lyrics_mode == "clean" else tr("保留原时间戳")
                    text = tr("歌词：{src}（{note}）", src=src, note=note)
                else:
                    text = tr("歌词：{src}（纯文本）", src=src)
            self.lyrics_label.configure(text=text)
            self.lyrics_edit_btn.configure(state="normal")
            self.lyrics_import_btn.configure(state="normal")
        elif audio_songs:
            with_lyr = sum(1 for s in audio_songs if s.effective_lyrics(self.lyrics_mode))
            self.lyrics_label.configure(text=tr("歌词：{with_lyr}/{n} 首含歌词", with_lyr=with_lyr, n=len(audio_songs)))
            self.lyrics_edit_btn.configure(state="disabled")
            self.lyrics_import_btn.configure(state="disabled")
        else:
            self.lyrics_label.configure(text=tr("歌词：无"))
            self.lyrics_edit_btn.configure(state="disabled")
            self.lyrics_import_btn.configure(state="disabled")

    def edit_lyrics(self):
        if len(self.selected_paths) != 1:
            return
        key = self.selected_paths[0]
        song = self.rows.get(key)
        if not song or song.is_video:
            return
        initial = song.lyrics if song.lyrics_edited else (song.effective_lyrics(self.lyrics_mode) or song.lyrics)

        def saved(new_text):
            self.rows[key] = replace(
                song,
                lyrics=new_text,
                lyrics_source="手动编辑" if new_text else "",
                lyrics_edited=True,
            )
            self._show_lyrics_status([self.rows[key]])

        dialogs.open_lyrics_dialog(
            self, self.px, title=song.title or song.display_name,
            initial_text=initial, source_label=song.lyrics_source, on_save=saved,
        )

    def pick_lyrics_file(self):
        if len(self.selected_paths) != 1:
            return
        key = self.selected_paths[0]
        song = self.rows.get(key)
        if not song or song.is_video:
            return
        chosen = filedialog.askopenfilename(parent=self, title=tr("选择歌词文件（.lrc / .txt）"),
                                            filetypes=tr_types(LYRICS_FILETYPES))
        if not chosen:
            return
        try:
            raw = read_lyrics_file(chosen)
        except Exception as exc:
            messagebox.showerror(tr("读取歌词失败"), str(exc), parent=self)
            return
        self.rows[key] = replace(
            song,
            lyrics=raw,
            lyrics_source=Path(chosen).name,
            lyrics_edited=False,
        )
        self._show_lyrics_status([self.rows[key]])

    def open_settings(self):
        if self.on_open_settings is not None and not self.loading:
            self.on_open_settings(self)

    def apply_setting(self, name, value):
        """A default changed in the 设置 window opened from here; the songs listed here follow it now."""
        if name == "cover_mode" and value in COVER_MODES:
            self._apply_cover_mode(value)
        elif name == "lossless_mode" and value in LOSSLESS_MODES:
            self._apply_lossless_mode(value)
        elif name == "lyrics_mode" and value in LYRICS_MODES:
            self.lyrics_mode = value
            if self.selected_paths:
                self._show_lyrics_status([self.rows[p] for p in self.selected_paths])
        elif name == "video_fit" and value in VIDEO_FIT_MODES:
            self.video_fit = value  # for videos added from now on; those listed keep their own framing
        elif name == "subtitle_font":
            self.subtitle_font = value
        elif name == "subtitle_size" and value in SUBTITLE_SIZES:
            self.subtitle_size = value
        elif name == "cover_region":
            self.cover_region = value

    def _show_cover_mode_note(self):
        if not self.supports_covers:
            text = tr("设备上不显示，封面仍写进文件")
        else:
            text = tr("非正方形封面：{value}", value=tr(COVER_MODES[self.cover_mode]))
        self.cover_mode_note.configure(text=text)

    def _apply_lossless_mode(self, selected):
        self.lossless_mode = selected
        for p, song in list(self.rows.items()):
            if selected == "cd" and "alac-cd" in song.choices and song.mode != "aac":
                self.rows[p] = replace(song, mode="alac-cd")
                self._row(self.rows[p])
            elif selected == "auto" and song.mode == "alac-cd" and song.choices:
                self.rows[p] = replace(song, mode=song.choices[0])
                self._row(self.rows[p])
        self._selection()

    def _apply_cover_mode(self, selected):
        self.cover_mode = selected
        self._show_cover_mode_note()
        songs = [self.rows[p] for p in self.selected_paths]
        self._show_cover(songs)
        self._hint(songs)

    def pick_cover(self):
        path = filedialog.askopenfilename(parent=self, title=tr("选择专辑封面"), filetypes=[(tr("图片"), "*.jpg *.jpeg *.png *.webp *.bmp")])
        if path:
            try:
                self.set_cover(Cover.from_file(path))
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                messagebox.showerror(tr("读取封面"), diagnostics.friendly_error(exc), parent=self)

    def set_cover(self, cover):
        for p in self.selected_paths:
            self.rows[p] = replace(self.rows[p], cover=cover)
        songs = [self.rows[p] for p in self.selected_paths]
        self._show_cover(songs)
        self._hint(songs)
        self._ready()

    def search_cover(self):
        if not self.selected_paths:
            return
        keys = tuple(self.selected_paths)
        songs = [self.rows[p] for p in keys if p in self.rows]
        if not songs:
            return
        artists = [s.artist.strip() for s in songs if s.artist.strip()]
        albums = [s.album.strip() for s in songs if s.album.strip()]
        artist = artists[0] if artists else ""
        album = albums[0] if albums else ""
        title = songs[0].title.strip()
        missing_meta = any(not s.artist.strip() or not s.album.strip() for s in songs)

        def apply_online(data, cand, apply_meta):
            try:
                cover = Cover.from_bytes(data, tr("在线封面 · {source}", source=cand.source))
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                messagebox.showerror(tr("应用在线封面"), diagnostics.friendly_error(exc), parent=self)
                return
            for p in keys:
                if p not in self.rows:
                    continue
                song = self.rows[p]
                updates = {"cover": cover}
                if apply_meta:
                    if cand.artist and (not missing_meta or not song.artist.strip()):
                        updates["artist"] = cand.artist
                    if cand.album and (not missing_meta or not song.album.strip()):
                        updates["album"] = cand.album
                self.rows[p] = replace(song, **updates)
                self._row(self.rows[p])
            self._selection()
            self._ready()

        CoverSearchDialog(self, artist=artist, album=album, title=title,
                          on_apply=apply_online, missing_meta=missing_meta,
                          region=self.cover_region, on_region_change=self._set_cover_region)

    def _set_cover_region(self, region):
        self.cover_region = normalize_region(region)
        if self.on_cover_region is not None:
            self.on_cover_region(self.cover_region)

    def fetch_missing_covers(self):
        if self.scanning:
            return
        groups = {}
        for key, song in self.rows.items():
            if song.cover is not None:
                continue
            album = song.album.strip()
            artist = song.artist.strip()
            group_key = ("album", artist.casefold(), album.casefold()) if album else ("track", key)
            groups.setdefault(group_key, []).append(key)
        if not groups:
            messagebox.showinfo(tr("抓取缺失封面"), tr("本次待导入歌曲都已经拥有封面。"), parent=self)
            return
        targets = []
        for gkey, song_keys in groups.items():
            first = self.rows[song_keys[0]]
            targets.append(AlbumTarget(gkey, first.artist.strip(), first.album.strip(),
                                       first.title.strip(), len(song_keys)))

        def apply_batch(selections, fill_meta):
            applied_songs = 0
            applied_albums = 0
            for gkey, (data, cand) in selections.items():
                song_keys = groups.get(gkey, ())
                if not song_keys:
                    continue
                try:
                    cover = Cover.from_bytes(data, tr("在线封面 · {source}", source=cand.source))
                except (OSError, ValueError, Image.DecompressionBombError):
                    continue
                applied_albums += 1
                for p in song_keys:
                    if p not in self.rows:
                        continue
                    song = self.rows[p]
                    updates = {"cover": cover}
                    if fill_meta:
                        if not song.artist.strip() and cand.artist:
                            updates["artist"] = cand.artist
                        if not song.album.strip() and cand.album:
                            updates["album"] = cand.album
                    self.rows[p] = replace(song, **updates)
                    self._row(self.rows[p])
                    applied_songs += 1
            self._selection()
            self._ready()
            if applied_songs:
                self.status.set(tr("已为 {applied_albums} 张专辑（{applied_songs} 首歌曲）应用在线封面。", applied_albums=applied_albums, applied_songs=applied_songs))

        BatchCoverDialog(self, targets=targets, on_apply=apply_batch, heading=tr("批量抓取缺失封面"),
                         region=self.cover_region, on_region_change=self._set_cover_region)

    def select_all(self, _=None):
        self.tree.selection_set(self.tree.get_children())
        return "break"

    def remove_selected(self, _=None):
        for iid in self.tree.selection():
            key = self.key_by_iid.pop(iid, None)
            if key is not None:
                self.rows.pop(key, None)
            self.tree.delete(iid)
        self._first()
        self._ready()
        return "break"

    def finish(self, direct):
        if self.scanning or (direct and (not self.device_name or not self.rows)) or (not self.rows and not self.editing):
            return
        if str(self.track_entry.cget("state")) == "normal" and self.track_entry.winfo_ismapped() \
                and parse_track_text(self.track_value.get()) is None:
            messagebox.showerror(tr("歌曲信息"), tr("音轨号请填数字，如 3，或带上专辑总轨数，如 3/12。"), parent=self)
            self.track_entry.focus_set()
            return
        changes = {}
        for key, song in self.rows.items():
            fields = {field: getattr(song, field).strip() for field in FIELDS}
            if not fields["title"] or any(any(ord(c) < 32 for c in value) for value in fields.values()):
                self.tree.selection_set(str(key))
                self.tree.see(str(key))
                if song.is_video:
                    err_title, err_field = tr("视频信息"), tr("视频标题")
                elif song.is_podcast:
                    err_title, err_field = tr("播客信息"), tr("单集标题")
                else:
                    err_title, err_field = tr("歌曲信息"), tr("歌名")
                messagebox.showerror(err_title, tr("请填写{err_field}，并使用单行文字。\n{display_name}", err_field=err_field, display_name=song.display_name), parent=self)
                return
            changes[key] = replace(song, **fields, genre=" ".join(song.genre.split()))
        target = self.targets[self.target.current()][0]
        if self.creating_playlist and changes:
            try:
                target = NewPlaylist(validate_playlist_name(self.snapshot, self.playlist_entry.get()))
            except ValueError as exc:
                self.status.set(str(exc))
                self.playlist_entry.focus_set()
                self.playlist_entry.selection_range(0, "end")
                return
        self.result = (changes, target, direct)
        self.cancel()

    def cancel(self):
        self.cancelled.set()
        self._stop_playback()
        for value, trace_id in getattr(self, "_value_traces", ()):
            try:
                value.trace_remove("write", trace_id)
            except tk.TclError:
                pass
        self._value_traces = []
        if self._play_timer is not None:
            try:
                self.after_cancel(self._play_timer)
            except tk.TclError:
                pass
            self._play_timer = None
        if self.timer is not None:
            self.after_cancel(self.timer)
        theme.release_tk_vars(self)
        self.destroy()
        self.on_close(self.result)
