"""Detect duplicate tracks before transfer and let the user choose skip, replace, or keep both."""

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
import re
import tkinter as tk
from tkinter import ttk
import unicodedata

from audio_convert import LABELS
from cover_dialog import _bind_mousewheel, _fit_toplevel
from library import (MUSIC, editable_playlist, fingerprint, inside, is_audiobook, is_music, is_podcast, is_video,
                     listening)
import theme
from progress import counted
from i18n import tr

DUPLICATE_MODES = {
    "ask": "每次询问（默认）",
    "skip": "自动跳过",
    "replace": "自动替换原曲",
    "keep_both": "总是保留两份",
}
DEFAULT_DUPLICATE_MODE = "ask"

ITEM_ACTIONS = {
    "skip": "跳过",
    "replace": "替换原曲",
    "keep_both": "保留两份",
}

REASON_LABELS = {
    "exact": "完全相同文件",
    "same_album": "同名同歌手（同专辑）",
    "same_artist": "同名同歌手（不同专辑）",
}


@dataclass(frozen=True)
class DuplicateMatch:
    song_key: object
    song: object
    existing: object
    reason: str
    existing_playlists: tuple[str, ...] = ()
    existing_rating: int = 0
    existing_plays: int = 0


def _norm(text):
    value = unicodedata.normalize("NFKC", (text or "").strip()).casefold()
    return re.sub(r"\s+", " ", value)


def _fmt_size(size_bytes):
    if not size_bytes or size_bytes <= 0:
        return ""
    mb = size_bytes / (1024 * 1024)
    return f"{mb:.1f} MB" if mb >= 1.0 else f"{max(1, round(size_bytes / 1024))} KB"


def _track_bucket(track):
    if is_video(track):
        return "video"
    if is_podcast(track):
        return "podcast"
    if is_audiobook(track):
        return "audiobook"
    if is_music(track):
        return "music"
    return "other"


def _song_bucket(song):
    if getattr(song, "is_video", False):
        return "video"
    if getattr(song, "is_podcast", False):
        return "podcast"
    if getattr(song, "is_audiobook", False):
        return "audiobook"
    return "music"


def format_track_spec(track):
    """Readable summary of an existing iPod track's format, bitrate and file size."""
    fmt = (getattr(track.metadata, "file_format", "") or "").lower()
    if "lossless" in fmt or "alac" in fmt:
        codec = tr("ALAC 无损")
    elif "mpeg" in fmt or "mp3" in fmt:
        codec = "MP3"
    elif "aac" in fmt:
        codec = "AAC"
    elif "wav" in fmt:
        codec = "WAV"
    elif "video" in fmt or is_video(track):
        codec = tr("M4V 视频")
    else:
        ext = Path(getattr(track.metadata, "location", "") or "").suffix.lstrip(".").upper()
        codec = ext or tr("音频")
    parts = [codec]
    kbps = getattr(track, "bitrate_kbps", 0) or 0
    if kbps and codec not in (tr("ALAC 无损"), "WAV", tr("M4V 视频")):
        parts.append(f"{kbps} kbps")
    size = _fmt_size(getattr(track, "size_bytes", 0))
    if size:
        parts.append(size)
    return " · ".join(parts)


def format_song_spec(song):
    """Readable summary of an incoming ImportSong's source format, transfer mode and file size."""
    ext = song.path.suffix.lstrip(".").upper() if getattr(song, "path", None) else ""
    mode_label = tr(LABELS.get(song.mode, song.mode))
    parts = [f"{ext} → {mode_label}" if ext and song.mode not in ("copy", "video-copy") else (tr("{ext}（{mode_label}）", ext=ext, mode_label=mode_label) if ext else mode_label)]
    if getattr(song, "cue", None) is None and getattr(song, "path", None):
        try:
            size = _fmt_size(song.path.stat().st_size)
            if size:
                parts.append(size)
        except OSError:
            pass
    return " · ".join(parts)


