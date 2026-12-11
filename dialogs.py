"""Modal dialogs shared by the main window: text viewers, track tag editor and help text."""

from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

import lyrics as lyr
import theme
from i18n import tr, tr_types


def help_text(backups_dir):
    return (
        tr("适用于 Windows 与 macOS 可读取的非 iOS 纯音频 iPod 家族：iPod classic、iPod video 第 5.5 代与 iPod shuffle 第 4 代（已经过真机实际测试）、iPod video（5 代）、iPod 1–4 代、iPod mini（1/2 代）、iPod nano（1–7 代）及 iPod shuffle（1–4 代）。其余机型尚未经真机验证，首次使用请先传几首确认。\n\n拖入歌曲、CUE 整轨或整个文件夹，在「导入预览」核对歌名、歌手、专辑和封面，也可多选一起修改。支持 MP3、M4A、FLAC、WAV、APE、WV、TTA、AIFF、DSF、DFF 以及 CUE 自动分轨。超过 24 位或 48 kHz 的音源和 DSF、DFF 统一转为 24 位 / 48 kHz ALAC。点「确认传入 iPod」，或先加入待传。在「传入位置」旁点「新建播放列表」，可以把本次传入的歌曲放进新歌单。传输完成后可点左侧「弹出设备」。\n\n传歌时会用内嵌图片生成原厂播放界面的封面。以前传入的歌可点「补齐设备封面」。同时自动配对同目录同名 .lrc / .txt 歌词或读取内嵌歌词，默认精简清理时间戳后写入 iPod 原厂歌词（支持 Classic、Video、Nano 1–7 代），也可点「整理机内歌词…」批量清理老曲库时间戳并修复不显示标志。\n\n点「新建播放列表」创建歌单。打开歌单可调序、改名、移出歌曲或删除列表。\n\n修改设备名称会更新 iPod 的原厂曲库名称。清空音乐库会清理歌曲和对应音频，保留其他文件。\n\n打开索引备份可查看每次改动前的曲库（每台设备自动保留最近 30 份，也可点「清理旧曲库备份…」手动瘦身）。恢复中断操作用于传歌、照片写入或替换歌曲时意外断开。仅在设备显示只读且已知本机标识时，需要手动填写 GUID。\n\n电脑备份位置\n{backups_dir}\n\n曲库引擎采用 iOpenPod。许可证为 GPL-3.0-or-later。", backups_dir=backups_dir)
    )


