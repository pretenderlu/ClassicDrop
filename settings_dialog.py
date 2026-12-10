"""The 设置 window: every remembered default in one place, instead of menus and the import preview.

It changes nothing itself. Each choice goes through the App's own set_* method, which checks it and saves it,
and the window then shows what the App actually holds. When it was opened from an import preview, the preview
is told as well, so that its cover preview, formats and lyrics notes follow at once.
"""

from pathlib import Path
import tkinter as tk
from tkinter import filedialog, ttk

from audio_convert import LOSSLESS_MODES
from duplicates import DUPLICATE_MODES
from lyrics import LYRICS_MODES
from native_covers import COVER_MODES
from online_covers import COVER_REGIONS
import space
import system
import theme
from video_convert import SUBTITLE_SIZES, VIDEO_FIT_MODES, available_subtitle_fonts, subtitle_font_label
import i18n
from i18n import tr, tr_all

CUSTOM_FONT = "自定义字体…"


class SettingsDialog(tk.Toplevel):
    def __init__(self, parent, app, *, import_dialog=None, on_close=None):
        super().__init__(parent)
        self.withdraw()
        self.app = app
        self.import_dialog = import_dialog
        self.on_close = on_close
        self.px = px = theme.scaler(parent)
        self.previous_grab = parent.grab_current()
        self.title(tr("设置"))
        self.configure(bg=theme.SURFACE)
        self.resizable(False, False)
        if parent.winfo_viewable():
            self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _: self.close())
        self.boxes = {}
        self.font_choices = available_subtitle_fonts()

        body = tk.Frame(self, bg=theme.SURFACE, padx=px(22), pady=px(16))
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)
        self.row = 0
        if app.busy:
            self._note(body, tr("正在进行操作，完成后才能修改设置。"), fg=theme.WARN_TEXT)

        self._section(body, tr("外观"))
        theme_row = tk.Frame(body, bg=theme.SURFACE)
        self._label(body, tr("主题"))
        theme_row.grid(row=self.row, column=1, sticky="w", pady=px(3))
        self.row += 1
        self.theme_buttons = {}
        for name, label in theme.THEMES.items():
            button = ttk.Button(theme_row, text=tr(label), command=lambda n=name: self._pick_theme(n),
                                style="Picked.Tool.TButton" if name == theme.CURRENT else "Tool.TButton")
            button.pack(side="left", padx=px(0, 4))
            self.theme_buttons[name] = button
        if import_dialog is not None:
            self._note(body, tr("关闭导入预览后可以切换主题。"), column=1)
        if import_dialog is not None or app.busy:
            for button in self.theme_buttons.values():
                button.state(["disabled"])
        if hasattr(app, "set_language"):
            # Language names stay in their own language, so each can be found whichever is shown.
            languages = {key: (tr(label) if key == "auto" else label) for key, label in i18n.LANGUAGES.items()}
            self._choice(body, "language", tr("语言"), languages, translate=False)
            if import_dialog is not None:
                self.boxes["language"][0].configure(state="disabled")

        self._section(body, tr("传输"))
        self._choice(body, "lossless_mode", tr("无损默认规格"), LOSSLESS_MODES,
                     tr("超过 24 位 / 48 kHz 的音源和 DSD 一律转换；选 CD 品质时，16 位 / 44.1 kHz 以上的无损音源也转成 CD 规格。"))
        self._choice(body, "duplicate_mode", tr("重复歌曲处理"), DUPLICATE_MODES,
                     tr("机内已有同一首歌时怎么办。选「每次询问」会在传入前列出来让你逐首决定。"))
        self._temp_row(body)

        self._section(body, tr("封面与歌词"))
        self._choice(body, "cover_mode", tr("非正方形封面"), COVER_MODES, tr("对之后传入和补齐的封面生效。"))
        self._choice(body, "cover_region", tr("在线封面地区"), COVER_REGIONS, tr("在 Apple Music 上搜封面时优先查的商店。"))
        self._choice(body, "lyrics_mode", tr("歌词处理"), LYRICS_MODES,
                     tr("配对同名 .lrc / .txt 或读取内嵌歌词后，以这种方式写入 iPod。"))

        self._section(body, tr("视频"))
        self._choice(body, "video_fit", tr("画面适配"), VIDEO_FIT_MODES, tr("新加入视频的默认画面；每部视频仍可在导入预览里单独调整。"))
        fonts = {key: label for key, label in self.font_choices}
        self._choice(body, "subtitle_font", tr("字幕字体"), {**fonts, CUSTOM_FONT: CUSTOM_FONT})
        self._choice(body, "subtitle_size", tr("字幕字号"), {key: label for key, (label, _) in SUBTITLE_SIZES.items()})

        buttons = tk.Frame(self, bg=theme.BAR, padx=px(22), pady=px(10))
        buttons.pack(fill="x")
        ttk.Button(buttons, text=tr("关闭"), command=self.close).pack(side="right")
        tk.Label(buttons, text=tr("保存在 {value}", value=self._settings_place()), bg=theme.BAR, fg=theme.FAINT,
                 font=(theme.FONT, 8)).pack(side="left")
        self.refresh()

        self.update_idletasks()
        x = max(0, parent.winfo_rootx() + (parent.winfo_width() - self.winfo_reqwidth()) // 2)
        y = max(0, parent.winfo_rooty() + (parent.winfo_height() - self.winfo_reqheight()) // 3)
        self.geometry(f"+{x}+{y}")
        self.deiconify()
        theme.title_bar(self)
        self.grab_set()
        self.focus_set()

    # Layout -------------------------------------------------------------------------------------------

    def _section(self, body, title):
        px = self.px
        tk.Label(body, text=title, bg=theme.SURFACE, fg=theme.MUTED, font=(theme.FONT, 9, "bold"),
                 anchor="w").grid(row=self.row, column=0, columnspan=2, sticky="ew",
                                   pady=px(14 if self.row else 0, 4))
        self.row += 1

    def _label(self, body, text):
        tk.Label(body, text=text, bg=theme.SURFACE, fg=theme.NAVY, font=(theme.FONT, 10), anchor="w").grid(
            row=self.row, column=0, sticky="w", padx=self.px(0, 18), pady=self.px(3))

    def _note(self, body, text, *, column=0, fg=None):
        tk.Label(body, text=text, bg=theme.SURFACE, fg=fg or theme.FAINT, font=(theme.FONT, 8), anchor="w",
                 justify="left", wraplength=self.px(320)).grid(
            row=self.row, column=column, columnspan=2 - column, sticky="w", pady=self.px(0, 4))
        self.row += 1

    def _choice(self, body, name, label, options, note=None, *, translate=True):
        if translate:
            options = tr_all(options)
        self._label(body, label)
        box = ttk.Combobox(body, state="disabled" if self.app.busy else "readonly", width=28,
                           values=list(options.values()))
        box.grid(row=self.row, column=1, sticky="ew", pady=self.px(3))
        box.bind("<<ComboboxSelected>>", lambda _, n=name: self._pick(n))
        self.row += 1
        self.boxes[name] = (box, options)
        if note:
            self._note(body, note, column=1)

    def _temp_row(self, body):
        """Where converted songs and covers wait until the batch is on the iPod."""
        px = self.px
        self.temp_label = self.temp_note = None
        if not hasattr(self.app, "temp_dir_status"):
            return
        self._label(body, tr("临时文件夹"))
        row = tk.Frame(body, bg=theme.SURFACE)
        row.grid(row=self.row, column=1, sticky="ew", pady=px(3))
        row.columnconfigure(0, weight=1)
        self.row += 1
        self.temp_label = tk.Label(row, bg=theme.SURFACE, fg=theme.NAVY, font=(theme.FONT, 9), anchor="w")
        self.temp_label.grid(row=0, column=0, sticky="ew", padx=px(0, 8))
        state = ["disabled"] if self.app.busy else []
        self.temp_change = ttk.Button(row, text=tr("更改…"), style="Tool.TButton", command=self._pick_temp)
        self.temp_change.grid(row=0, column=1)
        self.temp_reset = ttk.Button(row, text=tr("恢复默认"), style="Tool.TButton", command=lambda: self._set_temp(""))
        self.temp_reset.grid(row=0, column=2, padx=px(4, 0))
        for button in (self.temp_change, self.temp_reset):
            button.state(state)
        self.temp_note = tk.Label(body, bg=theme.SURFACE, fg=theme.FAINT, font=(theme.FONT, 8), anchor="w",
                                  justify="left", wraplength=px(320))
        self.temp_note.grid(row=self.row, column=1, sticky="w", pady=px(0, 2))
        self.row += 1
        self.temp_warn = tk.Label(body, bg=theme.SURFACE, fg=theme.WARN_TEXT, font=(theme.FONT, 8), anchor="w",
                                  justify="left", wraplength=px(320))
        self.temp_warn.grid(row=self.row, column=1, sticky="w", pady=px(0, 4))
        self.row += 1
        self.temp_error = ""

    def _show_temp(self):
        if self.temp_label is None:
            return
        folder, free, note = self.app.temp_dir_status()
        text = str(folder).replace(str(Path.home()), "~")
        measure = theme.measurer(self.temp_label, (theme.FONT, 9))
        width = self.px(230)
        shown = text
        while len(shown) > 8 and measure(shown) > width:
            # Keep the end of the path: the folder's own name tells it apart, not the drive.
            shown = "…" + shown[max(2, len(shown) // 10):].lstrip("…")
        self.temp_label.configure(text=shown)
        text = tr("转换后的歌曲和封面先暂存在这里，传完就删。一次传很多首时，按这里的剩余空间自动分批。")
        if free is not None:
            text += tr("\n所在磁盘剩余 {value}。", value=space.human(free))
        self.temp_note.configure(text=text)
        warning = "\n".join(line for line in (note, self.temp_error) if line)
        self.temp_warn.configure(text=warning)
        if warning:
            self.temp_warn.grid()
        else:
            self.temp_warn.grid_remove()
        self.temp_reset.state(["!disabled"] if self.app.temp_dir and not self.app.busy else ["disabled"])

    def _pick_temp(self):
        folder, _, _ = self.app.temp_dir_status()
        path = filedialog.askdirectory(parent=self, title=tr("选择临时文件夹"), initialdir=str(folder), mustexist=True)
        if path:
            self._set_temp(path)

    def _set_temp(self, path):
        error = self.app.set_temp_dir(path, from_dialog=True)
        self.temp_error = error or ""
        self._show_temp()

    def _settings_place(self):
        settings = getattr(self.app, "settings", None)
        if not settings:
            return tr("本次运行（不写入文件）")
        try:
            return str(Path(settings).parent).replace(str(Path.home()), "~")
        except (TypeError, ValueError):
            return str(settings)

    # Behaviour -----------------------------------------------------------------------------------------

    def current(self, name):
        return getattr(self.app, name)

    def refresh(self):
        """Show what the App holds, which is what took effect."""
        for name, (box, options) in self.boxes.items():
            value = self.current(name)
            if name == "subtitle_font":
                box.set(tr(subtitle_font_label(value)))
            else:
                box.set(options.get(value, ""))
        for name, button in self.theme_buttons.items():
            button.configure(style="Picked.Tool.TButton" if name == theme.CURRENT else "Tool.TButton")
        self._show_temp()

    def _pick(self, name):
        box, options = self.boxes[name]
        chosen = next((key for key, label in options.items() if label == box.get()), None)
        if name == "subtitle_font" and chosen == CUSTOM_FONT:
            path = filedialog.askopenfilename(parent=self, title=tr("选择字幕字体文件"),
                                              filetypes=[(tr("字体文件"), "*.ttf *.otf *.ttc")])
            chosen = str(Path(path).resolve()) if path else None
        if chosen is None:
            self.refresh()
            return
        app = self.app
        if name == "cover_region":
            app.set_cover_region(chosen)
        elif name in ("subtitle_font", "subtitle_size"):
            font = chosen if name == "subtitle_font" else app.subtitle_font
            size = chosen if name == "subtitle_size" else app.subtitle_size
            app.set_subtitle_style(font, size, from_dialog=True)
        else:
            getattr(app, "set_" + name)(chosen, from_dialog=True)
        self.refresh()
        if self.current(name) == chosen and self.import_dialog is not None and self.import_dialog.winfo_exists():
            self.import_dialog.apply_setting(name, chosen)

    def _pick_theme(self, name):
        if name == theme.CURRENT or self.import_dialog is not None or self.app.busy:
            return
        # Changing the theme rebuilds the main window and with it this one; the App opens it again afterwards.
        self.app.window.after(20, self.app.set_theme, name)

    def close(self):
        try:
            self.grab_release()
        except tk.TclError:
            pass
        if self.winfo_exists():
            self.destroy()
        if self.previous_grab is not None and self.previous_grab.winfo_exists() and system.MAC:
            self.previous_grab.grab_set()
        if self.on_close is not None:
            self.on_close()