def find_duplicates(device, reviewed, report=None):
    """Compare incoming reviewed ImportSongs against existing device tracks by exact SHA-256 and normalized tags.

    Returns a list of DuplicateMatch in batch order. Read-only and safe to run on a background thread.
    """
    if not device or not reviewed:
        return []
    songs = list(reviewed.values()) if isinstance(reviewed, dict) else list(reviewed)
    snap = device.library.snapshot
    if not snap.tracks:
        return []

    by_size = defaultdict(list)
    by_tag = defaultdict(list)
    by_id = {}
    for track in snap.tracks:
        by_id[track.track_id] = track
        loc = getattr(track.metadata, "location", "") or ""
        if loc.lower().startswith(MUSIC.lower() + "/"):
            by_size[track.size_bytes].append((track, loc))
        bucket = _track_bucket(track)
        nt = _norm(track.title)
        na = _norm(track.artist)
        if nt:
            by_tag[(bucket, nt, na)].append(track)

    track_playlists = defaultdict(list)
    for pl in snap.playlists:
        if editable_playlist(pl):
            for tid in pl.track_ids:
                if pl.name and pl.name not in track_playlists[tid]:
                    track_playlists[tid].append(pl.name)

    heard = {}
    try:
        heard = listening(device)
    except Exception:
        heard = {}

    hashed_device = {}  # sha256 -> Track
    hashed_sizes = set()
    matches = []

    for idx, song in enumerate(songs, 1):
        if report and idx % 20 == 1 and len(songs) > 20:
            report(counted(tr("正在检查重复项 {idx}/{n}…", idx=idx, n=len(songs)), idx, len(songs)))
        matched_track = None
        reason = None

        # 1. Exact file hash check for pass-through files (zero transcoding needed).
        is_passthrough = (
            song.mode in ("copy", "video-copy")
            and not getattr(song, "needs_copy", False)
            and getattr(song, "cue", None) is None
        )
        if is_passthrough and song.path.is_file():
            try:
                size = song.path.stat().st_size
                if size in by_size:
                    if size not in hashed_sizes:
                        hashed_sizes.add(size)
                        for dev_track, rel in by_size[size]:
                            cand = inside(device.root, rel)
                            if cand.is_file():
                                hashed_device.setdefault(fingerprint(cand), dev_track)
                    digest = fingerprint(song.path)
                    if digest in hashed_device:
                        matched_track = hashed_device[digest]
                        reason = "exact"
            except OSError:
                pass

        # 2. Normalized tag check (same title + same artist, regardless of format/bitrate/encoding).
        if matched_track is None:
            bucket = _song_bucket(song)
            nt = _norm(song.title)
            na = _norm(song.artist)
            nalb = _norm(song.album)
            if nt:
                candidates = by_tag.get((bucket, nt, na), ())
                if candidates:
                    if na:
                        same_alb = next((t for t in candidates if _norm(t.album) == nalb), None)
                        if same_alb is not None:
                            matched_track = same_alb
                            reason = "same_album"
                        else:
                            matched_track = candidates[0]
                            reason = "same_artist"
                    else:
                        # For untagged tracks with blank artist, require matching album (including both blank).
                        same_alb = next((t for t in candidates if _norm(t.album) == nalb), None)
                        if same_alb is not None:
                            matched_track = same_alb
                            reason = "same_album"

        if matched_track is not None:
            rating, plays = heard.get(matched_track.track_id, (matched_track.rating, matched_track.play_count))
            matches.append(DuplicateMatch(
                song_key=song.key,
                song=song,
                existing=matched_track,
                reason=reason,
                existing_playlists=tuple(track_playlists.get(matched_track.track_id, ())),
                existing_rating=rating,
                existing_plays=plays,
            ))
    return matches