def center_dialog(parent, dialog):
    dialog.update_idletasks()
    w = dialog.winfo_width()
    h = dialog.winfo_height()
    if w <= 1 or h <= 1:
        w, h = dialog.winfo_reqwidth(), dialog.winfo_reqheight()
    x = max(0, parent.winfo_rootx() + (parent.winfo_width() - w) // 2)
    y = max(0, parent.winfo_rooty() + (parent.winfo_height() - h) // 2)
    dialog.geometry(f"+{x}+{y}")


def create_text_dialog(parent, px, *, title, height, width=58, intro=None, heading=None,
                       link_text, on_link, on_close):
    """Build a modal read-only scrolled text dialog with a bottom link and button bar."""
    dialog = tk.Toplevel(parent)
    dialog.title(title)
    dialog.configure(bg=theme.SURFACE)
    dialog.resizable(False, False)
    dialog.transient(parent)
    dialog.grab_set()
    parent.after(60, theme.title_bar, dialog)
    frame = tk.Frame(dialog, bg=theme.SURFACE, padx=px(22), pady=px(20))
    frame.pack(fill="both", expand=True)
    state_label = None
    if heading is not None:
        tk.Label(frame, text=heading, bg=theme.SURFACE, fg=theme.NAVY,
                 font=(theme.FONT, 14, "bold")).pack(anchor="w")
        state_label = tk.Label(frame, bg=theme.SURFACE, font=(theme.FONT, 9))
        state_label.pack(anchor="w", pady=px(2, 0))
    if intro is not None:
        tk.Label(frame, text=intro, bg=theme.SURFACE, fg=theme.NAVY,
                 font=(theme.FONT, 10)).pack(anchor="w")
    box = tk.Frame(frame, bg=theme.LINE, padx=1, pady=1)
    box.pack(fill="both", expand=True, pady=px(12, 0))
    text_box = tk.Text(box, wrap="char", height=height, width=width, font=(theme.FONT, 10), bg=theme.BAR,
                       fg=theme.NAVY, relief="flat", highlightthickness=0, padx=px(12), pady=px(6),
                       cursor="arrow", spacing1=px(1), spacing3=px(1))
    scroll = ttk.Scrollbar(box, orient="vertical", command=text_box.yview)
    text_box.configure(yscrollcommand=scroll.set)
    text_box.pack(side="left", fill="both", expand=True)
    scroll.pack(side="right", fill="y")
    foot = tk.Frame(frame, bg=theme.SURFACE)
    foot.pack(fill="x", pady=px(14, 0))
    link = tk.Label(foot, text=link_text, bg=theme.SURFACE, fg=theme.BLUE, cursor="hand2",
                    font=(theme.FONT, 10, "underline"))
    link.pack(side="left")
    link.bind("<Button-1>", lambda _: on_link())
    buttons = tk.Frame(foot, bg=theme.SURFACE)
    buttons.pack(side="right")
    dialog.protocol("WM_DELETE_WINDOW", on_close)
    dialog.bind("<Escape>", lambda _: on_close())
    return dialog, text_box, state_label, buttons


def open_edit_track_dialog(parent, px, track, on_save, labels=("歌名", "歌手", "专辑"), number_label=None):
    """Modal editor for one iPod library track's title, artist and album.

    With number_label the track number ("3", or "3/12" with the album's track count) can be edited too, and
    on_save gets (number, total) as a fourth argument.
    """
    from music_import import parse_track_text, track_text
    dialog = tk.Toplevel(parent)
    dialog.title(tr("编辑 iPod 曲库信息"))
    dialog.configure(bg=theme.SURFACE)
    parent.after(60, theme.title_bar, dialog)
    dialog.transient(parent)
    dialog.grab_set()
    dialog.resizable(False, False)
    values = []
    for i, (label, value) in enumerate(zip(labels, (track.title, track.artist, track.album))):
        ttk.Label(dialog, text=label).grid(row=i, column=0, padx=px(15), pady=px(8))
        field = ttk.Entry(dialog, width=38)
        field.insert(0, value)
        field.grid(row=i, column=1, padx=px(0, 15), pady=px(8))
        values.append(field)
    number = hint = None
    if number_label:
        ttk.Label(dialog, text=number_label).grid(row=3, column=0, padx=px(15), pady=px(8))
        row = ttk.Frame(dialog)
        row.grid(row=3, column=1, sticky="w", padx=px(0, 15), pady=px(8))
        number = ttk.Entry(row, width=9)
        number.insert(0, track_text(track.track_number, track.metadata.total_tracks))
        number.pack(side="left")
        hint = ttk.Label(row, text=tr("如 3，或 3/12（第 3 轨，共 12 轨）"), foreground=theme.MUTED)
        hint.pack(side="left", padx=px(8, 0))

    def save(*_):
        title, artist, album = (v.get().strip() for v in values)
        if not title:
            values[0].focus_set()
            return
        found = parse_track_text(number.get()) if number is not None else None
        if number is not None and found is None:
            hint.configure(text=tr("请填数字，如 3 或 3/12"), foreground=theme.ALERT)
            number.focus_set()
            number.selection_range(0, "end")
            return
        dialog.destroy()
        on_save(title, artist, album, found) if number is not None else on_save(title, artist, album)

    ttk.Button(dialog, text=tr("保存到 iPod"), command=save).grid(row=4, column=1, sticky="e", padx=px(15), pady=px(11))
    dialog.bind("<Return>", save)
    dialog.bind("<Escape>", lambda _: dialog.destroy())
    values[0].focus_set()
    return dialog


def open_lyrics_dialog(parent, px, *, title, initial_text="", source_label="", readonly=False, on_save=None):
    """Modal lyrics viewer/editor with .lrc/.txt file import and one-click timestamp simplification."""
    dialog = tk.Toplevel(parent)
    dialog.withdraw()
    dialog.title(tr("歌词 · {title}", title=title) if title else tr("查看 / 编辑歌词"))
    dialog.configure(bg=theme.SURFACE)
    if parent.winfo_viewable():
        dialog.transient(parent)
    dialog.minsize(px(430), px(340))

    frame = tk.Frame(dialog, bg=theme.SURFACE, padx=px(16), pady=px(14))
    frame.pack(fill="both", expand=True)
    frame.columnconfigure(0, weight=1)
    frame.rowconfigure(2, weight=1)

    head = tk.Frame(frame, bg=theme.SURFACE)
    head.grid(row=0, sticky="ew")
    tk.Label(head, text=title or tr("未命名曲目"), bg=theme.SURFACE, fg=theme.NAVY,
             font=(theme.FONT, 11, "bold"), anchor="w").pack(fill="x")
    status_lbl = tk.Label(head, text="", bg=theme.SURFACE, fg=theme.MUTED,
                          font=(theme.FONT, 9), anchor="w")
    status_lbl.pack(fill="x", pady=px(2, 0))

    bar = tk.Frame(frame, bg=theme.SURFACE)
    bar.grid(row=1, sticky="ew", pady=px(8, 6))

    box_wrap = tk.Frame(frame, bg=theme.LINE, bd=1)
    box_wrap.grid(row=2, sticky="nsew")
    box_wrap.columnconfigure(0, weight=1)
    box_wrap.rowconfigure(0, weight=1)
    text_box = tk.Text(box_wrap, wrap="word", bd=0, padx=px(10), pady=px(8),
                       bg=theme.SURFACE, fg=theme.NAVY, insertbackground=theme.NAVY,
                       selectbackground=theme.SELECTED, selectforeground=theme.SELECTED_TEXT,
                       font=(theme.FONT, 10))
    scroll = ttk.Scrollbar(box_wrap, orient="vertical", command=text_box.yview)
    text_box.configure(yscrollcommand=scroll.set)
    text_box.grid(row=0, column=0, sticky="nsew")
    scroll.grid(row=0, column=1, sticky="ns")

    current_source = [source_label]
    if initial_text:
        text_box.insert("1.0", lyr.normalize_newlines(initial_text).strip("\n"))
    if readonly:
        text_box.configure(state="disabled")

    def current_text():
        return text_box.get("1.0", "end-1c")

    def refresh_status(_=None):
        val = current_text()
        src = tr("来源：{value} · ", value=current_source[0]) if current_source[0] else ""
        if not val.strip():
            status_lbl.configure(text=tr("{src}暂无歌词", src=src), fg=theme.MUTED)
            clean_btn.configure(state="disabled")
            clear_btn.configure(state="disabled")
            return
        line_count = len([ln for ln in val.splitlines() if ln.strip()])
        if lyr.has_timestamps(val):
            status_lbl.configure(
                text=tr("{src}检测到时间戳（共 {line_count} 行 · iPod 不识别时间轴，建议点「精简时间戳」）", src=src, line_count=line_count),
                fg=theme.ALERT,
            )
            clean_btn.configure(state="disabled" if readonly else "normal")
        else:
            status_lbl.configure(text=tr("{src}纯文本歌词（共 {line_count} 行，适配 iPod 显示）", src=src, line_count=line_count), fg=theme.MUTED)
            clean_btn.configure(state="disabled" if readonly else "normal")
        clear_btn.configure(state="disabled" if readonly else "normal")

    def import_file():
        chosen = filedialog.askopenfilename(parent=dialog, title=tr("选择歌词文件（.lrc / .txt）"),
                                            filetypes=tr_types(lyr.LYRICS_FILETYPES))
        if not chosen:
            return
        try:
            raw = lyr.read_lyrics_file(chosen)
        except Exception as exc:
            messagebox.showerror(tr("读取歌词失败"), str(exc), parent=dialog)
            return
        current_source[0] = Path(chosen).name
        text_box.delete("1.0", "end")
        text_box.insert("1.0", raw.strip("\n"))
        refresh_status()

    def do_clean():
        cleaned = lyr.clean_lyrics(current_text())
        text_box.delete("1.0", "end")
        text_box.insert("1.0", cleaned)
        refresh_status()

    def do_clear():
        text_box.delete("1.0", "end")
        current_source[0] = ""
        refresh_status()

    import_btn = ttk.Button(bar, text=tr("导入 .lrc / .txt…"), command=import_file,
                            state="disabled" if readonly else "normal")
    import_btn.pack(side="left", padx=px(0, 6))
    clean_btn = ttk.Button(bar, text=tr("精简清理时间戳"), command=do_clean)
    clean_btn.pack(side="left", padx=px(0, 6))
    clear_btn = ttk.Button(bar, text=tr("清空歌词"), command=do_clear)
    clear_btn.pack(side="left")

    foot = tk.Frame(frame, bg=theme.SURFACE)
    foot.grid(row=3, sticky="ew", pady=px(10, 0))

    def close():
        dialog.destroy()

    def save():
        val = lyr.normalize_newlines(current_text()).strip("\n")
        dialog.destroy()
        if on_save is not None:
            on_save(val)

    ttk.Button(foot, text=tr("关闭") if readonly else tr("取消"), command=close).pack(side="right")
    if not readonly:
        ttk.Button(foot, text=tr("保存歌词"), style="Accent.TButton", command=save).pack(side="right", padx=px(0, 6))

    text_box.bind("<KeyRelease>", refresh_status)
    dialog.bind("<Escape>", lambda _: close())
    dialog.protocol("WM_DELETE_WINDOW", close)
    dialog.bind("<Destroy>", lambda e: theme.release_tk_vars(dialog) if e.widget is dialog else None, add="+")
    refresh_status()

    w, h = min(px(560), dialog.winfo_screenwidth() - px(60)), min(px(490), dialog.winfo_screenheight() - px(90))
    dialog.geometry(f"{w}x{h}")
    center_dialog(parent, dialog)
    dialog.deiconify()
    dialog.grab_set()
    theme.title_bar(dialog)
    text_box.focus_set()
    return dialog


SUPPORT_TIERS = (
    ("中杯", "¥3"),
    ("大杯", "¥6"),
    ("超大杯", "¥12"),
)


def open_support_dialog(parent, px, *, qr_path, on_close):
    """Centered modal dialog inviting voluntary WeChat appreciation with the 3-tier QR code."""
    dialog = tk.Toplevel(parent)
    dialog.withdraw()
    dialog.title(tr("请我喝一杯"))
    dialog.configure(bg=theme.SURFACE)
    dialog.resizable(False, False)
    if parent.winfo_viewable():
        dialog.transient(parent)

    frame = tk.Frame(dialog, bg=theme.SURFACE, padx=px(24), pady=px(20))
    frame.pack(fill="both", expand=True)

    tk.Label(frame, text=tr("请作者喝一杯"), bg=theme.SURFACE, fg=theme.NAVY,
             font=(theme.FONT, 14, "bold")).pack(anchor="w")
    tk.Label(
        frame,
        text=tr("ClassicDrop 永久免费开源，无论支持与否功能完全一致。\n如果它帮你重新点亮了手里的 iPod，欢迎请我喝一杯～"),
        bg=theme.SURFACE, fg=theme.MUTED, justify="left", anchor="w",
        wraplength=px(360), font=(theme.FONT, 9),
    ).pack(fill="x", pady=px(6, 14))

    tiers = tk.Frame(frame, bg=theme.SURFACE)
    tiers.pack(fill="x", pady=px(0, 14))
    for col, (name, price) in enumerate(SUPPORT_TIERS):
        tiers.columnconfigure(col, weight=1, uniform="tier")
        border = tk.Frame(tiers, bg=theme.LINE, padx=1, pady=1)
        border.grid(row=0, column=col, sticky="ew", padx=px(0 if col == 0 else 4, 0 if col == 2 else 4))
        card = tk.Frame(border, bg=theme.BAR, padx=px(10), pady=px(8))
        card.pack(fill="both", expand=True)
        tk.Label(card, text=tr(name), bg=theme.BAR, fg=theme.MUTED, font=(theme.FONT, 9)).pack()
        tk.Label(card, text=price, bg=theme.BAR, fg=theme.NAVY,
                 font=(theme.FONT, 12, "bold")).pack(pady=px(2, 0))

    qr_wrap = tk.Frame(frame, bg=theme.LINE, padx=1, pady=1)
    qr_wrap.pack(pady=px(0, 10))
    # Always keep a pure-white quiet zone behind the QR code so dark theme never hurts scan reliability.
    qr_card = tk.Frame(qr_wrap, bg="#ffffff", padx=px(10), pady=px(10))
    qr_card.pack()
    dialog._qr_photo = None
    qr_side = px(208)
    qr_file = Path(qr_path) if qr_path else None
    if qr_file is not None and qr_file.is_file():
        try:
            with Image.open(qr_file) as raw:
                resized = raw.convert("RGB").resize((qr_side, qr_side), Image.Resampling.LANCZOS)
            photo = ImageTk.PhotoImage(resized, master=dialog)
            dialog._qr_photo = photo
            tk.Label(qr_card, image=photo, bg="#ffffff", bd=0).pack()
        except OSError:
            dialog._qr_photo = None
    if dialog._qr_photo is None:
        tk.Label(qr_card, text=tr("未找到收款码图片资源"), bg="#ffffff", fg="#526378",
                 width=22, height=10, font=(theme.FONT, 9)).pack()

    hint_row = tk.Frame(frame, bg=theme.SURFACE)
    hint_row.pack(pady=px(0, 14))
    tk.Label(hint_row, text="●", bg=theme.SURFACE, fg="#07C160", font=(theme.FONT, 8)).pack(side="left", padx=px(0, 4))
    tk.Label(hint_row, text=tr("微信「扫一扫」，扫码后可直接选择中杯 / 大杯 / 超大杯"),
             bg=theme.SURFACE, fg=theme.MUTED, font=(theme.FONT, 9)).pack(side="left")

    foot = tk.Frame(frame, bg=theme.SURFACE)
    foot.pack(fill="x")
    tk.Label(foot, text=tr("感谢每一位热爱 iPod 的朋友"), bg=theme.SURFACE, fg=theme.FAINT,
             font=(theme.FONT, 9)).pack(side="left")
    ttk.Button(foot, text=tr("关闭"), command=on_close).pack(side="right")

    def _cleanup(event):
        if event.widget is dialog:
            dialog._qr_photo = None
            theme.release_tk_vars(dialog)

    dialog.bind("<Escape>", lambda _: on_close())
    dialog.protocol("WM_DELETE_WINDOW", on_close)
    dialog.bind("<Destroy>", _cleanup, add="+")
    center_dialog(parent, dialog)
    dialog.deiconify()
    dialog.grab_set()
    theme.title_bar(dialog)
    return dialog
