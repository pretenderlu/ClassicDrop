"""Review local tracks, artwork and encoding together before a transfer."""

from dataclasses import dataclass, replace
from queue import Empty, Queue
from threading import Event, Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from mutagen import MutagenError
from PIL import Image, ImageTk
from tkinterdnd2 import DND_FILES
from audio_convert import ALAC_MODES, DEFAULT_LOSSLESS_MODE, DSD_FILES, LABELS, LOSSLESS_MODES, READERS
from cover_dialog import BatchCoverDialog, CoverSearchDialog
import diagnostics
from library import editable_playlist, validate_playlist_name
from music_import import Cover, FIELDS, cover_size, scan_inputs
from native_covers import COVER_MODES, DEFAULT_COVER_MODE, square_cover
from online_covers import AlbumTarget
import system
import theme

MODE_NAMES = {"copy": "保留原格式", "alac": "Apple Lossless（ALAC）", "alac-fit": "ALAC 兼容转换", "alac-48": LABELS["alac-48"],
              "alac-cd": "ALAC 16 位 / 44.1 kHz（CD 品质）", "aac": "AAC-LC（有损）"}
AUDIO_TYPES = [("音频与 CUE", " ".join("*" + suffix for suffix in (*READERS, ".cue")))]


@dataclass(frozen=True)
class NewPlaylist:
    name: str


def playlist_targets(snapshot, selected=None):
    options = [(None, "仅传入曲库")]
    if snapshot:
        options.extend((p.playlist_id, p.name) for p in snapshot.playlists if editable_playlist(p))
    if isinstance(selected, NewPlaylist):
        options.append((selected, f"{selected.name}（新建）"))
    return options