class DuplicateResolutionDialog(tk.Toplevel):
    """Modal dialog letting the user resolve each duplicate track (skip / replace / keep both) before transfer."""

    def __init__(self, parent, *, matches, on_close, default_action="skip"):
        super().__init__(parent)
        self.withdraw()
        self.title(tr("发现重复曲目"))
        self.px = theme.scaler(parent)
        self.previous_grab = parent.grab_current()
        if parent.winfo_viewable():
            self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.matches = list(matches)
        self.on_close = on_close
        self.default_action = default_action if default_action in ITEM_ACTIONS else "skip"
        self.row_vars = {}  # song_key -> StringVar (display label)
        self.row_checks = {}  # song_key -> BooleanVar (checked for batch actions)
        self.row_boxes = {}
        self.remember_var = tk.BooleanVar(self, value=False)
        self.summary_var = tk.StringVar(self)
        self.checked_var = tk.StringVar(self)
        self._closed = False

        self._layout()
        self._refresh_summary()
        self.bind("<Escape>", lambda _: self.cancel())
        self.bind("<Return>", lambda _: self.confirm())
        _fit_toplevel(self, parent, self.px(780), self.px(520), self.px(620), self.px(380))
        self.deiconify()
        self.grab_set()
        theme.title_bar(self)
        self.confirm_button.focus_set()

    def _layout(self):
        px = self.px
        self.configure(bg=theme.SURFACE)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        all_vid = self.matches and all(getattr(m.song, "is_video", False) for m in self.matches)
        all_pod = self.matches and all(getattr(m.song, "is_podcast", False) and not getattr(m.song, "is_video", False) for m in self.matches)
        all_book = self.matches and all(getattr(m.song, "is_audiobook", False) for m in self.matches)
        count = len(self.matches)
        unit = tr("部视频" if all_vid else "期播客" if all_pod else "条有声书" if all_book else "首歌曲", n=count)

        top = tk.Frame(self, bg=theme.BAR, padx=px(16), pady=px(10))
        top.grid(row=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        tk.Label(top, text=tr("设备上已有 {n} {unit}与本次导入重复", n=count, unit=unit),
                 bg=theme.BAR, fg=theme.NAVY, font=(theme.FONT, 11, "bold"), anchor="w").grid(row=0, column=0, sticky="w")
        tk.Label(top, text=tr("可用左侧复选框勾选多首进行批量设置，或在每行右侧单独选择（替换原曲自动保留原歌单与星级）。"),
                 bg=theme.BAR, fg=theme.MUTED, font=(theme.FONT, 9), anchor="w").grid(row=1, column=0, sticky="w", pady=px(2, 8))

        bar = tk.Frame(top, bg=theme.BAR)
        bar.grid(row=2, column=0, sticky="ew")
        bar.columnconfigure(1, weight=1)
        sel_btns = tk.Frame(bar, bg=theme.BAR)
        sel_btns.grid(row=0, column=0, sticky="w")
        self.btn_select_all = ttk.Button(sel_btns, text=tr("全选"), style="Tool.TButton", command=lambda: self.check_all(True))
        self.btn_select_all.pack(side="left", padx=px(0, 4))
        self.btn_clear_all = ttk.Button(sel_btns, text=tr("全不选"), style="Tool.TButton", command=lambda: self.check_all(False))
        self.btn_clear_all.pack(side="left", padx=px(0, 4))
        self.btn_invert = ttk.Button(sel_btns, text=tr("反选"), style="Tool.TButton", command=self.invert_checks)
        self.btn_invert.pack(side="left", padx=px(0, 8))
        tk.Label(sel_btns, textvariable=self.checked_var, bg=theme.BAR, fg=theme.MUTED,
                 font=(theme.FONT, 9)).pack(side="left")

        batch_btns = tk.Frame(bar, bg=theme.BAR)
        batch_btns.grid(row=0, column=2, sticky="e")
        tk.Label(batch_btns, text=tr("已勾选设为："), bg=theme.BAR, fg=theme.MUTED,
                 font=(theme.FONT, 9)).pack(side="left", padx=px(0, 4))
        self.btn_all_skip = ttk.Button(batch_btns, text=tr("跳过"), command=lambda: self.set_selected("skip"))
        self.btn_all_skip.pack(side="left", padx=px(0, 5))
        self.btn_all_replace = ttk.Button(batch_btns, text=tr("替换原曲"), command=lambda: self.set_selected("replace"))
        self.btn_all_replace.pack(side="left", padx=px(0, 5))
        self.btn_all_keep = ttk.Button(batch_btns, text=tr("保留两份"), command=lambda: self.set_selected("keep_both"))
        self.btn_all_keep.pack(side="left")

        body = tk.Frame(self, bg=theme.SURFACE, padx=px(12), pady=px(10))
        body.grid(row=1, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.list_canvas = tk.Canvas(body, bg=theme.SURFACE, bd=0, highlightthickness=0)
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.list_canvas.yview)
        self.list_canvas.configure(yscrollcommand=scroll.set)
        self.list_canvas.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.rows_frame = tk.Frame(self.list_canvas, bg=theme.SURFACE)
        self.rows_frame.columnconfigure(0, weight=1)
        self._window_id = self.list_canvas.create_window((0, 0), window=self.rows_frame, anchor="nw")
        self.rows_frame.bind("<Configure>", lambda _: self.list_canvas.configure(scrollregion=self.list_canvas.bbox("all")))
        self.list_canvas.bind("<Configure>", lambda e: self.list_canvas.itemconfigure(self._window_id, width=e.width))
        _bind_mousewheel(self.list_canvas, self.list_canvas)

        action_labels = [tr(v) for v in ITEM_ACTIONS.values()]
        default_label = tr(ITEM_ACTIONS[self.default_action])
        for idx, m in enumerate(self.matches):
            card = tk.Frame(self.rows_frame, bg=theme.SURFACE, padx=px(12), pady=px(8),
                            highlightthickness=1, highlightbackground=theme.LINE)
            card.grid(row=idx, sticky="ew", pady=px(0, 7))
            card.columnconfigure(1, weight=1)

            chk_var = tk.BooleanVar(self, value=True)
            chk = ttk.Checkbutton(card, variable=chk_var, command=self._refresh_summary)
            chk.grid(row=0, column=0, rowspan=3, sticky="w", padx=px(0, 10))
            self.row_checks[m.song_key] = chk_var

            head = tk.Frame(card, bg=theme.SURFACE)
            head.grid(row=0, column=1, sticky="ew")
            title_text = m.song.title or m.existing.title or tr("未命名")
            artist_text = m.song.artist or m.existing.artist
            heading = f"{title_text} — {artist_text}" if artist_text else title_text
            lbl_title = tk.Label(head, text=heading, bg=theme.SURFACE, fg=theme.NAVY,
                                 font=(theme.FONT, 10, "bold"), anchor="w")
            lbl_title.pack(side="left")
            badge_bg = theme.WARN_FILL if m.reason == "exact" else theme.SIDE
            badge_fg = theme.WARN_TEXT if m.reason == "exact" else theme.MUTED
            lbl_badge = tk.Label(head, text=tr(REASON_LABELS.get(m.reason, m.reason)),
                                 bg=badge_bg, fg=badge_fg, font=(theme.FONT, 8), padx=px(6), pady=px(1))
            lbl_badge.pack(side="left", padx=px(8, 0))

            dev_parts = []
            if m.existing.album:
                dev_parts.append(tr("专辑《{album}》", album=m.existing.album))
            dev_parts.append(format_track_spec(m.existing))
            if m.existing_rating:
                stars = "★" * (m.existing_rating // 20)
                if stars:
                    dev_parts.append(stars)
            if m.existing_playlists:
                shown_pls = tr("、").join(m.existing_playlists[:2]) + (tr(" 等") if len(m.existing_playlists) > 2 else "")
                dev_parts.append(tr("歌单「{shown_pls}」", shown_pls=shown_pls))
            lbl_old = tk.Label(card, text=tr("机内已有：") + " · ".join(dev_parts),
                               bg=theme.SURFACE, fg=theme.MUTED, font=(theme.FONT, 9), anchor="w")
            lbl_old.grid(row=1, column=1, sticky="ew", pady=px(3, 0))

            new_parts = []
            if m.song.album:
                new_parts.append(tr("专辑《{album}》", album=m.song.album))
            new_parts.append(format_song_spec(m.song))
            lbl_new = tk.Label(card, text=tr("本次传入：") + " · ".join(new_parts),
                               bg=theme.SURFACE, fg=theme.BLUE, font=(theme.FONT, 9), anchor="w")
            lbl_new.grid(row=2, column=1, sticky="ew", pady=px(1, 0))

            var = tk.StringVar(self, default_label)
            box = ttk.Combobox(card, state="readonly", width=10, textvariable=var, values=action_labels)
            box.grid(row=0, column=2, rowspan=3, sticky="e", padx=px(12, 0))
            box.bind("<<ComboboxSelected>>", lambda _: self._refresh_summary())
            self.row_vars[m.song_key] = var
            self.row_boxes[m.song_key] = box

            for w in (card, head, lbl_title, lbl_badge, lbl_old, lbl_new):
                _bind_mousewheel(self.list_canvas, w)

        ttk.Separator(self).grid(row=2, sticky="ew")
        foot = tk.Frame(self, bg=theme.BAR, padx=px(16), pady=px(10))
        foot.grid(row=3, sticky="ew")
        foot.columnconfigure(0, weight=1)
        left = tk.Frame(foot, bg=theme.BAR)
        left.grid(row=0, column=0, sticky="w")
        tk.Label(left, textvariable=self.summary_var, bg=theme.BAR, fg=theme.NAVY,
                 font=(theme.FONT, 9)).pack(anchor="w")
        self.remember_check = ttk.Checkbutton(
            left, text=tr("记住此选择作为默认策略（可在「工具与备份 → 设置… → 重复歌曲处理」改回）"),
            variable=self.remember_var,
        )
        self.remember_check.pack(anchor="w", pady=px(3, 0))

        btns = tk.Frame(foot, bg=theme.BAR)
        btns.grid(row=0, column=1, sticky="e")
        ttk.Button(btns, text=tr("取消传输"), command=self.cancel).pack(side="left", padx=px(0, 6))
        self.confirm_button = ttk.Button(btns, text=tr("确认继续"), style="Accent.TButton", command=self.confirm)
        self.confirm_button.pack(side="left")

    def check_all(self, value):
        for var in self.row_checks.values():
            var.set(bool(value))
        self._refresh_summary()

    def invert_checks(self):
        for var in self.row_checks.values():
            var.set(not var.get())
        self._refresh_summary()

    def set_selected(self, action):
        if action not in ITEM_ACTIONS:
            return
        label = tr(ITEM_ACTIONS[action])
        for key, chk in self.row_checks.items():
            if chk.get():
                self.row_vars[key].set(label)
        self._refresh_summary()

    def set_all(self, action):
        if action not in ITEM_ACTIONS:
            return
        label = tr(ITEM_ACTIONS[action])
        for var in self.row_vars.values():
            var.set(label)
        self._refresh_summary()

    def current_decisions(self):
        by_label = {tr(label): key for key, label in ITEM_ACTIONS.items()}
        return {key: by_label.get(var.get(), "skip") for key, var in self.row_vars.items()}

    def _refresh_summary(self):
        checked = sum(1 for v in self.row_checks.values() if v.get())
        total = len(self.row_checks)
        self.checked_var.set(tr("已选 {checked} / {total} 项", checked=checked, total=total))
        btn_state = "normal" if checked > 0 else "disabled"
        for btn in (self.btn_all_skip, self.btn_all_replace, self.btn_all_keep):
            btn.configure(state=btn_state)
        decisions = self.current_decisions()
        counts = {"skip": 0, "replace": 0, "keep_both": 0}
        for act in decisions.values():
            counts[act] = counts.get(act, 0) + 1
        parts = []
        if counts["skip"]:
            parts.append(tr("跳过 {value} 项", value=counts['skip']))
        if counts["replace"]:
            parts.append(tr("替换原曲 {value} 项", value=counts['replace']))
        if counts["keep_both"]:
            parts.append(tr("保留两份 {value} 项", value=counts['keep_both']))
        self.summary_var.set(tr("当前选择：") + " · ".join(parts))
        unique = set(decisions.values())
        if len(unique) == 1:
            self.remember_check.configure(state="normal")
        else:
            self.remember_var.set(False)
            self.remember_check.configure(state="disabled")

    def confirm(self):
        decisions = self.current_decisions()
        unique = set(decisions.values())
        remember = next(iter(unique)) if (self.remember_var.get() and len(unique) == 1) else None
        self._close((decisions, remember))

    def cancel(self):
        self._close(None)

    def _close(self, result):
        if self._closed:
            return
        self._closed = True
        try:
            self.list_canvas.unbind_all("<MouseWheel>")
        except tk.TclError:
            pass
        theme.release_tk_vars(self)
        if self.winfo_exists():
            self.destroy()
        if self.previous_grab and self.previous_grab.winfo_exists():
            self.previous_grab.grab_set()
        self.on_close(result)
