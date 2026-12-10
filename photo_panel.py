"""Embedded iPod Photos workspace: albums list, responsive thumbnail grid, lightbox preview and drag-and-drop."""

from datetime import datetime
from queue import Empty, Queue
from threading import Thread
import tkinter as tk
from tkinter import font as tkfont, ttk

from PIL import Image, ImageOps, ImageTk

from cover_dialog import _bind_mousewheel, _fit_toplevel
from iPodDB.library import PhotoAlbumKind, PhotoRepresentationKind
from library import inside
import native_photos
import theme
from i18n import tr


def _fmt_date(ts):
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return ""


def _fit_box(img, side):
    copy = img.copy()
    copy.thumbnail((side, side), Image.Resampling.LANCZOS)
    return copy


def open_photo_lightbox(parent, px, device_root, photo, formats):
    """Display one iPod photo at large size (full-resolution JPEG when present, else largest thumbnail)."""
    img = None
    orig = next((r for r in photo.representations if r.kind is PhotoRepresentationKind.FULL_RESOLUTION), None)
    if orig is not None:
        src = inside(device_root, orig.relative_path)
        if src.is_file():
            try:
                with Image.open(src) as opened:
                    img = ImageOps.exif_transpose(opened).convert("RGB")
            except OSError:
                img = None
    if img is None:
        img = native_photos.load_photo_thumbnail(device_root, photo, formats, target_px=2048)
    if img is None:
        return None
    dlg = tk.Toplevel(parent)
    dlg.withdraw()
    dlg.title(tr("照片预览 · #{photo_id}（{width}×{height}）", photo_id=photo.photo_id, width=img.width, height=img.height))
    dlg.configure(bg=theme.FLOW)
    if parent.winfo_viewable():
        dlg.transient(parent)
    max_w = min(px(820), dlg.winfo_screenwidth() - px(80))
    max_h = min(px(620), dlg.winfo_screenheight() - px(120))
    preview = img.copy()
    preview.thumbnail((max_w, max_h), Image.Resampling.LANCZOS)
    photo_img = ImageTk.PhotoImage(preview, master=dlg)
    dlg._photo = photo_img
    lbl = tk.Label(dlg, image=photo_img, bg=theme.FLOW, bd=0)
    lbl.pack(padx=px(12), pady=px(12))
    dlg.bind("<Escape>", lambda _: dlg.destroy())
    lbl.bind("<Button-1>", lambda _: dlg.destroy())
    _fit_toplevel(dlg, parent, preview.width + px(24), preview.height + px(24), px(240), px(180))
    dlg.deiconify()
    dlg.grab_set()
    theme.title_bar(dlg)
    return dlg


