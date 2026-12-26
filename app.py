import ctypes
import json
from dataclasses import replace
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import webbrowser
import tkinter as tk
from tkinter import filedialog, font as tkfont, messagebox, simpledialog, ttk

BASE = Path(__file__).resolve().parent
if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(BASE / "vendor"))

from PIL import Image, ImageTk
from tkinterdnd2 import TkinterDnD  # noqa: F401  (the tests create their windows through app.TkinterDnD)
from audio_convert import DEFAULT_LOSSLESS_MODE, LABELS, LOSSLESS_MODES
from cover_dialog import BatchCoverDialog, CoverSearchDialog
from coverflow import CoverFlow
from device_identity import describe
import device_backup
import diagnostics
import i18n
import space
import dialogs
from duplicates import DEFAULT_DUPLICATE_MODE, DUPLICATE_MODES, DuplicateResolutionDialog, find_duplicates
import encoders
import mac_update
from import_dialog import ALL_MEDIA_TYPES, AUDIO_TYPES, ImportDialog, MEDIA_KIND_NAMES, NewPlaylist, playlist_targets
from media_player import AudioPlayer, ChunkedPlayback, VideoPreviewDialog, format_clock
import native_photos
from online_covers import AlbumTarget, normalize_region
from photo_panel import PhotoPanel
from podcast_dialog import PodcastFeedDialog
from ratings import RatingMixin
from settings_dialog import SettingsDialog
from transfer_panel import TransferPanel
import theme
from library import (CDB, DB, SD, UNSIGNABLE_REASONS, Device, MediaType, PlaylistKind, editable_playlist,
                     inside, is_audiobook, is_managed_media, is_music, is_podcast, is_video, listening,
                     move_playlist_entries, playlist_edit, readonly_explanation, readonly_log_detail, readonly_message,
                     shuffle_issue_lines, album_artist_suggestion, album_mates, one_release, split_albums,
                     with_album_artist,
                     reclassify_tracks, rename_device, rename_playlist)
from lyrics import (DEFAULT_LYRICS_MODE, LYRICS_MODES, read_embedded_lyrics, supports_embedded_lyrics)
from native_covers import COVER_MODES, DEFAULT_COVER_MODE, device_covers, load_cover, square_cover
from transfer import (MANUAL_BACKUP_KEEP, PartialTransfer, apply_device_covers, backup_summary, can_recover_incomplete_shuffle,
                      export_tracks, format_bytes, has_pending_recovery, library_swap_pending, prune_backups, recover_interrupted,
                      repair_missing_database, scan_device_lyrics, transfer, transfer_with_duplicates,
                      update_device_lyrics)
from updates import PROJECT_URL, Release, check_for_updates, download_update, issue_url, plain_notes, release_history, version_key
from version import __version__
from video_convert import (CLASSIC_VIDEO, DEFAULT_SUBTITLE_FONT, DEFAULT_SUBTITLE_SIZE,
                           DEFAULT_VIDEO_FIT, SUBTITLE_SIZES, VIDEO_FIT_MODES, cleanup_video_cache)
import cpuarch
from progress import Cancelled, share as progress_share
import system
from i18n import tr, tr_types, trc

BACKUPS = system.DATA / "Backups"
SETTINGS = BACKUPS.with_name("settings.json")
MOD = system.MOD


def _asset_path(*parts):
    base = Path(getattr(sys, "_MEIPASS", BASE))
    candidate = base.joinpath(*parts)
    if candidate.is_file():
        return candidate
    return BASE.joinpath(*parts)


def _has_library(path):
    # A commit cut off while swapping the library leaves none of the three, only its journal.
    return ((path / DB).is_file() or (path / CDB).is_file() or (path / SD).is_file()
            or library_swap_pending(path))


def discover():
    return [d for d in system.volumes() if _has_library(d)]


def _guid_hex(dev):
    return dev.guid.hex() if dev and dev.guid else None


def _disabled(window):
    # "-disabled" is a Windows-only wm attribute; macOS gets modality from grab_set() in the dialog.
    return system.WINDOWS and window.attributes("-disabled")


def _media_batch_kind(songs):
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


# How a batch of each kind is counted and named in messages.
# The queue's first column: ticked items go to the iPod with 传入 iPod, unticked ones stay in the queue.
CHECK_COLUMN, CHECK_ON, CHECK_OFF = "✓", "☑", "☐"


BATCH_WORDS = {
    "music": ("首", "歌曲"),
    "video": ("部", "视频"),
    "podcast": ("期", "播客"),
    "audiobook": ("条", "有声书"),
    "mixed": ("项", "内容"),
}


def _counted(kind, count):
    """'3 部视频' or '2 条有声书'. Songs and mixed batches go without the noun: '5 首', '4 项'.

    In English '3 videos', '5 songs'.
    """
    unit, noun = BATCH_WORDS[kind]
    if i18n.english():
        return f"{count} {_unit(kind, count)}"
    return f"{count} {unit}" + ("" if kind in ("music", "mixed") else noun)


def _unit(kind, count):
    """The counter word after a number of items of kind: 首 in Chinese, song or songs in English."""
    return tr(BATCH_WORDS[kind][0], n=count)


def _noun(kind):
    """What follows the counter word in Chinese (首歌曲); in English the counter word already says it."""
    return "" if i18n.english() else BATCH_WORDS[kind][1]


