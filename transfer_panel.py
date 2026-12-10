"""The panel that opens at the bottom of the main window while songs go to the iPod.

While the batch runs it shows the step, the file, a bar, the speed and the time left, and a 取消 button that
works until the library is committed. Afterwards it shows what happened, with the failed files one click away,
until 完成 is pressed. It only displays; the App runs the work and decides what the buttons do.
"""

import time
import tkinter as tk
from tkinter import ttk

import theme
from i18n import tr

STATS_AFTER_S = 2.0  # no speed or time left before the step has run this long; early numbers jump about


def _clock(seconds):
    seconds = max(0, round(seconds))
    if seconds < 60:
        return tr("{value} 秒", value=max(1, seconds))
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return tr("{minutes} 分 {seconds} 秒", minutes=minutes, seconds=seconds) if minutes < 10 and seconds else tr("{minutes} 分", minutes=minutes)
    hours, minutes = divmod(minutes, 60)
    return tr("{hours} 小时 {minutes} 分", hours=hours, minutes=minutes)


def _series(line):
    """What tells one step of the work from the next: the words before the first digit, and the count.

    The batch of a send split into several ("第 2/8 批 · ") stands in front and counts as part of the step.
    """
    batch = getattr(line, "batch", None)
    text = getattr(line, "inner", None) if batch else None
    text = str(line) if text is None else text
    head = next((i for i, c in enumerate(text) if c.isdigit()), len(text))
    return batch, text[:head].strip(), getattr(line, "total", None)


