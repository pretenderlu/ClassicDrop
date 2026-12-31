"""Modal dialogs for single-album online cover search and batch missing-cover fetching."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import io
from queue import Empty, Queue
import re
from threading import Event, Thread
import tkinter as tk
from tkinter import messagebox, ttk
from urllib.parse import quote
import webbrowser

from PIL import Image, ImageGrab, ImageTk

import diagnostics
from music_import import cover_size, thumbnail
import online_covers
import system
import theme
from i18n import tr


def _bind_mousewheel(canvas, widget):
    """Scroll a Tk canvas smoothly on both Windows and macOS when hovering over it or its children."""
    def scroll(event):
        if system.MAC:
            delta = -int(event.delta)
        else:
            delta = -int(event.delta / 120) if abs(event.delta) >= 120 else (-1 if event.delta > 0 else 1)
        if delta:
            canvas.yview_scroll(delta, "units")

    def enter(_):
        canvas.bind_all("<MouseWheel>", scroll)

    def leave(_):
        canvas.unbind_all("<MouseWheel>")

    widget.bind("<Enter>", enter, add="+")
    widget.bind("<Leave>", leave, add="+")


def _fit_toplevel(dialog, parent, width, height, min_w, min_h):
    dialog.update_idletasks()
    w = min(width, dialog.winfo_screenwidth() - 24)
    h = min(height, dialog.winfo_screenheight() - 68)
    dialog.minsize(min(w, min_w), min(h, min_h))
    x = max(0, min(parent.winfo_rootx() + (parent.winfo_width() - w) // 2, dialog.winfo_screenwidth() - w))
    y = max(0, min(parent.winfo_rooty() + (parent.winfo_height() - h) // 2, dialog.winfo_screenheight() - h - 40))
    dialog.geometry(f"{w}x{h}+{x}+{y}")


_REGION_ITEMS = tuple(online_covers.COVER_REGIONS.items())


def _region_code(label):
    """The region code for a label as shown in the region box."""
    return next((code for code, name in _REGION_ITEMS if tr(name) == label), online_covers.DEFAULT_COVER_REGION)


# Album search pages to open in the browser, for covers the public catalogs don't have. Both sites show search
# results only to signed-in users. The user copies a cover there and pastes it back; ClassicDrop never calls them.
WEB_SEARCHES = (
    ("QQ 音乐", "https://y.qq.com/n/ryqq/search?w={query}&t=album"),
    ("网易云音乐", "https://music.163.com/#/search/m/?s={query}&type=10"),
)
_PASTED = "pasted:"  # cover_url prefix of a pasted image; its bytes stay in the dialog
_IMAGE_ADDRESS = re.compile(r"https?://\S+", re.I)
_SHARP_SIDE = 320  # the largest cover an iPod shows


def _is_pasted(cand):
    return cand.cover_url.startswith(_PASTED)


def _read_clipboard(widget):
    """A cover the clipboard holds: ("image", Pillow image), ("url", image address) or None."""
    try:
        grabbed = ImageGrab.grabclipboard()
    except Exception:
        grabbed = None
    if isinstance(grabbed, Image.Image):
        return "image", grabbed
    try:
        text = widget.clipboard_get().strip()
    except tk.TclError:
        return None
    return ("url", text) if _IMAGE_ADDRESS.fullmatch(text) else None


def _image_bytes(image):
    """Encode a pasted bitmap as a cover: JPEG, or PNG when it has real transparency."""
    if image.mode == "RGBA":
        low, high = image.getchannel("A").getextrema()
        if low == high:  # Windows bitmaps often carry an alpha channel nobody filled in
            image = image.convert("RGB")
    buffer = io.BytesIO()
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        image.save(buffer, format="PNG")
    else:
        image.convert("RGB").save(buffer, format="JPEG", quality=95)
    return buffer.getvalue()


class CoverSearchDialog(tk.Toplevel):
    """Search Apple Music / Deezer / MusicBrainz for one album's cover and metadata."""

    def __init__(self, parent, *, artist="", album="", title="", on_apply,
                 missing_meta=False, initial_candidates=None,
                 region=online_covers.DEFAULT_COVER_REGION, on_region_change=None):
        super().__init__(parent)
        self.withdraw()
        self.title(tr("在线搜索专辑封面"))
        self.px = theme.scaler(parent)
        self.parent = parent
        self.previous_grab = parent.grab_current()
        if parent.winfo_viewable():
            self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.artist = (artist or "").strip()
        self.album = (album or "").strip()
        self.title_hint = (title or "").strip()
        self.on_apply = on_apply
        self.missing_meta = bool(missing_meta)
        self.region = online_covers.normalize_region(region)
        self.on_region_change = on_region_change
        self.candidates = []
        self.selected_index = -1
        self.cards = []
        self.photos = {}
        self.pasted = {}
        self.paste_count = 0
        self.downloading = False
        self.searching = False
        self.search_gen = 0
        self.cancelled = Event()
        self.messages = Queue()
        self.timer = None

        init_artist = online_covers.clean_text(self.artist) or self.artist
        init_album = online_covers.clean_text(self.album) or self.album
        init_title = online_covers.clean_text(self.title_hint, strip_track=True) or self.title_hint
        self.artist_var = tk.StringVar(self, init_artist)
        self.album_var = tk.StringVar(self, init_album)
        self.title_var = tk.StringVar(self, init_title)
        self.region_var = tk.StringVar(self, tr(online_covers.COVER_REGIONS[self.region]))
        self.query_var = tk.StringVar(self, online_covers.default_query(init_artist, init_album, init_title))
        self.status_var = tk.StringVar(self)
        self.apply_meta_var = tk.BooleanVar(self, value=self.missing_meta)
        self._layout()
        self.bind("<Escape>", lambda _: self.cancel())
        _fit_toplevel(self, parent, self.px(750), self.px(560), self.px(630), self.px(420))
        self.deiconify()
        self.grab_set()
        theme.title_bar(self)
        focus_entry = self.album_entry if (init_album or not init_title) else self.title_entry
        focus_entry.focus_set()
        focus_entry.selection_range(0, "end")
        self.timer = self.after(45, self._poll)

        if initial_candidates is not None:
            self._show_candidates(list(initial_candidates))
        elif self._composed_query():
            self.start_search()
        else:
            self.status_var.set(tr("请输入专辑名、歌名或歌手（任意一项或组合），按 Enter 或点「搜索」。"))

    def _layout(self):
        px = self.px
        self.configure(background=theme.SURFACE)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        top = tk.Frame(self, bg=theme.BAR, padx=px(14), pady=px(10))
        top.grid(row=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        search_row = tk.Frame(top, bg=theme.BAR)
        search_row.grid(row=0, sticky="ew")
        for col in (0, 1, 2):
            search_row.columnconfigure(col, weight=1)

        tk.Label(search_row, text=tr("歌手"), bg=theme.BAR, fg=theme.MUTED, anchor="w",
                 font=(theme.FONT, 8)).grid(row=0, column=0, sticky="w", padx=px(0, 6))
        tk.Label(search_row, text=tr("专辑名"), bg=theme.BAR, fg=theme.MUTED, anchor="w",
                 font=(theme.FONT, 8)).grid(row=0, column=1, sticky="w", padx=px(0, 6))
        tk.Label(search_row, text=tr("歌名"), bg=theme.BAR, fg=theme.MUTED, anchor="w",
                 font=(theme.FONT, 8)).grid(row=0, column=2, sticky="w", padx=px(0, 6))
        tk.Label(search_row, text=tr("地区"), bg=theme.BAR, fg=theme.MUTED, anchor="w",
                 font=(theme.FONT, 8)).grid(row=0, column=3, sticky="w", padx=px(0, 8))

        self.artist_entry = ttk.Entry(search_row, textvariable=self.artist_var)
        self.artist_entry.grid(row=1, column=0, sticky="ew", padx=px(0, 6), pady=px(2, 0))
        self.album_entry = ttk.Entry(search_row, textvariable=self.album_var)
        self.album_entry.grid(row=1, column=1, sticky="ew", padx=px(0, 6), pady=px(2, 0))
        self.title_entry = ttk.Entry(search_row, textvariable=self.title_var)
        self.title_entry.grid(row=1, column=2, sticky="ew", padx=px(0, 6), pady=px(2, 0))
        # Keep query_entry as an alias for album_entry for callers/tests inspecting the primary search input.
        self.query_entry = self.album_entry

        self.region_combo = ttk.Combobox(
            search_row, textvariable=self.region_var,
            values=[tr(label) for _, label in _REGION_ITEMS],
            state="readonly", width=13,
        )
        self.region_combo.grid(row=1, column=3, sticky="ew", padx=px(0, 8), pady=px(2, 0))
        self.region_combo.bind("<<ComboboxSelected>>", self._region_selected)

        self.artist_entry.bind("<Return>", lambda _: self.start_search())
        self.album_entry.bind("<Return>", lambda _: self.start_search())
        self.title_entry.bind("<Return>", lambda _: self.start_search(prefer_title=True))

        self.search_button = ttk.Button(search_row, text=tr("搜索"), style="Accent.TButton", command=self.start_search)
        self.search_button.grid(row=1, column=4, padx=px(0, 5), pady=px(2, 0))
        self.clear_fields_button = ttk.Button(search_row, text=tr("清空"), command=self.clear_fields)
        self.clear_fields_button.grid(row=1, column=5, pady=px(2, 0))

        status_row = tk.Frame(top, bg=theme.BAR)
        status_row.grid(row=1, sticky="ew", pady=px(6, 0))
        status_row.columnconfigure(0, weight=1)
        status = tk.Label(status_row, textvariable=self.status_var, bg=theme.BAR, fg=theme.MUTED, anchor="w",
                          justify="left", font=(theme.FONT, 9))
        status.grid(row=0, column=0, sticky="ew")
        status.bind("<Configure>", lambda e: e.widget.configure(wraplength=max(e.width - 2, 40)))
        self.web_menu = tk.Menu(self, tearoff=False)
        for name, address in WEB_SEARCHES:
            self.web_menu.add_command(label=tr("{site}（需登录）", site=tr(name)),
                                      command=lambda a=address: self.open_web_search(a))
        self.web_button = ttk.Button(status_row, text=tr("网页搜索 ▾"), command=self.web_search_menu)
        self.web_button.grid(row=0, column=1, sticky="ne", padx=px(8, 5))
        self.paste_button = ttk.Button(status_row, text=tr("粘贴图片"), command=self.paste_image)
        self.paste_button.grid(row=0, column=2, sticky="ne")

        body = tk.Frame(self, bg=theme.SURFACE, padx=px(12), pady=px(10))
        body.grid(row=1, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.list_canvas = tk.Canvas(body, bg=theme.SURFACE, bd=0, highlightthickness=0)
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.list_canvas.yview)
        self.list_canvas.configure(yscrollcommand=scroll.set)
        self.list_canvas.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.cards_frame = tk.Frame(self.list_canvas, bg=theme.SURFACE)
        self.cards_frame.columnconfigure(0, weight=1)
        self._window_id = self.list_canvas.create_window((0, 0), window=self.cards_frame, anchor="nw")
        self.cards_frame.bind("<Configure>", lambda _: self.list_canvas.configure(scrollregion=self.list_canvas.bbox("all")))
        self.list_canvas.bind("<Configure>", lambda e: self.list_canvas.itemconfigure(self._window_id, width=e.width))
        _bind_mousewheel(self.list_canvas, self.list_canvas)

        ttk.Separator(self).grid(row=2, sticky="ew")
        foot = tk.Frame(self, bg=theme.BAR, padx=px(14), pady=px(10))
        foot.grid(row=3, sticky="ew")
        foot.columnconfigure(0, weight=1)
        meta_label = tr("同时补全空白的歌手与专辑") if self.missing_meta else tr("同时用所选结果更新歌手与专辑")
        self.meta_check = ttk.Checkbutton(foot, text=meta_label, variable=self.apply_meta_var)
        self.meta_check.grid(row=0, column=0, sticky="w")
        btns = tk.Frame(foot, bg=theme.BAR)
        btns.grid(row=0, column=1, sticky="e")
        ttk.Button(btns, text=tr("取消"), command=self.cancel).pack(side="left", padx=px(0, 6))
        self.apply_button = ttk.Button(btns, text=tr("使用所选封面"), style="Accent.TButton",
                                       command=self.confirm, state="disabled")
        self.apply_button.pack(side="left")

    def _composed_query(self, *, prefer_title=False):
        artist = self.artist_var.get().strip()
        album = self.album_var.get().strip()
        title = self.title_var.get().strip()
        if prefer_title and title:
            return online_covers.default_query(artist, "", title) or title
        return online_covers.default_query(artist, album, title) or " ".join(x for x in (artist, album, title) if x)

    def clear_fields(self):
        if self.downloading:
            return
        self.artist_var.set("")
        self.album_var.set("")
        self.title_var.set("")
        self.query_var.set("")
        self.status_var.set(tr("已清空条件，可手动输入专辑名、歌名或歌手后点「搜索」。"))
        self.album_entry.focus_set()

    def _region_selected(self, _event=None):
        chosen = _region_code(self.region_var.get())
        if chosen == self.region:
            return
        self.region = chosen
        if self.on_region_change is not None:
            self.on_region_change(chosen)
        if not self.downloading and self._composed_query():
            self.start_search()

    def start_search(self, *, prefer_title=False):
        if self.downloading:
            return
        artist = self.artist_var.get().strip()
        album = self.album_var.get().strip()
        title = self.title_var.get().strip()
        query = self._composed_query(prefer_title=prefer_title)
        self.query_var.set(query)
        if not query:
            self.status_var.set(tr("请至少输入歌手、专辑名或歌名中的一项再搜索。"))
            self.album_entry.focus_set()
            return
        self.search_gen += 1
        gen = self.search_gen
        region = self.region
        self.searching = True
        self.search_button.configure(state="disabled")
        self.apply_button.configure(state="disabled")
        if region != online_covers.DEFAULT_COVER_REGION:
            label = tr(online_covers.COVER_REGIONS[region])
            self.status_var.set(tr("正在从 {label} 检索「{query}」的封面与专辑信息…", label=label, query=query))
        else:
            self.status_var.set(tr("正在检索「{query}」的封面与专辑信息…", query=query))
        self._clear_cards(tr("正在搜索…"))
        search_album = "" if (prefer_title and title) else album
        include_songs = bool(title)
        messages, cancelled = self.messages, self.cancelled

        def worker():
            try:
                hits = online_covers.search_albums(
                    query, artist=artist, album=search_album, title=title,
                    limit=12, include_songs=include_songs, region=region,
                )
                if not cancelled.is_set():
                    messages.put(("results", gen, hits))
            except Exception as exc:
                if not cancelled.is_set():
                    messages.put(("search_error", gen, diagnostics.friendly_error(exc)))

        Thread(target=worker, daemon=True).start()

    def web_search_menu(self):
        button = self.web_button
        self.web_menu.tk_popup(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())

    def open_web_search(self, address):
        query = self._composed_query()
        if not query:
            self.status_var.set(tr("请至少输入歌手、专辑名或歌名中的一项再搜索。"))
            self.album_entry.focus_set()
            return
        webbrowser.open(address.format(query=quote(query)), new=2)
        self.status_var.set(tr("已在浏览器打开搜索页。要先在网页上登录，登录后才会显示搜索结果。找到封面后右键选「复制图片地址」或「复制图片」，再回来点「粘贴图片」。"))

    def paste_image(self):
        if self.downloading:
            return
        clip = _read_clipboard(self)
        if clip is None:
            self.status_var.set(tr("剪贴板里没有图片或图片地址。在网页上右键封面，选「复制图片地址」或「复制图片」，再点「粘贴图片」。"))
            return
        kind, value = clip
        if kind == "image":
            try:
                data = _image_bytes(value)
                cover_size(data)
            except Exception as exc:
                self.status_var.set(tr("粘贴的图片无法使用：{value}", value=diagnostics.friendly_error(exc)))
                return
            self._show_pasted(data, tr("剪贴板图片"))
            return
        self.status_var.set(tr("正在下载粘贴的图片…"))
        gen = self.search_gen
        messages, cancelled = self.messages, self.cancelled

        def worker():
            try:
                data = online_covers.download_pasted_image(value)
                if not cancelled.is_set():
                    messages.put(("pasted", gen, data, online_covers.image_source_name(value)))
            except Exception as exc:
                if not cancelled.is_set():
                    messages.put(("paste_error", gen, diagnostics.friendly_error(exc)))

        Thread(target=worker, daemon=True).start()

    def _show_pasted(self, data, source):
        """Show a pasted image as the only, selected card. It applies like a search result, without metadata."""
        width, height = cover_size(data)
        self.paste_count += 1
        key = f"{_PASTED}{self.paste_count}"
        self.pasted = {key: data}
        self.search_gen += 1
        self.searching = False
        self.search_button.configure(state="normal")
        self._show_candidates([online_covers.AlbumCandidate(source=source, album="", artist="", cover_url=key,
                                                            score=100.0)])
        if min(width, height) < _SHARP_SIDE:
            self.status_var.set(tr("已粘贴 {width}×{height} 的图片，尺寸偏小，在 iPod 上可能不清晰。改为复制图片地址再粘贴，QQ 音乐和网易云音乐的图片会自动换成大图。",
                                   width=width, height=height))
        else:
            self.status_var.set(tr("已粘贴 {width}×{height} 的图片，点「使用所选封面」使用它。", width=width, height=height))

    def _clear_cards(self, placeholder=""):
        for child in self.cards_frame.winfo_children():
            child.destroy()
        self.cards = []
        self.photos = {}
        self.selected_index = -1
        if placeholder:
            tk.Label(self.cards_frame, text=placeholder, bg=theme.SURFACE, fg=theme.MUTED,
                     pady=self.px(36), font=(theme.FONT, 10)).grid(row=0, sticky="ew")

    def _show_candidates(self, hits):
        self.candidates = hits
        self._clear_cards()
        if not hits:
            self.status_var.set(tr("未找到匹配的专辑封面，可点「清空」后手动输入准确的专辑名或歌名重试。"))
            self._clear_cards(tr("没有找到匹配的专辑。"))
            self.apply_button.configure(state="disabled")
            return

        px = self.px
        thumb_side = px(68)
        self.status_var.set(tr("找到 {n} 个候选结果，点击选择封面（双击直接应用）。", n=len(hits)))
        for idx, cand in enumerate(hits):
            card = tk.Frame(self.cards_frame, bg=theme.SURFACE, padx=px(10), pady=px(8),
                            highlightthickness=2, highlightbackground=theme.LINE, cursor="hand2")
            card.grid(row=idx, sticky="ew", pady=px(0, 8))
            card.columnconfigure(1, weight=1)
            canvas = tk.Canvas(card, width=thumb_side, height=thumb_side, bg=theme.SIDE, bd=0,
                               highlightthickness=1, highlightbackground=theme.LINE, cursor="hand2")
            canvas.grid(row=0, column=0, rowspan=3, sticky="nw", padx=px(0, 12))
            center = thumb_side // 2 + 1
            canvas.create_text(center, center, text="…", fill=theme.MUTED, font=(theme.FONT, 9))

            title, info = cand.album, cand.summary
            badge_text = tr("推荐匹配") if cand.score >= online_covers.AUTO_SELECT_SCORE else ""
            if _is_pasted(cand):
                width, height = cover_size(self.pasted[cand.cover_url])
                title, info = tr("粘贴的图片"), f"{cand.source} · {width}×{height}"
                badge_text = tr("尺寸偏小") if min(width, height) < _SHARP_SIDE else ""
            title_lbl = tk.Label(card, text=title, bg=theme.SURFACE, fg=theme.NAVY, anchor="w",
                                 justify="left", font=(theme.FONT, 10, "bold"))
            title_lbl.grid(row=0, column=1, sticky="ew")
            info_lbl = tk.Label(card, text=info, bg=theme.SURFACE, fg=theme.MUTED, anchor="w",
                                justify="left", font=(theme.FONT, 9))
            info_lbl.grid(row=1, column=1, sticky="ew", pady=px(2, 0))
            badge_lbl = tk.Label(card, text=badge_text, bg=theme.SURFACE,
                                 fg=theme.BLUE if badge_text else theme.MUTED,
                                 anchor="w", font=(theme.FONT, 8))
            badge_lbl.grid(row=2, column=1, sticky="ew", pady=px(2, 0))

            widgets = (card, canvas, title_lbl, info_lbl, badge_lbl)
            for w in widgets:
                w.bind("<Button-1>", lambda _, i=idx: self.select_index(i))
                w.bind("<Double-Button-1>", lambda _, i=idx: (self.select_index(i), self.confirm()))
                _bind_mousewheel(self.list_canvas, w)
            self.cards.append((card, canvas, title_lbl, info_lbl, badge_lbl))

        self.list_canvas.yview_moveto(0)
        self.select_index(0)
        self._load_thumbnails(self.search_gen, hits)

    def _load_thumbnails(self, gen, hits):
        messages, cancelled = self.messages, self.cancelled
        side = self.px(64)
        pasted = dict(self.pasted)

        def worker():
            def fetch_one(idx, url):
                if cancelled.is_set() or not url:
                    return
                try:
                    data = pasted.get(url) or online_covers.download_image(url)
                    img = thumbnail(data, side)
                    if not cancelled.is_set():
                        messages.put(("thumb", gen, idx, img))
                except Exception:
                    if not cancelled.is_set():
                        messages.put(("thumb_fail", gen, idx))

            with ThreadPoolExecutor(max_workers=4) as pool:
                for idx, cand in enumerate(hits):
                    pool.submit(fetch_one, idx, cand.thumb_url or cand.cover_url)

        Thread(target=worker, daemon=True).start()

    def select_index(self, idx):
        if not (0 <= idx < len(self.cards)):
            return
        self.selected_index = idx
        for i, (card, _, title_lbl, info_lbl, badge_lbl) in enumerate(self.cards):
            active = i == idx
            bg = theme.SIDE if active else theme.SURFACE
            border = theme.BLUE if active else theme.LINE
            card.configure(bg=bg, highlightbackground=border)
            for lbl in (title_lbl, info_lbl, badge_lbl):
                lbl.configure(bg=bg)
        # A pasted image has no artist or album to fill in.
        pasted = idx < len(self.candidates) and _is_pasted(self.candidates[idx])
        self.meta_check.configure(state="disabled" if pasted else "normal")
        if not self.downloading:
            self.apply_button.configure(state="normal")

    def confirm(self):
        if self.downloading or not (0 <= self.selected_index < len(self.candidates)):
            return
        cand = self.candidates[self.selected_index]
        self.downloading = True
        self.apply_button.configure(state="disabled")
        self.search_button.configure(state="disabled")
        gen = self.search_gen
        if _is_pasted(cand):
            self.messages.put(("downloaded", gen, cand, self.pasted[cand.cover_url]))
            return
        self.status_var.set(tr("正在下载高清封面 · {album}…", album=cand.album))
        messages, cancelled = self.messages, self.cancelled

        def worker():
            try:
                data = online_covers.download_image(cand.cover_url)
                if not cancelled.is_set():
                    messages.put(("downloaded", gen, cand, data))
            except Exception as exc:
                if not cancelled.is_set():
                    messages.put(("download_error", gen, diagnostics.friendly_error(exc)))

        Thread(target=worker, daemon=True).start()

    def _poll(self):
        self.timer = None
        if self.cancelled.is_set():
            return
        try:
            while True:
                msg = self.messages.get_nowait()
                kind, gen = msg[0], msg[1]
                if gen != self.search_gen:
                    continue
                if kind == "results":
                    self.searching = False
                    self.search_button.configure(state="normal")
                    self._show_candidates(msg[2])
                elif kind == "search_error":
                    self.searching = False
                    self.search_button.configure(state="normal")
                    self.status_var.set(tr("在线搜索失败：{value}", value=msg[2]))
                    self._clear_cards(tr("无法连接在线曲库，请检查网络后重试。"))
                elif kind == "thumb":
                    idx, img = msg[2], msg[3]
                    if 0 <= idx < len(self.cards):
                        canvas = self.cards[idx][1]
                        photo = ImageTk.PhotoImage(img, master=self)
                        self.photos[idx] = photo
                        canvas.delete("all")
                        center = int(canvas["width"]) // 2 + 1
                        canvas.create_image(center, center, image=photo)
                elif kind == "thumb_fail":
                    idx = msg[2]
                    if 0 <= idx < len(self.cards):
                        canvas = self.cards[idx][1]
                        canvas.delete("all")
                        center = int(canvas["width"]) // 2 + 1
                        canvas.create_text(center, center, text=tr("无图"), fill=theme.MUTED, font=(theme.FONT, 8))
                elif kind == "downloaded":
                    cand, data = msg[2], msg[3]
                    apply_meta = bool(self.apply_meta_var.get())
                    self._close()
                    self.on_apply(data, cand, apply_meta)
                    return
                elif kind == "pasted":
                    self._show_pasted(msg[2], msg[3])
                elif kind == "paste_error":
                    self.status_var.set(tr("粘贴的图片无法使用：{value}", value=msg[2]))
                elif kind == "download_error":
                    self.downloading = False
                    self.search_button.configure(state="normal")
                    self.apply_button.configure(state="normal" if self.selected_index >= 0 else "disabled")
                    self.status_var.set(tr("下载封面失败：{value}", value=msg[2]))
                    messagebox.showerror(tr("下载封面失败"), msg[2], parent=self)
        except Empty:
            pass
        if not self.cancelled.is_set() and self.winfo_exists():
            self.timer = self.after(50, self._poll)

    def _close(self):
        self.cancelled.set()
        if self.timer is not None:
            try:
                self.after_cancel(self.timer)
            except tk.TclError:
                pass
            self.timer = None
        try:
            self.list_canvas.unbind_all("<MouseWheel>")
        except tk.TclError:
            pass
        theme.release_tk_vars(self)
        if self.winfo_exists():
            self.destroy()
        if self.previous_grab and self.previous_grab.winfo_exists():
            self.previous_grab.grab_set()

    def cancel(self):
        self._close()


class BatchCoverDialog(tk.Toplevel):
    """Fetch covers for multiple missing-cover albums in parallel, preview and confirm before applying."""

    def __init__(self, parent, *, targets, on_apply, heading=None, allow_meta_fill=True,
                 region=online_covers.DEFAULT_COVER_REGION, on_region_change=None):
        super().__init__(parent)
        self.withdraw()
        heading = heading or tr("批量在线抓取缺失封面")
        self.title(heading)
        self.px = theme.scaler(parent)
        self.parent = parent
        self.previous_grab = parent.grab_current()
        if parent.winfo_viewable():
            self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.targets = list(targets)
        self.on_apply = on_apply
        self.allow_meta_fill = allow_meta_fill
        self.region = online_covers.normalize_region(region)
        self.on_region_change = on_region_change
        self.rows = []  # per-target dicts: target, var, check, canvas, info_lbl, pick_btn, candidates, chosen, bytes
        self.photos = {}
        self.fetching = False
        self.applying = False
        self.batch_gen = 0
        self.stop_fetch = Event()
        self.cancelled = Event()
        self.messages = Queue()
        self.timer = None
        self.done_count = 0
        self.batch_total = len(self.targets)

        self.status_var = tk.StringVar(self, tr("准备抓取 {n} 张无封面专辑…", n=len(self.targets)))
        self.count_var = tk.StringVar(self)
        self.fill_meta_var = tk.BooleanVar(self, value=True)
        self.region_var = tk.StringVar(self, tr(online_covers.COVER_REGIONS[self.region]))
        self._layout()
        self.bind("<Escape>", lambda _: self.cancel())
        _fit_toplevel(self, parent, self.px(800), self.px(560), self.px(660), self.px(420))
        self.deiconify()
        self.grab_set()
        theme.title_bar(self)
        self.timer = self.after(50, self._poll)
        self._start_batch()

    def _layout(self):
        px = self.px
        self.configure(background=theme.SURFACE)
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        top = tk.Frame(self, bg=theme.BAR, padx=px(14), pady=px(10))
        top.grid(row=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        tk.Label(top, textvariable=self.status_var, bg=theme.BAR, fg=theme.NAVY, anchor="w",
                 font=(theme.FONT, 10)).grid(row=0, column=0, sticky="ew")
        top_btns = tk.Frame(top, bg=theme.BAR)
        top_btns.grid(row=0, column=1, sticky="e")
        tk.Label(top_btns, text=tr("地区"), bg=theme.BAR, fg=theme.MUTED, font=(theme.FONT, 9)).pack(side="left", padx=px(8, 4))
        self.region_combo = ttk.Combobox(
            top_btns, textvariable=self.region_var,
            values=[tr(label) for _, label in _REGION_ITEMS],
            state="readonly", width=13,
        )
        self.region_combo.pack(side="left", padx=px(0, 8))
        self.region_combo.bind("<<ComboboxSelected>>", self._region_selected)
        self.stop_button = ttk.Button(top_btns, text=tr("停止抓取"), command=self._stop)
        self.stop_button.pack(side="left", padx=px(0, 6))
        self.select_all_button = ttk.Button(top_btns, text=tr("全选已匹配"), command=lambda: self._toggle_all(True))
        self.select_all_button.pack(side="left", padx=px(0, 6))
        self.clear_all_button = ttk.Button(top_btns, text=tr("全不选"), command=lambda: self._toggle_all(False))
        self.clear_all_button.pack(side="left")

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

        thumb_side = px(52)
        for idx, target in enumerate(self.targets):
            card = tk.Frame(self.rows_frame, bg=theme.SURFACE, padx=px(10), pady=px(7),
                            highlightthickness=1, highlightbackground=theme.LINE)
            card.grid(row=idx, sticky="ew", pady=px(0, 6))
            card.columnconfigure(2, weight=1)
            var = tk.BooleanVar(self, value=False)
            check = ttk.Checkbutton(card, variable=var, state="disabled", command=self._update_counts)
            check.grid(row=0, column=0, rowspan=2, padx=px(0, 8))
            canvas = tk.Canvas(card, width=thumb_side, height=thumb_side, bg=theme.SIDE, bd=0,
                               highlightthickness=1, highlightbackground=theme.LINE)
            canvas.grid(row=0, column=1, rowspan=2, padx=px(0, 10))
            center = thumb_side // 2 + 1
            canvas.create_text(center, center, text=tr("等待"), fill=theme.MUTED, font=(theme.FONT, 8))

            head = tr("{display_name}（{count} 首）", display_name=target.display_name, count=target.count)
            title_lbl = tk.Label(card, text=head, bg=theme.SURFACE, fg=theme.NAVY, anchor="w",
                                 font=(theme.FONT, 10, "bold"))
            title_lbl.grid(row=0, column=2, sticky="ew")
            info_lbl = tk.Label(card, text=tr("等待检索…"), bg=theme.SURFACE, fg=theme.MUTED, anchor="w",
                                font=(theme.FONT, 9))
            info_lbl.grid(row=1, column=2, sticky="ew", pady=px(2, 0))
            pick_btn = ttk.Button(card, text=tr("手动搜索"), command=lambda i=idx: self._pick_for_row(i))
            pick_btn.grid(row=0, column=3, rowspan=2, padx=px(10, 0))

            for w in (card, canvas, title_lbl, info_lbl):
                _bind_mousewheel(self.list_canvas, w)
            self.rows.append({
                "target": target, "var": var, "check": check, "canvas": canvas,
                "info_lbl": info_lbl, "pick_btn": pick_btn,
                "candidates": None, "candidates_region": None, "chosen": None, "bytes": None, "manual": False,
            })

        ttk.Separator(self).grid(row=2, sticky="ew")
        foot = tk.Frame(self, bg=theme.BAR, padx=px(14), pady=px(10))
        foot.grid(row=3, sticky="ew")
        foot.columnconfigure(0, weight=1)
        left = tk.Frame(foot, bg=theme.BAR)
        left.grid(row=0, column=0, sticky="w")
        if self.allow_meta_fill:
            ttk.Checkbutton(left, text=tr("同时补全空白的歌手与专辑信息"), variable=self.fill_meta_var).pack(anchor="w")
        tk.Label(left, textvariable=self.count_var, bg=theme.BAR, fg=theme.MUTED, font=(theme.FONT, 9)).pack(anchor="w")
        btns = tk.Frame(foot, bg=theme.BAR)
        btns.grid(row=0, column=1, sticky="e")
        ttk.Button(btns, text=tr("取消"), command=self.cancel).pack(side="left", padx=px(0, 6))
        self.apply_button = ttk.Button(btns, text=tr("应用所选封面"), style="Accent.TButton",
                                       command=self.confirm, state="disabled")
        self.apply_button.pack(side="left")
        self._update_counts()

    def _region_selected(self, _event=None):
        chosen = _region_code(self.region_var.get())
        if chosen == self.region:
            return
        self.region = chosen
        if self.on_region_change is not None:
            self.on_region_change(chosen)
        if self.applying:
            return
        pending_indices = []
        for idx, row in enumerate(self.rows):
            if row["manual"]:
                continue
            row["candidates"] = None
            row["candidates_region"] = None
            row["chosen"] = None
            row["bytes"] = None
            row["var"].set(False)
            row["check"].configure(state="disabled")
            row["pick_btn"].configure(text=tr("手动搜索"))
            self.photos.pop(idx, None)
            canvas = row["canvas"]
            canvas.delete("all")
            center = int(canvas["width"]) // 2 + 1
            canvas.create_text(center, center, text=tr("等待"), fill=theme.MUTED, font=(theme.FONT, 8))
            row["info_lbl"].configure(text=tr("等待重新检索…"), fg=theme.MUTED)
            pending_indices.append(idx)
        self._update_counts()
        if pending_indices:
            self._start_batch(indices=pending_indices)

    def _child_region_changed(self, chosen):
        chosen = online_covers.normalize_region(chosen)
        if chosen != self.region:
            self.region = chosen
            self.region_var.set(tr(online_covers.COVER_REGIONS[chosen]))
            if self.on_region_change is not None:
                self.on_region_change(chosen)

    def _start_batch(self, *, indices=None):
        self.stop_fetch.set()
        self.stop_fetch = Event()
        self.batch_gen += 1
        gen = self.batch_gen
        region = self.region
        self.fetching = True
        self.done_count = 0
        work_indices = list(range(len(self.targets))) if indices is None else list(indices)
        self.batch_total = len(work_indices)
        self.stop_button.configure(state="normal")
        if region != online_covers.DEFAULT_COVER_REGION:
            label = tr(online_covers.COVER_REGIONS[region])
            self.status_var.set(tr("正在从 {label} 抓取 {batch_total} 张专辑…", label=label, batch_total=self.batch_total))
        else:
            self.status_var.set(tr("正在抓取 0/{batch_total} 张专辑…", batch_total=self.batch_total))
        messages, stop_fetch, cancelled = self.messages, self.stop_fetch, self.cancelled
        targets = [(idx, self.targets[idx]) for idx in work_indices]
        side = self.px(48)

        def fetch_one(idx, target):
            if stop_fetch.is_set() or cancelled.is_set():
                return
            messages.put(("row_start", gen, idx))
            query = target.query
            if not query:
                messages.put(("row_done", gen, idx, [], None, tr("缺少可搜索的专辑或歌曲名"), region))
                return
            try:
                hits = online_covers.search_albums(query, artist=target.artist, album=target.album,
                                                   title=target.title, limit=8, region=region)
                thumb_img = None
                if hits and not stop_fetch.is_set() and not cancelled.is_set():
                    try:
                        raw = online_covers.download_image(hits[0].thumb_url or hits[0].cover_url)
                        thumb_img = thumbnail(raw, side)
                    except Exception:
                        thumb_img = None
                if not cancelled.is_set():
                    messages.put(("row_done", gen, idx, hits, thumb_img, "", region))
            except Exception as exc:
                if not cancelled.is_set():
                    messages.put(("row_done", gen, idx, [], None, diagnostics.friendly_error(exc), region))

        def worker():
            with ThreadPoolExecutor(max_workers=3) as pool:
                futures = [pool.submit(fetch_one, idx, t) for idx, t in targets]
                for fut in as_completed(futures):
                    try:
                        fut.result()
                    except Exception:
                        pass
            if not cancelled.is_set():
                messages.put(("batch_done", gen))

        Thread(target=worker, daemon=True).start()

    def _stop(self):
        self.stop_fetch.set()
        self.stop_button.configure(state="disabled")
        self.status_var.set(tr("正在停止剩余抓取…"))

    def _toggle_all(self, value):
        for row in self.rows:
            if row["chosen"] is not None:
                row["var"].set(value)
        self._update_counts()

    def _pick_for_row(self, idx):
        if self.applying:
            return
        row = self.rows[idx]
        target = row["target"]
        missing = not target.artist.strip() or not target.album.strip()

        def picked(data, cand, _apply_meta):
            row["chosen"] = cand
            row["bytes"] = data
            row["manual"] = True
            row["check"].configure(state="normal")
            row["var"].set(True)
            row["pick_btn"].configure(text=tr("换一张"))
            self._render_row_match(idx, cand, thumbnail(data, self.px(48)))
            self._update_counts()

        CoverSearchDialog(
            self, artist=target.artist, album=target.album, title=target.title,
            on_apply=picked, missing_meta=missing,
            initial_candidates=row["candidates"] if row.get("candidates_region") == self.region else None,
            region=self.region, on_region_change=self._child_region_changed,
        )

    def _render_row_match(self, idx, cand, img):
        row = self.rows[idx]
        canvas = row["canvas"]
        canvas.delete("all")
        center = int(canvas["width"]) // 2 + 1
        if img is not None:
            photo = ImageTk.PhotoImage(img, master=self)
            self.photos[idx] = photo
            canvas.create_image(center, center, image=photo)
        else:
            canvas.create_text(center, center, text=tr("有图") if cand else tr("未命中"), fill=theme.MUTED, font=(theme.FONT, 8))
        if cand is not None and _is_pasted(cand):
            row["info_lbl"].configure(text=tr("已选用：{summary}", summary=cand.summary), fg=theme.MUTED)
        elif cand is not None:
            hint = "" if cand.score >= online_covers.AUTO_SELECT_SCORE else tr("（低置信度，请确认）")
            row["info_lbl"].configure(text=tr("匹配：{album} · {summary}{hint}", album=cand.album, summary=cand.summary, hint=hint), fg=theme.MUTED)

    def _update_counts(self):
        matched = sum(1 for r in self.rows if r["chosen"] is not None)
        checked = sum(1 for r in self.rows if r["chosen"] is not None and r["var"].get())
        self.count_var.set(tr("已匹配 {matched} / {n} 张专辑，已勾选 {checked} 张", matched=matched, n=len(self.rows), checked=checked))
        self.apply_button.configure(state="normal" if checked and not self.applying else "disabled")

    def confirm(self):
        if self.applying:
            return
        selected = [(idx, row) for idx, row in enumerate(self.rows)
                    if row["chosen"] is not None and row["var"].get()]
        if not selected:
            return
        self.stop_fetch.set()
        self.applying = True
        self.apply_button.configure(state="disabled")
        self.stop_button.configure(state="disabled")
        for row in self.rows:
            row["pick_btn"].configure(state="disabled")
        self.status_var.set(tr("正在下载 {n} 张高清封面…", n=len(selected)))
        messages, cancelled = self.messages, self.cancelled

        def worker():
            results = {}
            failed = []
            def fetch_full(row):
                cand = row["chosen"]
                data = row["bytes"] if row["bytes"] is not None else online_covers.download_image(cand.cover_url)
                cover_size(data)
                return row["target"].key, (data, cand)

            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {pool.submit(fetch_full, row): row["target"].display_name for _, row in selected}
                done = 0
                for fut in as_completed(futures):
                    name = futures[fut]
                    done += 1
                    try:
                        key, pair = fut.result()
                        results[key] = pair
                    except Exception as exc:
                        failed.append(tr("{name}：{value}", name=name, value=diagnostics.friendly_error(exc)))
                    if not cancelled.is_set():
                        messages.put(("apply_progress", done, len(selected)))
            if not cancelled.is_set():
                messages.put(("apply_done", results, failed))

        Thread(target=worker, daemon=True).start()

    def _poll(self):
        self.timer = None
        if self.cancelled.is_set():
            return
        try:
            while True:
                msg = self.messages.get_nowait()
                kind = msg[0]
                if kind == "row_start":
                    gen, idx = msg[1], msg[2]
                    if gen != self.batch_gen:
                        continue
                    row = self.rows[idx]
                    if row["chosen"] is None:
                        row["info_lbl"].configure(text=tr("正在检索…"))
                        canvas = row["canvas"]
                        canvas.delete("all")
                        center = int(canvas["width"]) // 2 + 1
                        canvas.create_text(center, center, text="…", fill=theme.MUTED, font=(theme.FONT, 9))
                elif kind == "row_done":
                    gen, idx, hits, img, err, used_region = msg[1], msg[2], msg[3], msg[4], msg[5], msg[6]
                    if gen != self.batch_gen:
                        continue
                    self.done_count += 1
                    row = self.rows[idx]
                    row["candidates"] = hits
                    row["candidates_region"] = used_region
                    # Don't overwrite if the user already manually picked a cover for this row.
                    if row["chosen"] is None:
                        if hits:
                            top = hits[0]
                            row["chosen"] = top
                            row["check"].configure(state="normal")
                            row["var"].set(top.score >= online_covers.AUTO_SELECT_SCORE)
                            row["pick_btn"].configure(text=tr("换一张"))
                            self._render_row_match(idx, top, img)
                        else:
                            canvas = row["canvas"]
                            canvas.delete("all")
                            center = int(canvas["width"]) // 2 + 1
                            canvas.create_text(center, center, text=tr("未命中"), fill=theme.MUTED, font=(theme.FONT, 8))
                            row["info_lbl"].configure(text=err or tr("未找到匹配封面，可点右侧「手动搜索」。"))
                    if self.fetching and not self.applying:
                        self.status_var.set(tr("正在抓取 {done_count}/{batch_total} 张专辑…", done_count=self.done_count, batch_total=self.batch_total))
                    self._update_counts()
                elif kind == "batch_done":
                    if msg[1] != self.batch_gen:
                        continue
                    self.fetching = False
                    self.stop_button.configure(state="disabled")
                    if not self.applying:
                        matched = sum(1 for r in self.rows if r["chosen"] is not None)
                        self.status_var.set(
                            tr("抓取已停止：当前匹配 {matched} / {n} 张专辑。", matched=matched, n=len(self.rows))
                            if self.stop_fetch.is_set()
                            else tr("抓取完成：匹配 {matched} / {n} 张专辑，确认后点「应用所选封面」。", matched=matched, n=len(self.rows))
                        )
                    self._update_counts()
                elif kind == "apply_progress":
                    self.status_var.set(tr("正在下载高清封面 {value}/{value2}…", value=msg[1], value2=msg[2]))
                elif kind == "apply_done":
                    results, failed = msg[1], msg[2]
                    if failed and not results:
                        self.applying = False
                        for row in self.rows:
                            row["pick_btn"].configure(state="normal")
                        self._update_counts()
                        messagebox.showerror(tr("下载封面失败"), "\n".join(failed[:6]), parent=self)
                        continue
                    if failed:
                        messagebox.showwarning(
                            tr("部分封面下载失败"),
                            tr("有 {n} 张专辑未能下载高清封面，其余 {n2} 张将继续应用：\n\n", n=len(failed), n2=len(results))
                            + "\n".join(failed[:6]),
                            parent=self,
                        )
                    fill_meta = bool(self.fill_meta_var.get()) if self.allow_meta_fill else False
                    self._close()
                    self.on_apply(results, fill_meta)
                    return
        except Empty:
            pass
        if not self.cancelled.is_set() and self.winfo_exists():
            self.timer = self.after(50, self._poll)

    def _close(self):
        self.cancelled.set()
        self.stop_fetch.set()
        if self.timer is not None:
            try:
                self.after_cancel(self.timer)
            except tk.TclError:
                pass
            self.timer = None
        try:
            self.list_canvas.unbind_all("<MouseWheel>")
        except tk.TclError:
            pass
        theme.release_tk_vars(self)
        if self.winfo_exists():
            self.destroy()
        if self.previous_grab and self.previous_grab.winfo_exists():
            self.previous_grab.grab_set()

    def cancel(self):
        self._close()