class PhotoPanel(tk.Frame):
    """Interactive Photo Albums + Thumbnail Grid panel embedded inside the main App window."""

    def __init__(self, master, px, *, on_add_files, on_add_folder, on_drop_paths,
                 on_new_album, on_rename_album, on_delete_album, on_export, on_delete):
        super().__init__(master, bg=theme.SURFACE)
        self.px = px
        self.on_add_files = on_add_files
        self.on_add_folder = on_add_folder
        self.on_drop_paths = on_drop_paths
        self.on_new_album = on_new_album
        self.on_rename_album = on_rename_album
        self.on_delete_album = on_delete_album
        self.on_export = on_export
        self.on_delete = on_delete

        self.device = None
        self.photo_lib = None
        self.formats = ()
        self.active_album_id = None  # None means Master ("所有照片")
        self.album_keys = []
        self.visible_photos = []
        self.selected_ids = set()
        self.last_clicked = None
        self.thumb_cache = {}  # (root_str, photo_id) -> ImageTk.PhotoImage
        self.cards = {}  # photo_id -> (frame, canvas, caption)
        self.cols = 4
        self.load_gen = 0
        self.thumb_queue = Queue()
        self.poll_timer = None
        self.writable = False
        self.busy = False

        self._layout()
        self.bind("<Destroy>", self._on_destroy, add="+")

    def _on_destroy(self, event):
        if event.widget is self:
            self.load_gen += 1
            if self.poll_timer is not None:
                try:
                    self.after_cancel(self.poll_timer)
                except tk.TclError:
                    pass
                self.poll_timer = None
            self.on_add_files = self.on_add_folder = self.on_drop_paths = None
            self.on_new_album = self.on_rename_album = self.on_delete_album = None
            self.on_export = self.on_delete = None
            self._count_font = None

    def _layout(self):
        px = self.px
        self.columnconfigure(1, weight=1)
        self.rowconfigure(1, weight=1)

        bar = tk.Frame(self, bg=theme.SURFACE)
        bar.grid(row=0, column=0, columnspan=2, sticky="ew", pady=px(0, 10))
        self.add_btn = ttk.Button(bar, text=tr("添加照片"), style="Accent.TButton", command=lambda: self.on_add_files(self.active_album_id))
        self.add_btn.pack(side="left")
        self.folder_btn = ttk.Button(bar, text=tr("导入图片文件夹"), command=lambda: self.on_add_folder(self.active_album_id))
        self.folder_btn.pack(side="left", padx=px(6, 12))
        self.new_album_btn = ttk.Button(bar, text=tr("新建相册"), style="Tool.TButton", command=lambda: self.on_new_album(tuple(self.selected_ids)))
        self.new_album_btn.pack(side="left")
        self.rename_album_btn = ttk.Button(bar, text=tr("改相册名"), style="Tool.TButton", command=lambda: self.on_rename_album(self.active_album_id))
        self.rename_album_btn.pack(side="left", padx=px(5, 0))
        self.del_album_btn = ttk.Button(bar, text=tr("删除相册"), style="Tool.TButton", command=lambda: self.on_delete_album(self.active_album_id))
        self.del_album_btn.pack(side="left", padx=px(5, 12))
        self.select_all_btn = ttk.Button(bar, text=tr("全选"), style="Tool.TButton", command=self.select_all)
        self.select_all_btn.pack(side="left")
        self.export_btn = ttk.Button(bar, text=tr("导出选中"), style="Tool.TButton", command=self._trigger_export)
        self.export_btn.pack(side="left", padx=px(5, 0))
        self.delete_btn = ttk.Button(bar, text=tr("删除选中"), style="Tool.TButton", command=self._trigger_delete)
        self.delete_btn.pack(side="left", padx=px(5, 0))

        # Left album sidebar
        alb_pane = tk.Frame(self, bg=theme.LINE, padx=1, pady=1, width=px(206))
        alb_pane.grid(row=1, column=0, sticky="nsew", padx=px(0, 10))
        alb_pane.grid_propagate(False)
        alb_pane.columnconfigure(0, weight=1)
        alb_pane.rowconfigure(0, weight=1)
        self.albums_tree = ttk.Treeview(alb_pane, style="Nav.Treeview", columns=("count",), show="tree", selectmode="browse")
        self.albums_tree.column("#0", width=px(138), stretch=True, minwidth=px(60))
        self.albums_tree.column("count", width=px(54), anchor="e", stretch=False)
        self._count_font = tkfont.Font(root=self, font=(theme.FONT, 10))
        alb_scroll = ttk.Scrollbar(alb_pane, orient="vertical", command=self.albums_tree.yview)
        self.albums_tree.configure(yscrollcommand=alb_scroll.set)
        self.albums_tree.grid(row=0, column=0, sticky="nsew")
        alb_scroll.grid(row=0, column=1, sticky="ns")
        self.albums_tree.bind("<<TreeviewSelect>>", self._choose_album)
        theme.hover_rows(self.albums_tree, theme.STRIPE)

        # Right thumbnail grid canvas
        grid_wrap = tk.Frame(self, bg=theme.LINE, padx=1, pady=1)
        grid_wrap.grid(row=1, column=1, sticky="nsew")
        grid_wrap.columnconfigure(0, weight=1)
        grid_wrap.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(grid_wrap, bg=theme.SURFACE, bd=0, highlightthickness=0)
        scroll = ttk.Scrollbar(grid_wrap, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scroll.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.grid_frame = tk.Frame(self.canvas, bg=theme.SURFACE, padx=px(10), pady=px(10))
        self._win = self.canvas.create_window((0, 0), window=self.grid_frame, anchor="nw")
        self.grid_frame.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._on_resize)
        _bind_mousewheel(self.canvas, self.canvas)
        self.empty_lbl = tk.Label(self.canvas, bg=theme.SURFACE, fg=theme.MUTED, justify="center",
                                  font=(theme.FONT, 11))

        theme.enable_file_drop((self, self.canvas, self.grid_frame, self.empty_lbl), self._drop)

    def _drop(self, event):
        if self.busy or not self.writable:
            return "refuse_drop"
        paths = self.tk.splitlist(event.data)
        self.after(0, lambda: self.on_drop_paths(paths, self.active_album_id))
        return "copy"

    def _on_resize(self, event):
        self.canvas.itemconfigure(self._win, width=event.width)
        tile_w = self.px(142)
        new_cols = max(1, (event.width - self.px(20)) // tile_w)
        if new_cols != self.cols and self.visible_photos:
            self.cols = new_cols
            self._relayout_cards()

    def set_data(self, device, photo_lib, *, writable=False, busy=False):
        self.device = device
        self.photo_lib = photo_lib
        self.writable = writable
        self.busy = busy
        artwork = native_photos.photo_layout(device) if device else None
        self.formats = native_photos.photo_formats(artwork) if artwork else ()
        if not device:
            self.thumb_cache.clear()
        albums = list(photo_lib.albums) if photo_lib else []
        user_albums = [a for a in albums if a.kind is PhotoAlbumKind.ALBUM]
        valid_ids = {a.album_id for a in user_albums}
        if self.active_album_id not in valid_ids:
            self.active_album_id = None
        self.album_keys = [None] + [a.album_id for a in user_albums]
        self.albums_tree.delete(*self.albums_tree.get_children())
        total = len(photo_lib.photos) if photo_lib else 0
        count_texts = [str(total)] if total else []
        count_texts.extend(str(len(alb.photo_ids)) for alb in user_albums if alb.photo_ids)
        widest = max((self._count_font.measure(txt) for txt in count_texts), default=0)
        self.albums_tree.column("count", width=max(self.px(54), widest + self.px(18)))
        self.albums_tree.insert("", "end", iid="0", text=tr("所有照片"), values=(total or "",))
        for i, alb in enumerate(user_albums, 1):
            self.albums_tree.insert("", "end", iid=str(i), text=alb.name or tr("未命名相册"), values=(len(alb.photo_ids) or "",))
        idx = self.album_keys.index(self.active_album_id) if self.active_album_id in self.album_keys else 0
        self.albums_tree.selection_set(str(idx))
        self._render_grid()

    def _choose_album(self, _):
        sel = self.albums_tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        if 0 <= idx < len(self.album_keys):
            chosen = self.album_keys[idx]
            if chosen != self.active_album_id:
                self.active_album_id = chosen
                self.selected_ids.clear()
                self._render_grid()

    def _render_grid(self):
        self.load_gen += 1
        gen = self.load_gen
        for child in self.grid_frame.winfo_children():
            child.destroy()
        self.cards.clear()
        self.empty_lbl.place_forget()

        if self.photo_lib is None or not self.photo_lib.photos:
            self.visible_photos = []
        elif self.active_album_id is None:
            self.visible_photos = list(self.photo_lib.photos)
        else:
            alb = next((a for a in self.photo_lib.albums if a.album_id == self.active_album_id), None)
            by_id = {p.photo_id: p for p in self.photo_lib.photos}
            self.visible_photos = [by_id[pid] for pid in (alb.photo_ids if alb else ()) if pid in by_id]

        valid_visible = {p.photo_id for p in self.visible_photos}
        self.selected_ids &= valid_visible
        self._update_buttons()

        if not self.visible_photos:
            msg = (tr("这里还没有照片\n点上方「添加照片」或直接把图片拖进来")
                   if self.writable else tr("当前 iPod 上还没有照片"))
            self.empty_lbl.configure(text=msg)
            self.empty_lbl.place(relx=0.5, rely=0.45, anchor="center")
            return

        px = self.px
        side = px(112)
        root_key = str(self.device.root) if self.device else ""
        missing = []
        for idx, photo in enumerate(self.visible_photos):
            pid = photo.photo_id
            selected = pid in self.selected_ids
            bg = theme.SIDE if selected else theme.SURFACE
            border = theme.BLUE if selected else theme.LINE
            card = tk.Frame(self.grid_frame, bg=bg, padx=px(6), pady=px(6),
                            highlightthickness=2, highlightbackground=border, cursor="hand2")
            cv = tk.Canvas(card, width=side, height=side, bg=theme.BAR, bd=0,
                           highlightthickness=1, highlightbackground=theme.LINE, cursor="hand2")
            cv.pack()
            cached = self.thumb_cache.get((root_key, pid))
            if cached is not None:
                cv.create_image(side // 2 + 1, side // 2 + 1, image=cached)
            else:
                cv.create_text(side // 2 + 1, side // 2 + 1, text="…", fill=theme.MUTED, font=(theme.FONT, 9))
                missing.append(photo)
            orig = next((r for r in photo.representations if r.kind is PhotoRepresentationKind.FULL_RESOLUTION), None)
            dim = f"{orig.width}×{orig.height}" if orig else f"#{pid}"
            date = _fmt_date(photo.taken_date or photo.original_date)
            cap = tk.Label(card, text=date or dim, bg=bg, fg=theme.MUTED, font=(theme.FONT, 8), cursor="hand2")
            cap.pack(pady=px(4, 0))
            for w in (card, cv, cap):
                w.bind("<Button-1>", lambda e, p=pid: self._click_card(e, p))
                w.bind("<Double-Button-1>", lambda _, ph=photo: self._preview_photo(ph))
                _bind_mousewheel(self.canvas, w)
            self.cards[pid] = (card, cv, cap)
        self._relayout_cards()
        self.canvas.yview_moveto(0)
        if missing and self.device and self.formats:
            self._load_thumbnails_async(gen, self.device.root, missing, self.formats, side - px(2))

    def _relayout_cards(self):
        px = self.px
        cols = max(1, self.cols)
        for idx, photo in enumerate(self.visible_photos):
            card_info = self.cards.get(photo.photo_id)
            if card_info is not None:
                r, c = divmod(idx, cols)
                card_info[0].grid(row=r, column=c, padx=px(5), pady=px(5), sticky="n")

    def _load_thumbnails_async(self, gen, root, photos, formats, side):
        q = self.thumb_queue
        root_key = str(root)

        def worker():
            for photo in photos:
                if gen != self.load_gen:
                    return
                try:
                    img = native_photos.load_photo_thumbnail(root, photo, formats, target_px=side)
                    if img is not None:
                        q.put((gen, root_key, photo.photo_id, _fit_box(img, side)))
                except Exception:
                    continue

        Thread(target=worker, daemon=True).start()
        if self.poll_timer is None:
            self.poll_timer = self.after(45, self._poll_thumbs)

    def _poll_thumbs(self):
        self.poll_timer = None
        if not self.winfo_exists():
            return
        processed = 0
        try:
            while processed < 20:
                gen, root_key, pid, img = self.thumb_queue.get_nowait()
                processed += 1
                if gen != self.load_gen:
                    continue
                photo_img = theme.safe_photo(img, self)
                if photo_img is None:
                    continue
                self.thumb_cache[(root_key, pid)] = photo_img
                card_info = self.cards.get(pid)
                if card_info is not None and card_info[1].winfo_exists():
                    cv = card_info[1]
                    cv.delete("all")
                    center = int(cv["width"]) // 2 + 1
                    cv.create_image(center, center, image=photo_img)
                if len(self.thumb_cache) > 350:
                    for old_key in list(self.thumb_cache):
                        if len(self.thumb_cache) <= 280:
                            break
                        if old_key == (root_key, pid):
                            continue
                        old_card = self.cards.get(old_key[1])
                        if old_card is not None and old_card[1].winfo_exists():
                            old_card[1].delete("all")
                            c = int(old_card[1]["width"]) // 2 + 1
                            old_card[1].create_text(c, c, text="…", fill=theme.MUTED, font=(theme.FONT, 9))
                        self.thumb_cache.pop(old_key, None)
        except Empty:
            pass
        if processed > 0 or not self.thumb_queue.empty():
            self.poll_timer = self.after(45, self._poll_thumbs)

    def _click_card(self, event, pid):
        ctrl = bool(event.state & 0x0004) or bool(event.state & 0x0008)
        shift = bool(event.state & 0x0001)
        order = [p.photo_id for p in self.visible_photos]
        if shift and self.last_clicked in order and pid in order:
            a, b = order.index(self.last_clicked), order.index(pid)
            lo, hi = min(a, b), max(a, b)
            self.selected_ids.update(order[lo:hi + 1])
        elif ctrl:
            if pid in self.selected_ids:
                self.selected_ids.remove(pid)
            else:
                self.selected_ids.add(pid)
            self.last_clicked = pid
        else:
            if self.selected_ids == {pid}:
                self.selected_ids.clear()
            else:
                self.selected_ids = {pid}
            self.last_clicked = pid
        self._refresh_selection_styles()

    def _refresh_selection_styles(self):
        for pid, (card, _, cap) in self.cards.items():
            sel = pid in self.selected_ids
            bg = theme.SIDE if sel else theme.SURFACE
            border = theme.BLUE if sel else theme.LINE
            card.configure(bg=bg, highlightbackground=border)
            cap.configure(bg=bg)
        self._update_buttons()

    def select_all(self):
        self.selected_ids = {p.photo_id for p in self.visible_photos}
        self._refresh_selection_styles()

    def _preview_photo(self, photo):
        if self.device:
            open_photo_lightbox(self.winfo_toplevel(), self.px, self.device.root, photo, self.formats)

    def _trigger_export(self):
        if not self.selected_ids:
            return
        chosen = [p for p in self.visible_photos if p.photo_id in self.selected_ids]
        if chosen:
            self.on_export(chosen)

    def _trigger_delete(self):
        if self.selected_ids:
            self.on_delete(tuple(self.selected_ids))

    def _update_buttons(self):
        can_write = self.writable and not self.busy
        is_user_album = self.active_album_id is not None
        has_sel = bool(self.selected_ids)
        self.add_btn.configure(state="normal" if can_write else "disabled")
        self.folder_btn.configure(state="normal" if can_write else "disabled")
        self.new_album_btn.configure(state="normal" if can_write else "disabled")
        self.rename_album_btn.configure(state="normal" if can_write and is_user_album else "disabled")
        self.del_album_btn.configure(state="normal" if can_write and is_user_album else "disabled")
        self.select_all_btn.configure(state="normal" if self.visible_photos else "disabled")
        self.export_btn.configure(state="normal" if has_sel and not self.busy else "disabled")
        self.delete_btn.configure(state="normal" if can_write and has_sel else "disabled")