class TransferPanel(tk.Frame):
    def __init__(self, parent, px, *, on_cancel, on_done, on_eject, on_failures):
        super().__init__(parent, bg=theme.BAR, highlightthickness=1, highlightbackground=theme.LINE,
                         padx=px(14), pady=px(10))
        self.px = px
        self.on_cancel, self.on_done, self.on_eject, self.on_failures = on_cancel, on_done, on_eject, on_failures
        self.state = "hidden"  # hidden, running, finished
        self.columnconfigure(0, weight=1)
        self.title = tk.Label(self, bg=theme.BAR, fg=theme.NAVY, font=(theme.FONT, 10, "bold"), anchor="w")
        self.title.grid(row=0, column=0, sticky="ew")
        self.detail = tk.Label(self, bg=theme.BAR, fg=theme.MUTED, font=(theme.FONT, 9), anchor="w", justify="left")
        self.detail.grid(row=1, column=0, sticky="ew", pady=px(3, 0))
        self.bar_row = tk.Frame(self, bg=theme.BAR)
        self.bar_row.grid(row=2, column=0, sticky="ew", pady=px(7, 0))
        self.bar_row.columnconfigure(0, weight=1)
        self.bar = ttk.Progressbar(self.bar_row, mode="indeterminate", maximum=100)
        self.bar.grid(row=0, column=0, sticky="ew")
        self.stats = tk.Label(self.bar_row, bg=theme.BAR, fg=theme.MUTED, font=(theme.FONT, 9), anchor="e")
        self.stats.grid(row=0, column=1, padx=px(12, 0))
        self.failures = tk.Label(self, bg=theme.BAR, fg=theme.BLUE, cursor="hand2", font=(theme.FONT, 9), anchor="w")
        self.failures.bind("<Button-1>", lambda _: self.on_failures())
        self.buttons = tk.Frame(self, bg=theme.BAR)
        self.buttons.grid(row=0, column=1, rowspan=3, sticky="ne", padx=px(16, 0))
        self.cancel_button = ttk.Button(self.buttons, text=tr("取消"), command=self._cancel)
        self.eject_button = ttk.Button(self.buttons, text=tr("弹出设备"), command=self.on_eject)
        self.done_button = ttk.Button(self.buttons, text=tr("完成"), style="Accent.TButton", command=self.on_done)
        self._series_key = None
        self._series_start = None
        self._series_bytes = None
        self._series_step = None
        self._cancelling = False
        self.grid_remove()

    # Running ------------------------------------------------------------------------------------------

    def start(self, title):
        self.state = "running"
        self._cancelling = False
        self._series_key = None
        self.title.configure(text=title, fg=theme.NAVY)
        self.detail.configure(text=tr("正在准备…"))
        self.stats.configure(text="")
        self.failures.grid_remove()
        self.bar_row.grid()
        self.bar.configure(mode="indeterminate", maximum=100, value=0)
        self.bar.start(18)
        for button in (self.eject_button, self.done_button):
            button.pack_forget()
        self.cancel_button.configure(text=tr("取消"), state="normal")
        self.cancel_button.pack(side="right")
        self.grid()

    @property
    def running(self):
        return self.state == "running"

    def update_line(self, line):
        """Show one status line of the running batch."""
        if not self.running:
            return
        if getattr(line, "cancellable", False) and not self._cancelling:
            self.cancel_button.configure(text=tr("取消"), state="normal")
        if getattr(line, "committing", False):
            self.cancel_button.configure(text=tr("正在提交"), state="disabled")
            self.detail.configure(text=getattr(line, "note", None) or tr("正在提交曲库，这一步不能取消。"))
            self._indeterminate()
            self.stats.configure(text="")
            return
        self.detail.configure(text=self._fit(str(line)))
        if self._cancelling:
            self.detail.configure(text=tr("正在取消，处理完当前这一项后停止…"))
        fraction, step, total = (getattr(line, name, None) for name in ("fraction", "step", "total"))
        if fraction is None and step and total:
            fraction = max(0.0, (step - 0.5) / total)
        if fraction is None:
            self._indeterminate()
            self.stats.configure(text="")
            return
        self.bar.stop()
        self.bar.configure(mode="determinate", maximum=100, value=round(fraction * 100))
        self.stats.configure(text=self._stats(line, fraction))

    def _indeterminate(self):
        if str(self.bar["mode"]) != "indeterminate":
            self.bar.configure(mode="indeterminate", maximum=100, value=0)
            self.bar.start(18)

    def _stats(self, line, fraction):
        now = time.monotonic()
        key = _series(line)
        done_bytes = getattr(line, "done_bytes", None)
        step = getattr(line, "step", None)
        if key != self._series_key:
            self._series_key, self._series_start = key, now
            self._series_bytes, self._series_step = done_bytes, step
        parts = [f"{round(fraction * 100)}%"]
        elapsed = now - self._series_start
        if elapsed < STATS_AFTER_S:
            return "  ·  ".join(parts)
        total_bytes = getattr(line, "total_bytes", None)
        left = None
        if done_bytes is not None and total_bytes and self._series_bytes is not None:
            rate = (done_bytes - self._series_bytes) / elapsed
            if rate > 0:
                parts.append(f"{rate / 2**20:.1f} MB/s")
                left = (total_bytes - done_bytes) / rate
        elif step and line.total and self._series_step is not None and step > self._series_step:
            per_item = elapsed / (step - self._series_step)
            left = per_item * (line.total - step + 0.5)
        if left is not None:
            parts.append(tr("剩余约 ") + _clock(left))
        return "  ·  ".join(parts)

    def _fit(self, text):
        width = self.detail.winfo_width() or self.px(600)
        return theme.ellipsize(text, theme.measurer(self.detail, (theme.FONT, 9)), max(self.px(200), width - 4))

    def _cancel(self):
        if not self.running or self._cancelling:
            return
        self._cancelling = True
        self.cancel_button.configure(text=tr("正在取消…"), state="disabled")
        self.detail.configure(text=tr("正在取消，处理完当前这一项后停止…"))
        self.on_cancel()

    # Finished -----------------------------------------------------------------------------------------

    def finish(self, title, summary, *, failures=0, ok=True, can_eject=True):
        """The outcome, which stays until 完成 is pressed. failures is how many files could not go in."""
        self.state = "finished"
        self.bar.stop()
        self.bar_row.grid_remove()
        self.title.configure(text=("✓ " if ok else "") + title, fg=theme.OK_TEXT if ok else theme.WARN_TEXT)
        self.detail.configure(text=summary, wraplength=max(self.px(300), self.winfo_width() - self.px(220)))
        if failures:
            self.failures.configure(text=tr("查看 {failures} 项未能传入的文件及原因", failures=failures))
            self.failures.grid(row=2, column=0, sticky="w", pady=self.px(6, 0))
        else:
            self.failures.grid_remove()
        self.cancel_button.pack_forget()
        self.done_button.pack(side="right")
        if can_eject:
            self.eject_button.pack(side="right", padx=self.px(0, 6))
        else:
            self.eject_button.pack_forget()
        self.grid()

    def set_eject_state(self, enabled):
        self.eject_button.configure(state="normal" if enabled else "disabled")

    def hide(self):
        self.state = "hidden"
        self.bar.stop()
        self.grid_remove()