class ImportDialog(tk.Toplevel):
    def __init__(self, parent, *, on_close, paths=(), initial=(), known=None, device_name="", snapshot=None,
                 target=None, new_playlist=False, allow_alac=True, cover_mode=DEFAULT_COVER_MODE,
                 on_cover_mode=None, supports_covers=True, lossless_mode=DEFAULT_LOSSLESS_MODE,
                 on_lossless_mode=None):
        super().__init__(parent)
        self.withdraw()
        self.title("导入预览")
        if parent.winfo_viewable():
            self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.px = theme.scaler(parent)
        self.known = known or {}
        self.allow_alac = allow_alac
        self.cover_mode = cover_mode if cover_mode in COVER_MODES else DEFAULT_COVER_MODE
        self.on_cover_mode = on_cover_mode
        self.supports_covers = supports_covers
        self.lossless_mode = lossless_mode if lossless_mode in LOSSLESS_MODES else DEFAULT_LOSSLESS_MODE
        self.on_lossless_mode = on_lossless_mode
        self.preview_image = None
        self._cover_size = None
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
        self.entries = {}
        self._layout(target, new_playlist)
        for key, value in self.values.items():
            value.trace_add("write", lambda *_, field=key: self.change_text(field))
        for song in self.rows.values():
            self._row(song)
        self._first()
        self._ready()
        self.bind("<Escape>", lambda _: self.cancel())
        self.bind(f"<{system.MOD}-Return>", lambda _: self.finish(bool(self.device_name)))
        for widget in (self, self.tree):
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", self._drop)
        self.update_idletasks()
        width = min(self.px(960), self.winfo_screenwidth() - self.px(24))
        height = min(self.px(690), self.winfo_screenheight() - self.px(68))
        self.minsize(min(width, self.px(780)), min(height, self.px(540)))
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
        self.add_files = ttk.Button(top, text="添加文件", command=self.pick_files)
        self.add_folder = ttk.Button(top, text="添加文件夹", command=self.pick_folder)
        self.add_files.pack(side="left")
        self.add_folder.pack(side="left", padx=px(5, 12))
        ttk.Button(top, text="全选", command=self.select_all).pack(side="left")
        ttk.Button(top, text="移出本次", command=self.remove_selected).pack(side="left", padx=px(5))
        self.fetch_missing_button = ttk.Button(top, text="抓取缺失封面", command=self.fetch_missing_covers)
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
        for key, label, width in zip((*FIELDS, "mode"), ("歌名", "歌手", "专辑", "格式"), (156, 100, 115, 140)):
            self.tree.heading(key, text=label, anchor="w")
            self.tree.column(key, width=self.px(width), minwidth=self.px(136 if key == "mode" else 44), anchor="w", stretch=True)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._selection)
        self.tree.bind(f"<{system.MOD}-a>", self.select_all)
        self.tree.bind("<Delete>", self.remove_selected)

        edit = ttk.Frame(content, padding=px(16, 0, 4, 0), style="Import.TFrame")
        edit.grid(row=0, column=1, sticky="ns")
        edit.columnconfigure(0, minsize=px(312))
        cover_head = ttk.Frame(edit, style="Import.TFrame")
        cover_head.grid(row=0, sticky="ew", pady=px(1, 6))
        cover_head.columnconfigure(1, weight=1, minsize=px(172))
        self.cover_side = px(120)
        self.canvas = tk.Canvas(cover_head, width=self.cover_side, height=self.cover_side, bd=0, highlightthickness=1,
                                highlightbackground=theme.LINE, bg=theme.SIDE)
        self.canvas.grid(row=0, column=0, rowspan=4, sticky="nw", padx=px(0, 12))
        self.search_cover_button = ttk.Button(cover_head, text="在线搜索封面", command=self.search_cover)
        self.search_cover_button.grid(row=4, column=0, sticky="ew", padx=px(0, 12), pady=px(5, 0))
        self.cover_name = ttk.Label(cover_head, anchor="w", wraplength=px(170), style="Import.TLabel",
                                    foreground=theme.MUTED, font=(theme.FONT, 9))
        self.cover_name.grid(row=0, column=1, sticky="ew", pady=px(0, 4))
        art = ttk.Frame(cover_head, style="Import.TFrame")
        art.grid(row=1, column=1, sticky="w", pady=px(0, 6))
        self.replace_button = ttk.Button(art, text="更换封面", command=self.pick_cover)
        self.replace_button.pack(side="left", padx=px(0, 6))
        self.clear_button = ttk.Button(art, text="移除封面", command=lambda: self.set_cover(None))
        self.clear_button.pack(side="left")
        ttk.Label(cover_head, text="非正方形封面（默认）", style="Import.TLabel", foreground=theme.MUTED,
                  font=(theme.FONT, 9)).grid(row=2, column=1, sticky="w", pady=px(2, 2))
        self.cover_mode_box = ttk.Combobox(
            cover_head, width=14, state="readonly" if self.supports_covers else "disabled",
            values=list(COVER_MODES.values()))
        self.cover_mode_box.grid(row=3, column=1, sticky="ew")
        self.cover_mode_box.set(COVER_MODES[self.cover_mode])
        self.cover_mode_box.bind("<<ComboboxSelected>>", self.change_cover_mode)
        def field(row, label, widget):
            ttk.Label(edit, text=label, style="Import.TLabel", foreground=theme.MUTED, font=(theme.FONT, 9)).grid(
                row=row, sticky="w", pady=px(4, 1))
            widget.grid(row=row + 1, sticky="ew")
            return widget
        for row, (key, label) in zip((1, 3, 5), zip(FIELDS, ("歌名", "歌手", "专辑"))):
            self.entries[key] = field(row, label, ttk.Entry(edit, textvariable=self.values[key]))
        self.mode = field(7, "传输格式", ttk.Combobox(edit, state="readonly"))
        self.mode.bind("<<ComboboxSelected>>", self.change_mode)
        self.lossless_mode_box = field(
            9, "无损默认规格（记住为默认）",
            ttk.Combobox(edit, state="readonly" if self.allow_alac else "disabled",
                         values=list(LOSSLESS_MODES.values())))
        self.lossless_mode_box.set(LOSSLESS_MODES[self.lossless_mode])
        self.lossless_mode_box.bind("<<ComboboxSelected>>", self.change_lossless_mode)
        self.hint_box = tk.Frame(edit, bg=theme.BAR, padx=px(10), pady=px(7))
        self.hint_box.grid(row=11, sticky="ew", pady=px(8, 0))
        self.hint = tk.Label(self.hint_box, wraplength=px(290), justify="left", anchor="w", bg=theme.BAR, fg=theme.MUTED,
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
        ttk.Button(buttons, text="取消", command=self.cancel).pack(side="left", padx=px(4))
        self.queue_button = ttk.Button(buttons, text="保存到待传" if self.editing else "加入待传",
                                      command=lambda: self.finish(False),
                                      style="TButton" if self.device_name else "Accent.TButton")
        self.queue_button.pack(side="left", padx=px(4))
        self.send_button = ttk.Button(buttons, text="确认传入 iPod", style="Accent.TButton", command=lambda: self.finish(True))
        if self.device_name:
            self.send_button.pack(side="left", padx=px(4, 0))

    def set_new_playlist(self, active):
        self.creating_playlist = active
        self.target_label.configure(text="列表名称" if active else "传入位置")
        self.new_list_button.configure(text="取消新建" if active else "新建播放列表")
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
        self.scan(filedialog.askopenfilenames(parent=self, title="选择音乐文件", filetypes=AUDIO_TYPES))

    def pick_folder(self):
        folder = filedialog.askdirectory(parent=self, title="选择音乐文件夹（包含子文件夹）", mustexist=True)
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
        self.status.set("正在扫描文件夹和歌曲信息…")
        known = {**self.known, **self.rows}
        messages, cancelled = self.messages, self.cancelled
        def worker():
            try:
                result = scan_inputs(paths, known, lambda s: messages.put(("progress", s)), cancelled.is_set)
            except Exception as exc:
                diagnostics.log.warning("扫描待导入文件失败：%s", exc)
                result = [], [diagnostics.friendly_error(exc)]
            messages.put(("done", result))
        Thread(target=worker, daemon=True).start()
        self.timer = self.after(45, self._poll)

    def _fit_song(self, song, *, apply_default=True):
        """Drop ALAC choices for models without ALAC support, and apply the default lossless quality preset."""
        if not self.allow_alac:
            choices = tuple(c for c in song.choices if c not in ALAC_MODES) or ("aac",)
            mode = song.mode if song.mode in choices else choices[0]
            if (mode, choices) == (song.mode, song.choices):
                return song
            return replace(song, mode=mode, choices=choices)
        if apply_default and self.lossless_mode == "cd" and "alac-cd" in song.choices and song.mode != "aac":
            return replace(song, mode="alac-cd")
        return song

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
                    self.status.set("本次未找到可读取的音频文件或 CUE 分轨表。")
                return
        except Empty:
            self.timer = self.after(55, self._poll)

    def show_errors(self):
        messagebox.showinfo("已跳过的文件", "\n\n".join(self.errors[:12]) +
                            (f"\n\n另有 {len(self.errors) - 12} 项。" if len(self.errors) > 12 else ""), parent=self)

    def _row(self, song):
        values = (song.title, song.artist, song.album, LABELS[song.mode])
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
        self.status.set(f"本次共 {len(self.rows)} 首　·　" +
                        (f"设备「{self.device_name}」" if self.device_name else "可先加入待传，连接可写 iPod 后传入。"))
        for widget in (self.add_files, self.add_folder):
            widget.configure(state="disabled" if self.scanning else "normal")
        self.queue_button.configure(state="normal" if not self.scanning and (self.rows or self.editing) else "disabled")
        self.send_button.configure(state="normal" if self.device_name and self.rows and not self.scanning else "disabled")
        has_missing = self.supports_covers and any(s.cover is None for s in self.rows.values())
        self.fetch_missing_button.configure(state="normal" if has_missing and not self.scanning else "disabled")
        if self.errors:
            self.skipped.configure(text=f"已跳过 {len(self.errors)} 项")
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
            self.mode.configure(values=[MODE_NAMES[k] for k in choices], state="readonly" if editable else "disabled")
            self.mode.set(MODE_NAMES[modes.pop()] if len(modes) == 1 else "保留各曲设置" if songs else "")
            self._show_cover(songs)
            self._hint(songs)
        finally:
            self.loading = False

    def _hint(self, songs):
        lines = []
        if len(songs) == 1:
            s = songs[0]
            lines.append(s.display_name)
            missing = [label for i, label in ((1, "歌手"), (2, "专辑")) if not s.original_text[i] and getattr(s, FIELDS[i])]
            if missing:
                lines.append("已补全" + "、".join(missing))
        elif songs:
            lines.append(f"已选 {len(songs)} 首，修改将应用到所选歌曲。")
        if not self.allow_alac and songs:
            lines.append("当前机型不支持 ALAC，已自动改用 AAC-LC。")
        if any(s.cue is not None for s in songs):
            lines.append("将按 CUE 自动分轨并转为独立曲目。")
        if any(s.path.suffix.lower() in DSD_FILES for s in songs):
            lines.append("DSF、DFF 的 DSD 音频会先转换为 PCM。")
        if any(s.mode == "alac-48" for s in songs):
            lines.append(f"高规格音源统一转为 {LABELS['alac-48']}，最多双声道。")
        if any(s.mode == "alac-cd" for s in songs):
            lines.append(f"将转为 {LABELS['alac-cd']}（CD 品质），最多双声道。")
        if any(s.mode == "alac-fit" for s in songs):
            lines.append("兼容转换保留采样率，最多输出双声道。")
        elif any(s.mode == "aac" for s in songs):
            lines.append("AAC-LC 使用立体声 256 / 单声道 128 kbps。")
        if not self.supports_covers and any(s.cover for s in songs):
            lines.append("当前机型不支持显示封面。")
        elif self.supports_covers and self._cover_size and self._cover_size[0] != self._cover_size[1]:
            width, height = self._cover_size
            lines.append(f"原图 {width}×{height}，将按「{COVER_MODES[self.cover_mode]}」生成设备封面。")
        self.hint.configure(text="\n".join(lines))
        if lines:
            self.hint_box.grid()
        else:
            self.hint_box.grid_remove()

    def _show_cover(self, songs):
        covers = {s.cover for s in songs}
        common = next(iter(covers)) if len(covers) == 1 else None
        note = "多张封面" if len(covers) > 1 else "无封面"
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
                note = "封面无法读取"
        self.canvas.delete("all")
        center = self.cover_side // 2 + 1
        if self.photo:
            item = self.canvas.create_image(center, center, image=self.photo)
            if self.preview_image.width != self.preview_image.height:
                x0, y0, x1, y1 = self.canvas.bbox(item)
                self.canvas.create_rectangle(x0 - 1, y0 - 1, x1, y1, outline=theme.LINE)
        else:
            self.canvas.create_text(center, center, text="多张封面" if len(covers) > 1 else "无预览", fill=theme.MUTED)
        self.cover_name.configure(text=note)
        self.replace_button.configure(state="normal" if songs else "disabled")
        self.clear_button.configure(state="normal" if any(s.cover for s in songs) else "disabled")
        self.search_cover_button.configure(state="normal" if songs and self.supports_covers else "disabled")

    def change_text(self, field):
        if self.loading or (field == "title" and len(self.selected_paths) != 1):
            return
        value = self.values[field].get()
        for p in self.selected_paths:
            self.rows[p] = replace(self.rows[p], **{field: value})
            self._row(self.rows[p])

    def change_mode(self, _=None):
        selected = next((k for k, v in MODE_NAMES.items() if v == self.mode.get()), None)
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
                self.rows[p] = replace(song, mode=mode)
                self._row(self.rows[p])
        self._hint([self.rows[p] for p in self.selected_paths])

    def change_lossless_mode(self, _=None):
        selected = next((k for k, v in LOSSLESS_MODES.items() if v == self.lossless_mode_box.get()), None)
        if not selected:
            return
        self.lossless_mode = selected
        if self.on_lossless_mode:
            self.on_lossless_mode(selected)
        for p, song in list(self.rows.items()):
            if selected == "cd" and "alac-cd" in song.choices and song.mode != "aac":
                self.rows[p] = replace(song, mode="alac-cd")
                self._row(self.rows[p])
            elif selected == "auto" and song.mode == "alac-cd" and song.choices:
                self.rows[p] = replace(song, mode=song.choices[0])
                self._row(self.rows[p])
        self._selection()

    def change_cover_mode(self, _=None):
        selected = next((k for k, v in COVER_MODES.items() if v == self.cover_mode_box.get()), None)
        if not selected:
            return
        self.cover_mode = selected
        if self.on_cover_mode:
            self.on_cover_mode(selected)
        songs = [self.rows[p] for p in self.selected_paths]
        self._show_cover(songs)
        self._hint(songs)

    def pick_cover(self):
        path = filedialog.askopenfilename(parent=self, title="选择专辑封面", filetypes=[("图片", "*.jpg *.jpeg *.png *.webp *.bmp")])
        if path:
            try:
                self.set_cover(Cover.from_file(path))
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                messagebox.showerror("读取封面", diagnostics.friendly_error(exc), parent=self)

    def set_cover(self, cover):
        for p in self.selected_paths:
            self.rows[p] = replace(self.rows[p], cover=cover)
        songs = [self.rows[p] for p in self.selected_paths]
        self._show_cover(songs)
        self._hint(songs)
        self._ready()

    def search_cover(self):
        if not self.selected_paths or not self.supports_covers:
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
                cover = Cover.from_bytes(data, f"在线封面 · {cand.source}")
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                messagebox.showerror("应用在线封面", diagnostics.friendly_error(exc), parent=self)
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
                          on_apply=apply_online, missing_meta=missing_meta)

    def fetch_missing_covers(self):
        if self.scanning or not self.supports_covers:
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
            messagebox.showinfo("抓取缺失封面", "本次待导入歌曲都已经拥有封面。", parent=self)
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
                    cover = Cover.from_bytes(data, f"在线封面 · {cand.source}")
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
                self.status.set(f"已为 {applied_albums} 张专辑（{applied_songs} 首歌曲）应用在线封面。")

        BatchCoverDialog(self, targets=targets, on_apply=apply_batch, heading="批量抓取缺失封面")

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
        changes = {}
        for key, song in self.rows.items():
            fields = {field: getattr(song, field).strip() for field in FIELDS}
            if not fields["title"] or any(any(ord(c) < 32 for c in value) for value in fields.values()):
                self.tree.selection_set(str(key))
                self.tree.see(str(key))
                messagebox.showerror("歌曲信息", f"请填写歌名，并使用单行文字。\n{song.display_name}", parent=self)
                return
            changes[key] = replace(song, **fields)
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
        if self.timer is not None:
            self.after_cancel(self.timer)
        self.destroy()
        self.on_close(self.result)