class App(RatingMixin):
    def __init__(self, window, browse="all", settings=None, check_updates=False, watch_devices=False):
        """settings is the file that remembers the theme and browsing mode. Without it nothing is read or saved.

        check_updates asks GitHub for a newer release shortly after start. watch_devices notices an iPod being
        plugged in or pulled without the user pressing 刷新.
        """
        self.window = window
        self._watching = watch_devices
        self._volumes_seen = None
        self._shuffle_rebuild_ok = set()  # (root, iTunesSD digest) the user agreed to rebuild from what could be read
        self._looking_at_volumes = False
        self.latest_update = self.update_dialog = self.feedback_dialog = self.support_dialog = None
        self.settings_dialog = None
        self.history_stamp = 0
        self.settings = settings
        saved = {}
        if settings:
            try:
                saved = json.loads(Path(settings).read_text(encoding="utf8"))
            except (OSError, ValueError):
                pass
        saved = saved if isinstance(saved, dict) else {}
        theme.use(saved.get("theme") if saved.get("theme") in theme.THEMES else "light")
        language = saved.get("language") if saved.get("language") in i18n.LANGUAGES else i18n.DEFAULT_LANGUAGE
        if settings:
            i18n.use(language)  # without a settings file (the tests) the language stays as it is
        if saved.get("browse") in ("all", "album", "artist"):
            browse = saved["browse"]
        cover_mode = saved.get("cover_mode") if saved.get("cover_mode") in COVER_MODES else DEFAULT_COVER_MODE
        cover_region = normalize_region(saved.get("cover_region"))
        lossless_mode = saved.get("lossless_mode") if saved.get("lossless_mode") in LOSSLESS_MODES else DEFAULT_LOSSLESS_MODE
        duplicate_mode = saved.get("duplicate_mode") if saved.get("duplicate_mode") in DUPLICATE_MODES else DEFAULT_DUPLICATE_MODE
        lyrics_mode = saved.get("lyrics_mode") if saved.get("lyrics_mode") in LYRICS_MODES else DEFAULT_LYRICS_MODE
        subtitle_font = (saved.get("subtitle_font")
                         if isinstance(saved.get("subtitle_font"), str) and saved.get("subtitle_font")
                         else DEFAULT_SUBTITLE_FONT)
        subtitle_size = saved.get("subtitle_size") if saved.get("subtitle_size") in SUBTITLE_SIZES else DEFAULT_SUBTITLE_SIZE
        video_fit = saved.get("video_fit") if saved.get("video_fit") in VIDEO_FIT_MODES else DEFAULT_VIDEO_FIT
        confirmed = saved.get("confirmed_unverified")
        confirmed_unverified = set(x for x in confirmed if isinstance(x, str)) if isinstance(confirmed, list) else set()
        temp_dir = saved.get("temp_dir") if isinstance(saved.get("temp_dir"), str) else ""
        self.backup_folder = saved.get("backup_folder") if isinstance(saved.get("backup_folder"), str) else ""
        self.backup_layout = (saved.get("backup_layout") if saved.get("backup_layout") in device_backup.LAYOUTS
                              else device_backup.DEFAULT_LAYOUT)
        if temp_dir:
            try:
                space.apply_temp_folder(temp_dir)
            except ValueError as exc:
                space.apply_temp_folder("")
                diagnostics.log.warning("设置的临时文件夹不可用，暂用系统默认：%s", exc)
        px = self.px = theme.scaler(window)
        window.title(tr("ClassicDrop · iPod 音乐管理"))
        width = min(px(1100), window.winfo_screenwidth() - px(28))
        height = min(px(780), window.winfo_screenheight() - px(68))
        window.geometry(f"{width}x{height}")
        window.minsize(min(width, px(810)), min(height, px(505)))
        if (BASE / "ClassicDrop.ico").exists():
            if system.WINDOWS:
                window.iconbitmap(default=str(BASE / "ClassicDrop.ico"))
            theme.ICON = BASE / "ClassicDrop.ico"
        window.option_add("*Font", (theme.FONT, 10))
        if settings:
            cleanup_video_cache()
        self.device = None
        self.photo_lib = None
        self.pending = {}
        self.unchecked = set()  # pending keys the user unticked: kept in the queue, left out of 传入 iPod
        self.queue_target = None
        self.target_keys = [None]
        self.view = "library"
        self.browse = browse
        self.cover_mode = cover_mode
        self.cover_region = cover_region
        self.lossless_mode = lossless_mode
        self.duplicate_mode = duplicate_mode
        self.lyrics_mode = lyrics_mode
        self.subtitle_font = subtitle_font
        self.subtitle_size = subtitle_size
        self.video_fit = video_fit
        self.confirmed_unverified = confirmed_unverified
        self.temp_dir = temp_dir  # "" for the system's temp folder
        self.language = language
        self.audio_player = AudioPlayer()
        self._playback = None  # the ChunkedPlayback feeding audio_player
        self._play_meta = None
        self._play_dragging = False
        self._video_dialog = None
        self.group = self.album = None
        self.album_rows = {}
        self.group_keys = []
        self.group_shown = None
        self.group_arts = {}
        self.group_art_rows = {}
        self.group_loaded_iids = set()
        self.group_paint_after = None
        self.nav_full, self.group_full = {}, {}  # complete texts of the sidebar and album-list rows that are cut
        self.covers, self.cover_reads, self.sharp_covers, self.cover_thumbs = {}, {}, {}, {}
        self.nav_shown = self.columns_shown = self.usage = None
        self.listening = {}
        self.pending_ratings = {}
        self.rating_timer = self.hover_row = self._slot_glyphs = None
        self.cover_images = {}
        self.cover_pending = set()
        self.cover_stamp = 0
        self.cover_lock = Lock()
        self.busy = False
        self.events = Queue()
        self.search = tk.StringVar()
        self.status = tk.StringVar(value=tr("连接 iPod 后点「刷新」，或选择 iPod 的根目录。"))
        self.render_version = 0
        self.search_after = self.progress_after = None
        self.keys = []
        self.rows = {}
        self._layout()
        self._search_trace = self.search.trace_add("write", self._search_changed)
        window.bind("<Destroy>", self._on_window_destroy, add="+")
        self.render()
        self._poll_after = window.after(65, self._poll)
        self._title_after = window.after(120, theme.title_bar, window)
        self._update_after = window.after(1500, self.check_updates) if check_updates else None
        self._watch_after = window.after(2000, self._watch_devices) if watch_devices else None
        window.protocol("WM_DELETE_WINDOW", self.close)
        window.report_callback_exception = self._callback_error

    def _callback_error(self, kind, exc, tb):
        diagnostics.remember(str(exc) or kind.__name__, exc)

    def _layout(self):
        w = self.window
        px = self.px
        theme.apply(w, px)
        w.configure(bg=theme.SURFACE)
        w.columnconfigure(1, weight=1)
        w.rowconfigure(0, weight=1)
        side = tk.Frame(w, width=px(210), bg=theme.SIDE)
        side.grid(row=0, column=0, sticky="nsew")
        side.grid_propagate(False)
        side.columnconfigure(0, weight=1)
        side.rowconfigure(3, weight=1)
        card = tk.Frame(side, bg=theme.SURFACE, highlightthickness=1, highlightbackground=theme.LINE)
        card.grid(row=1, sticky="ew", padx=px(14), pady=px(20, 0))
        card.columnconfigure(1, weight=1)
        self.players = {}
        self.device_picture = tk.Label(card, bg=theme.SURFACE)
        self.device_picture.grid(row=0, column=0, rowspan=3, sticky="n", padx=px(11, 0), pady=px(11, 0))
        self.device_name = tk.Label(card, text=tr("尚未连接"), font=(theme.FONT, 12, "bold"), bg=theme.SURFACE, fg=theme.NAVY,
                                    wraplength=px(112), anchor="w", justify="left")
        self.device_name.grid(row=0, column=1, sticky="ew", padx=px(9, 10), pady=px(9, 1))
        self.device_name.bind("<Double-1>", lambda _: self.change_device_name())
        state = tk.Frame(card, bg=theme.SURFACE)
        state.grid(row=1, column=1, sticky="ew", padx=px(10, 10))
        self.device_model = tk.Label(card, bg=theme.SURFACE, fg=theme.MUTED, font=(theme.FONT, 8), anchor="w", justify="left")
        self.device_model.grid(row=2, column=1, sticky="new", padx=px(10, 10), pady=px(2, 0))
        self.device_badge = tk.Label(state, font=(theme.FONT, 8), padx=px(6), pady=px(1))
        self.device_badge.bind("<Button-1>", lambda _: self.explain_readonly())
        self.device_info = tk.Label(state, bg=theme.SURFACE, fg=theme.MUTED, font=(theme.FONT, 9))
        self.device_info.pack(side="left")
        self.capacity = tk.Frame(card, bg=theme.SURFACE)
        self.capacity.grid(row=3, columnspan=2, sticky="ew", padx=px(12), pady=px(9, 0))
        track = tk.Frame(self.capacity, bg=theme.LINE, height=px(4))
        track.pack(fill="x")
        self.capacity_fill = tk.Frame(track, bg=theme.BLUE)
        self.capacity_text = tk.Label(self.capacity, bg=theme.SURFACE, fg=theme.MUTED, font=(theme.FONT, 8))
        self.capacity_text.pack(anchor="w", pady=px(3, 0))
        device_actions = tk.Frame(card, bg=theme.SURFACE)
        device_actions.grid(row=4, columnspan=2, sticky="ew", padx=px(11), pady=px(10, 11))
        device_actions.columnconfigure(0, weight=1)
        ttk.Button(device_actions, text=tr("选择设备"), command=self.pick_device).grid(row=0, column=0, sticky="ew", padx=px(0, 5))
        ttk.Button(device_actions, text=tr("刷新"), command=self.refresh).grid(row=0, column=1)
        self.eject_button = ttk.Button(device_actions, text=tr("弹出设备"), command=self.eject)
        self.eject_button.grid(row=1, columnspan=2, sticky="ew", pady=px(5, 0))
        tk.Label(side, text=tr("资料库"), font=(theme.FONT, 9), bg=theme.SIDE, fg=theme.MUTED).grid(row=2, sticky="w", padx=px(20), pady=px(16, 0))
        nav_box = tk.Frame(side, bg=theme.SIDE)
        nav_box.grid(row=3, sticky="nsew", padx=px(10), pady=px(5, 10))
        nav_box.columnconfigure(0, weight=1)
        nav_box.rowconfigure(0, weight=1)
        self.nav = ttk.Treeview(nav_box, style="Nav.Treeview", show="tree", selectmode="browse", columns=("count",))
        self.nav.column("#0", stretch=True, minwidth=px(60))
        self.nav.column("count", width=px(54), stretch=False, anchor="e")
        self._nav_count_font = tkfont.Font(root=w, font=(theme.FONT, 10))
        self.nav.tag_configure("group", foreground=theme.MUTED, font=(theme.FONT, 9))
        self.nav.grid(row=0, column=0, sticky="nsew")
        # Many playlists or a short window: without a scrollbar nothing shows that the list goes on.
        self.nav_scroll = ttk.Scrollbar(nav_box, orient="vertical", style="Side.Vertical.TScrollbar",
                                        command=self.nav.yview)
        self.nav.configure(yscrollcommand=self._on_nav_yscroll)
        self.nav.bind("<<TreeviewSelect>>", self.navigate)
        theme.hover_rows(self.nav, theme.NAV_HOVER)
        theme.cell_tips(self.nav, px, text=lambda row, _column: self.nav_full.get(row, ""))
        self.new_list = ttk.Button(side, text=tr("＋ 新建播放列表"), command=self.change_playlist)
        self.new_list.grid(row=4, sticky="ew", padx=px(18), pady=px(0, 4))
        self.tools_button = ttk.Button(side, text=tr("工具与备份 ▾"), command=self.tools_menu)
        self.tools_button.grid(row=5, sticky="ew", padx=px(18), pady=px(3, 13))
        body = tk.Frame(w, bg=theme.SURFACE)
        body.grid(row=0, column=1, sticky="nsew", padx=px(22), pady=px(20, 16))
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)
        head = tk.Frame(body, bg=theme.SURFACE)
        head.grid(row=0, sticky="ew")
        self.heading = tk.Label(head, font=(theme.FONT, 19, "bold"), bg=theme.SURFACE, fg=theme.NAVY)
        self.heading.pack(side="left")
        self.counter = tk.Label(head, font=(theme.FONT, 10), bg=theme.SURFACE, fg=theme.MUTED)
        self.counter.pack(side="left", padx=px(10), anchor="s", pady=px(4))
        self.find = ttk.Entry(head, textvariable=self.search, width=30)
        self.find.pack(side="right")
        self.find_hint = theme.Placeholder(self.find, self.search, tr("搜索歌名、歌手、专辑"), px)
        self.media_tools = tools = tk.Frame(body, bg=theme.SURFACE)
        tools.grid(row=1, sticky="ew", pady=px(14, 9))
        tools.columnconfigure(0, weight=1)
        self.browse_bar = tk.Frame(tools, bg=theme.SURFACE)
        self.browse_bar.grid(row=0, column=1)
        self.browse_buttons = {}
        for mode, label in (("all", tr("全部")), ("album", trc("browse", "专辑")), ("artist", trc("browse", "歌手"))):
            button = ttk.Button(self.browse_bar, text=label, style="Tool.TButton", command=lambda m=mode: self.set_browse(m))
            button.pack(side="left", padx=px(0, 2))
            self.browse_buttons[mode] = button
        self.play_button = ttk.Button(tools, text=tr("▶ 试听"), command=self.play_selected)
        self.play_button.grid(row=0, column=2, padx=px(8, 0))
        self.actions = ttk.Button(tools, text=tr("选中项操作 ▾"), command=self.action_menu)
        self.actions.grid(row=0, column=3, padx=px(6, 0))
        self.queue_bar = tk.Frame(tools, bg=theme.SURFACE)
        self.queue_bar.grid(row=0, column=0, sticky="ew")
        # When the window is narrow the 传入位置 box gives up room first, then its label goes; the buttons on
        # either side always keep their full width (packed in a row, the last one used to shrink to nothing).
        self.preview_button = ttk.Button(self.queue_bar, text=tr("预览与编辑"), command=self.edit_pending)
        self.preview_button.grid(row=0, column=0)
        self.target_label = tk.Label(self.queue_bar, text=tr("传入位置"), bg=theme.SURFACE, fg=theme.MUTED)
        self.target_label.grid(row=0, column=1, padx=px(12, 5))
        self.target = ttk.Combobox(self.queue_bar, state="readonly", width=19)
        self.target.grid(row=0, column=2, sticky="ew")
        self.target.bind("<<ComboboxSelected>>", self.choose_target)
        self.queue_new_list = ttk.Button(self.queue_bar, text=tr("新建播放列表"), command=lambda: self.edit_pending(new_playlist=True))
        self.queue_new_list.grid(row=0, column=3, padx=px(5))
        # The empty last column takes nearly all spare room, so the box keeps its size in a wide window and is
        # the only thing that shrinks in a narrow one.
        self.queue_bar.columnconfigure(2, weight=1, minsize=px(118))
        self.queue_bar.columnconfigure(4, weight=1000)
        self.queue_bar.bind("<Configure>", self._fit_queue_bar)
        self.list_bar = tk.Frame(tools, bg=theme.SURFACE)
        self.list_bar.grid(row=0, column=0, sticky="w")
        for label, func in ((tr("上移"), lambda: self.manage_list("up")), (tr("下移"), lambda: self.manage_list("down")),
                            (tr("移出歌单"), lambda: self.change_playlist(self.view, True)),
                            (tr("改名"), lambda: self.manage_list("rename")), (tr("删除歌单"), lambda: self.manage_list("delete"))):
            ttk.Button(self.list_bar, text=label, style="Tool.TButton", command=func).pack(side="left", padx=px(0, 5))
        self.add_to_list = ttk.Button(tools, text=tr("加入播放列表 ▾"), command=self.playlist_menu)
        self.add_to_list.grid(row=0, column=0, sticky="w")
        self.media_content = content = tk.Frame(body, bg=theme.SURFACE)
        content.grid(row=2, sticky="nsew")
        content.columnconfigure(1, weight=1)
        content.rowconfigure(0, weight=1)
        self.photo_panel = PhotoPanel(
            body, px,
            on_add_files=self.pick_photos,
            on_add_folder=self.pick_photo_folder,
            on_drop_paths=self.import_photo_paths,
            on_new_album=self.new_photo_album,
            on_rename_album=self.rename_photo_album_ui,
            on_delete_album=self.delete_photo_album_ui,
            on_export=self.export_selected_photos,
            on_delete=self.delete_selected_photos,
        )
        self.photo_panel.grid(row=2, sticky="nsew")
        self.photo_panel.grid_remove()
        self.group_pane = tk.Frame(content, bg=theme.LINE, padx=1, pady=1, width=px(236))
        self.group_pane.grid(row=0, column=0, sticky="nsew", padx=px(0, 10))
        self.group_pane.grid_propagate(False)
        self.group_pane.columnconfigure(0, weight=1)
        self.group_pane.rowconfigure(0, weight=1)
        self.groups = ttk.Treeview(self.group_pane, style="Group.Treeview", show="tree", selectmode="browse")
        self.group_scroll = group_scroll = ttk.Scrollbar(self.group_pane, orient="vertical", command=self.groups.yview)
        self.groups.configure(yscrollcommand=self._on_groups_yscroll)
        self.groups.grid(row=0, column=0, sticky="nsew")
        group_scroll.grid(row=0, column=1, sticky="ns")
        self.groups.bind("<<TreeviewSelect>>", self.choose_group)
        self.groups.bind("<Configure>", lambda _: self._schedule_group_covers())
        if system.MAC:
            self.groups.bind("<Button-2>", self.group_context_click)
            self.groups.bind("<Control-Button-1>", self.group_context_click)
        else:
            self.groups.bind("<Button-3>", self.group_context_click)
        theme.hover_rows(self.groups, theme.STRIPE)
        theme.cell_tips(self.groups, px, text=lambda row, _column: self.group_full.get(row, ""))
        self.no_cover = ImageTk.PhotoImage(theme.blank_cover(px(40)), master=w)
        right = tk.Frame(content, bg=theme.SURFACE)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        self.flow = CoverFlow(right, px, picture=self._flow_picture, on_pick=self.choose_album, wanted=self._want_covers)
        self.flow.grid(row=0, sticky="ew", pady=px(0, 10))
        content.bind("<Configure>", self._fit_flow, add="+")
        holder = tk.Frame(right, bg=theme.LINE, padx=1, pady=1)
        holder.grid(row=1, sticky="nsew")
        holder.columnconfigure(0, weight=1)
        holder.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(holder, show="headings", selectmode="extended")
        bar = ttk.Scrollbar(holder, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.tag_configure("odd", background=theme.STRIPE)
        self.tree.grid(row=0, column=0, sticky="nsew")
        bar.grid(row=0, column=1, sticky="ns")
        self.empty = tk.Label(self.tree, bg=theme.SURFACE, fg=theme.MUTED, justify="center", font=(theme.FONT, 11))
        self.tree.bind("<Button-1>", self._table_click)
        self.tree.bind("<Motion>", self._rating_hover)
        self.tree.bind("<Leave>", lambda _: self._rating_hover(None))
        if system.MAC:
            self.tree.bind("<Button-2>", self.context_click)
            self.tree.bind("<Control-Button-1>", self.context_click)
        else:
            self.tree.bind("<Button-3>", self.context_click)
        self.tree.bind("<Double-1>", lambda _: self.edit_pending() if self.view == "queue" else self.edit_tags())
        self.tree.bind(f"<{MOD}-a>", self.select_all)
        self.tree.bind("<Delete>", self.delete_key)
        self.tree.bind("<space>", self._space_play)
        self.tree.bind("<<TreeviewSelect>>", self._picked)
        theme.cell_tips(self.tree, px)
        w.bind(f"<{MOD}-f>", lambda _: self.find.focus_set())
        w.bind(f"<{MOD}-o>", lambda _: self.pick_files())
        w.bind(f"<{MOD}-Return>", lambda _: self.send())
        w.bind("<F5>", lambda _: self.refresh())
        w.bind("<F2>", lambda _: self.change_device_name())
        w.bind(f"<{MOD}-comma>", lambda _: self.open_settings())
        theme.enable_file_drop((w, self.tree, self.empty), self.drop_files)
        self.player_bar = tk.Frame(body, bg=theme.BAR, highlightthickness=1, highlightbackground=theme.LINE,
                                   padx=px(10), pady=px(6))
        self.player_bar.grid(row=3, sticky="ew", pady=px(8, 0))
        self.player_bar.columnconfigure(2, weight=1)
        self.player_toggle_btn = ttk.Button(self.player_bar, text=tr("⏸ 暂停"), width=7, command=self.toggle_playback)
        self.player_toggle_btn.grid(row=0, column=0, padx=px(0, 6))
        self.player_stop_btn = ttk.Button(self.player_bar, text=tr("■ 停止"), width=6, command=self.stop_playback)
        self.player_stop_btn.grid(row=0, column=1, padx=px(0, 10))
        self.player_title = tk.Label(self.player_bar, text="", bg=theme.BAR, fg=theme.NAVY,
                                     font=(theme.FONT, 9, "bold"), anchor="w")
        self.player_title.grid(row=0, column=2, sticky="ew", padx=px(0, 10))
        self.player_pos_var = tk.DoubleVar(w, 0.0)
        self.player_slider = ttk.Scale(self.player_bar, from_=0.0, to=1.0, variable=self.player_pos_var,
                                       orient="horizontal", length=px(200), command=self._on_player_slide,
                                       style="Bar.Horizontal.TScale")
        self.player_slider.grid(row=0, column=3, padx=px(0, 10))
        self.player_slider.bind("<ButtonPress-1>", self._player_drag_start)
        self.player_slider.bind("<ButtonRelease-1>", self._player_drag_end)
        self.player_clock = tk.Label(self.player_bar, text="0:00 / 0:00", bg=theme.BAR, fg=theme.MUTED,
                                     font=(theme.FONT, 9))
        self.player_clock.grid(row=0, column=4)
        self.player_bar.grid_remove()
        self.transfer_panel = TransferPanel(body, px, on_cancel=self._cancel_transfer,
                                            on_done=lambda: self.transfer_panel.hide(),
                                            on_eject=self._eject_after_transfer,
                                            on_failures=self._show_transfer_failures)
        self.transfer_panel.grid(row=4, sticky="ew", pady=px(8, 0))
        self.transfer_panel.grid_remove()
        foot = tk.Frame(body, bg=theme.SURFACE)
        foot.grid(row=5, sticky="ew", pady=px(12, 0))
        ttk.Button(foot, text=tr("添加歌曲"), command=self.pick_files).pack(side="left")
        ttk.Button(foot, text=tr("导入文件夹"), command=self.pick_folder).pack(side="left", padx=px(6, 0))
        self.podcast_button = ttk.Button(foot, text=tr("播客与有声书"), command=self.open_podcast_rss)
        self.podcast_button.pack(side="left", padx=px(6, 0))
        self.send_button = ttk.Button(foot, style="Accent.TButton", command=self.send)
        self.send_button.pack(side="right")
        self.progress = ttk.Progressbar(foot, mode="indeterminate", length=px(180))
        statusbar = tk.Frame(w, bg=theme.BAR)
        statusbar.grid(row=1, columnspan=2, sticky="ew")
        note = self.rating_note = tk.Frame(statusbar, bg=theme.BAR)
        self.rating_count = tk.Label(note, bg=theme.BAR, fg=theme.MUTED, font=(theme.FONT, 9))
        self.rating_count.pack(side="left", padx=px(16, 0))
        undo = tk.Label(note, text=tr("撤销"), bg=theme.BAR, fg=theme.BLUE, cursor="hand2", font=(theme.FONT, 9))
        undo.pack(side="left", padx=px(6, 0))
        undo.bind("<Button-1>", lambda _: self._undo_ratings())
        tk.Label(statusbar, textvariable=self.status, bg=theme.BAR, fg=theme.MUTED, anchor="w",
                 padx=px(16), pady=px(6), font=(theme.FONT, 9)).pack(side="left", fill="x", expand=True)
        links = tk.Frame(statusbar, bg=theme.BAR)
        links.pack(side="right", padx=px(0, 14))
        def link(text, action):
            label = tk.Label(links, text=text, bg=theme.BAR, fg=theme.MUTED, cursor="hand2", font=(theme.FONT, 9))
            label.bind("<Button-1>", lambda _: action())
            label.bind("<Enter>", lambda _: label.configure(fg=theme.BLUE))
            label.bind("<Leave>", lambda _: label.configure(fg=theme.MUTED))
            return label
        self.support_link = link(tr("请我喝一杯"), self.open_support)
        self.support_link.pack(side="left", padx=px(0, 14))
        self.github_link = link("GitHub", lambda: webbrowser.open(PROJECT_URL, new=2))
        self.github_link.pack(side="left", padx=px(0, 14))
        self.feedback_link = link(tr("反馈"), self.open_feedback)
        self.feedback_link.pack(side="left", padx=px(0, 14))
        self.version_link = link("v" + __version__, self.open_versions)
        self.version_link.pack(side="left")
        # Shown beside the version number while a newer release is waiting.
        self.update_dot = tk.Label(links, text="●", bg=theme.BAR, fg=theme.ALERT, cursor="hand2", font=(theme.FONT, 7))
        self.update_dot.bind("<Button-1>", lambda _: self.open_versions())
        self._offer_update()

    def _on_nav_yscroll(self, first, last):
        """Show the sidebar's scrollbar only while the list is longer than its room."""
        self.nav_scroll.set(first, last)
        if float(first) <= 0.0 and float(last) >= 1.0:
            self.nav_scroll.grid_remove()
        else:
            self.nav_scroll.grid(row=0, column=1, sticky="ns")

    def _fit_flow(self, event=None):
        """Let the cover strip shrink in a short window so that the song table keeps about seven rows."""
        if event is not None and event.widget is not self.media_content:
            return
        room = self.media_content.winfo_height()
        if room <= 1:
            return
        px = self.px
        height = max(px(104), min(px(236), room - px(10) - px(262)))
        if int(self.flow.cget("height")) != height:
            self.flow.configure(height=height)

    def _search_changed(self, *_):
        if self.search_after:
            self.window.after_cancel(self.search_after)
        def delayed():
            self.search_after = None
            self.render()
        self.search_after = self.window.after(100, delayed)

    def _commit_ratings(self, dev, report, ratings):
        transfer(dev, [], BACKUPS, report, ratings=ratings)

    def _work(self, status, function, done, *, panel_title=None, on_error=None, panel_error_title=None):
        """Run function(report) in the background and done(result) on the interface thread.

        With panel_title the transfer panel opens and follows the work instead of the small bar in the footer.
        If supplied, on_error() runs on the interface thread before the error prompt.
        """
        if self.busy:
            return
        self.stop_playback()
        self.busy = True
        self.status.set(status)
        self._buttons()
        self._panel_error_title = panel_error_title
        self._backup_failures = None  # set again by a backup's own result; a later send shows its own list
        if panel_title:
            self.transfer_panel.start(panel_title)
        else:
            self.progress_after = self.window.after(300, self._show_progress)
        diagnostics.log.info("%s", status)
        def report(text):
            diagnostics.log.info("%s", text)
            self.events.put(("status", text))
        def worker():
            with self.cover_lock:
                pass  # let a cover that is being read finish before the device is used
            try:
                result = function(report)
                self.events.put(("done", (done, result)))
            except Exception as exc:
                raw = str(exc) or type(exc).__name__
                diagnostics.remember(raw, exc)
                self.events.put(("error", (on_error, diagnostics.friendly_error(exc))))
        Thread(target=worker, daemon=True).start()

    def _show_error(self, title, message):
        messagebox.showerror(title, tr("{message}\n\n如需反馈，点窗口右下角的「反馈」，报错信息会自动附上。", message=message),
                             parent=self.window)

    def _fail(self, title, message, exc=None):
        raw = (str(exc) or message) if exc is not None else message
        diagnostics.remember(raw, exc)
        shown = diagnostics.friendly_error(exc) if exc is not None else message
        self._show_error(title, shown)

    def _show_progress(self):
        self.progress_after = None
        self.progress.pack(side="right", padx=self.px(0, 14))
        if str(self.progress["mode"]) == "indeterminate":
            if float(self.progress["maximum"]) != 100:
                self.progress.configure(maximum=100, value=0)
            self.progress.start(18)

    def _track_progress(self, text):
        """The bar follows the numbers a Progress line carries; any other line makes it run indeterminate."""
        fraction, step, total = (getattr(text, name, None) for name in ("fraction", "step", "total"))
        if fraction is not None:
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=100, value=round(fraction * 100))
        elif step is not None and total:
            self.progress.stop()
            self.progress.configure(mode="determinate", maximum=total, value=max(0.0, min(step - 0.5, total)))
        else:
            if str(self.progress["mode"]) != "indeterminate" or float(self.progress["maximum"]) != 100:
                self.progress.stop()
                self.progress.configure(mode="indeterminate", maximum=100, value=0)
            if self.progress.winfo_manager():
                self.progress.start(18)

    def _end_progress(self):
        if self.progress_after:
            self.window.after_cancel(self.progress_after)
            self.progress_after = None
        self.progress.stop()
        self.progress.configure(mode="indeterminate", maximum=100, value=0)
        self.progress.pack_forget()

    def _poll(self):
        try:
            try:
                while True:
                    kind, data = self.events.get_nowait()
                    if kind == "status":
                        self.status.set(data)
                        if self.transfer_panel.running:
                            self.transfer_panel.update_line(data)
                        else:
                            self._track_progress(data)
                    elif kind == "update":
                        self._update_checked(*data)
                    elif kind == "history":
                        self._history_arrived(*data)
                    elif kind == "volumes":
                        self._looking_at_volumes = False
                        self._volumes_changed(*data)
                    elif kind == "cover":
                        stamp, art, image = data
                        self.cover_pending.discard(art)
                        if stamp == self.cover_stamp and image is not None:
                            self.sharp_covers[art] = image
                            if image:
                                self.flow.refresh(art)
                    else:
                        self.busy = False
                        self._end_progress()
                        self._buttons()
                        if kind == "done":
                            diagnostics.log.info("操作完成")
                            callback, result = data
                            callback(result)
                        else:
                            on_error, data = data
                            if on_error is not None:
                                on_error()
                            self.status.set(tr("操作未完成，请查看提示。"))
                            if self.transfer_panel.running:
                                self.transfer_panel.finish(getattr(self, "_panel_error_title", None) or tr("传输未完成"),
                                                           data, ok=False)
                            self._show_error("ClassicDrop", data)
            except Empty:
                pass
            self._tick_player()
        finally:
            if self.window.winfo_exists():
                self._poll_after = self.window.after(65, self._poll)

    def _buttons(self):
        writable = self.device and self.device.writable and not self.busy
        can_eject = bool(self.device and self.device.usb_instance and not self.busy)
        self.eject_button.configure(state="normal" if can_eject else "disabled")
        self.transfer_panel.set_eject_state(can_eject)
        chosen = len(self.pending) - len(self.unchecked & set(self.pending))
        allowed = writable and chosen
        # Photos go to the iPod as soon as they are added; 传入 iPod is only for the queue, so it is hidden there.
        if self.view == "photos":
            self.send_button.pack_forget()
        elif not self.send_button.winfo_manager():
            self.send_button.pack(side="right", **({"before": self.progress} if self.progress.winfo_manager() else {}))
        self.send_button.configure(text=tr("传入 iPod  ({chosen})", chosen=chosen) if self.pending else tr("传入 iPod"),
                                   state="normal" if allowed else "disabled")
        self.new_list.configure(state="normal" if writable else "disabled")
        self.podcast_button.configure(state="normal" if not self.busy and (not self.device or getattr(self.device, "supports_podcasts", True)) else "disabled")
        self.preview_button.configure(state="normal" if self.pending and not self.busy else "disabled")
        self.queue_new_list.configure(state="normal" if self.pending and not self.busy else "disabled")
        self.target.configure(state="readonly" if not self.busy and len(self.target_keys) > 1 else "disabled")
        selected = bool(self.tree.selection())
        self.add_to_list.configure(state="normal" if writable and selected else "disabled")
        sel_items = self.selected() if self.view != "photos" else []
        first_sel = sel_items[0] if sel_items else None
        sel_is_video = bool(
            first_sel is not None and (
                (self.view == "queue" and first_sel in self.pending and self.pending[first_sel].is_video)
                or (self.view != "queue" and is_video(first_sel))
            )
        )
        self.play_button.configure(
            text=tr("▶ 试看") if sel_is_video else tr("▶ 试听"),
            state="normal" if (not self.busy and bool(sel_items)) else "disabled",
        )
        for i, button in enumerate(self.list_bar.winfo_children()):
            # Reordering works on the whole playlist, so it waits until the album or artist filter is cleared.
            button.configure(state="normal" if writable and (i >= 3 or selected) and (i >= 2 or self.browse == "all")
                             else "disabled")

    def choose_target(self, _):
        index = self.target.current()
        self.queue_target = self.target_keys[index] if index >= 0 else None

    def refresh(self, after=None):
        self._flush_ratings(lambda: self._refresh(after))

    def _refresh(self, after=None):
        if self.busy:
            return
        if self.device and self.device.root.is_dir() and _has_library(self.device.root):
            self.load(self.device.root, after_load=after)
        else:
            self.device = None
            self.render()
            def found(drives):
                if len(drives) == 1:
                    self.load(drives[0], after_load=after)
                    return
                elif drives:
                    self.status.set(tr("检测到多台 iPod，请点「选择设备」指定盘符。"))
                else:
                    self.status.set(tr("未发现 iPod。请用数据线连接并启用磁盘使用，然后刷新。"))
                if after:
                    after()
            self._work(tr("正在查找 iPod…"), lambda _: discover(), found)

    def _watch_devices(self):
        """Every two seconds, see in the background which volumes there are and whether a new one is an iPod.

        Listing volumes does not touch the disks. Only a volume that has just appeared is looked into.
        """
        try:
            if not (self.busy or _disabled(self.window) or self._looking_at_volumes):
                self._looking_at_volumes = True
                seen = self._volumes_seen

                def look():
                    try:
                        volumes = set(system.volumes())
                        found = [v for v in sorted(volumes - seen) if _has_library(v)] if seen is not None else []
                    except Exception:  # a volume vanishing in the middle of the listing is not worth a report
                        volumes, found = None, []
                    self.events.put(("volumes", (volumes, found)))

                Thread(target=look, daemon=True).start()
        finally:
            if self._watching and self.window.winfo_exists():
                self._watch_after = self.window.after(2000, self._watch_devices)

    def _volumes_changed(self, volumes, found):
        """volumes is what is mounted now; found are the iPods among the volumes that were not there before."""
        if volumes is None or self.busy or _disabled(self.window):
            return  # not recorded, so the same change shows again on the next look
        seen, self._volumes_seen = self._volumes_seen, volumes
        dev = self.device
        if dev is not None and seen is not None and dev.root in seen and dev.root not in volumes:
            name = dev.library.snapshot.device_name or "iPod"
            self.stop_playback()
            self.pending_ratings = {}
            self._cancel_rating_timer()
            self._show_pending()
            self.device = None
            if not isinstance(self.queue_target, NewPlaylist):
                self.queue_target = None
            self.render()
            self.status.set(tr("「{name}」已断开。", name=name))
        # Removal and insertion can arrive in the same poll. The next poll already considers found seen.
        if self.device is None and len(found) == 1:
            self.load(found[0])

    def pick_device(self):
        if not self.busy:
            folder = filedialog.askdirectory(title=tr("选择包含 iPod_Control 的设备根目录"), parent=self.window)
            if folder:
                self.load(folder)

    def eject(self):
        self._flush_ratings(self._eject)

    def _eject(self):
        dev = self.device
        if self.busy or not dev or not dev.usb_instance:
            return
        name = dev.library.snapshot.device_name or "iPod"
        def removed(_):
            self.device = None
            if not isinstance(self.queue_target, NewPlaylist):
                self.queue_target = None
            self.render()
            self.status.set(tr("「{name}」已安全弹出，可以拔下数据线。", name=name))
        # _work logs the status; keep the personal device name only in the UI after ejection.
        self._work(tr("正在安全弹出「{name}」…", name="iPod"), lambda _: dev.eject(), removed)

    def load(self, folder, guid=None, status=None, after_load=None, *, reload_covers=True):
        self._flush_ratings(lambda: self._load(folder, guid, status, after_load, reload_covers=reload_covers))

    def _load(self, folder, guid=None, status=None, after_load=None, *, reload_covers=True):
        if self.busy:
            return
        old = self.device
        resolved = Path(folder).resolve()
        if (not old or old.root != resolved) and not isinstance(self.queue_target, NewPlaylist):
            self.queue_target = None
        if old and old.root != resolved:
            self.view = "library"
        if guid is None and old and old.guid and old.root == resolved:
            saved = old.guid.hex()
        else:
            saved = None
        same_guid = guid is None or (old is not None and old.guid is not None and guid.lower() == old.guid.hex())
        light = not reload_covers and same_guid and old is not None and old.root == resolved
        # Keep the same read-only view available if a manually entered GUID fails.
        if not (guid and old and not old.writable and old.root == resolved):
            self.device = None
        self._buttons()
        side = self.px(40)
        def read(_):
            # A power cut inside the final library swap leaves no library to open. Put it back first.
            repaired = repair_missing_database(folder, BACKUPS)
            device = None
            if light:
                device = old.reload()
            else:
                if saved:
                    try:
                        device = Device.open(folder, saved)
                    except ValueError:
                        pass
                device = device or Device.open(folder, guid)
            if (device.readonly_reason == "shuffle_incomplete" and device.shuffle_rebuildable
                    and (device.root, device.shuffle_sd_digest) in self._shuffle_rebuild_ok):
                device = device.accept_shuffle_rebuild()  # agreed earlier this run, the iTunesSD is unchanged
            # Asking a sleeping disk for its free space can take seconds, so it is done here, off the interface.
            try:
                usage = shutil.disk_usage(device.root) if system.is_volume_root(device.root) else None
            except OSError:
                usage = None
            covers_bundle = None
            if not light:
                small, large = device_covers(device)
                thumbs = {}
                for art, image in small.items():
                    try:
                        if image.width <= 0 or image.height <= 0:
                            continue
                        if image.width == image.height:
                            thumbs[art] = image.resize((side, side), Image.Resampling.LANCZOS)
                        else:
                            fitted = image.copy()
                            fitted.thumbnail((side, side), Image.Resampling.LANCZOS)
                            box = Image.new("RGBA", (side, side), (0, 0, 0, 0))
                            box.paste(fitted.convert("RGBA"), ((side - fitted.width) // 2, (side - fitted.height) // 2))
                            thumbs[art] = box
                    except Exception:
                        continue
                covers_bundle = (small, large, thumbs)
            photo_lib = None
            if getattr(device, "supports_photos", False) or (device.root / native_photos.PHOTO_DB).is_file():
                try:
                    _, photo_lib = native_photos.load_photo_library(device)
                except Exception as exc:
                    diagnostics.log.warning("读取 iPod 照片库失败：%s", exc)
                    photo_lib = None
            return device, usage, covers_bundle, listening(device), photo_lib, repaired
        def loaded(result):
            device, usage, covers_bundle, heard, photo_lib, repaired = result
            self._hide_device(device)
            self.device = device
            self.photo_lib = photo_lib
            self.usage, self.listening = usage, heard
            self.group_shown = None
            if covers_bundle is not None:
                self._clear_group_cover_images()
                self.covers, self.cover_reads, self.cover_thumbs = covers_bundle
                self.sharp_covers, self.cover_images = {}, {}
                self.cover_pending.clear()
                self.cover_stamp += 1
                self.flow.forget()
            self.render()
            message = status or tr("曲库已读取。")
            if not status and device.profile and not device.profile.proven:
                message = (tr("已读取 {name} 的曲库。这个机型尚未经真机验证，每次改动前的曲库都会备份在电脑上，传歌后请在 iPod 上核对。", name=device.profile.name))
            if not device.writable:
                message = readonly_message(device)
            if repaired == "forward":
                message = tr("上次写入在替换曲库的最后一步中断，已把校验过的新曲库放回原位。")
            elif repaired == "back":
                message = tr("上次写入在替换曲库的最后一步中断，已用电脑上的备份还原原曲库。")
            if has_pending_recovery(device.root):
                message += tr(" 检测到中断记录，请先点「工具与备份 → 恢复中断操作」。")
            self.status.set(message)
            if after_load:
                after_load()
        self.render(keep_view=True)
        self._work(tr("正在读取 iPod 曲库…"), read, loaded)

    def _confirm_unverified_write(self, dev=None):
        """Show a one-time risk confirmation before the first write to an unverified iPod model."""
        dev = self.device if dev is None else dev
        profile = getattr(dev, "profile", None)
        if dev is None or profile is None or profile.proven:
            return True
        key = f"{profile.family}|{profile.generation or ''}"
        if key in self.confirmed_unverified:
            return True
        model_label = describe(profile) or profile.name
        ok = messagebox.askyesno(
            tr("未真机验证机型确认"),
            (tr("当前连接的「{model_label}」尚未经过开发者真机完整验证，程序按开源协议规范和机型目录进行写入。\n\n建议首次使用时先只传入 1～2 首测试歌曲，安全弹出后在 iPod 上核对能否正常看到、播放和显示封面，确认无误后再批量导入。\n\n每次改动前的曲库索引都会自动备份在电脑上；是否继续本次写入？", model_label=model_label)),
            icon="warning", default="no", parent=self.window,
        )
        if not ok:
            self.status.set(tr("已取消写入未验证机型。"))
            return False
        self.confirmed_unverified.add(key)
        self._remember()
        return True

    def explain_readonly(self):
        dev = self.device
        if dev and not dev.writable:
            messagebox.showinfo(tr("当前为只读"), readonly_explanation(dev), parent=self.window)

    def _hide_device(self, dev):
        """The serial, FireWire GUID and device name must never reach the log or the feedback report."""
        name = dev.library.snapshot.device_name or ""
        generic = {"ipod", "ipod classic", (dev.profile.name if dev.profile else "").lower()}
        values = [name if name.strip().lower() not in generic else "", dev.usb_instance or "", *dev.disk_ids,
                  *getattr(dev, "secrets", ())]
        if dev.guid:
            values.append(dev.guid.hex())
        diagnostics.hide(*values)
        model = describe(dev.profile) or tr("未知机型")
        if getattr(dev, "writable", bool(dev.guid)):
            diagnostics.log.info("已识别设备：%s（可写入）", model)
        else:
            diagnostics.log.info("已识别设备：%s（只读，%s）", model, readonly_log_detail(dev))

    def navigate(self, _):
        chosen = self.nav.selection()
        if not chosen:
            return
        if chosen[0] == "group":
            at = self.keys.index(self.view) if self.view in self.keys else 0
            offset = getattr(self, "_playlist_offset", 2)
            self.nav.selection_set(str(offset if at < offset else max(0, offset - 1)))
            return
        key = self.keys[int(chosen[0])]
        if key != self.view:
            self.view = key
            self.group = self.album = None
            self.search.set("")
            self.render()

    def set_browse(self, mode):
        if mode != self.browse:
            self.browse, self.group, self.album = mode, None, None
            self._remember()
            self.render()

    def _remember(self):
        if self.settings:
            try:
                Path(self.settings).parent.mkdir(parents=True, exist_ok=True)
                Path(self.settings).write_text(
                    json.dumps({"theme": theme.CURRENT, "browse": self.browse,
                                "cover_mode": self.cover_mode, "cover_region": self.cover_region,
                                "lossless_mode": self.lossless_mode,
                                "duplicate_mode": self.duplicate_mode, "lyrics_mode": self.lyrics_mode,
                                "subtitle_font": self.subtitle_font, "subtitle_size": self.subtitle_size,
                                "video_fit": self.video_fit, "temp_dir": self.temp_dir,
                                "language": self.language,
                                "backup_folder": self.backup_folder, "backup_layout": self.backup_layout,
                                "confirmed_unverified": sorted(self.confirmed_unverified)}),
                    encoding="utf8")
            except OSError:
                pass

    def set_subtitle_style(self, font, size, *, from_dialog=False):
        if not isinstance(font, str) or not font or size not in SUBTITLE_SIZES:
            return
        if (font, size) == (self.subtitle_font, self.subtitle_size):
            return
        if self.busy or (not from_dialog and _disabled(self.window)):
            return
        self.subtitle_font = font
        self.subtitle_size = size
        self._remember()

    def set_video_fit(self, mode, *, from_dialog=False):
        if mode == self.video_fit or mode not in VIDEO_FIT_MODES or self.busy or (not from_dialog and _disabled(self.window)):
            return
        self.video_fit = mode
        self._remember()

    def set_cover_mode(self, mode, *, from_dialog=False):
        if mode == self.cover_mode or mode not in COVER_MODES or self.busy or (not from_dialog and _disabled(self.window)):
            return
        self.cover_mode = mode
        self._remember()
        if not from_dialog:
            self.status.set(tr("非正方形封面已设为：{value}（对后续传入和补齐的封面生效）。", value=tr(COVER_MODES[mode])))

    def set_cover_region(self, region):
        normalized = normalize_region(region)
        if normalized == self.cover_region:
            return
        self.cover_region = normalized
        self._remember()

    def set_lossless_mode(self, mode, *, from_dialog=False):
        if mode == self.lossless_mode or mode not in LOSSLESS_MODES or self.busy or (not from_dialog and _disabled(self.window)):
            return
        self.lossless_mode = mode
        self._remember()
        if not from_dialog:
            self.status.set(tr("无损默认规格已设为：{value}（对后续导入的无损歌曲生效）。", value=tr(LOSSLESS_MODES[mode])))

    def set_duplicate_mode(self, mode, *, from_dialog=False):
        if mode == self.duplicate_mode or mode not in DUPLICATE_MODES or self.busy or (not from_dialog and _disabled(self.window)):
            return
        self.duplicate_mode = mode
        self._remember()
        if not from_dialog:
            self.status.set(tr("重复歌曲处理已设为：{value}。", value=tr(DUPLICATE_MODES[mode])))

    def set_lyrics_mode(self, mode, *, from_dialog=False):
        if mode == self.lyrics_mode or mode not in LYRICS_MODES or self.busy or (not from_dialog and _disabled(self.window)):
            return
        self.lyrics_mode = mode
        self._remember()
        if not from_dialog:
            self.status.set(tr("歌词处理已设为：{value}（对后续传入的歌曲生效）。", value=tr(LYRICS_MODES[mode])))

    def set_temp_dir(self, path, *, from_dialog=False):
        """Stage converted songs and covers in path ("" for the system default). Returns an error, or None."""
        path = str(path or "").strip()
        if self.busy or (not from_dialog and _disabled(self.window)):
            return tr("正在处理其他任务，请完成后再更改临时文件夹。")
        forbidden = [self.device.root] if self.device is not None else []
        try:
            folder = space.check_temp_folder(path, forbidden=forbidden) if path else None
        except ValueError as exc:
            return str(exc)
        value = str(folder) if folder else ""
        space.apply_temp_folder(value)
        if value != self.temp_dir:
            self.temp_dir = value
            self._remember()
        return None

    def temp_dir_status(self):
        """(folder in use, free bytes or None, note) for the 设置 window."""
        folder = space.temp_folder()
        note = ""
        if self.temp_dir and Path(self.temp_dir) != folder:
            note = tr("找不到设置的文件夹（{temp_dir}），暂用系统默认。", temp_dir=self.temp_dir)
        return folder, space.free_space(folder), note

    def open_settings(self, import_dialog=None):
        """The 设置 window, over the main window or over the import preview it was opened from."""
        dialog = self.settings_dialog
        if dialog is not None and dialog.winfo_exists():
            dialog.lift()
            dialog.focus_set()
            return dialog
        if import_dialog is None and _disabled(self.window):
            return None  # another window has the main one disabled; it opens 设置 itself when it can
        parent = import_dialog if import_dialog is not None else self.window

        def closed():
            self.settings_dialog = None

        self.settings_dialog = SettingsDialog(parent, self, import_dialog=import_dialog, on_close=closed)
        return self.settings_dialog

    def set_theme(self, name):
        if name == theme.CURRENT or name not in theme.THEMES or self.busy or _disabled(self.window):
            return
        theme.use(name)
        self._remember()
        self._rebuild()

    def set_language(self, choice, *, from_dialog=False):
        """跟随系统, 简体中文 or English; the window is built again in that language, as for a theme."""
        if choice == self.language or choice not in i18n.LANGUAGES or self.busy:
            return
        if not from_dialog and _disabled(self.window):
            return
        before = i18n.current()
        self.language = choice
        self._remember()
        if i18n.use(choice) != before:
            self.window.after(20, self._rebuild)

    def _rebuild(self):
        """Lay the main window out again from the same state, for a new theme or language."""
        reopen = self.settings_dialog is not None and self.settings_dialog.winfo_exists()
        if reopen:
            self.settings_dialog.destroy()
        self.settings_dialog = None
        self.stop_playback()
        self._cancel_group_paint()
        self.cover_images.clear()
        self.group_arts.clear()
        self.group_art_rows.clear()
        self.group_loaded_iids.clear()
        # Colours and text are fixed when a widget is made, so the window is laid out again from the same state.
        for child in self.window.winfo_children():
            child.destroy()
        self.group_shown = self.nav_shown = self.columns_shown = None
        self._layout()
        self.render()
        self._show_pending()
        theme.title_bar(self.window)
        if reopen:
            self.open_settings()  # it went with the old widgets; bring it back in the new colours

    def _picked(self, _):
        self._buttons()
        chosen = self.tree.selection()
        if self.album_rows and chosen and chosen[0] in self.rows:
            album = self.rows[chosen[0]][0].album.strip()
            if album != self.album and album in self.album_rows:
                self.album = album
                self.flow.show(self.flow.items, album)

    def choose_group(self, _):
        chosen = self.groups.selection()
        at = self.groups.index(chosen[0]) if chosen else -1
        if not 0 <= at < len(self.group_keys):
            return
        group = self.group_keys[at]
        if self.browse == "album":
            self.choose_album(group)
        elif group != self.group:
            self.group, self.album = group, None
            self.render()

    def choose_album(self, album):
        if album == self.album:
            return
        self.album = album
        if self.browse != "all":
            self.render()
        elif album in self.album_rows:
            # The whole list stays in view: bring the album forward and jump to its first song.
            self.flow.show(self.flow.items, album)
            row = self.album_rows[album]
            if self.tree.exists(row):
                self.tree.selection_set(row)
                self.tree.see(row)

    def _albums(self, rows):
        found = {}
        for row in rows:
            found.setdefault(row[0].album.strip(), []).append(row)
        return {name: found[name] for name in sorted(found, key=lambda name: (not name, name.casefold()))}

    @staticmethod
    def _album_detail(tracks):
        artists = {t.artist.strip() for t in tracks}
        return ((artists.pop() or tr("未知歌手")) if len(artists) == 1 else tr("多位歌手")) + tr(" · {n} 首", n=len(tracks))

    def _show_strip(self, albums):
        if self.album not in albums:
            self.album = next(iter(albums), None)
        self.flow.show([(name, name or tr("未知专辑"), self._album_detail([row[0] for row in members]),
                         self._art([row[0] for row in members])) for name, members in albums.items()], self.album)

    def _art(self, tracks):
        return next((t.artwork_id for t in tracks if t.artwork_id in self.covers), 0)

    def _cover(self, tracks):
        art = self._art(tracks)
        return self._group_photo(art)

    def _group_photo(self, art):
        if not art or art not in self.cover_thumbs:
            return self.no_cover
        if art in self.cover_images:
            self.cover_images[art] = self.cover_images.pop(art)
            return self.cover_images[art]
        photo = theme.safe_photo(self.cover_thumbs[art], self.window)
        if photo is None:
            return self.no_cover
        self.cover_images[art] = photo
        return photo

    def _cancel_group_paint(self):
        if self.group_paint_after is not None:
            try:
                self.window.after_cancel(self.group_paint_after)
            except tk.TclError:
                pass
            self.group_paint_after = None

    def _clear_group_cover_images(self):
        self._cancel_group_paint()
        if hasattr(self, "groups") and self.groups.winfo_exists():
            for iid in list(self.group_loaded_iids):
                if self.groups.exists(iid):
                    try:
                        self.groups.item(iid, image=self.no_cover)
                    except tk.TclError:
                        pass
        self.group_loaded_iids.clear()
        self.cover_images.clear()

    def _on_groups_yscroll(self, first, last):
        self.group_scroll.set(first, last)
        self._schedule_group_covers()

    def _schedule_group_covers(self):
        if self.group_paint_after is None and self.group_arts and self.window.winfo_exists():
            self.group_paint_after = self.window.after_idle(self._paint_visible_groups)

    def _paint_visible_groups(self, *, max_cache=200, keep_cache=140):
        """Materialize PhotoImages ONLY for visible left-pane album/artist rows to stay far below Windows' 10k GDI limit."""
        self.group_paint_after = None
        if not self.group_arts or not self.groups.winfo_exists():
            return
        items = self.groups.get_children()
        total = len(items)
        if not total:
            return
        try:
            first, last = self.groups.yview()
        except tk.TclError:
            first, last = 0.0, 1.0
        # Before first layout on large libraries, yview() reports (0.0, 1.0); anchor around selection instead.
        if last - first >= 0.99 and total > 40:
            sel = self.groups.selection()
            anchor = self.groups.index(sel[0]) if sel and self.groups.exists(sel[0]) else 0
            start = max(0, anchor - 20)
            end = min(total, anchor + 35)
        else:
            start = max(0, int(first * total) - 12)
            end = min(total, int(last * total) + 14)
            if end - start > 120:
                end = min(total, start + 120)
        visible_arts = set()
        for iid in items[start:end]:
            art = self.group_arts.get(iid, 0)
            if not art or art not in self.cover_thumbs:
                continue
            photo = self._group_photo(art)
            visible_arts.add(art)
            if iid not in self.group_loaded_iids:
                self.groups.item(iid, image=photo)
                self.group_loaded_iids.add(iid)
        if len(self.cover_images) > max_cache:
            for art in list(self.cover_images):
                if len(self.cover_images) <= keep_cache:
                    break
                if art in visible_arts:
                    continue
                for iid in self.group_art_rows.get(art, ()):
                    if iid in self.group_loaded_iids and self.groups.exists(iid):
                        self.groups.item(iid, image=self.no_cover)
                        self.group_loaded_iids.discard(iid)
                self.cover_images.pop(art, None)

    def _flow_picture(self, art):
        if self.sharp_covers.get(art):
            return self.sharp_covers[art], 2
        return (self.covers[art], 1) if art in self.covers else None

    def _want_covers(self, arts):
        """Read the large version of covers that are on screen, in the background and only while idle."""
        dev = self.device
        missing = [a for a in dict.fromkeys(arts) if a in self.cover_reads and a not in self.sharp_covers
                   and a not in self.cover_pending]
        if not missing or self.busy or not dev:
            return
        self.cover_pending.update(missing)
        stamp, reads = self.cover_stamp, self.cover_reads
        def worker():
            for art in missing:
                image = None
                with self.cover_lock:
                    if not self.busy and stamp == self.cover_stamp:
                        try:
                            image = load_cover(dev.root, reads[art])
                        except Exception:
                            image = False  # unreadable, so do not ask again
                self.events.put(("cover", (stamp, art, image)))
        Thread(target=worker, daemon=True).start()

    def _show_groups(self, rows, signature):
        """Fill the left list with artists or albums, then lay the albums out in the cover strip.

        Returns the rows of the album in front.
        """
        by_album = self.browse == "album"
        if by_album:
            albums = listed = self._albums(rows)
            self.group, self.group_keys = None, list(albums)
        else:
            found = {}
            for row in rows:
                found.setdefault(row[0].artist.strip(), []).append(row)
            listed = {name: found[name] for name in sorted(found, key=lambda name: (not name, name.casefold()))}
            if self.group not in listed:
                self.group = None
            self.group_keys = [None, *listed]
            albums = self._albums(listed[self.group] if self.group is not None else rows)
        if signature != self.group_shown:
            self.group_shown = signature
            self._cancel_group_paint()
            self.groups.delete(*self.groups.get_children())
            self.group_arts = {}
            self.group_art_rows = {}
            self.group_loaded_iids = set()
            self.group_full = {}
            # Room for a line: the pane's fixed width less its border, scrollbar, cover and padding.
            room = self.px(236 - 2 - 14 - 40 - 14 - 4)
            measure = theme.measurer(self.groups, (theme.FONT, 10))
            if not by_album:
                self.groups.insert("", "end", image=self.no_cover, text=tr("  全部歌手\n  {n} 位，{n2} 首", n=len(listed), n2=len(rows)))
            for name, members in listed.items():
                tracks = [row[0] for row in members]
                detail = (self._album_detail(tracks) if by_album
                          else tr("{n} 张专辑 · {n2} 首", n=len({t.album.strip() for t in tracks}), n2=len(tracks)))
                label = name or (tr("未知专辑") if by_album else tr("未知歌手"))
                lines = "  " + label, "  " + detail
                shown = tuple(theme.ellipsize(line, measure, room) for line in lines)
                iid = self.groups.insert("", "end", image=self.no_cover, text="\n".join(shown))
                if shown != lines:
                    self.group_full[iid] = f"{label}\n{detail}"
                art = self._art(tracks)
                if art:
                    self.group_arts[iid] = art
                    self.group_art_rows.setdefault(art, []).append(iid)
        self._show_strip(albums)
        items = self.groups.get_children()
        current = self.album if by_album else self.group
        if current in self.group_keys and items:
            chosen = items[self.group_keys.index(current)]
            if self.groups.selection() != (chosen,):
                self.groups.selection_set(chosen)
                self.groups.see(chosen)
        self._paint_visible_groups()
        return albums.get(self.album, [])

    def render(self, keep_view=False):
        if self.search_after:
            self.window.after_cancel(self.search_after)
            self.search_after = None
        self.render_version += 1
        self.hover_row = None
        generation = self.render_version
        dev = self.device
        snap = dev.library.snapshot if dev else None
        player = dev.profile if dev else None
        self.device_name.configure(text=(snap.device_name or (player.name if player else "iPod classic")) if snap else tr("尚未连接"))
        usage = None
        look = (player.finish or None, player.shape) if player else (None, "classic")
        if look not in self.players:
            self.players[look] = ImageTk.PhotoImage(theme.player_image(self.px(56), *look), master=self.window)
        self.device_picture.configure(image=self.players[look])
        self.device_model.configure(text=describe(player) + (tr("\n尚未真机验证") if player and not player.proven else ""))
        if dev:
            on_drive = system.is_volume_root(dev.root)
            self.device_info.configure(text=dev.root.drive if on_drive and system.WINDOWS else dev.root.name)
            self.device_badge.configure(text=tr("可写入") if dev.writable else tr("只读"), bg=theme.OK_FILL if dev.writable else theme.WARN_FILL,
                                        fg=theme.OK_TEXT if dev.writable else theme.WARN_TEXT,
                                        cursor="" if dev.writable else "hand2")
            self.device_badge.pack(side="left", padx=self.px(0, 6), before=self.device_info)
            usage = self.usage
        else:
            self.device_info.configure(text=tr("连接后点「刷新」"))
            self.device_badge.pack_forget()
        if usage and usage.total:
            self.capacity_fill.place(relwidth=usage.used / usage.total, relheight=1)
            self.capacity_text.configure(text=tr("已用 {value:.1f} GB，共 {value2:.1f} GB", value=usage.used / 2**30, value2=usage.total / 2**30))
            self.capacity.grid()
        else:
            self.capacity.grid_remove()
        all_tracks = snap.tracks if snap else ()
        music_tracks = tuple(t for t in all_tracks if not is_podcast(t) and not is_audiobook(t) and not is_video(t))
        audiobook_tracks = tuple(t for t in all_tracks if is_audiobook(t))
        podcast_tracks = tuple(t for t in all_tracks if is_podcast(t))
        video_tracks = tuple(t for t in all_tracks if is_video(t) and not is_podcast(t))
        show_audiobooks = bool(dev)
        show_podcasts = bool(dev and (getattr(dev, "supports_podcasts", True) or podcast_tracks))
        show_videos = bool(dev and (getattr(dev, "supports_video", False) or video_tracks))
        if dev and self.photo_lib is None and (getattr(dev, "supports_photos", False) or (dev.root / native_photos.PHOTO_DB).is_file()):
            try:
                _, self.photo_lib = native_photos.load_photo_library(dev)
            except Exception:
                self.photo_lib = native_photos.PhotoLibrary()
        photo_count = len(self.photo_lib.photos) if (dev and self.photo_lib) else 0
        show_photos = bool(dev and (getattr(dev, "supports_photos", False) or photo_count))
        raw_lists = list(snap.playlists) if snap else []
        lists = [p for p in raw_lists if not (show_podcasts and p.system_managed and p.kind == PlaylistKind.PLAYLIST and "podcast" in (p.name or "").lower())]
        targets = playlist_targets(snap if dev and dev.writable else None, self.queue_target)
        self.target_keys = [key for key, _ in targets]
        self.target.configure(values=[label for _, label in targets])
        if snap and self.queue_target not in self.target_keys:
            self.queue_target = None
        self.target.current(self.target_keys.index(self.queue_target) if self.queue_target in self.target_keys else 0)
        fixed_items = [("library", tr("所有歌曲"), len(music_tracks) if snap else "")]
        if show_audiobooks:
            fixed_items.append(("audiobooks", tr("有声书"), len(audiobook_tracks) or ""))
        if show_podcasts:
            fixed_items.append(("podcasts", tr("播客"), len(podcast_tracks) or ""))
        if show_videos:
            fixed_items.append(("videos", tr("视频"), len(video_tracks) or ""))
        if show_photos:
            fixed_items.append(("photos", tr("照片"), photo_count or ""))
        qkind = _media_batch_kind(self.pending.values())
        queue_nav_label = tr("待传列表") if qkind != "music" else tr("待传歌曲")
        fixed_items.append(("queue", queue_nav_label, len(self.pending) or ""))
        self._playlist_offset = len(fixed_items)
        self.keys = [k for k, _, _ in fixed_items] + [p.playlist_id for p in lists]
        if not keep_view and self.view not in self.keys and (snap or not self.busy):
            self.view = "library"
        # Rebuilding the sidebar and the table columns is slow in Tk, so both are left alone until they change.
        sidebar = (tuple((k, lbl, cnt) for k, lbl, cnt in fixed_items),
                   tuple((p.name or tr("未命名歌单"), len(p.entries)) for p in lists))
        if sidebar != self.nav_shown or not self.nav.get_children():
            self.nav_shown = sidebar
            top = self.nav.yview()[0]
            all_counts = [str(cnt) for _, _, cnt in sidebar[0] if cnt != ""] + [str(cnt) for _, cnt in sidebar[1]]
            widest = max((self._nav_count_font.measure(txt) for txt in all_counts), default=0)
            count_width = max(self.px(54), widest + self.px(18))
            self.nav.column("count", width=count_width)
            # Room for a name: the sidebar's fixed width less its margins, the count column and a scrollbar.
            room = self.px(210 - 20 - 18 - 12) - count_width
            measure = theme.measurer(self.nav, (theme.FONT, 10))
            self.nav_full = {}
            self.nav.delete(*self.nav.get_children())
            for i, (_, lbl, cnt) in enumerate(sidebar[0]):
                self.nav.insert("", "end", iid=str(i), text=lbl, values=(cnt,))
            if lists:
                self.nav.insert("", "end", iid="group", text=tr("播放列表"), tags=("group",))
            for i, (name, count) in enumerate(sidebar[1], len(sidebar[0])):
                shown = theme.ellipsize(name, measure, room)
                if shown != name:
                    self.nav_full[str(i)] = name
                self.nav.insert("", "end", iid=str(i), text=shown, values=(count,))
            self.nav.yview_moveto(top)
        chosen = (str(self.keys.index(self.view)),) if self.view in self.keys else ()
        if self.nav.selection() != chosen:
            self.nav.selection_set(chosen)
        queue_view = self.view == "queue"
        audiobook_view = self.view == "audiobooks"
        podcast_view = self.view == "podcasts"
        video_view = self.view == "videos"
        photo_view = self.view == "photos"
        if photo_view:
            self.media_tools.grid_remove()
            self.media_content.grid_remove()
            self.photo_panel.grid()
            self.heading.configure(text=tr("照片"))
            self.counter.configure(text=tr("{photo_count} 张", photo_count=photo_count))
            self.rows = {}
            self.photo_panel.set_data(dev, self.photo_lib, writable=bool(dev and dev.writable), busy=self.busy)
            self._buttons()
            return
        self.photo_panel.grid_remove()
        self.media_tools.grid()
        self.media_content.grid()
        playlist = next((p for p in lists if p.playlist_id == self.view), None)
        for bar in (self.queue_bar, self.list_bar, self.add_to_list):
            bar.grid_remove()
        if queue_view:
            self.queue_bar.grid()
        elif playlist and editable_playlist(playlist):
            self.list_bar.grid()
        elif snap:
            self.add_to_list.grid()
        # One album at a time is listed in track order, with the track number in front.
        numbered = bool(snap) and not queue_view and not video_view and self.browse != "all"
        if queue_view:
            columns = {
                "video": (("视频标题", 210), ("作者", 130), ("专辑/剧集", 140), ("传输格式", 160)),
                "podcast": (("单集标题", 210), ("主播", 130), ("播客节目", 140), ("传输格式", 160)),
                "audiobook": (("章节标题", 210), ("作者", 130), ("书名", 140), ("传输格式", 160)),
                "mixed": (("标题", 210), ("作者/歌手", 130), ("专辑/书名/节目", 140), ("传输格式", 160)),
            }.get(qkind, (("歌名", 210), ("歌手", 130), ("专辑", 140), ("传输格式", 160)))
            columns = ((CHECK_COLUMN, 40), *columns)
        elif audiobook_view:
            columns = (("章节标题", 230), ("作者", 130), ("书名", 155), ("评级", 84), ("播放", 46), ("时长", 60))
        elif podcast_view:
            columns = (("单集标题", 230), ("主播", 130), ("播客节目", 155), ("评级", 84), ("播放", 46), ("时长", 60))
        elif video_view:
            columns = (("视频标题", 220), ("作者", 125), ("分类", 96), ("专辑/剧集", 135), ("播放", 46), ("时长", 60))
        else:
            columns = (("歌名", 225), ("歌手", 132), ("专辑", 160), ("评级", 84), ("播放", 46), ("时长", 60))
        if numbered:
            # Every row belongs to the album/show named above the table, so its column makes room for the others.
            drop_col = "播客节目" if podcast_view else "书名" if audiobook_view else "专辑"
            columns = (("#", 46), *(c for c in columns if c[0] != drop_col))
        if columns != self.columns_shown:
            self.columns_shown = columns
            self.tree.configure(columns=tuple(str(i) for i in range(len(columns))))
            for i, (name, width) in enumerate(columns):
                side = "center" if name in ("#", "播放", CHECK_COLUMN) else "w"
                self.tree.heading(str(i), text=tr(name), anchor=side)
                self.tree.column(str(i), width=self.px(width), minwidth=self.px(136 if name == "传输格式" else 40),
                                 stretch=name not in ("时长", "#", "评级", "播放", CHECK_COLUMN), anchor=side)
            if columns and columns[0][0] == CHECK_COLUMN:
                self.tree.column("0", minwidth=self.px(36))
        self.tree.delete(*self.tree.get_children())
        self.empty.place_forget()
        query = self.search.get().strip().casefold()
        def _video_label(track):
            if MediaType.VIDEO_PODCAST in track.media_types:
                return tr("视频播客")
            if MediaType.TV_SHOW in track.media_types:
                return tr("电视节目")
            if MediaType.MUSIC_VIDEO in track.media_types:
                return tr("音乐视频")
            return tr("电影")
        if queue_view:
            heading = {"video": tr("待传视频"), "podcast": tr("待传播客"), "audiobook": tr("待传有声书"), "mixed": tr("待传列表")}.get(qkind, tr("待传歌曲"))
            self.unchecked &= set(self.pending)
            data = [
                (p, (CHECK_OFF if p in self.unchecked else CHECK_ON, song.title, song.artist, song.album,
                     (f"{tr(MEDIA_KIND_NAMES.get(song.media_kind, song.media_kind))} · {tr(LABELS[song.mode])}"
                      if song.media_kind != "music" else tr(LABELS[song.mode]))), None)
                for p, song in self.pending.items()
            ]
        else:
            heading = playlist.name if playlist else (tr("有声书") if audiobook_view else tr("播客") if podcast_view else tr("视频") if video_view else tr("所有歌曲"))
            tracks = all_tracks
            if playlist:
                by_id = {t.track_id: t for t in tracks}
                ordered = ((by_id[e.track_id], e.entry_id) for e in playlist.entries if e.track_id in by_id)
            elif audiobook_view:
                ordered = ((t, None) for t in audiobook_tracks)
            elif podcast_view:
                ordered = ((t, None) for t in sorted(podcast_tracks, key=lambda x: -(x.metadata.release_date or x.metadata.date_added or 0)))
            elif video_view:
                ordered = ((t, None) for t in video_tracks)
            else:
                ordered = ((t, None) for t in music_tracks)
            def heard(track):
                plays = self.listening.get(track.track_id, (track.rating, track.play_count))[1]
                return self._rating_text(self._rating(track)), plays or ""
            if video_view:
                data = [(t, (t.title, t.artist, _video_label(t), t.show or t.album, heard(t)[1],
                             f"{t.length_ms // 60000}:{t.length_ms // 1000 % 60:02}"), entry)
                        for t, entry in ordered]
            else:
                data = [(t, (tr("{title} [视频播客]", title=t.title) if podcast_view and is_video(t) else t.title,
                             t.artist, t.album, *heard(t), f"{t.length_ms // 60000}:{t.length_ms // 1000 % 60:02}"), entry)
                        for t, entry in ordered]
        self.heading.configure(text=heading)
        count = len(data)
        if query:
            # Text and the last column only: a digit typed into the search should not match play counts.
            text = slice(1, 4) if queue_view else slice(0, 3)
            data = [row for row in data if any(query in str(x).casefold() for x in row[1][text] + row[1][-1:])
                    or (queue_view and query in str(row[0]).casefold())]
        browsing = bool(snap) and not queue_view
        for mode, button in self.browse_buttons.items():
            button.configure(style="Picked.Tool.TButton" if mode == self.browse else "Tool.TButton")
        if browsing and not video_view:
            self.browse_bar.grid()
        else:
            self.browse_bar.grid_remove()
        self.album_rows = {}
        if browsing and not video_view and self.browse != "all":
            listed = bool(data)
            data = self._show_groups(data, (self.view, self.browse, query, id(snap)))
            if podcast_view:
                data = [(row[0], (str(i), *row[1][:2], *row[1][3:]), row[2]) for i, row in enumerate(data, 1)]
            else:
                discs = {row[0].metadata.disc_number for row in data} - {0}
                def place(row):
                    disc, number = row[0].metadata.disc_number, row[0].track_number
                    return (disc or 1) if len(discs) > 1 else 0, number or 1 << 30
                data = [(row[0], ((f"{place(row)[0]}-{row[0].track_number}" if len(discs) > 1 else row[0].track_number)
                                  if row[0].track_number else "", *row[1][:2], *row[1][3:]), row[2])
                        for row in sorted(data, key=place)]
            if listed:
                self.group_pane.grid()
                self.flow.grid()
            else:
                # Nothing to list: only the hint in the table shows, not an empty album list and an empty strip.
                self.group_pane.grid_remove()
                self.flow.grid_remove()
        elif browsing and data:
            # Every song/video stays listed. The strip follows the selected item and jumps to it when clicked.
            self.group = None
            self.group_pane.grid_remove()
            for index, row in enumerate(data):
                self.album_rows.setdefault((row[0].show or row[0].album).strip() if video_view else row[0].album.strip(), str(index))
            self._show_strip(self._albums(data))
            self.flow.grid()
        else:
            # The chosen artist and album are kept, so that they are still in front once a reload has finished.
            self.group_pane.grid_remove()
            self.flow.grid_remove()
        if queue_view:
            unit = {"video": tr("部视频", n=count), "podcast": tr("期播客", n=count), "audiobook": tr("条有声书", n=count),
                    "mixed": tr("项", n=count)}.get(qkind, tr("首", n=count))
        else:
            unit = (tr("条", n=count) if audiobook_view else tr("期", n=count) if podcast_view
                    else tr("部", n=count) if video_view else tr("首", n=count))
        counted = f"{len(data)} / {count} {unit}" if len(data) != count else f"{count} {unit}"
        self._counter_base = counted  # without the ticked count, which follows the ticks
        if queue_view and self.unchecked:
            counted += tr("，已勾选 {value}", value=count - len(self.unchecked))
        self.counter.configure(text=counted)
        self.rows = {str(i): (record, entry) for i, (record, _, entry) in enumerate(data)}
        def fill(start):
            if generation != self.render_version:
                return
            end = min(start + 350, len(data))
            for i in range(start, end):
                self.tree.insert("", "end", iid=str(i), values=data[i][1], tags=("odd",) if i % 2 else ())
            if end < len(data):
                self.window.after_idle(lambda: fill(end))
        fill(0)
        if not data:
            empty = (tr("没有匹配的条目") if query else tr("把音乐、有声书、播客或视频文件拖到这里") if queue_view else
                     tr("这里还没有有声书\n可点下方「播客与有声书」下载 LibriVox 公版有声书，或直接拖入 M4B、MP3 等音频") if audiobook_view else
                     tr("这里还没有播客\n可点下方「播客与有声书」搜索并下载，或直接拖入音频") if podcast_view else
                     tr("这里还没有视频\n可直接把 MP4 / MKV / MOV 视频拖到这里") if video_view else
                     tr("连接 iPod 以查看曲库\n也可以先拖入音乐文件或文件夹") if not dev else tr("这里还没有歌曲"))
            self.empty.configure(text=empty)
            self.empty.place(relx=0.5, rely=0.48, anchor="center")
        self._buttons()

    def selected(self):
        return [self.rows[i][0] for i in self.tree.selection() if i in self.rows]

    def select_all(self, _):
        self.tree.selection_set(self.tree.get_children())
        return "break"

    def pick_files(self):
        if not self.busy:
            allow_video = getattr(self.device, "supports_video", False) if self.device else True
            types = tr_types(ALL_MEDIA_TYPES if allow_video else AUDIO_TYPES)
            title = tr("选择音乐、有声书、播客或视频文件") if allow_video else tr("选择音乐、有声书或播客文件")
            self.add_files(filedialog.askopenfilenames(parent=self.window, title=title, filetypes=types))

    def pick_folder(self):
        if not self.busy:
            folder = filedialog.askdirectory(parent=self.window, title=tr("选择媒体文件夹（包含子文件夹）"), mustexist=True)
            if folder:
                self.add_files([folder])

    def open_podcast_rss(self):
        dev = self.device
        if self.busy or _disabled(self.window) or (dev and not getattr(dev, "supports_podcasts", True)):
            return
        synced_episodes = set()
        synced_books = set()
        if dev:
            for t in dev.library.snapshot.tracks:
                if is_podcast(t):
                    synced_episodes.add((t.metadata.podcast_rss_url, t.album or "", t.artist or "",
                                         t.metadata.podcast_guid, t.title))
                elif is_audiobook(t) and t.title:
                    synced_books.add((t.album or "", t.title))
        PodcastFeedDialog(
            self.window,
            on_ready=lambda songs: self.add_files((), initial=songs),
            allow_video=getattr(dev, "supports_video", False) if dev else True,
            video_profile=getattr(dev, "video_profile", None) if dev else None,
            synced_episodes=synced_episodes,
            synced_books=synced_books,
        )

    def _reload_photos(self, message):
        dev = self.device
        if dev:
            try:
                _, self.photo_lib = native_photos.load_photo_library(dev)
            except Exception as exc:
                diagnostics.log.warning("刷新照片库失败：%s", exc)
            try:
                self.usage = shutil.disk_usage(dev.root) if system.is_volume_root(dev.root) else None
            except OSError:
                pass
        self.render(keep_view=True)
        self.status.set(message)

    def pick_photos(self, album_id=None):
        if self.busy or not self.device or not self.device.writable:
            return
        files = filedialog.askopenfilenames(parent=self.window, title=tr("选择要传入 iPod 的照片"),
                                            filetypes=tr_types(native_photos.PHOTO_FILETYPES))
        if files:
            self.import_photo_paths(files, album_id)

    def pick_photo_folder(self, album_id=None):
        if self.busy or not self.device or not self.device.writable:
            return
        folder = filedialog.askdirectory(parent=self.window, title=tr("选择照片文件夹（包含子文件夹）"), mustexist=True)
        if folder:
            self.import_photo_paths([folder], album_id)

    def import_photo_paths(self, paths, album_id=None):
        dev = self.device
        if self.busy or not dev or not dev.writable or not paths:
            return
        images = []
        seen = set()
        for raw in paths:
            p = Path(raw)
            if p.is_dir():
                for dirpath, subdirs, files in p.walk():
                    subdirs[:] = sorted(d for d in subdirs if not system.junk_file(d) and not (dirpath / d).is_junction())
                    for name in sorted(files):
                        if system.junk_file(name):
                            continue
                        f = (dirpath / name).resolve()
                        if f.suffix.lower() in native_photos.PHOTO_EXTENSIONS and f not in seen and f.is_file():
                            seen.add(f)
                            images.append(f)
            elif p.is_file() and p.suffix.lower() in native_photos.PHOTO_EXTENSIONS:
                f = p.resolve()
                if f not in seen:
                    seen.add(f)
                    images.append(f)
        if not images:
            self.status.set(tr("未找到可导入的图片文件（支持 JPG、PNG、WebP、BMP）。"))
            return
        if not self._confirm_unverified_write(dev):
            return

        # Photos have no queue: they go to the iPod as soon as they are added, so the work shows in the transfer
        # panel like a send, with 取消 up to the write step.
        cancel = self._transfer_cancel = Event()

        def run_photo_import(report):
            failed = []
            try:
                count = native_photos.add_photos(dev, images, BACKUPS, report, album_id=album_id, failed_out=failed,
                                                 cancelled=cancel.is_set)
            except Cancelled:
                return None
            return count, failed

        def photos_done(result):
            if result is None:
                self.status.set(tr("已取消导入照片，设备没有改动。"))
                self.transfer_panel.finish(tr("已取消"), tr("设备没有改动。"), ok=False)
                return
            count, failed = result
            self._transfer_failures = (failed, count)
            if count == 0 and failed:
                message = tr("未能导入所选照片（共 {n} 张文件异常），未改动设备。", n=len(failed))
                self.status.set(message)
                self.transfer_panel.finish(tr("未能传入"), message, failures=len(failed), ok=False)
                return
            if failed:
                message = tr("已传入 {count} 张照片到 iPod，另有 {n} 张因文件异常已跳过。可以安全弹出设备。", count=count, n=len(failed))
            else:
                message = tr("已传入 {count} 张照片到 iPod。可以安全弹出设备。", count=count)
            self.transfer_panel.finish(tr("传输完成"), message, failures=len(failed), ok=not failed)
            self._reload_photos(message)

        self._work(tr("正在准备导入 {n} 张照片…", n=len(images)), run_photo_import, photos_done,
                   panel_title=tr("正在传入照片"))

    def new_photo_album(self, photo_ids=()):
        dev = self.device
        if self.busy or not dev or not dev.writable:
            return
        name = simpledialog.askstring(tr("新建照片相册"), tr("请输入相册名称"), parent=self.window)
        if not name or not name.strip():
            return
        if not self._confirm_unverified_write(dev):
            return
        cleaned = name.strip()
        self._work(
            tr("正在创建照片相册…"),
            lambda _: native_photos.create_photo_album(dev, cleaned, BACKUPS, photo_ids=photo_ids),
            lambda _: self._reload_photos(tr("已新建照片相册「{cleaned}」。", cleaned=cleaned)),
        )

    def rename_photo_album_ui(self, album_id):
        dev = self.device
        if self.busy or not dev or not dev.writable or album_id is None or not self.photo_lib:
            return
        current = next((a.name for a in self.photo_lib.albums if a.album_id == album_id), "")
        name = simpledialog.askstring(tr("重命名相册"), tr("请输入新的相册名称"), initialvalue=current, parent=self.window)
        if not name or not name.strip() or name.strip() == current:
            return
        if not self._confirm_unverified_write(dev):
            return
        cleaned = name.strip()
        self._work(
            tr("正在重命名相册…"),
            lambda _: native_photos.rename_photo_album(dev, album_id, cleaned, BACKUPS),
            lambda _: self._reload_photos(tr("相册已改名为「{cleaned}」。", cleaned=cleaned)),
        )

    def delete_photo_album_ui(self, album_id):
        dev = self.device
        if self.busy or not dev or not dev.writable or album_id is None or not self.photo_lib:
            return
        current = next((a.name for a in self.photo_lib.albums if a.album_id == album_id), "")
        if not messagebox.askyesno(tr("删除照片相册"),
                                   tr("删除相册「{current}」？\n\n仅移除相册分类，照片仍保留在「所有照片」中。", current=current),
                                   parent=self.window):
            return
        if not self._confirm_unverified_write(dev):
            return
        self._work(
            tr("正在删除相册…"),
            lambda _: native_photos.delete_photo_album(dev, album_id, BACKUPS),
            lambda _: self._reload_photos(tr("已删除相册「{current}」。", current=current)),
        )

    def export_selected_photos(self, photos):
        dev = self.device
        if self.busy or not dev or not photos:
            return
        folder = filedialog.askdirectory(parent=self.window, title=tr("将选中照片导出到电脑文件夹"))
        if folder:
            self._work(
                tr("正在导出照片…"),
                lambda report: native_photos.export_photos(dev, photos, folder, report),
                lambda count: self.status.set(tr("已导出 {count} 张照片到 {folder}。", count=count, folder=folder)),
            )

    def delete_selected_photos(self, photo_ids):
        dev = self.device
        if self.busy or not dev or not dev.writable or not photo_ids:
            return
        if not messagebox.askyesno(tr("删除照片"),
                                   tr("从 iPod 删除选中的 {n} 张照片？\n\n照片会从所有相册移除，删除前会自动备份照片库索引。", n=len(photo_ids)),
                                   icon="warning", default="no", parent=self.window):
            return
        if not self._confirm_unverified_write(dev):
            return
        self._work(
            tr("正在更新照片库…"),
            lambda _: native_photos.delete_photos(dev, photo_ids, BACKUPS),
            lambda _: self._reload_photos(tr("已从 iPod 删除 {n} 张照片。", n=len(photo_ids))),
        )

    def drop_files(self, event):
        if self.busy or _disabled(self.window):
            return "refuse_drop"
        paths = self.window.tk.splitlist(event.data)
        # tkdnd runs idle callbacks inside the OLE drop. A timer lets Explorer finish the drag first.
        if self.view == "photos":
            self.window.after(0, self.import_photo_paths, paths, self.photo_panel.active_album_id)
        else:
            self.window.after(0, self.add_files, paths)
        return "copy"

    def edit_pending(self, *, new_playlist=False):
        if self.busy or self.view != "queue" or not self.pending:
            return
        paths = self.pending if new_playlist else self.selected() or self.pending
        self.add_files((), initial=[self.pending[p] for p in paths], new_playlist=new_playlist)

    def add_files(self, paths, *, initial=(), new_playlist=False):
        if self.busy or _disabled(self.window) or not (paths or initial):
            return
        self.stop_playback()
        dev = self.device
        writable = dev and dev.writable
        system.WINDOWS and self.window.attributes("-disabled", True)
        try:
            ImportDialog(self.window, on_close=lambda result: self._finish_preview(initial, result),
                         paths=paths, initial=initial, known=self.pending, target=self.queue_target, new_playlist=new_playlist,
                         snapshot=dev.library.snapshot if dev else None,
                         device_name=(dev.library.snapshot.device_name or (dev.profile.name if dev.profile else "iPod classic"))
                         if writable else "",
                         allow_alac=dev.supports_alac if dev else True,
                         cover_mode=self.cover_mode,
                         supports_covers=dev.supports_covers if dev else True,
                         lossless_mode=self.lossless_mode,
                         allow_podcasts=getattr(dev, "supports_podcasts", True) if dev else True,
                         allow_video=getattr(dev, "supports_video", False) if dev else True,
                         video_profile=getattr(dev, "video_profile", None) if dev else None,
                         default_kind=("audiobook" if self.view == "audiobooks"
                                       else "podcast" if self.view == "podcasts"
                                       else "music"),
                         subtitle_font=self.subtitle_font,
                         subtitle_size=self.subtitle_size,
                         on_subtitle_style=lambda f, s: self.set_subtitle_style(f, s, from_dialog=True),
                         video_fit=self.video_fit,
                         on_video_fit=lambda mode: self.set_video_fit(mode, from_dialog=True),
                         lyrics_mode=self.lyrics_mode,
                         supports_lyrics=getattr(dev, "supports_lyrics", True) if dev else True,
                         cover_region=self.cover_region,
                         on_cover_region=self.set_cover_region,
                         on_open_settings=lambda dialog: self.open_settings(import_dialog=dialog))
        except Exception:
            system.WINDOWS and self.window.attributes("-disabled", False)
            raise

    def _prune_video_cache(self):
        keep = [s.preconverted.path for s in self.pending.values() if getattr(s, "preconverted", None) is not None]
        cleanup_video_cache(keep)

    def _finish_preview(self, initial, result):
        system.WINDOWS and self.window.attributes("-disabled", False)
        if result is None:
            self._prune_video_cache()
            return
        batch, target, direct = result
        for song in initial:
            if song.key not in batch:
                self.pending.pop(song.key, None)
        self.pending.update(batch)
        self._prune_video_cache()
        previous_target = self.queue_target
        if batch:
            self.queue_target = target
        elif not self.pending:
            self.queue_target = None
        self.view = "queue"
        self.search.set("")
        self.render()
        if direct:
            self.send(batch, previous_target=previous_target)
        else:
            qkind = _media_batch_kind(self.pending.values())
            self.status.set(tr("待传 {value}。点「传入 iPod」开始。", value=_counted(qkind, len(self.pending))))

    def _fit_queue_bar(self, _=None):
        """Drop the 传入位置 label when the bar cannot fit it next to a usable box; bring it back when it can."""
        bar = self.queue_bar
        label_room = self.target_label.winfo_reqwidth() + self.px(17)
        others = sum(w.winfo_reqwidth() for w in (self.preview_button, self.queue_new_list)) + self.px(10)
        fits = bar.winfo_width() >= others + label_room + self.px(118)
        if fits and not self.target_label.winfo_manager():
            self.target_label.grid()
        elif not fits and self.target_label.winfo_manager():
            self.target_label.grid_remove()

    def _table_click(self, event):
        if self.view == "queue":
            return self._check_click(event)
        return self._rating_click(event)

    def _check_click(self, event):
        """A click in the tick column ticks or unticks that row; on the heading, every listed row."""
        if self.busy or self.tree.identify_column(event.x) != "#1":
            return None
        if self.tree.identify_region(event.x, event.y) == "heading":
            keys = [record for record, _ in self.rows.values()]
            self._apply_checked(keys, any(k in self.unchecked for k in keys))
            return "break"
        iid = self.tree.identify_row(event.y)
        if iid not in self.rows:
            return None
        key = self.rows[iid][0]
        self._apply_checked([key], key in self.unchecked)
        return "break"

    def set_checked(self, checked):
        if self.busy or self.view != "queue":
            return
        self._apply_checked(self.selected(), checked)

    def _apply_checked(self, keys, checked):
        keys = [k for k in keys if k in self.pending]
        if not keys:
            return
        if checked:
            self.unchecked.difference_update(keys)
        else:
            self.unchecked.update(keys)
        for iid, (record, _) in self.rows.items():
            if record in keys and self.tree.exists(iid):
                self.tree.set(iid, "0", CHECK_OFF if record in self.unchecked else CHECK_ON)
        self._show_checked_count()
        self._buttons()

    def _show_checked_count(self):
        total = len(self.pending)
        text = getattr(self, "_counter_base", None) or str(self.counter["text"])
        left = len(self.unchecked & set(self.pending))
        self.counter.configure(text=tr("{text}，已勾选 {value}", text=text, value=total - left) if left else text)

    def remove_pending(self):
        if self.busy or self.view != "queue":
            return
        selected = set(self.selected())
        for path in selected:
            self.pending.pop(path)
        self.unchecked -= selected
        self._prune_video_cache()
        if not self.pending and isinstance(self.queue_target, NewPlaylist):
            self.queue_target = None
        self.render()

    def send(self, batch=None, *, previous_target=None):
        self._flush_ratings(lambda: self._send(batch, previous_target=previous_target))

    def _send(self, batch=None, *, previous_target=None):
        if batch is None:
            batch = {k: v for k, v in self.pending.items() if k not in self.unchecked}
        dev, reviewed, target = self.device, batch, self.queue_target
        if not dev or not dev.writable or not reviewed or self.busy:
            return
        if not self._confirm_unverified_write(dev):
            return
        if not dev.library.snapshot.tracks:
            self._execute_send(dev, reviewed, target, previous_target=previous_target)
            return

        def on_checked(matches):
            if not matches:
                self._execute_send(dev, reviewed, target, previous_target=previous_target)
                return
            match_existing = {m.song_key: m.existing.track_id for m in matches}
            if self.duplicate_mode != "ask":
                decisions = {m.song_key: self.duplicate_mode for m in matches}
                self._execute_send(dev, reviewed, target, previous_target=previous_target,
                                   decisions=decisions, match_existing=match_existing)
                return

            def on_resolved(result):
                if result is None:
                    self.status.set(tr("已取消本次传输。"))
                    return
                decisions, remember = result
                if remember in DUPLICATE_MODES:
                    self.set_duplicate_mode(remember, from_dialog=True)
                self._execute_send(dev, reviewed, target, previous_target=previous_target,
                                   decisions=decisions, match_existing=match_existing)

            DuplicateResolutionDialog(self.window, matches=matches, on_close=on_resolved)

        self._work(tr("正在检查重复曲目…"), lambda report: find_duplicates(dev, reviewed, report), on_checked)

    def _show_partial_failures(self, failed, *, succeeded=0):
        """Show a concise summary of source files skipped due to corruption or read/encode errors."""
        if not failed:
            return
        max_shown = 8
        lines = [tr("· {name}：{value}", name=name, value=reason.splitlines()[0]) for _, name, reason in failed[:max_shown]]
        if len(failed) > max_shown:
            lines.append(tr("…其余 {value} 项原因已记入运行日志，点右下角「反馈」可查看。", value=len(failed) - max_shown))
        body = "\n".join(lines)
        if succeeded > 0:
            messagebox.showwarning(
                tr("部分文件未能传入"),
                tr("以下 {n} 个文件因源文件异常已自动跳过，其余正常文件已成功写入 iPod（无需重新传输）：\n\n{body}", n=len(failed), body=body),
                parent=self.window,
            )
        else:
            messagebox.showerror(
                tr("未能传入文件"),
                tr("以下 {n} 个文件因源文件异常未能传入（设备未改动）：\n\n{body}\n\n如需反馈，点窗口右下角的「反馈」，报错信息会自动附上。", n=len(failed), body=body),
                parent=self.window,
            )

    def _execute_send(self, dev, reviewed, target, *, previous_target=None, decisions=None, match_existing=None):
        new_name = target.name if isinstance(target, NewPlaylist) else None
        bkind = _media_batch_kind(reviewed.values())
        noun = _noun(bkind)

        cancel = self._transfer_cancel = Event()

        def done(result):
            if result is None:  # cancelled before the commit: nothing changed, the queue stays as it was
                self.render()
                self.status.set(tr("已取消本次传输，设备没有改动。"))
                self.transfer_panel.finish(tr("已取消"), tr("设备没有改动，待传列表保持不变。"), ok=False)
                return
            added, skipped, replaced, backup, failed, partial = result
            failed_keys = {k for k, _, _ in failed}
            done_keys = None if partial is None else set(partial.done_keys)
            for path in reviewed:
                if path not in failed_keys and (done_keys is None or path in done_keys):
                    self.pending.pop(path, None)
            stop_note = ""
            cleanup_failed = partial is not None and partial.recovery_pending
            if cleanup_failed:
                stop_note = "\n" + str(partial.cause)
                if partial.done_parts < partial.parts:
                    left = sum(1 for path in reviewed if path in self.pending and path not in failed_keys)
                    stop_note += tr("\n已写入前 {done_parts}/{parts} 批，剩下 {left} {unit}仍在待传列表里。",
                                    done_parts=partial.done_parts, parts=partial.parts, left=left, unit=_unit(bkind, left))
            elif partial is not None:
                left = sum(1 for path in reviewed if path in self.pending and path not in failed_keys)
                where = tr("第 {value}/{parts} 批", value=partial.done_parts + 1, parts=partial.parts)
                if partial.cancelled:
                    stop_note = (tr("已在{where}取消，前 {done_parts} 批已经写入。剩下 {left} {unit}没有传，仍在待传列表里。", where=where, done_parts=partial.done_parts, left=left, unit=_unit(bkind, left)))
                else:
                    stop_note = (tr("{where}出错，已停止：{value}\n前 {done_parts} 批已经写入；剩下 {left} {unit}没有传，仍在待传列表里，处理好后可以接着传。", where=where, value=diagnostics.friendly_error(partial.cause), done_parts=partial.done_parts, left=left, unit=_unit(bkind, left)))
            self._prune_video_cache()
            self.search.set("")
            self._transfer_failures = (failed, added + replaced or skipped)
            if added == 0 and replaced == 0 and backup is None:
                unit_dup = tr("{unit}重复{noun}", unit=_unit(bkind, skipped), noun=noun)
                self.queue_target = previous_target if self.pending and previous_target != target else None
                self.render()
                if failed and skipped == 0:
                    message = tr("本次未能传入（共 {n} {unit}源文件异常），未改动设备。", n=len(failed), unit=_unit(bkind, len(failed)))
                    title = tr("未能传入")
                elif failed:
                    message = tr("已跳过 {skipped} {unit_dup}，另有 {n} {unit}因源文件异常未能传入，未改动设备。", skipped=skipped, unit_dup=unit_dup, n=len(failed), unit=_unit(bkind, len(failed)))
                    title = tr("没有传入新内容")
                else:
                    message = tr("已跳过 {skipped} {unit_dup}，未改动设备。", skipped=skipped, unit_dup=unit_dup)
                    title = tr("都已在 iPod 上")
                if stop_note:
                    message, title = message + stop_note, (tr("已取消") if partial.cancelled else tr("未能传完"))
                self.status.set(message)
                self.transfer_panel.finish(title, message, failures=len(failed), ok=not failed and not partial,
                                           can_eject=not cleanup_failed)
                return
            if replaced:
                parts = []
                if added:
                    parts.append(tr("已传入 {added} {unit}", added=added, unit=_unit(bkind, added)))
                parts.append(tr("已替换 {replaced} {unit}", replaced=replaced, unit=_unit(bkind, replaced)) if not parts else tr("替换 {replaced} {unit}", replaced=replaced, unit=_unit(bkind, replaced)))
                if skipped:
                    parts.append(tr("跳过 {skipped} {unit}重复{noun}", skipped=skipped, unit=_unit(bkind, skipped), noun=noun))
                message = tr("，").join(parts) + tr("。")
            else:
                message = tr("已传入 {value}", value=_counted(bkind, added)) + (tr("，跳过 {skipped} {unit}重复{noun}", skipped=skipped, unit=_unit(bkind, skipped), noun=noun) if skipped else "") + tr("。")
            if failed:
                message += tr("另有 {n} {unit}因源文件异常已跳过。", n=len(failed), unit=_unit(bkind, len(failed)))
            if new_name is not None:
                message += tr("已新建播放列表「{new_name}」。", new_name=new_name)
            elif target is not None:
                message += tr("已更新目标播放列表。")

            def show_target():
                saved = target
                if new_name is not None:
                    saved = next((p.playlist_id for p in self.device.library.snapshot.playlists if p.name == new_name), None)
                self.queue_target = previous_target if self.pending and previous_target != target else saved
                default_view = {"video": "videos", "podcast": "podcasts", "audiobook": "audiobooks"}.get(bkind, "library")
                self.view = saved if saved is not None else default_view
                self.render()

            title, ok = tr("传输完成"), True
            if stop_note:
                message += stop_note
                title, ok = (tr("部分完成，已取消") if partial.cancelled else tr("部分完成")), False
            elif cancel.is_set():
                message += tr("取消时已经开始提交，这一批已经写入。")
            if not cleanup_failed:
                message += tr("可以安全弹出设备。")
            self.transfer_panel.finish(title, message, failures=len(failed), ok=ok, can_eject=not cleanup_failed)
            self.load(dev.root, _guid_hex(dev), message, show_target)

        cover_mode = self.cover_mode
        lyrics_mode = self.lyrics_mode
        start_msg = {
            "video": tr("正在准备导入视频…"),
            "podcast": tr("正在准备导入播客…"),
            "audiobook": tr("正在准备导入有声书…"),
            "mixed": tr("正在准备导入媒体…"),
        }.get(bkind, tr("准备传歌…"))

        def run_send(report):
            failed = []
            try:
                added, skipped, replaced, backup = transfer_with_duplicates(
                    dev, reviewed, BACKUPS, report,
                    decisions=decisions, match_existing=match_existing,
                    playlist_id=target if new_name is None else None,
                    new_playlist_name=new_name, cover_mode=cover_mode,
                    failed_out=failed, lyrics_mode=lyrics_mode, cancelled=cancel.is_set,
                )
            except Cancelled:
                return None
            except PartialTransfer as partial:
                if not partial.cancelled:
                    diagnostics.remember(str(partial.cause), partial.cause)
                return partial.added, partial.skipped, partial.replaced, partial.backup, failed, partial
            return added, skipped, replaced, backup, failed, None

        panel_title = {"video": tr("正在传入视频"), "podcast": tr("正在传入播客"), "audiobook": tr("正在传入有声书")}.get(
            bkind, tr("正在传入 iPod"))
        self._work(start_msg, run_send, done, panel_title=panel_title)

    def _cancel_transfer(self):
        """取消 in the panel. The batch stops at its next check and is undone, unless the commit has begun."""
        cancel = getattr(self, "_transfer_cancel", None)
        if cancel is not None:
            cancel.set()

    def _show_transfer_failures(self):
        backup_failed = getattr(self, "_backup_failures", None)
        if backup_failed:
            self._show_backup_failures(backup_failed)
            return
        failed, succeeded = getattr(self, "_transfer_failures", ((), 0))
        self._show_partial_failures(failed, succeeded=succeeded)

    def backup_contents(self):
        """工具与备份 → 备份 iPod 内容到电脑…: copy the iPod's media to a computer folder. Read-only iPods too."""
        dev = self.device
        if self.busy or not dev:
            return

        def start(folder, layout):
            self.backup_folder, self.backup_layout = folder, layout
            self._remember()
            cancel = self._transfer_cancel = Event()
            self._backup_failures = None

            def run(report):
                try:
                    return device_backup.backup_device(dev, folder, layout=layout, report=report,
                                                       cancelled=cancel.is_set)
                except Cancelled:
                    return None

            def done(result):
                if result is None:
                    message = tr("已取消备份。已复制的内容会保留，下次备份到同一文件夹时从这里继续。")
                    self.status.set(message)
                    self.transfer_panel.finish(tr("已取消"), message, ok=False)
                    return
                parts = [tr("新复制 {n} 项", n=result.copied)]
                if result.updated:
                    parts.append(tr("更新 {n} 项", n=result.updated))
                if result.skipped:
                    parts.append(tr("{n} 项已是最新", n=result.skipped))
                if result.playlists:
                    parts.append(tr("歌单 {n} 个", n=result.playlists))
                message = tr("已备份到 {folder}：{parts}。", folder=result.folder, parts=tr("，").join(parts))
                if result.untagged:
                    message += tr(" 其中 {n} 项的格式无法写入歌曲信息，已按 iPod 上的原样保存。", n=result.untagged)
                self._backup_failures = list(result.failed)
                self.status.set(message)
                self.transfer_panel.finish(
                    tr("备份完成") if not result.failed else tr("备份完成，部分内容未能备份"), message,
                    failures=len(result.failed), ok=not result.failed,
                    failures_text=tr("查看 {n} 项未能备份的内容及原因", n=len(result.failed)))

            self._work(tr("正在备份 iPod 内容…"), run, done, panel_title=tr("正在备份到电脑"),
                       panel_error_title=tr("备份未完成"))

        dialogs.open_backup_dialog(self.window, self.px, device_name=dev.library.snapshot.device_name or "iPod",
                                   folder=self.backup_folder, layout=self.backup_layout,
                                   layouts=device_backup.LAYOUTS, on_start=start)

    def _show_backup_failures(self, failed):
        max_shown = 8
        lines = [tr("· {name}：{value}", name=name, value=reason.splitlines()[0]) for name, reason in failed[:max_shown]]
        if len(failed) > max_shown:
            lines.append(tr("…其余 {value} 项原因已记入运行日志，点右下角「反馈」可查看。", value=len(failed) - max_shown))
        messagebox.showwarning(tr("部分内容未能备份"),
                               tr("以下 {n} 项没有备份，其余内容已复制到电脑：\n\n{body}", n=len(failed), body="\n".join(lines)),
                               parent=self.window)

    def _eject_after_transfer(self):
        self.transfer_panel.hide()
        self.eject()

    def _save(self, desired, message, after_load=None):
        dev = self.device
        if desired == dev.library.snapshot:
            self.status.set(tr("没有需要保存的改动。"))
            return
        if not self._confirm_unverified_write(dev):
            return
        self._work(tr("正在保存曲库…"), lambda report: transfer(dev, [], BACKUPS, report, desired=desired),
                   lambda _: self.load(dev.root, _guid_hex(dev), message, after_load, reload_covers=False))

    def change_device_name(self):
        self._flush_ratings(self._change_device_name)

    def _change_device_name(self):
        dev = self.device
        if self.busy or not dev or not dev.writable:
            return
        snap = dev.library.snapshot
        name = simpledialog.askstring(tr("修改设备名称"), tr("iPod 原厂曲库中的设备名称"),
                                      initialvalue=snap.device_name, parent=self.window)
        if name is None:
            return
        try:
            desired = rename_device(snap, name)
            if desired.device_name.strip().lower() not in {"ipod", "ipod classic"}:
                diagnostics.hide(desired.device_name)
        except ValueError as exc:
            self._fail(tr("修改设备名称"), str(exc), exc)
            return
        self._save(desired, tr("设备已改名为「{device_name}」。", device_name=desired.device_name))

    def repair_covers(self):
        self._flush_ratings(self._repair_covers)

    def _repair_covers(self):
        dev = self.device
        if self.busy or not dev or not dev.writable or not dev.supports_covers:
            return
        if not self._confirm_unverified_write(dev):
            return
        def done(result):
            count, missing, _ = result
            message = tr("已补齐 {count} 首歌曲的设备封面。", count=count) if count else tr("设备封面已核对。")
            if missing:
                message += tr("{missing} 首歌曲没有可读取的内嵌封面。", missing=missing)
            self.load(dev.root, _guid_hex(dev), message + tr("可以安全弹出设备。"))
        cover_mode = self.cover_mode
        self._work(tr("正在检查原厂封面…"), lambda report: transfer(dev, (), BACKUPS, report, repair_covers=True,
                                                              cover_mode=cover_mode), done)

    def _cover_targets(self, tracks=None):
        if tracks is not None:
            return [t for t in tracks if is_managed_media(t)]
        selected = [t for t in self.selected() if is_managed_media(t)]
        if selected:
            return selected
        if self.browse != "all":
            return [row[0] for row in self.rows.values() if is_managed_media(row[0])]
        return []

    def _commit_device_covers(self, custom_covers, *, desired=None, album_count=0,
                              work_label=None, kind_label=None):
        work_label = work_label or tr("正在写入设备封面…")
        kind_label = kind_label or tr("封面")
        dev = self.device
        if self.busy or not dev or not dev.writable or not dev.supports_covers or not custom_covers:
            return
        cover_mode = self.cover_mode
        removing = all(v is None for v in custom_covers.values())
        def run():
            if not self._confirm_unverified_write(dev):
                return
            def done(result):
                count, missing, _ = result
                if removing:
                    message = tr("已移除 {count} 项内容的设备封面。", count=count) if count else tr("选中内容没有设备封面。")
                elif album_count > 1:
                    message = tr("已为 {album_count} 张专辑（{count} 首歌曲）写入{kind_label}。", album_count=album_count, count=count, kind_label=kind_label)
                else:
                    message = tr("已为 {count} 项内容写入{kind_label}。", count=count, kind_label=kind_label) if count else tr("未写入新封面。")
                if missing:
                    message += tr("另有 {missing} 项封面未能处理。", missing=missing)
                self.load(dev.root, _guid_hex(dev), message + tr("可以安全弹出设备。"))
            self._work(work_label,
                       lambda report: apply_device_covers(dev, custom_covers, BACKUPS, report,
                                                          desired=desired, cover_mode=cover_mode),
                       done)
        self._flush_ratings(run)

    def _commit_online_covers(self, custom_covers, desired=None, album_count=0):
        self._commit_device_covers(custom_covers, desired=desired, album_count=album_count,
                                   work_label=tr("正在写入在线封面…"), kind_label=tr("在线封面"))

    def replace_device_cover_from_file(self, tracks=None):
        dev = self.device
        if self.busy or not dev or not dev.writable or not dev.supports_covers or self.view == "queue":
            return
        targets = self._cover_targets(tracks)
        if not targets:
            return
        path = filedialog.askopenfilename(
            parent=self.window,
            title=tr("选择本地封面图片"),
            filetypes=[(tr("图片"), "*.jpg *.jpeg *.png *.webp *.bmp")],
        )
        if not path:
            return
        try:
            data = Path(path).read_bytes()
            square_cover(data, 320, self.cover_mode)
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            messagebox.showerror(tr("无法读取图片"), tr("所选封面图片无效或无法解析：\n{exc}", exc=exc), parent=self.window)
            return
        custom = {t.track_id: data for t in targets}
        self._commit_device_covers(custom, work_label=tr("正在写入本地封面…"), kind_label=tr("本地封面"))

    def remove_device_cover(self, tracks=None):
        dev = self.device
        if self.busy or not dev or not dev.writable or not dev.supports_covers or self.view == "queue":
            return
        targets = [t for t in self._cover_targets(tracks) if t.artwork_id]
        if not targets:
            return
        ids = tuple(dict.fromkeys(t.track_id for t in targets))
        preview = tr("、").join(dict.fromkeys(t.title or tr("未命名") for t in targets[:3]))
        text = (tr("从 iPod 原厂封面库删除选中的 {n} 项设备封面？\n\n{preview}{value}\n\n此操作只移除 iPod 封面库中的显示封面，不会修改机内原始音频文件。", n=len(ids), preview=preview, value='…' if len(ids) > 3 else ''))
        if not messagebox.askyesno(tr("删除设备封面"), text, icon="warning", default="no", parent=self.window):
            return
        custom = {tid: None for tid in ids}
        self._commit_device_covers(custom, work_label=tr("正在移除设备封面…"))

    def search_device_cover(self, tracks=None):
        dev = self.device
        if self.busy or not dev or not dev.writable or not dev.supports_covers or self.view == "queue":
            return
        tracks = self._cover_targets(tracks)
        if not tracks:
            return
        track_ids = tuple(dict.fromkeys(t.track_id for t in tracks))
        artists = [t.artist.strip() for t in tracks if t.artist.strip()]
        albums = [t.album.strip() for t in tracks if t.album.strip()]
        artist = artists[0] if artists else ""
        album = albums[0] if albums else ""
        title = tracks[0].title.strip()
        missing_meta = any(not t.artist.strip() or not t.album.strip() for t in tracks)

        def apply_online(data, cand, apply_meta):
            if self.busy or self.device is not dev:
                return
            custom = {tid: data for tid in track_ids}
            desired = None
            if apply_meta and (cand.artist or cand.album):
                snap = dev.library.snapshot
                id_set = set(track_ids)
                edited = []
                changed = False
                for t in snap.tracks:
                    if t.track_id in id_set:
                        new_artist = (cand.artist if cand.artist and (not missing_meta or not t.artist.strip())
                                      else t.artist)
                        new_album = (cand.album if cand.album and (not missing_meta or not t.album.strip())
                                     else t.album)
                        if (new_artist, new_album) != (t.artist, t.album):
                            t = replace(t, artist=new_artist, album=new_album)
                            changed = True
                    edited.append(t)
                if changed:
                    desired = replace(snap, tracks=tuple(edited))
            self._commit_online_covers(custom, desired=desired, album_count=1)

        CoverSearchDialog(self.window, artist=artist, album=album, title=title,
                          on_apply=apply_online, missing_meta=missing_meta,
                          region=self.cover_region, on_region_change=self.set_cover_region)

    def fetch_missing_device_covers(self):
        dev = self.device
        if self.busy or not dev or not dev.writable or not dev.supports_covers:
            return
        snap = dev.library.snapshot
        groups = {}
        for track in snap.tracks:
            if not is_managed_media(track):
                continue
            if track.artwork_id and track.artwork_id in self.covers:
                continue
            album = track.album.strip()
            artist = track.artist.strip()
            gkey = ("album", artist.casefold(), album.casefold()) if album else ("track", track.track_id)
            groups.setdefault(gkey, []).append(track)
        if not groups:
            messagebox.showinfo(tr("在线补齐缺失封面"), tr("当前 iPod 曲库中的所有音乐都已有封面，无需补齐。"), parent=self.window)
            return
        targets = []
        for gkey, members in groups.items():
            first = members[0]
            targets.append(AlbumTarget(gkey, first.artist.strip(), first.album.strip(),
                                       first.title.strip(), len(members)))

        def apply_batch(selections, fill_meta):
            if self.busy or self.device is not dev or not selections:
                return
            custom = {}
            meta_updates = {}
            for gkey, (data, cand) in selections.items():
                for track in groups.get(gkey, ()):
                    custom[track.track_id] = data
                    if fill_meta:
                        new_artist = cand.artist if not track.artist.strip() and cand.artist else track.artist
                        new_album = cand.album if not track.album.strip() and cand.album else track.album
                        if (new_artist, new_album) != (track.artist, track.album):
                            meta_updates[track.track_id] = (new_artist, new_album)
            desired = None
            if meta_updates:
                desired = replace(snap, tracks=tuple(
                    replace(t, artist=meta_updates[t.track_id][0], album=meta_updates[t.track_id][1])
                    if t.track_id in meta_updates else t
                    for t in snap.tracks
                ))
            self._commit_online_covers(custom, desired=desired, album_count=len(selections))

        BatchCoverDialog(self.window, targets=targets, on_apply=apply_batch,
                         heading=tr("批量在线补齐 iPod 缺失封面"),
                         region=self.cover_region, on_region_change=self.set_cover_region)

    def delete_music(self, *, all_music=False):
        self._flush_ratings(lambda: self._delete_music(all_music=all_music))

    def _delete_music(self, *, all_music=False):
        dev = self.device
        if self.busy or not dev or not dev.writable or (not all_music and self.view == "queue"):
            return
        snap = dev.library.snapshot
        tracks = ([t for t in snap.tracks if is_music(t)] if all_music else self.selected())
        if not tracks or not all(is_music(t) if all_music else is_managed_media(t) for t in tracks):
            return
        if not self._confirm_unverified_write(dev):
            return
        ids = tuple(dict.fromkeys(t.track_id for t in tracks))
        device = tr("「{value}」 ({root})", value=snap.device_name or 'iPod', root=dev.root)
        if all_music:
            text = (tr("将从 {device} 删除全部 {n} 首音乐，并释放机内音频空间。\n保留普通歌单、播客、有声书、视频、设置及其他文件。\n\n自动备份仅含曲库索引。要保留歌曲，请先导出音频。\n\n输入「清空」以继续。", device=device, n=len(ids)))
            answer = simpledialog.askstring(tr("清空音乐库"), text, parent=self.window)
            # The word to type is 清空 in either language; the English text names "clear" as well.
            if answer is None or answer.strip().casefold() not in {"清空", trc("confirm", "清空").casefold()}:
                return
            message = tr("音乐库已清空，共删除 {n} 首音乐。", n=len(ids))
        else:
            kind_name = (tr("有声书") if self.view == "audiobooks"
                         else tr("播客") if self.view == "podcasts"
                         else tr("视频") if self.view == "videos" else tr("歌曲"))
            preview = tr("、").join(dict.fromkeys(t.title or tr("未命名") for t in tracks[:3]))
            text = (tr("从 {device} 删除选中的 {n} 项{kind_name}？\n\n{preview}{value}\n\n会从所有歌单移除，并清理机内文件。自动备份仅含曲库索引。", device=device, n=len(ids), kind_name=kind_name, preview=preview, value='…' if len(ids) > 3 else ''))
            if not messagebox.askyesno(tr("从 iPod 删除{kind_name}", kind_name=kind_name), text, icon="warning", default="no", parent=self.window):
                return
            message = tr("已从 iPod 删除 {n} 项{kind_name}。", n=len(ids), kind_name=kind_name)
        self._work(tr("正在整理曲库与媒体文件…"),
                   lambda report: transfer(dev, [], BACKUPS, report, remove_ids=ids, remove_music_only=all_music),
                   lambda _: self.load(dev.root, _guid_hex(dev), message, reload_covers=False))

    def change_playlist(self, playlist_id=None, remove=False):
        self._flush_ratings(lambda: self._change_playlist(playlist_id, remove))

    def _change_playlist(self, playlist_id=None, remove=False):
        if self.busy or not self.device or not self.device.writable:
            return
        name = None
        if playlist_id is None:
            name = simpledialog.askstring(tr("新建歌单"), tr("歌单名称"), parent=self.window)
            if not name:
                return
        tracks = [t.track_id for t in self.selected()] if self.view != "queue" else []
        try:
            entries = [self.rows[i][1] for i in self.tree.selection()] if remove else None
            desired = playlist_edit(self.device.library.snapshot, tracks, playlist_id=playlist_id, name=name,
                                    remove=remove, entry_ids=entries)
        except ValueError as exc:
            self._fail(tr("歌单"), str(exc), exc)
            return
        def show_new():
            created = next(p for p in self.device.library.snapshot.playlists if p.name == name.strip())
            if self.view == "queue":
                self.queue_target = created.playlist_id
            else:
                self.view = created.playlist_id
                self.search.set("")
            self.render()
        self._save(desired, tr("歌单已保存到 iPod。"), show_new if name is not None else None)

    def playlist_menu(self):
        if self.busy or not self.device or not self.device.writable or not self.selected():
            return
        menu = tk.Menu(self.window, tearoff=False)
        for playlist in self.device.library.snapshot.playlists:
            if editable_playlist(playlist):
                menu.add_command(label=playlist.name, command=lambda i=playlist.playlist_id: self.change_playlist(i))
        if menu.index("end") is not None:
            menu.add_separator()
        menu.add_command(label=tr("新建播放列表"), command=self.change_playlist)
        menu.tk_popup(self.add_to_list.winfo_rootx(), self.add_to_list.winfo_rooty() + self.add_to_list.winfo_height())

    def delete_key(self, _):
        if self.view == "queue":
            self.remove_pending()
        elif self.view in ("library", "audiobooks", "podcasts", "videos"):
            self.delete_music()
        elif self.view in self.target_keys:
            self.change_playlist(self.view, True)
        return "break"

    def manage_list(self, action):
        self._flush_ratings(lambda: self._manage_list(action))

    def _manage_list(self, action):
        dev = self.device
        if self.busy or not dev or not dev.writable or self.view not in self.target_keys:
            return
        snap = dev.library.snapshot
        playlist = next(p for p in snap.playlists if p.playlist_id == self.view)
        if action == "delete":
            if not self._confirm_unverified_write(dev):
                return
            if messagebox.askyesno(tr("删除播放列表"), tr("删除播放列表「{name}」？\n其中的歌曲会保留在曲库中。", name=playlist.name),
                                   default="no", parent=self.window):
                self._work(tr("正在删除播放列表…"),
                           lambda report: transfer(dev, (), BACKUPS, report, delete_playlist_id=playlist.playlist_id),
                           lambda _: self.load(dev.root, _guid_hex(dev), tr("播放列表已删除，歌曲已保留。"), reload_covers=False))
            return
        try:
            if action == "rename":
                name = simpledialog.askstring(tr("播放列表改名"), tr("新的播放列表名称"), initialvalue=playlist.name, parent=self.window)
                if name is not None:
                    self._save(rename_playlist(snap, playlist.playlist_id, name), tr("播放列表已改名。"))
            else:
                chosen = {self.rows[i][1] for i in self.tree.selection()}
                desired = move_playlist_entries(snap, playlist.playlist_id, chosen, -1 if action == "up" else 1)
                updated = next(p for p in desired.playlists if p.playlist_id == playlist.playlist_id)
                positions = [i for i, e in enumerate(updated.entries) if e.entry_id in chosen]
                def reselect():
                    current = next(p for p in self.device.library.snapshot.playlists if p.playlist_id == playlist.playlist_id)
                    entries = {current.entries[i].entry_id for i in positions}
                    self.tree.selection_set([i for i, (_, e) in self.rows.items() if e in entries and self.tree.exists(i)])
                self._save(desired, tr("播放顺序已保存。"), reselect)
        except ValueError as exc:
            self._fail(tr("播放列表"), str(exc), exc)

    def edit_tags(self):
        self._flush_ratings(self._edit_tags)

    def _edit_tags(self):
        tracks = self.selected()
        if self.busy or not self.device or not self.device.writable or self.view == "queue" or not tracks:
            return
        if len(tracks) > 1:
            ids = {t.track_id for t in tracks}
            name = simpledialog.askstring(tr("批量修改歌手"), tr("将选中 {n} 首歌曲的曲库歌手统一设为", n=len(ids)),
                                          parent=self.window)
            if name and name.strip():
                snap = self.device.library.snapshot
                edited = tuple(replace(t, artist=name.strip()) if t.track_id in ids else t for t in snap.tracks)
                self._save(replace(snap, tracks=edited), tr("已更新 {n} 首歌曲的曲库歌手。", n=len(ids)))
            return
        track = tracks[0]
        def save(title, artist, album, number=None):
            snapshot = self.device.library.snapshot
            changed = replace(track, title=title, artist=artist, album=album)
            if number is not None:
                changed = replace(changed, track_number=number[0],
                                  metadata=replace(changed.metadata, total_tracks=number[1]))
            desired = replace(snapshot, tracks=tuple(changed if t.track_id == track.track_id else t for t in snapshot.tracks))
            kind_done = (tr("视频信息") if is_video(track)
                         else tr("有声书信息") if is_audiobook(track)
                         else tr("播客信息") if is_podcast(track) else tr("歌曲信息"))
            self._save(desired, tr("{kind_done}已保存到 iPod 曲库。", kind_done=kind_done))
        edit_labels = ((tr("视频标题"), tr("作者"), tr("专辑/剧集")) if is_video(track)
                       else (tr("章节标题"), tr("作者"), tr("书名")) if is_audiobook(track)
                       else (tr("单集标题"), tr("主播"), tr("播客节目")) if is_podcast(track)
                       else (tr("歌名"), tr("歌手"), tr("专辑")))
        # Music and audiobooks are listed by track number within an album or book; videos and podcasts are not.
        number_label = (None if is_video(track) or is_podcast(track)
                        else tr("章节序号") if is_audiobook(track) else tr("音轨号"))
        dialogs.open_edit_track_dialog(self.window, self.px, track, save, labels=edit_labels, number_label=number_label)

    def set_album_artist(self):
        self._flush_ratings(self._set_album_artist)

    def _set_album_artist(self):
        """One album artist for the whole album of the selected songs, which joins an album the iPod lists as several."""
        dev, selected = self.device, self.selected()
        if self.busy or not dev or not dev.writable or self.view == "queue" or not selected:
            return
        # The whole album, wherever the iPod has split it, but not a same-named album by someone else.
        tracks = album_mates(dev.library.snapshot.tracks, selected)
        note = ""
        if not one_release(tracks):
            # Repeated track numbers: same-named albums by this artist that are different releases.
            chosen = {t.track_id for t in selected}
            tracks = [t for t in tracks if t.track_id in chosen]
            note = tr("同名的专辑里有重复的音轨号，可能是不同的版本，这次只修改选中的歌曲。") + "\n\n"
        current = {t.album_artist for t in tracks if t.album_artist}
        initial = next(iter(current)) if len(current) == 1 else album_artist_suggestion(tracks)[0]
        artists = sorted({t.artist for t in tracks if t.artist})
        shown = tr("、").join(artists[:4]) + (tr("……") if len(artists) > 4 else "")
        names = sorted({t.album for t in tracks if t.album})
        album = names[0] if len(names) == 1 else tr("{n} 张专辑", n=len(names))
        name = simpledialog.askstring(
            tr("设置专辑艺术家"),
            note + tr("「{album}」共 {n} 首，歌手：{artists}\n\n专辑艺术家相同的歌，在 iPod 上算同一张专辑并按音轨号排列。将它们的专辑艺术家设为：",
                      album=album, n=len(tracks), artists=shown or tr("未知")),
            initialvalue=initial, parent=self.window)
        if name is None:
            return
        try:
            desired = with_album_artist(dev.library.snapshot, [t.track_id for t in tracks], name)
        except ValueError as exc:
            self._fail(tr("设置专辑艺术家"), str(exc), exc)
            return
        self._save(desired, tr("已设置 {n} 首歌曲的专辑艺术家。", n=len(tracks)))

    def merge_split_albums(self):
        self._flush_ratings(self._merge_split_albums)

    def _merge_split_albums(self):
        """工具与备份 → 合并被拆开的专辑…: give each album the iPod lists as several its shared lead artist."""
        dev = self.device
        if self.busy or not dev or not dev.writable:
            return
        sure, unsure = {}, []
        for album, tracks in split_albums(dev.library.snapshot.tracks).items():
            name, certain = album_artist_suggestion(tracks)
            if certain:
                sure[album] = (name, tracks)
            else:
                unsure.append(album)
        if not sure and not unsure:
            messagebox.showinfo(tr("合并被拆开的专辑"), tr("没有发现被拆开的专辑。"), parent=self.window)
            return
        later = (tr("\n\n以下专辑的歌手没有共同的主歌手，没有自动处理。需要的话，选中其中的歌曲后右键「设置专辑艺术家…」：\n{albums}",
                    albums="\n".join(f"· {a}" for a in unsure[:10]) + (tr("\n……另有 {n} 张", n=len(unsure) - 10) if len(unsure) > 10 else ""))
                 if unsure else "")
        if not sure:
            messagebox.showinfo(tr("合并被拆开的专辑"), tr("没有可以自动合并的专辑。") + later, parent=self.window)
            return
        lines = "\n".join(tr("· {album} → {name}（{n} 首）", album=album, name=name, n=len(tracks))
                          for album, (name, tracks) in list(sure.items())[:15])
        if len(sure) > 15:
            lines += tr("\n……另有 {n} 张", n=len(sure) - 15)
        if not messagebox.askokcancel(
                tr("合并被拆开的专辑"),
                tr("这些专辑有歌曲缺少专辑艺术家，在 iPod 上被拆成了几张，歌曲也不按音轨号排列。"
                   "将为这些歌曲补上专辑艺术家：\n\n{lines}{later}\n\n只改 iPod 曲库，不改音频文件，改动前的曲库会备份在电脑上。",
                   lines=lines, later=later),
                parent=self.window):
            return
        snap = dev.library.snapshot
        for name, tracks in sure.values():
            snap = with_album_artist(snap, [t.track_id for t in tracks if not t.album_artist], name)
        self._save(snap, tr("已合并 {n} 张被拆开的专辑。", n=len(sure)))

    def reclassify_selected(self, target_kind):
        self._flush_ratings(lambda: self._reclassify_selected(target_kind))

    def _reclassify_selected(self, target_kind):
        dev = self.device
        tracks = [t for t in self.selected() if not is_video(t)]
        if self.busy or not dev or not dev.writable or self.view == "queue" or not tracks:
            return
        if target_kind == "podcast" and not getattr(dev, "supports_podcasts", True):
            return
        ids = tuple(dict.fromkeys(t.track_id for t in tracks))
        try:
            desired = reclassify_tracks(dev.library.snapshot, ids, target_kind)
        except ValueError as exc:
            self._fail(tr("切换内容分类"), str(exc), exc)
            return
        if desired == dev.library.snapshot:
            return
        label = tr(MEDIA_KIND_NAMES.get(target_kind, target_kind))
        self._save(desired, tr("已将 {n} 项内容切换为「{label}」。", n=len(ids), label=label))

    def export(self):
        dev, tracks = self.device, tuple(self.selected())
        if self.busy or not dev or not tracks or self.view == "queue":
            return
        all_vid = all(is_video(t) for t in tracks)
        all_pod = all(is_podcast(t) and not is_video(t) for t in tracks)
        all_book = all(is_audiobook(t) for t in tracks)
        exp_batch = "video" if all_vid else "audiobook" if all_book else "podcast" if all_pod else "music"
        exp_kind = trc("noun", BATCH_WORDS[exp_batch][1])
        folder = filedialog.askdirectory(parent=self.window, title=tr("将{exp_kind}导出到电脑上的文件夹", exp_kind=exp_kind))
        if folder:
            self._work(tr("正在导出{exp_kind}…", exp_kind=exp_kind), lambda report: export_tracks(dev, tracks, folder, report),
                       lambda n: self.status.set(tr("新导出 {n} {exp_unit}到 {folder}。相同内容已跳过。", n=n, exp_unit=_unit(exp_batch, n), folder=folder)))

    def rate(self, rating):
        """Give the selected songs this rating, from 0 to 100. Saving also merges what the iPod recorded."""
        dev, tracks = self.device, self.selected()
        if self.busy or not dev or not dev.writable or not tracks or self.view == "queue":
            return
        if not self._confirm_unverified_write(dev):
            return
        ratings = {**self.pending_ratings, **{t.track_id: rating for t in tracks}}
        self.pending_ratings = {}
        self._cancel_rating_timer()
        done = tr("已将 {n} 首歌曲评为 {value}。", n=len(ratings), value='★' * (rating // 20)) if rating else tr("已清除 {n} 首歌曲的评级。", n=len(ratings))
        self._write_ratings(ratings, done)

    def group_context_click(self, event):
        if self.busy or self.browse != "album" or self.view == "queue":
            return
        row = self.groups.identify_row(event.y)
        if not row:
            return
        self.groups.selection_set(row)
        self.choose_group(None)
        dev = self.device
        can_cover = bool(dev and dev.writable and dev.supports_covers)
        tracks = [item[0] for item in self.rows.values() if is_managed_media(item[0])]
        has_album_cover = any(t.artwork_id for t in tracks)
        menu = tk.Menu(self.window, tearoff=False)
        menu.add_command(label=tr("从本地图片更换该专辑封面…"),
                         state="normal" if can_cover and tracks else "disabled",
                         command=lambda: self.replace_device_cover_from_file(tracks))
        menu.add_command(label=tr("在线抓取该专辑封面与信息…"),
                         state="normal" if can_cover and tracks else "disabled",
                         command=lambda: self.search_device_cover(tracks))
        menu.add_command(label=tr("删除该专辑设备封面"),
                         state="normal" if can_cover and has_album_cover else "disabled",
                         command=lambda: self.remove_device_cover(tracks))
        menu.add_separator()
        menu.add_command(label=tr("批量在线补齐缺失封面…"),
                         state="normal" if can_cover else "disabled",
                         command=self.fetch_missing_device_covers)
        menu.tk_popup(event.x_root, event.y_root)

    def context_click(self, event):
        row = self.tree.identify_row(event.y)
        if row and row not in self.tree.selection():
            self.tree.selection_set(row)
        elif not row:
            self.tree.selection_remove(*self.tree.selection())
        self.action_menu(event.x_root, event.y_root)

    def action_menu(self, x=None, y=None):
        if self.busy:
            return
        menu = tk.Menu(self.window, tearoff=False)
        selected = self.selected()
        writable = self.device is not None and self.device.writable
        first_sel = selected[0] if selected else None
        sel_is_video = bool(
            first_sel is not None and (
                (self.view == "queue" and first_sel in self.pending and self.pending[first_sel].is_video)
                or (self.view != "queue" and is_video(first_sel))
            )
        )
        if self.view == "queue":
            menu.add_command(label=tr("▶ 试看视频") if sel_is_video else tr("▶ 试听音频"), accelerator="Space",
                             command=self.play_selected, state="normal" if selected else "disabled")
            menu.add_separator()
            menu.add_command(label=tr("勾选"), command=lambda: self.set_checked(True), state="normal" if selected else "disabled")
            menu.add_command(label=tr("取消勾选"), command=lambda: self.set_checked(False), state="normal" if selected else "disabled")
            menu.add_separator()
            menu.add_command(label=tr("从待传列表移除"), command=self.remove_pending, state="normal" if selected else "disabled")
        else:
            menu.add_command(label=tr("▶ 试看视频") if sel_is_video else tr("▶ 播放 / 试听"), accelerator="Space",
                             command=self.play_selected, state="normal" if selected else "disabled")
            menu.add_separator()
            menu.add_command(label=tr("导出到电脑"), state="normal" if selected else "disabled", command=self.export)
            edit_single = (tr("编辑视频信息") if self.view == "videos"
                           else tr("编辑有声书信息") if self.view == "audiobooks"
                           else tr("编辑播客信息") if self.view == "podcasts"
                           else tr("编辑歌曲信息"))
            menu.add_command(label=tr("批量修改歌手") if len(selected) > 1 else edit_single,
                             state="normal" if writable and selected else "disabled",
                             command=self.edit_tags)
            menu.add_command(label=tr("设置专辑艺术家…"),
                             state="normal" if writable and selected and all(map(is_music, selected)) else "disabled",
                             command=self.set_album_artist)
            audio_sel = bool(selected) and all(not is_video(t) for t in selected)
            kind_menu = tk.Menu(menu, tearoff=False)
            kind_menu.add_command(label=tr("音乐"), command=lambda: self.reclassify_selected("music"))
            kind_menu.add_command(label=tr("有声书"), command=lambda: self.reclassify_selected("audiobook"))
            if not self.device or getattr(self.device, "supports_podcasts", True):
                kind_menu.add_command(label=tr("播客"), command=lambda: self.reclassify_selected("podcast"))
            menu.add_cascade(label=tr("切换内容分类"), menu=kind_menu,
                             state="normal" if writable and audio_sel else "disabled")
            can_lyrics = bool(
                len(selected) == 1 and self.device and not is_video(selected[0])
                and selected[0].metadata.location and supports_embedded_lyrics(selected[0].metadata.location)
            )
            menu.add_command(label=tr("查看 / 编辑歌词…") if (writable and getattr(self.device, "supports_lyrics", True)) else tr("查看歌词…"),
                             state="normal" if can_lyrics else "disabled",
                             command=self.edit_device_lyrics)
            cover_targets = self._cover_targets()
            can_cover = bool(writable and self.device.supports_covers and cover_targets)
            cover_menu = tk.Menu(menu, tearoff=False)
            cover_menu.add_command(label=tr("从本地图片更换封面…"),
                                   state="normal" if can_cover else "disabled",
                                   command=self.replace_device_cover_from_file)
            cover_menu.add_command(label=tr("在线抓取封面与信息…"),
                                   state="normal" if can_cover else "disabled",
                                   command=self.search_device_cover)
            cover_menu.add_separator()
            cover_menu.add_command(label=tr("删除设备封面"),
                                   state="normal" if can_cover and any(t.artwork_id for t in cover_targets) else "disabled",
                                   command=self.remove_device_cover)
            menu.add_cascade(label=tr("封面"), menu=cover_menu, state="normal" if can_cover else "disabled")
            stars = tk.Menu(menu, tearoff=False)
            for count in (5, 4, 3, 2, 1):
                stars.add_command(label="★" * count, command=lambda count=count: self.rate(count * 20))
            stars.add_separator()
            stars.add_command(label=tr("清除评级"), command=lambda: self.rate(0))
            menu.add_cascade(label=tr("评级"), menu=stars, state="normal" if writable and selected else "disabled")
            menu.add_separator()
            menu.add_command(label=tr("新建歌单"), state="normal" if writable else "disabled", command=self.change_playlist)
            editable = [p for p in self.device.library.snapshot.playlists if editable_playlist(p)] if self.device else []
            sub = tk.Menu(menu, tearoff=False)
            for p in editable:
                sub.add_command(label=p.name, command=lambda i=p.playlist_id: self.change_playlist(i))
            menu.add_cascade(label=tr("加入已有歌单"), menu=sub, state="normal" if writable and selected and editable else "disabled")
            if any(p.playlist_id == self.view for p in editable):
                menu.add_command(label=tr("从当前歌单移除"), command=lambda: self.change_playlist(self.view, True),
                                 state="normal" if writable and selected else "disabled")
            menu.add_separator()
            del_label = (tr("从 iPod 删除有声书") if self.view == "audiobooks"
                         else tr("从 iPod 删除播客") if self.view == "podcasts"
                         else tr("从 iPod 删除视频") if self.view == "videos"
                         else tr("从 iPod 删除歌曲"))
            menu.add_command(label=del_label, accelerator="Delete" if self.view in ("library", "audiobooks", "podcasts", "videos") else "",
                             command=self.delete_music,
                             state="normal" if writable and selected and all(is_managed_media(t) for t in selected) else "disabled")
        if x is None:
            x, y = self.actions.winfo_rootx(), self.actions.winfo_rooty() + self.actions.winfo_height()
        menu.tk_popup(x, y)

    def tools_menu(self):
        menu = tk.Menu(self.window, tearoff=False)
        dev = self.device
        writable = dev and dev.writable and not self.busy
        music_state = "normal" if writable and any(map(is_music, dev.library.snapshot.tracks)) else "disabled"
        media_state = "normal" if writable and any(map(is_managed_media, dev.library.snapshot.tracks)) else "disabled"
        cover_state = "normal" if media_state == "normal" and dev.supports_covers else "disabled"
        lyrics_state = ("normal" if writable and getattr(dev, "supports_lyrics", True)
                        and any(not is_video(t) for t in dev.library.snapshot.tracks) else "disabled")
        menu.add_command(label=tr("修改设备名称"), accelerator="F2", command=self.change_device_name,
                         state="normal" if writable else "disabled")
        menu.add_command(label=tr("清空音乐库"), command=lambda: self.delete_music(all_music=True), state=music_state)
        menu.add_command(label=tr("补齐设备封面"), command=self.repair_covers, state=cover_state)
        menu.add_command(label=tr("在线补齐缺失封面…"), command=self.fetch_missing_device_covers, state=cover_state)
        menu.add_command(label=tr("整理机内歌词…"), command=self.organize_lyrics, state=lyrics_state)
        menu.add_command(label=tr("合并被拆开的专辑…"), command=self.merge_split_albums, state=music_state)
        menu.add_separator()
        has_media = bool(dev and any(map(is_managed_media, dev.library.snapshot.tracks)))
        menu.add_command(label=tr("备份 iPod 内容到电脑…"), command=self.backup_contents,
                         state="normal" if has_media and not self.busy else "disabled")
        menu.add_command(label=tr("打开电脑上的曲库索引备份"), state="normal" if BACKUPS.is_dir() else "disabled",
                         command=lambda: system.open_folder(BACKUPS))
        menu.add_command(label=tr("清理旧曲库备份…"), state="normal" if BACKUPS.is_dir() and not self.busy else "disabled",
                         command=self.cleanup_backups)
        def enter_guid():
            value = simpledialog.askstring(tr("设备校验"), tr("输入这台 iPod 的 16 位十六进制 FireWire GUID"), parent=self.window)
            if value:
                self.load(dev.root, value.strip())
        can_enter_guid = (dev and not dev.writable and getattr(dev, "readonly_reason", "") not in UNSIGNABLE_REASONS
                          and not self.busy)
        menu.add_command(label=tr("填写设备 GUID"), command=enter_guid,
                         state="normal" if can_enter_guid else "disabled")
        menu.add_command(label=tr("Apple 编码器"), command=self.apple_encoders,
                         state="disabled" if self.busy else "normal")
        has_interrupted = bool(dev and not self.busy and (dev.writable or can_recover_incomplete_shuffle(dev))
                               and has_pending_recovery(dev.root))
        menu.add_command(label=tr("恢复中断操作"),
                         command=lambda: self._work(tr("核对中断记录…"), lambda report: recover_interrupted(dev, BACKUPS, report),
                                                    lambda note: self.load(dev.root, _guid_hex(dev), note or tr("中断记录已处理。"))),
                         state="normal" if has_interrupted else "disabled")
        if dev and getattr(dev, "readonly_reason", "") == "shuffle_incomplete" and dev.shuffle_rebuildable:
            menu.add_command(label=tr("按可读内容重建 Shuffle 曲库…"), command=self.rebuild_shuffle,
                             state="disabled" if self.busy or has_pending_recovery(dev.root) else "normal")
        menu.add_separator()
        # The defaults (theme, formats, covers, lyrics, duplicates, video) live in the 设置 window.
        menu.add_command(label=tr("设置…"), accelerator="Cmd+," if system.MAC else "Ctrl+,",
                         command=lambda: self.window.after(20, self.open_settings))
        menu.add_command(label=tr("检查更新"), command=lambda: self.check_updates(asked=True))
        menu.add_command(label=tr("使用说明"), command=lambda: messagebox.showinfo(
            "ClassicDrop " + __version__, dialogs.help_text(BACKUPS), parent=self.window))
        menu.tk_popup(self.tools_button.winfo_rootx(), self.tools_button.winfo_rooty() + self.tools_button.winfo_height())

    def rebuild_shuffle(self):
        """Let an iTunesSD-only shuffle be written although part of its iTunesSD can't be read or rewritten."""
        dev = self.device
        if (self.busy or dev is None or dev.readonly_reason != "shuffle_incomplete" or not dev.shuffle_rebuildable
                or has_pending_recovery(dev.root)):
            return
        lines = "\n".join("· " + line for line in shuffle_issue_lines(dev))
        if not messagebox.askokcancel(
                tr("按可读内容重建 Shuffle 曲库"),
                tr("这台 Shuffle 的 iTunesSD 有以下内容读不出来，或本软件不能重写：\n\n{lines}\n\n"
                   "继续后，下次写入（传歌、删除或改歌单）会按能读取的内容重写 iTunesSD，以上内容不再出现在 iPod 上。"
                   "音频文件仍留在 iPod 上，不会删除；写入前的 iTunesSD 会备份到电脑。\n\n要继续吗？", lines=lines),
                icon="warning", default=messagebox.CANCEL, parent=self.window):
            return
        self._shuffle_rebuild_ok.add((dev.root, dev.shuffle_sd_digest))
        diagnostics.log.info("用户同意按可读内容重建 Shuffle 曲库（%d 处无法读取）", len(dev.shuffle_issues))
        self.device = dev.accept_shuffle_rebuild()
        self.render()
        self.status.set(tr("已可以写入。下次写入时会按能读取的内容重写 iTunesSD。"))

    def edit_device_lyrics(self):
        self._flush_ratings(self._edit_device_lyrics)

    def _edit_device_lyrics(self):
        dev, tracks = self.device, self.selected()
        if self.busy or not dev or self.view == "queue" or len(tracks) != 1:
            return
        track = tracks[0]
        loc = track.metadata.location
        if is_video(track) or not loc or not supports_embedded_lyrics(loc):
            messagebox.showinfo(tr("查看歌词"), tr("该文件格式不支持 iPod 原厂内嵌歌词（仅支持 MP3 和 M4A）。"), parent=self.window)
            return
        audio_path = inside(dev.root, loc)
        if not audio_path.is_file():
            self._fail(tr("读取歌词"), tr("设备上找不到这首歌的音频文件。"))
            return
        try:
            current = read_embedded_lyrics(audio_path)
        except Exception as exc:
            self._fail(tr("读取歌词"), diagnostics.friendly_error(exc), exc)
            return
        readonly = not (dev.writable and getattr(dev, "supports_lyrics", True))

        def on_save(new_text):
            if readonly:
                return
            if not self._confirm_unverified_write(dev):
                return
            def done(res):
                rew, flg, _ = res
                if rew or flg:
                    msg = tr("歌词已保存到 iPod。可以安全弹出设备。") if new_text else tr("已清除该歌曲的机内歌词。")
                    self.load(dev.root, _guid_hex(dev), msg, reload_covers=False)
                else:
                    self.status.set(tr("歌词没有改动。"))
            self._work(tr("正在写入歌词到 iPod…"),
                       lambda report: update_device_lyrics(dev, {track.track_id: new_text}, BACKUPS, report),
                       done)

        dialogs.open_lyrics_dialog(
            self.window, self.px, title=track.title, initial_text=current,
            source_label=tr("机内音频") if current else "", readonly=readonly, on_save=on_save,
        )

    def organize_lyrics(self):
        self._flush_ratings(self._organize_lyrics)

    def _organize_lyrics(self):
        dev = self.device
        if self.busy or not dev or not dev.writable or not getattr(dev, "supports_lyrics", True):
            return

        def scanned(summary):
            updates = summary.merged_updates
            if not updates:
                messagebox.showinfo(
                    tr("整理机内歌词"),
                    tr("已检查机内 {scanned_tracks} 首音频，所有歌词均已整洁且显示标志正常，无需整理。", scanned_tracks=summary.scanned_tracks),
                    parent=self.window,
                )
                return
            lines = []
            if summary.timestamp_updates:
                lines.append(tr("· {n} 首带有 LRC 时间戳（将精简为纯文本并保留作词作曲行）", n=len(summary.timestamp_updates)))
            if summary.flag_fixes:
                lines.append(tr("· {n} 首已有内嵌歌词但未开启设备歌词显示标志（将自动修复）", n=len(summary.flag_fixes)))
            if summary.v23_upgrades:
                lines.append(tr("· {n} 首 MP3 歌词格式 iPod 读不到（ID3v2.4 或 TXXX，将转为 iPod 兼容的 ID3v2.3）", n=len(summary.v23_upgrades)))
            if summary.stale_flags:
                lines.append(tr("· {n} 首空歌词但仍标有歌词标志（将自动清理）", n=len(summary.stale_flags)))
            prompt = (
                tr("共检查机内 {scanned_tracks} 首音频，发现 {n} 首需要整理：\n\n", scanned_tracks=summary.scanned_tracks, n=len(updates))
                + "\n".join(lines)
                + tr("\n\n整理前会自动备份原曲库与待改音频，中断可安全回滚。是否立即整理？")
            )
            if not messagebox.askyesno(tr("整理机内歌词"), prompt, parent=self.window):
                return
            if not self._confirm_unverified_write(dev):
                return

            def done(res):
                rew, flg, _ = res
                parts = []
                if rew:
                    parts.append(tr("已精简/更新 {rew} 首音频歌词", rew=rew))
                if flg:
                    parts.append(tr("修复 {flg} 首设备显示标志", flg=flg))
                msg = (tr("，").join(parts) + tr("。可以安全弹出设备。")) if parts else tr("机内歌词已是最新状态。")
                self.load(dev.root, _guid_hex(dev), msg, reload_covers=False)

            self._work(tr("正在整理机内歌词…"),
                       lambda report: update_device_lyrics(dev, updates, BACKUPS, report),
                       done)

        self._work(tr("正在扫描机内歌词…"), lambda report: scan_device_lyrics(dev, report), scanned)

    def cleanup_backups(self):
        """Inspect backup disk usage and safely prune old snapshots while protecting any pending recovery."""
        if self.busy or not BACKUPS.is_dir():
            return
        dev = self.device

        def inspect(_):
            return backup_summary(BACKUPS, device=dev, keep=MANUAL_BACKUP_KEEP, all_devices=True)

        def ready(summary):
            if summary.removable_snapshots == 0:
                if summary.skipped_pending_device:
                    msg = (tr("当前连接设备存在未完成的中断记录，已自动跳过该设备的备份以保障恢复安全；"
                           "其余设备暂无超出保留份数的旧备份。"))
                else:
                    msg = (tr("电脑上当前共有 {total_snapshots} 份曲库索引备份（约 {value}），均在每台设备最近 {MANUAL_BACKUP_KEEP} 份保留范围内，无需清理。", total_snapshots=summary.total_snapshots, value=format_bytes(summary.total_bytes), MANUAL_BACKUP_KEEP=MANUAL_BACKUP_KEEP))
                messagebox.showinfo(tr("清理旧曲库备份"), msg, parent=self.window)
                return
            note = (tr("\n\n注意：当前连接设备存在中断恢复记录，该设备的备份将被自动跳过以保障安全恢复。")
                    if summary.skipped_pending_device else "")
            prompt = (tr("电脑上当前共有 {total_snapshots} 份曲库索引备份（约 {value}）。\n\n将为每台设备保留最近 {MANUAL_BACKUP_KEEP} 份，清理其余 {removable_snapshots} 份旧备份（预计释放约 {value2}）。{note}\n\n是否继续清理？", total_snapshots=summary.total_snapshots, value=format_bytes(summary.total_bytes), MANUAL_BACKUP_KEEP=MANUAL_BACKUP_KEEP, removable_snapshots=summary.removable_snapshots, value2=format_bytes(summary.removable_bytes), note=note))
            if not messagebox.askyesno(tr("清理旧曲库备份"), prompt, parent=self.window):
                return

            def do_prune(_):
                return prune_backups(BACKUPS, device=dev, keep=MANUAL_BACKUP_KEEP, all_devices=True)

            def pruned(res):
                removed, freed = res
                if removed:
                    self.status.set(tr("已清理 {removed} 份旧曲库备份，释放约 {value}。", removed=removed, value=format_bytes(freed)))
                else:
                    self.status.set(tr("没有需要清理的旧曲库备份。"))

            self._work(tr("正在清理旧曲库备份…"), do_prune, pruned)

        self._work(tr("正在统计曲库备份…"), inspect, ready)

    def apple_encoders(self):
        """Offer Apple's CoreAudioToolbox encoder, fetched from Apple's iTunes installer, or remove ours."""
        if self.busy:
            return
        if system.MAC:
            messagebox.showinfo(tr("Apple 编码器"),
                                tr("转换 AAC 时使用 macOS 内置的 Apple 编码器，ALAC 无损直接使用内置 FFmpeg 编码，无需安装其他组件。"),
                                parent=self.window)
            return
        def checked(_):
            encoders.refresh()
            return encoders.apple_version(), encoders.apple_source()
        def done(result):
            version, source = result
            if version and source == "qtfiles":
                self.status.set(tr("Apple 编码器已启用（{version}）。", version=version))
                if messagebox.askyesno(tr("Apple 编码器"),
                                       tr("Apple 编码器已启用（{version}）。转换 ALAC 和 AAC 时使用 Apple 的编码器。要移除这些组件吗？", version=version), parent=self.window):
                    encoders.remove_apple()
                    self.status.set(tr("已移除 Apple 编码器组件。"))
            elif version:
                self.status.set(tr("Apple 编码器已启用（{version}），来自已安装的 iTunes。", version=version))
                messagebox.showinfo(tr("Apple 编码器"),
                                    tr("正在使用电脑上已安装的 iTunes 提供的 Apple 编码器（{version}），不需要另外下载。", version=version), parent=self.window)
            else:
                self.status.set(tr("Apple 编码器未启用。"))
                if messagebox.askyesno(tr("Apple 编码器"),
                                       tr("转换 AAC 时可以改用 Apple 的编码器，音质更好。程序会从 Apple 官网下载 iTunes "
                                       "安装包（约 200 MB），只提取编码器需要的组件（约 43 MB），不会安装 iTunes。要继续吗？"),
                                       parent=self.window):
                    self._work(tr("正在下载 iTunes 安装包…"), encoders.install_apple, installed)
        def installed(version):
            self.status.set(tr("Apple 编码器已启用（{version}）。", version=version))
            messagebox.showinfo(tr("Apple 编码器"), tr("Apple 编码器已启用（{version}）。", version=version), parent=self.window)
        self._work(tr("正在检查 Apple 编码器…"), checked, done)

    def check_updates(self, asked=False):
        """Look for a newer release without holding up the window. asked is True when the user chose the menu item."""
        if asked:
            self.status.set(tr("正在检查更新…"))
        def worker():
            try:
                found = check_for_updates(__version__)
            except Exception as exc:
                found = exc
            self.events.put(("update", (found, asked)))
        Thread(target=worker, daemon=True).start()

    def _update_checked(self, found, asked):
        if isinstance(found, Exception):
            if asked:
                self.status.set(tr("检查更新失败：{value}", value=diagnostics.friendly_error(found)))
            return
        if not found:
            if asked:
                self.status.set(tr("当前已是最新版本 {version}。", version=__version__))
            return
        self.latest_update = found
        self._offer_update()
        self.status.set(tr("发现新版本 {version} · 点右下角的版本号查看", version=found.version))
        if asked:
            self.open_versions()

    def _offer_update(self):
        if self.latest_update:
            self.update_dot.pack(side="left", padx=self.px(3, 0))
        else:
            self.update_dot.pack_forget()

    def _can_update_now(self):
        """Installing closes the program, so it waits for work in progress and for songs still queued."""
        if self.busy or _disabled(self.window):
            messagebox.showwarning(tr("无法更新"), tr("请等待当前操作完成后再更新。"), parent=self.window)
            return False
        if self.pending:
            kind = _media_batch_kind(self.pending.values())
            messagebox.showwarning(tr("无法更新"), tr("待传列表里还有 {n} {unit}{noun}，请先传入或移除后再更新。", n=len(self.pending), unit=_unit(kind, len(self.pending)), noun=_noun(kind)),
                                   parent=self.window)
            return False
        return True

    def open_support(self):
        """Show the centered voluntary support dialog with the 3-tier WeChat QR code."""
        if self.support_dialog and self.support_dialog.winfo_exists():
            return
        self.support_dialog = dialogs.open_support_dialog(
            self.window, self.px,
            qr_path=_asset_path("assets", "support_qr.png"),
            on_close=self.close_support,
        )

    def close_support(self):
        if self.support_dialog and self.support_dialog.winfo_exists():
            self.support_dialog.destroy()
        self.support_dialog = None

    def open_feedback(self):
        """Prepare the diagnostics for an Issue: environment, the last error and the recent log."""
        if self.feedback_dialog and self.feedback_dialog.winfo_exists():
            return
        player = self.device.profile if self.device else None
        model = tr("{name}（{value}）", name=player.name, value=describe(player)) if player else ""
        text = diagnostics.report(model)
        def show_logs():
            diagnostics.LOGS.mkdir(parents=True, exist_ok=True)
            system.open_folder(diagnostics.LOGS)
        dialog, notes, _, buttons = dialogs.create_text_dialog(
            self.window, self.px, title=tr("反馈问题"), height=20,
            intro=tr("下面的内容会复制到剪贴板。Issue 是公开的，提交前可以在 GitHub 上删改。"),
            link_text=tr("打开日志文件夹"), on_link=show_logs, on_close=self.close_feedback)
        self.feedback_dialog, self.feedback_text, self.feedback_buttons = dialog, notes, buttons
        notes.insert("end", text)
        notes.configure(state="disabled")
        def copy_and_open():
            self.window.clipboard_clear()
            self.window.clipboard_append(text)
            webbrowser.open(issue_url(model), new=2)
            self.close_feedback()
        ttk.Button(buttons, text=tr("关闭"), command=self.close_feedback).pack(side="left")
        ttk.Button(buttons, text=tr("复制并打开 GitHub"), style="Accent.TButton",
                   command=copy_and_open).pack(side="left", padx=self.px(8, 0))
        dialogs.center_dialog(self.window, dialog)

    def close_feedback(self):
        if self.feedback_dialog and self.feedback_dialog.winfo_exists():
            self.feedback_dialog.destroy()
        self.feedback_dialog = None

    def open_versions(self):
        """Show what each release changed, and offer the newer one when there is one."""
        if self.update_dialog and self.update_dialog.winfo_exists():
            return
        px = self.px
        dialog, notes, state_label, buttons = dialogs.create_text_dialog(
            self.window, px, title=tr("版本与更新"), height=17, heading="ClassicDrop " + __version__,
            link_text=tr("在 GitHub 上查看全部版本"),
            on_link=lambda: webbrowser.open(PROJECT_URL + "/releases", new=2),
            on_close=self.close_versions)
        self.update_dialog, self.version_notes, self.version_state, self.version_buttons = (
            dialog, notes, state_label, buttons)
        notes.tag_configure("version", font=(theme.FONT, 11, "bold"), spacing1=px(9))
        notes.tag_configure("date", foreground=theme.MUTED, font=(theme.FONT, 9))
        notes.tag_configure("new", foreground=theme.ALERT, font=(theme.FONT, 9, "bold"))
        notes.tag_configure("quiet", foreground=theme.MUTED)
        self._show_versions((), tr("正在读取更新记录…"), checked=False)
        dialogs.center_dialog(self.window, dialog)
        self.history_stamp += 1
        stamp = self.history_stamp
        def worker():
            try:
                found = release_history(__version__)
            except Exception as exc:
                found = exc
            self.events.put(("history", (stamp, found)))
        Thread(target=worker, daemon=True).start()

    def close_versions(self):
        if self.update_dialog and self.update_dialog.winfo_exists():
            self.update_dialog.destroy()
        self.update_dialog = None

    def _history_arrived(self, stamp, found):
        if stamp != self.history_stamp or not (self.update_dialog and self.update_dialog.winfo_exists()):
            return
        if isinstance(found, Exception):
            self._show_versions((), tr("无法读取更新记录：{value}", value=diagnostics.friendly_error(found)), checked=False)
            return
        releases, update = found
        if update:
            self.latest_update = update
            self._offer_update()
        self._show_versions(releases, "" if releases else tr("还没有发布记录。"), checked=True)

    def _show_versions(self, releases, remark, *, checked):
        """Fill the open dialog. checked is True once GitHub has answered."""
        info = self.latest_update
        listed = list(releases)
        if info and all(version_key(r.version) != version_key(info.version) for r in listed):
            # Known from the check at start, even when the full list cannot be read now.
            listed.insert(0, Release(info.version, info.url, "", plain_notes(info.notes)))
        notes = self.version_notes
        font = tkfont.Font(font=notes["font"])
        room = (int(notes["width"]) - 1) * font.measure("0")  # the box is that many digits wide
        notes.configure(state="normal")
        notes.delete("1.0", "end")
        for release in listed:
            notes.insert("end", release.version, "version")
            if release.published:
                notes.insert("end", "   " + release.published, "date")
            if info and version_key(release.version) == version_key(info.version):
                notes.insert("end", tr("   新版本"), "new")
            elif version_key(release.version) == version_key(__version__):
                notes.insert("end", tr("   当前版本"), "date")
            notes.insert("end", "\n" + theme.wrap_lines(release.notes or tr("（没有更新说明）"), font.measure, room) + "\n")
        if remark:
            notes.insert("end", ("\n" if listed else "") + remark, "quiet")
        notes.configure(state="disabled")
        self.version_state.configure(text=tr("发现新版本 {version}", version=info.version) if info else tr("已是最新版本") if checked else "",
                                     fg=theme.ALERT if info else theme.MUTED)
        for button in self.version_buttons.winfo_children():
            button.destroy()
        ttk.Button(self.version_buttons, text=tr("关闭"), command=self.close_versions).pack(side="left")
        if info:
            def accept():
                self.close_versions()
                if info.download_url:
                    self.download_update()
                else:
                    webbrowser.open(info.url, new=2)
            ttk.Button(self.version_buttons, text=tr("下载并安装 {version}", version=info.version) if info.download_url else (tr("打开下载页") if system.MAC else tr("打开发布页")),
                       style="Accent.TButton", command=accept).pack(side="left", padx=self.px(8, 0))

    def download_update(self):
        info = self.latest_update
        if not info or not self._can_update_now():
            return
        destination = Path(tempfile.gettempdir()) / "ClassicDrop" / "updates" / info.installer_name
        def work(report):
            shown = [-1]
            def progress(done, total):
                share = done * 100 // total if total else 0
                if share != shown[0]:
                    shown[0] = share
                    report(progress_share(tr("正在下载更新 {value:.1f} MB · {share}%", value=done / 2**20, share=share) if total
                                          else tr("正在下载更新 {value:.1f} MB", value=done / 2**20), done, total))
            try:
                package = download_update(info, destination, progress)
                if system.MAC:
                    return mac_update.prepare(package, info.version, report)
                return package
            except Exception as exc:
                return exc
        self._work(tr("正在下载更新 {version}…", version=info.version), work, self._install_update)

    def _install_update(self, installer):
        # The user can still click stars during the download. Neither installer may start before
        # the final write succeeds; launching first could terminate us with a write in progress.
        if not isinstance(installer, Exception) and not (system.MAC and installer[0] == "manual"):
            self._flush_ratings(lambda: self._launch_update(installer))
        else:
            self._launch_update(installer)

    def _launch_update(self, installer):
        info = self.latest_update
        if system.MAC and not isinstance(installer, Exception):
            if installer[0] == "manual":
                subprocess.Popen(["open", str(installer[1])])
                self.status.set(tr("已打开更新包。请把新版 ClassicDrop 拖到「应用程序」文件夹替换旧版。"))
                return
            try:
                mac_update.launch_swap(installer[1], installer[2], system.LOGS / "update.log")
            except OSError as exc:
                installer = exc
            else:
                self.close()  # the helper swaps once we exit
                return
        if not isinstance(installer, Exception):
            self.status.set(tr("更新包校验完成，正在安装…"))
            try:
                # The installer closes this program, replaces its files and starts the new version.
                subprocess.Popen([str(installer), "/VERYSILENT", "/NORESTART", "/SUPPRESSMSGBOXES"], cwd=installer.parent)
            except OSError as exc:
                installer = exc
            else:
                self.window.destroy()
                return
        diagnostics.remember(str(installer) or type(installer).__name__, installer)
        shown = diagnostics.friendly_error(installer)
        self.status.set(tr("自动更新失败：{shown}", shown=shown))
        choice = messagebox.askyesnocancel(
            tr("自动更新失败"), tr("{shown}\n\n选择「是」重试下载，选择「否」打开发布页手动下载。", shown=shown), parent=self.window)
        if choice:
            self.download_update()
        elif choice is False and info:
            webbrowser.open(info.url, new=2)

    def _space_play(self, _=None):
        self.play_selected()
        return "break"

    def play_selected(self):
        if self.busy or self.view == "photos":
            return
        chosen = self.selected()
        if not chosen:
            return
        item = chosen[0]
        if self.view == "queue":
            song = self.pending.get(item)
            if song is None:
                return
            if not song.path.is_file():
                self.status.set(tr("找不到本地文件，无法试听/试看。"))
                return
            if song.is_video:
                profile = getattr(self.device, "video_profile", None) or CLASSIC_VIDEO
                ready = song.valid_preconverted(profile)
                self._open_video_preview(
                    song.path, song.title,
                    subtitle_path=song.subtitle,
                    subtitle_font=song.subtitle_font,
                    subtitle_size=song.subtitle_size,
                    framing=song.video_framing,
                    preconverted=ready,
                )
                return
            key = ("queue", song.key)
            if self._play_meta and self._play_meta.get("key") == key:
                self.toggle_playback()
                return
            start_s = song.cue.start_seconds if song.cue else 0.0
            dur_s = None
            if song.cue and song.cue.end_frames is not None:
                dur_s = max(0.5, song.cue.end_frames / 75.0 - song.cue.start_seconds)
            label = f"{song.title} · {song.artist}" if song.artist else song.title
            self._start_audio_playback(song.path, label, key=key, start_s=start_s, duration_s=dur_s)
            return

        dev = self.device
        if dev is None:
            return
        location = getattr(item.metadata, "location", "")
        if not location:
            self.status.set(tr("该条目没有可播放的设备文件路径。"))
            return
        src = inside(dev.root, location)
        if not src.is_file():
            self.status.set(tr("设备上找不到该媒体文件，请先刷新设备。"))
            return
        if is_video(item):
            self._open_video_preview(src, item.title)
            return
        key = ("track", item.track_id)
        if self._play_meta and self._play_meta.get("key") == key:
            self.toggle_playback()
            return
        label = f"{item.title} · {item.artist}" if item.artist else item.title
        self._start_audio_playback(src, label, key=key, duration_ms=getattr(item, "length_ms", 0))

    def _open_video_preview(self, path, title, *, subtitle_path=None,
                            subtitle_font=DEFAULT_SUBTITLE_FONT, subtitle_size=DEFAULT_SUBTITLE_SIZE,
                            framing=None, preconverted=None):
        self.stop_playback()
        profile = getattr(self.device, "video_profile", None) or CLASSIC_VIDEO
        self._video_dialog = VideoPreviewDialog(
            self.window, path=path, title=title, profile=profile,
            subtitle_path=subtitle_path, subtitle_font=subtitle_font, subtitle_size=subtitle_size,
            framing=framing, preconverted=preconverted,
        )

    def _start_audio_playback(self, path, title, *, key, start_s=0.0, duration_s=None, duration_ms=0):
        """Play an audio file, or a span of it, a few minutes at a time (see ChunkedPlayback)."""
        self.stop_playback()
        self._play_meta = {"key": key, "title": title}
        self.player_title.configure(text=tr("正在准备：{title}", title=title))
        self.player_toggle_btn.configure(text=tr("准备中…"), state="disabled")
        self.player_slider.configure(state="disabled", to=1.0)
        self.player_pos_var.set(0.0)
        self.player_clock.configure(text="0:00 / " + (format_clock(duration_ms / 1000.0) if duration_ms else "--:--"))
        self.player_bar.grid()
        self._playback = ChunkedPlayback(self.audio_player, path, start_s=start_s, duration_s=duration_s,
                                         duration_ms=duration_ms)
        self._playback.start(0)

    def toggle_playback(self):
        playback = self._playback
        if playback is None:
            return
        state = playback.state
        if state == "ended":
            playback.start(0)
        elif state == "paused" or (state == "loading" and playback.wants_pause):
            playback.resume()
        elif state in ("playing", "loading"):
            playback.pause()
        self._show_player_state()

    def _player_drag_start(self, _):
        self._play_dragging = True

    def _on_player_slide(self, val):
        if self._play_dragging and self._playback is not None:
            total = self._playback.duration_ms / 1000.0
            self.player_clock.configure(text=f"{format_clock(float(val))} / "
                                             + (format_clock(total) if total else "--:--"))

    def _player_drag_end(self, _):
        self._play_dragging = False
        if self._playback is not None and self._playback.ready:
            self._playback.seek(int(float(self.player_pos_var.get()) * 1000))
            self._show_player_state()

    def _show_player_state(self):
        """The player bar as the playback stands: button, slider range and clock."""
        playback = self._playback
        state = playback.state
        if not playback.ready:
            return  # still preparing the first chunk
        if self._play_meta.get("title_shown") is None:
            self._play_meta["title_shown"] = True
            self.player_title.configure(text=self._play_meta["title"])
            self.player_slider.configure(state="normal")
        label = {"playing": tr("⏸ 暂停"), "paused": tr("▶ 继续"), "ended": tr("▶ 重播")}.get(state)
        if label is None:  # between two chunks, or after a seek: the button keeps doing what it did
            label = tr("▶ 继续") if playback.wants_pause else tr("⏸ 暂停")
        if self.player_toggle_btn["text"] != label or str(self.player_toggle_btn["state"]) != "normal":
            self.player_toggle_btn.configure(text=label, state="normal")
        total_s = playback.duration_ms / 1000.0
        if total_s and abs(float(self.player_slider.cget("to")) - total_s) > 0.05:
            self.player_slider.configure(to=max(0.1, total_s))
        if not self._play_dragging:
            pos_s = playback.position_ms / 1000.0
            self.player_pos_var.set(min(pos_s, total_s) if total_s else pos_s)
            self.player_clock.configure(text=f"{format_clock(pos_s)} / "
                                             + (format_clock(total_s) if total_s else "--:--"))

    def _tick_player(self):
        playback = self._playback
        if playback is None:
            return
        playback.tick()
        if playback.error:
            message = playback.error
            self.stop_playback()
            self.status.set(tr("试听失败：{message}", message=message))
            return
        self._show_player_state()

    def stop_playback(self):
        self._play_meta = None
        self._play_dragging = False
        if self._playback is not None:
            self._playback.close()
            self._playback = None
        self.audio_player.stop()
        if self._video_dialog is not None:
            try:
                if self._video_dialog.winfo_exists():
                    self._video_dialog.close()
            except Exception:
                pass
            self._video_dialog = None
        if hasattr(self, "player_bar") and self.player_bar.winfo_exists():
            self.player_bar.grid_remove()

    def _on_window_destroy(self, event):
        if event.widget is self.window:
            self._watching = False
            for timer in (self._poll_after, self._watch_after, self._title_after, self._update_after):
                if timer is not None:
                    self.window.after_cancel(timer)
            if getattr(self, "_search_trace", None):
                try:
                    self.search.trace_remove("write", self._search_trace)
                except tk.TclError:
                    pass
                self._search_trace = None
            self.window.__dict__.pop("report_callback_exception", None)
            self.stop_playback()
            self._nav_count_font = None
            theme.release_tk_vars(self)

    def close(self):
        if self.busy:
            self.status.set(tr("当前操作正在进行，结束后即可关闭窗口。"))
        else:
            self.stop_playback()
            cleanup_video_cache()
            self._flush_ratings(self.window.destroy)


def main():
    if sys.argv[1:2] == ["--self-test"]:
        from selftest import self_test
        sys.exit(self_test(Path(sys.argv[2])))
    if system.WINDOWS:
        ctypes.windll.user32.SetProcessDPIAware()
    diagnostics.setup()
    diagnostics.log.info("ClassicDrop %s 启动 · %s · 架构 %s", __version__, system.os_label(), cpuarch.describe())
    window = theme.create_root_window()
    app = App(window, browse="album", settings=SETTINGS, check_updates=True, watch_devices=True)
    if system.MAC:
        window.createcommand("tk::mac::Quit", app.close)
    paths = [Path(value) for value in sys.argv[1:]]
    folder = next((p for p in paths if p.is_dir() and (p / "iPod_Control/iTunes").is_dir()), None)
    sources = [p for p in paths if p != folder]
    def start():
        preview = (lambda: app.add_files(sources)) if sources else None
        if folder:
            app.load(folder, after_load=preview)
        else:
            app.refresh(after=preview)
    window.after(100, start)
    window.mainloop()


if __name__ == "__main__":
    main()
