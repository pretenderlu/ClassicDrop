"""Dedicated two-pane podcast subscription center: subscribe, browse shows, fetch RSS and download episodes."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from queue import Empty, Queue
from threading import Event, Thread
import tkinter as tk
from tkinter import messagebox, ttk

from PIL import ImageTk

from cover_dialog import _bind_mousewheel, _fit_toplevel
import diagnostics
from music_import import Cover, DownloadedSource, scan_inputs, thumbnail
import podcast_feed
import system
import theme
from i18n import tr

PODCAST_CACHE = system.DATA / "PodcastCache"
EPISODE_PAGE = 60
SOURCES = ("播客", "LibriVox 有声书")


def _fmt_date(ts):
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return ""


class PodcastFeedDialog(tk.Toplevel):
    """Dedicated Podcast Subscriptions & RSS Manager with left subscriptions rail and right discovery/episodes pane."""

    def __init__(self, parent, *, on_ready, allow_video=True, video_profile=None,
                 subscriptions_path=podcast_feed.SUBSCRIPTIONS_FILE,
                 synced_episodes=(), synced_books=frozenset()):
        super().__init__(parent)
        self.withdraw()
        self.title(tr("播客与有声书"))
        self.px = theme.scaler(parent)
        self.parent = parent
        self.previous_grab = parent.grab_current()
        if parent.winfo_viewable():
            self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self.on_ready = on_ready
        self.allow_video = allow_video
        self.video_profile = video_profile
        self.subscriptions_path = subscriptions_path
        self.synced_episodes = podcast_feed.PodcastSyncIndex(synced_episodes)
        # (album, title) of the audiobook chapters on the iPod; chapter titles alone repeat from book to book.
        self.synced_books = frozenset((a.casefold(), t.casefold()) for a, t in synced_books if t)

        self.subscriptions = podcast_feed.load_subscriptions(subscriptions_path)
        self.active_sub_url = None
        self.shows = []
        self.feed = None
        self.feed_cover_bytes = None
        self.episode_rows = []  # (episode, BooleanVar, disabled), for the episodes shown so far
        self.more_button = None
        self.ordered = ()  # the feed's episodes in the order shown: newest first, or reading order for a book
        self.pending_kind = None  # what a show card said the feed being loaded is
        self.photos = {}
        self.sub_photos = {}
        self.sub_cards = {}
        self.busy = False
        self.downloading = False
        self.gen = 0
        self.cancelled = Event()
        self.messages = Queue()
        self.timer = None

        self.input_var = tk.StringVar(self)
        self.source_var = tk.StringVar(self, tr(SOURCES[0]))
        self.audiobook_var = tk.BooleanVar(self, False)
        self.status_var = tk.StringVar(self, tr("在左侧点选订阅查看单集，或在上方搜索播客 / LibriVox 有声书，也可以粘贴 RSS 地址。"))
        self.count_var = tk.StringVar(self)
        self._layout()
        self.bind("<Escape>", lambda _: self.cancel())
        _fit_toplevel(self, parent, self.px(920), self.px(620), self.px(740), self.px(480))
        self.deiconify()
        self.grab_set()
        theme.title_bar(self)
        self.timer = self.after(50, self._poll)
        self._render_subscriptions()
        if self.subscriptions:
            self.select_subscription(self.subscriptions[0].feed_url)
        else:
            self.entry.focus_set()

    def _layout(self):
        px = self.px
        self.configure(background=theme.SURFACE)
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)

        # Left sidebar: persistent podcast subscriptions
        side = tk.Frame(self, bg=theme.SIDE, width=px(244))
        side.grid(row=0, column=0, rowspan=3, sticky="nsew")
        side.grid_propagate(False)
        side.columnconfigure(0, weight=1)
        side.rowconfigure(1, weight=1)

        side_head = tk.Frame(side, bg=theme.SIDE, padx=px(12), pady=px(10))
        side_head.grid(row=0, sticky="ew")
        side_head.columnconfigure(0, weight=1)
        tk.Label(side_head, text=tr("我的订阅"), bg=theme.SIDE, fg=theme.NAVY, anchor="w",
                 font=(theme.FONT, 11, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Button(side_head, text=tr("+ 发现"), style="Tool.TButton", command=self.show_discover).grid(row=0, column=1, sticky="e")

        sub_wrap = tk.Frame(side, bg=theme.SIDE)
        sub_wrap.grid(row=1, sticky="nsew", padx=px(6, 2), pady=px(0, 8))
        sub_wrap.columnconfigure(0, weight=1)
        sub_wrap.rowconfigure(0, weight=1)
        self.sub_canvas = tk.Canvas(sub_wrap, bg=theme.SIDE, bd=0, highlightthickness=0)
        sub_scroll = ttk.Scrollbar(sub_wrap, orient="vertical", command=self.sub_canvas.yview)
        self.sub_canvas.configure(yscrollcommand=sub_scroll.set)
        self.sub_canvas.grid(row=0, column=0, sticky="nsew")
        sub_scroll.grid(row=0, column=1, sticky="ns")
        self.sub_frame = tk.Frame(self.sub_canvas, bg=theme.SIDE)
        self.sub_frame.columnconfigure(0, weight=1)
        self._sub_win = self.sub_canvas.create_window((0, 0), window=self.sub_frame, anchor="nw")
        self.sub_frame.bind("<Configure>", lambda _: self.sub_canvas.configure(scrollregion=self.sub_canvas.bbox("all")))
        self.sub_canvas.bind("<Configure>", lambda e: self.sub_canvas.itemconfigure(self._sub_win, width=e.width))
        _bind_mousewheel(self.sub_canvas, self.sub_canvas)

        # Right main area: search bar + show/episodes content + footer
        main = tk.Frame(self, bg=theme.SURFACE)
        main.grid(row=0, column=1, rowspan=3, sticky="nsew")
        main.columnconfigure(0, weight=1)
        main.rowconfigure(1, weight=1)

        top = tk.Frame(main, bg=theme.BAR, padx=px(14), pady=px(10))
        top.grid(row=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        row = tk.Frame(top, bg=theme.BAR)
        row.grid(row=0, sticky="ew")
        row.columnconfigure(1, weight=1)
        self.source_box = ttk.Combobox(row, textvariable=self.source_var, values=[tr(s) for s in SOURCES], state="readonly", width=14)
        self.source_box.grid(row=0, column=0, padx=px(0, 8))
        self.source_box.bind("<<ComboboxSelected>>", lambda _: self._source_changed())
        self.entry = ttk.Entry(row, textvariable=self.input_var)
        self.entry.grid(row=0, column=1, sticky="ew", padx=px(0, 8))
        self.entry.bind("<Return>", lambda _: self.go())
        self.go_button = ttk.Button(row, text=tr("搜索 / 读取 RSS"), command=self.go)
        self.go_button.grid(row=0, column=2)
        theme.wrap_to_width(tk.Label(top, textvariable=self.status_var, bg=theme.BAR, fg=theme.MUTED, anchor="w",
                                     justify="left", font=(theme.FONT, 9)), px(400)).grid(row=1, sticky="ew", pady=px(6, 0))

        body = tk.Frame(main, bg=theme.SURFACE, padx=px(12), pady=px(8))
        body.grid(row=1, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)

        self.show_header = tk.Frame(body, bg=theme.BAR, padx=px(10), pady=px(8))
        self.show_header.grid(row=0, sticky="ew", pady=px(0, 8))
        self.show_header.columnconfigure(1, weight=1)
        self.show_header.grid_remove()
        self.show_canvas = tk.Canvas(self.show_header, width=px(52), height=px(52), bg=theme.SIDE, bd=0,
                                     highlightthickness=1, highlightbackground=theme.LINE)
        self.show_canvas.grid(row=0, column=0, rowspan=2, padx=px(0, 10))
        self.show_title_lbl = tk.Label(self.show_header, bg=theme.BAR, fg=theme.NAVY, anchor="w",
                                       font=(theme.FONT, 10, "bold"))
        self.show_title_lbl.grid(row=0, column=1, sticky="ew")
        self.show_sub_lbl = tk.Label(self.show_header, bg=theme.BAR, fg=theme.MUTED, anchor="w",
                                     font=(theme.FONT, 9))
        self.show_sub_lbl.grid(row=1, column=1, sticky="ew")
        hdr_btns = tk.Frame(self.show_header, bg=theme.BAR)
        hdr_btns.grid(row=0, column=2, padx=px(8, 0))
        # The user knows whether a show is an audiobook read in parts; downloads then arrive as audiobooks.
        # Below the buttons rather than beside them, so long show titles keep their room.
        self.audiobook_check = ttk.Checkbutton(self.show_header, text=tr("作为有声书导入（按章节顺序排列）"),
                                               variable=self.audiobook_var, command=self._toggle_audiobook)
        self.audiobook_check.grid(row=1, column=2, sticky="e", pady=px(4, 0))
        self.sub_toggle_btn = ttk.Button(hdr_btns, text=tr("订阅"), command=self.toggle_current_subscription)
        self.sub_toggle_btn.pack(side="left", padx=px(0, 5))
        self.refresh_feed_btn = ttk.Button(hdr_btns, text=tr("刷新"), command=self.refresh_current_feed)
        self.refresh_feed_btn.pack(side="left", padx=px(0, 5))
        self.recent_button = ttk.Button(hdr_btns, text=tr("选最新 5 期"), command=lambda: self._select_recent(5))
        self.recent_button.pack(side="left", padx=px(0, 5))
        ttk.Button(hdr_btns, text=tr("全不选"), command=lambda: self._select_recent(0)).pack(side="left")

        list_wrap = tk.Frame(body, bg=theme.SURFACE)
        list_wrap.grid(row=1, sticky="nsew")
        list_wrap.columnconfigure(0, weight=1)
        list_wrap.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(list_wrap, bg=theme.SURFACE, bd=0, highlightthickness=0)
        scroll = ttk.Scrollbar(list_wrap, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scroll.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.items_frame = tk.Frame(self.canvas, bg=theme.SURFACE)
        self.items_frame.columnconfigure(0, weight=1)
        self._win_id = self.canvas.create_window((0, 0), window=self.items_frame, anchor="nw")
        self.items_frame.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self._win_id, width=e.width))
        _bind_mousewheel(self.canvas, self.canvas)
        self._placeholder(self._discover_hint())

        ttk.Separator(main).grid(row=2, sticky="ew")
        foot = tk.Frame(main, bg=theme.BAR, padx=px(14), pady=px(10))
        foot.grid(row=3, sticky="ew")
        foot.columnconfigure(0, weight=1)
        tk.Label(foot, textvariable=self.count_var, bg=theme.BAR, fg=theme.MUTED, anchor="w",
                 font=(theme.FONT, 9)).grid(row=0, column=0, sticky="w")
        btns = tk.Frame(foot, bg=theme.BAR)
        btns.grid(row=0, column=1, sticky="e")
        ttk.Button(btns, text=tr("取消"), command=self.cancel).pack(side="left", padx=px(0, 6))
        self.download_button = ttk.Button(btns, text=tr("下载并导入预览"), style="Accent.TButton",
                                          command=self.download_selected, state="disabled")
        self.download_button.pack(side="left")

    def _is_subscribed(self, feed_url):
        return any(s.feed_url == feed_url for s in self.subscriptions)

    def _render_subscriptions(self):
        for child in self.sub_frame.winfo_children():
            child.destroy()
        self.sub_cards = {}
        px = self.px
        if not self.subscriptions:
            theme.wrap_to_width(tk.Label(self.sub_frame, text=tr("还没有订阅节目\n在右侧搜索或粘贴 RSS 添加"),
                                         bg=theme.SIDE, fg=theme.MUTED, justify="center", pady=px(28),
                                         font=(theme.FONT, 9)), px(160)).grid(row=0, sticky="ew")
            return
        for idx, sub in enumerate(self.subscriptions):
            active = sub.feed_url == self.active_sub_url
            bg = theme.SURFACE if active else theme.SIDE
            border = theme.BLUE if active else theme.SIDE
            card = tk.Frame(self.sub_frame, bg=bg, padx=px(8), pady=px(6),
                            highlightthickness=1, highlightbackground=border, cursor="hand2")
            card.grid(row=idx, sticky="ew", pady=px(0, 4))
            card.columnconfigure(1, weight=1)
            cv = tk.Canvas(card, width=px(36), height=px(36), bg=theme.BAR, bd=0,
                           highlightthickness=1, highlightbackground=theme.LINE, cursor="hand2")
            cv.grid(row=0, column=0, rowspan=2, padx=px(0, 8))
            cached = self.sub_photos.get(sub.feed_url)
            if cached is not None:
                cv.create_image(px(18) + 1, px(18) + 1, image=cached)
            else:
                cv.create_text(px(18) + 1, px(18) + 1, text=tr("播"), fill=theme.MUTED, font=(theme.FONT, 8))
            t_lbl = tk.Label(card, text=sub.title, bg=bg, fg=theme.NAVY, anchor="w",
                             font=(theme.FONT, 9, "bold"), cursor="hand2")
            t_lbl.grid(row=0, column=1, sticky="ew")
            who = sub.author or tr("RSS 订阅")
            a_lbl = tk.Label(card, text=tr("有声书 · {who}", who=who) if sub.is_audiobook else who, bg=bg, fg=theme.MUTED, anchor="w",
                             font=(theme.FONT, 8), cursor="hand2")
            a_lbl.grid(row=1, column=1, sticky="ew")
            for w in (card, cv, t_lbl, a_lbl):
                w.bind("<Button-1>", lambda _, u=sub.feed_url: self.select_subscription(u))
                _bind_mousewheel(self.sub_canvas, w)
            self.sub_cards[sub.feed_url] = (card, cv, t_lbl, a_lbl)
        self._load_sub_thumbs()

    def _load_sub_thumbs(self):
        missing = [s for s in self.subscriptions if s.cover_url and s.feed_url not in self.sub_photos]
        if not missing:
            return
        messages, cancelled = self.messages, self.cancelled
        side = self.px(34)

        def worker():
            def one(sub):
                if cancelled.is_set():
                    return
                data = podcast_feed.download_cover(sub.cover_url)
                if data and not cancelled.is_set():
                    messages.put(("sub_thumb", 0, sub.feed_url, thumbnail(data, side)))

            with ThreadPoolExecutor(max_workers=4) as pool:
                for sub in missing:
                    pool.submit(one, sub)

        Thread(target=worker, daemon=True).start()

    def select_subscription(self, feed_url):
        if self.downloading:
            return
        self.active_sub_url = feed_url
        self._render_subscriptions()
        self.load_feed(feed_url)

    def show_discover(self):
        if self.busy or self.downloading:
            return
        self.active_sub_url = None
        self.feed = None
        self.show_header.grid_remove()
        self.download_button.configure(state="disabled")
        self.count_var.set("")
        self._render_subscriptions()
        if self.shows:
            self._render_shows(self.shows)
        else:
            self._placeholder(self._discover_hint())
        self.entry.focus_set()

    def _librivox_mode(self):
        return self.source_var.get() == tr(SOURCES[1])

    def _discover_hint(self):
        if self._librivox_mode():
            return (tr("LibriVox 是志愿者朗读的公版书，免费、没有版权限制，以英文为主。\n"
                    "按书名开头（如「Pride」）或作者姓氏（如「Austen」）搜索，点「订阅」可收藏到左侧。"))
        return tr("搜索喜爱的播客节目（如「声东击西」「忽左忽右」「Lex Fridman」）或粘贴 RSS 地址，点击「订阅」即可常驻左侧。")

    def _source_changed(self):
        if self.busy or self.downloading:
            return
        self.shows = []
        self.show_discover()

    def _subscription(self, feed_url):
        return next((s for s in self.subscriptions if s.feed_url == feed_url), None)

    def _is_audiobook(self):
        return bool(self.audiobook_var.get())

    def _unit(self, n):
        """The counter word for n episodes or chapters ("episodes" in English)."""
        return tr("章" if self._is_audiobook() else "期", n=n)

    def _toggle_audiobook(self):
        """Mark the feed shown as an audiobook (or not): remembered for a subscription, listed in reading order."""
        if self.feed is None or self.downloading:
            return
        book = self._is_audiobook()
        if self._is_subscribed(self.feed.feed_url):
            self.subscriptions = podcast_feed.add_subscription(self.feed, self.subscriptions_path,
                                                               kind="audiobook" if book else "podcast")
            self._render_subscriptions()
        self._show_episodes()
        self.status_var.set((tr("以后从这里下载的单集会作为有声书导入，按章节顺序排列。") if book else
                             tr("以后从这里下载的单集会作为播客导入。"))
                            + (tr("在导入预览里仍可修改。") if self._is_subscribed(self.feed.feed_url) else
                               tr("订阅后会记住这个选择，在导入预览里仍可修改。")))

    def subscribe_item(self, show_or_feed):
        self.subscriptions = podcast_feed.add_subscription(show_or_feed, self.subscriptions_path)
        self._render_subscriptions()
        self._refresh_sub_button()
        if self.feed is None and self.shows:
            self._render_shows(self.shows)
        self.status_var.set(tr("已订阅「{title}」。", title=show_or_feed.title))

    def unsubscribe_url(self, feed_url, title=""):
        self.subscriptions = podcast_feed.remove_subscription(feed_url, self.subscriptions_path)
        if self.active_sub_url == feed_url:
            self.active_sub_url = None
        self._render_subscriptions()
        self._refresh_sub_button()
        if self.feed is None and self.shows:
            self._render_shows(self.shows)
        self.status_var.set(tr("已取消订阅「{value}」。", value=title or feed_url))

    def toggle_current_subscription(self):
        if self.feed is None:
            return
        if self._is_subscribed(self.feed.feed_url):
            self.unsubscribe_url(self.feed.feed_url, self.feed.title)
        else:
            self.active_sub_url = self.feed.feed_url
            self.subscribe_item(self.feed)

    def refresh_current_feed(self):
        if self.feed is not None and not self.busy and not self.downloading:
            self.load_feed(self.feed.feed_url)

    def _refresh_sub_button(self):
        if self.feed is None:
            return
        subscribed = self._is_subscribed(self.feed.feed_url)
        self.sub_toggle_btn.configure(text=tr("已订阅（点击退订）") if subscribed else tr("+ 订阅节目"))

    def _clear(self):
        for child in self.items_frame.winfo_children():
            child.destroy()
        self.episode_rows = []
        self.more_button = None
        self.photos.clear()

    def _placeholder(self, text):
        self._clear()
        theme.wrap_to_width(tk.Label(self.items_frame, text=text, bg=theme.SURFACE, fg=theme.MUTED, justify="center",
                                     padx=self.px(24), pady=self.px(44), font=(theme.FONT, 10)),
                            self.px(400)).grid(row=0, sticky="ew")

    def go(self):
        if self.busy or self.downloading:
            return
        text = self.input_var.get().strip()
        if not text:
            self.status_var.set(tr("请输入播客节目名或 RSS 地址。"))
            self.entry.focus_set()
            return
        if text.lower().startswith(("http://", "https://")):
            self.active_sub_url = text if self._is_subscribed(text) else None
            self._render_subscriptions()
            self.load_feed(text)
        else:
            self.search(text)

    def search(self, query):
        self.gen += 1
        gen = self.gen
        self.busy = True
        self.feed = None
        self.active_sub_url = None
        self._render_subscriptions()
        self.show_header.grid_remove()
        self.go_button.configure(state="disabled")
        self.download_button.configure(state="disabled")
        self.count_var.set("")
        librivox = self._librivox_mode()
        self.status_var.set(tr("正在检索{value}「{query}」…", value=tr('有声书') if librivox else tr('播客'), query=query))
        self._placeholder(tr("正在检索 LibriVox 书目…") if librivox else tr("正在检索 Apple Podcasts 目录…"))
        messages, cancelled = self.messages, self.cancelled

        def worker():
            try:
                hits = (podcast_feed.search_librivox(query, limit=20) if librivox
                        else podcast_feed.search_podcasts(query, limit=12))
                if not cancelled.is_set():
                    messages.put(("shows", gen, hits))
            except Exception as exc:
                if not cancelled.is_set():
                    messages.put(("error", gen, diagnostics.friendly_error(exc)))

        Thread(target=worker, daemon=True).start()

    def load_feed(self, url):
        self.gen += 1
        gen = self.gen
        self.busy = True
        self.go_button.configure(state="disabled")
        self.download_button.configure(state="disabled")
        self.count_var.set("")
        self.status_var.set(tr("正在读取 RSS 单集列表…"))
        self._placeholder(tr("正在读取 RSS 订阅源…"))
        messages, cancelled = self.messages, self.cancelled

        def worker():
            try:
                feed = podcast_feed.fetch_feed(url)
                cover = podcast_feed.download_cover(feed.cover_url) if feed.cover_url else None
                if not cancelled.is_set():
                    messages.put(("feed", gen, feed, cover))
            except Exception as exc:
                if not cancelled.is_set():
                    messages.put(("error", gen, diagnostics.friendly_error(exc)))

        Thread(target=worker, daemon=True).start()

    def _render_shows(self, shows):
        self.shows = list(shows)
        self._clear()
        if not shows:
            if self._librivox_mode():
                self.status_var.set(tr("LibriVox 没有找到匹配的书。它按书名开头或作者姓氏匹配，书名大多是英文。"))
                self._placeholder(tr("没有找到匹配的有声书。"))
            else:
                self.status_var.set(tr("未找到匹配的播客节目，可以直接粘贴 RSS 订阅链接。"))
                self._placeholder(tr("没有找到匹配的播客。"))
            return
        px = self.px
        if self._librivox_mode():
            self.status_var.set(tr("找到 {n} 本有声书，可直接点「订阅」收藏或「查看章节」。", n=len(shows)))
        else:
            self.status_var.set(tr("找到 {n} 个播客节目，可直接点「订阅」收藏或「查看单集」。", n=len(shows)))
        for idx, show in enumerate(shows):
            card = tk.Frame(self.items_frame, bg=theme.SURFACE, padx=px(10), pady=px(8),
                            highlightthickness=1, highlightbackground=theme.LINE, cursor="hand2")
            card.grid(row=idx, sticky="ew", pady=px(0, 6))
            card.columnconfigure(1, weight=1)
            cv = tk.Canvas(card, width=px(48), height=px(48), bg=theme.SIDE, bd=0,
                           highlightthickness=1, highlightbackground=theme.LINE, cursor="hand2")
            cv.grid(row=0, column=0, rowspan=2, padx=px(0, 10))
            cv.create_text(px(24) + 1, px(24) + 1, text="…", fill=theme.MUTED, font=(theme.FONT, 8))
            t_lbl = tk.Label(card, text=show.title, bg=theme.SURFACE, fg=theme.NAVY, anchor="w",
                             font=(theme.FONT, 10, "bold"), cursor="hand2")
            t_lbl.grid(row=0, column=1, sticky="ew")
            sub = " · ".join(p for p in (show.author, show.genre) if p) or show.feed_url
            s_lbl = tk.Label(card, text=sub, bg=theme.SURFACE, fg=theme.MUTED, anchor="w",
                             font=(theme.FONT, 9), cursor="hand2")
            s_lbl.grid(row=1, column=1, sticky="ew", pady=px(2, 0))
            actions = tk.Frame(card, bg=theme.SURFACE)
            actions.grid(row=0, column=2, rowspan=2, padx=px(8, 0))
            subscribed = self._is_subscribed(show.feed_url)
            sub_btn = ttk.Button(
                actions,
                text=tr("✓ 已订阅") if subscribed else tr("+ 订阅"),
                command=(lambda s=show: self.unsubscribe_url(s.feed_url, s.title)) if subscribed
                else (lambda s=show: self.subscribe_item(s)),
            )
            sub_btn.pack(side="left", padx=px(0, 5))
            ttk.Button(actions, text=tr("查看章节") if show.kind == "audiobook" else tr("查看单集"),
                       command=lambda s=show: self._open_show(s)).pack(side="left")
            for w in (card, cv, t_lbl, s_lbl):
                w.bind("<Button-1>", lambda _, s=show: self._open_show(s))
                _bind_mousewheel(self.canvas, w)
            self.photos[f"cv-{idx}"] = cv
        self.canvas.yview_moveto(0)
        self._load_show_thumbs(self.gen, shows)

    def _open_show(self, show):
        self.pending_kind = show.kind or None
        self.load_feed(show.feed_url)

    def _load_show_thumbs(self, gen, shows):
        messages, cancelled = self.messages, self.cancelled
        side = self.px(46)

        def worker():
            def one(idx, url):
                if cancelled.is_set() or not url:
                    return
                data = podcast_feed.download_cover(url)
                if data and not cancelled.is_set():
                    messages.put(("show_thumb", gen, idx, thumbnail(data, side)))

            with ThreadPoolExecutor(max_workers=4) as pool:
                for idx, show in enumerate(shows):
                    pool.submit(one, idx, show.cover_url)

        Thread(target=worker, daemon=True).start()

    def _episode_synced(self, ep):
        if self._is_audiobook():
            album = self.feed.title.casefold() if self.feed is not None else ""
            return bool(ep.title) and (album, ep.title.casefold()) in self.synced_books
        return self.feed is not None and self.synced_episodes.contains(self.feed, ep)

    def _render_feed(self, feed, cover_bytes):
        self.feed = feed
        self.feed_cover_bytes = cover_bytes
        sub = self._subscription(feed.feed_url)
        kind = sub.kind if sub is not None else (self.pending_kind or podcast_feed.default_kind(feed.feed_url))
        self.pending_kind = None
        self.audiobook_var.set(kind == "audiobook")
        if self._is_subscribed(feed.feed_url):
            self.active_sub_url = feed.feed_url
            self.subscriptions = podcast_feed.add_subscription(feed, self.subscriptions_path)
            self._render_subscriptions()
        self._clear()
        px = self.px
        self.show_title_lbl.configure(text=feed.title)
        self._refresh_sub_button()
        self.show_canvas.delete("all")
        if cover_bytes:
            photo = ImageTk.PhotoImage(thumbnail(cover_bytes, px(50)), master=self)
            self.photos["show_header"] = photo
            self.show_canvas.create_image(px(26) + 1, px(26) + 1, image=photo)
        else:
            self.show_canvas.create_text(px(26) + 1, px(26) + 1, text=tr("播客"), fill=theme.MUTED, font=(theme.FONT, 8))
        self.show_header.grid()

        if not feed.episodes:
            self.status_var.set(tr("该 RSS 源中没有可下载的音频或视频单集。"))
            self._placeholder(tr("未找到单集。"))
            self.show_sub_lbl.configure(text=feed.author)
            return
        self._show_episodes()

    def _show_episodes(self):
        """List the feed from the top: newest episode first, or a book's chapters in reading order."""
        feed = self.feed
        for child in self.items_frame.winfo_children():  # not _clear(): that also drops the header cover
            child.destroy()
        self.episode_rows = []
        self.more_button = None
        if self._is_audiobook():
            # Oldest first; undated chapters (LibriVox dates none) keep the feed's own order.
            self.ordered = tuple(sorted(feed.episodes, key=lambda e: e.published))
        else:
            self.ordered = feed.episodes
        self.recent_button.configure(text=tr("选接下来 5 章") if self._is_audiobook() else tr("选最新 5 期"))
        self._add_episodes()
        self.canvas.yview_moveto(0)

    def _add_episodes(self):
        """Add the next EPISODE_PAGE episodes below those shown, and the 再显示 button while more are left.

        Every episode is a few widgets, so a show with hundreds of them is shown a page at a time.
        """
        px, feed = self.px, self.feed
        if feed is None:
            return
        if self.more_button is not None:
            self.more_button.destroy()
            self.more_button = None
        first = len(self.episode_rows)
        auto_pick = first == 0  # the newest episode not yet on the iPod starts ticked
        for idx, ep in enumerate(self.ordered[first:first + EPISODE_PAGE], start=first):
            unsupported_vid = ep.is_video and not self.allow_video
            synced = self._episode_synced(ep)
            card = tk.Frame(self.items_frame, bg=theme.SURFACE, padx=px(10), pady=px(7),
                            highlightthickness=1, highlightbackground=theme.LINE)
            card.grid(row=idx, sticky="ew", pady=px(0, 5))
            card.columnconfigure(1, weight=1)
            default_check = auto_pick and not unsupported_vid and not synced
            if default_check:
                auto_pick = False
            var = tk.BooleanVar(self, value=default_check)
            chk = ttk.Checkbutton(card, variable=var, state="disabled" if unsupported_vid else "normal",
                                  command=self._update_count)
            chk.grid(row=0, column=0, rowspan=2, padx=px(0, 8))
            badges = []
            if synced:
                badges.append(tr("已传到 iPod"))
            if unsupported_vid:
                badges.append(tr("视频 · 当前机型不支持"))
            elif ep.is_video:
                badges.append(tr("视频播客"))
            suffix = f"  [{' · '.join(badges)}]" if badges else ""
            t_lbl = tk.Label(card, text=ep.title + suffix, bg=theme.SURFACE,
                             fg=theme.MUTED if (unsupported_vid or synced) else theme.NAVY, anchor="w",
                             font=(theme.FONT, 10, "bold"))
            t_lbl.grid(row=0, column=1, sticky="ew")
            meta_parts = [p for p in (_fmt_date(ep.published), ep.duration_text, ep.description[:90]) if p]
            m_lbl = tk.Label(card, text=" · ".join(meta_parts), bg=theme.SURFACE, fg=theme.MUTED, anchor="w",
                             font=(theme.FONT, 9))
            m_lbl.grid(row=1, column=1, sticky="ew", pady=px(2, 0))
            for w in (card, t_lbl, m_lbl):
                _bind_mousewheel(self.canvas, w)
            self.episode_rows.append((ep, var, unsupported_vid))
        shown, total = len(self.episode_rows), len(self.ordered)
        unit = self._unit(total)
        left = total - shown
        if left:
            later = tr("后面的") if self._is_audiobook() else tr("更早的")
            self.more_button = ttk.Button(self.items_frame, text=tr("再显示 {value} {unit}（还有 {left} {unit}{later}）", value=min(left, EPISODE_PAGE), unit=self._unit(min(left, EPISODE_PAGE)), left=left, later=later),
                                          command=self._add_episodes)
            self.more_button.grid(row=shown, pady=px(4, 10))
            _bind_mousewheel(self.canvas, self.more_button)
        self.show_sub_lbl.configure(text=" · ".join(p for p in (feed.author, tr("共 {total} {unit}", total=total, unit=unit)) if p))
        first_part = tr("前") if self._is_audiobook() else tr("最新 ")
        shown_text = tr("共 {total} {unit}", total=total, unit=unit) if not left else tr("共 {total} {unit}，显示{first_part}{shown} {unit}", total=total, unit=unit, first_part=first_part, shown=shown)
        self.status_var.set(tr("已加载「{title}」{shown_text}，勾选后点「下载并导入预览」。", title=feed.title, shown_text=shown_text))
        self._update_count()

    def _select_recent(self, count):
        picked = 0
        for ep, var, disabled in self.episode_rows:
            if disabled:
                var.set(False)
                continue
            if picked < count and not self._episode_synced(ep):
                var.set(True)
                picked += 1
            else:
                var.set(False)
        self._update_count()

    def _update_count(self):
        chosen = sum(1 for _, var, disabled in self.episode_rows if not disabled and var.get())
        self.count_var.set(tr("已勾选 {chosen} 章有声书", chosen=chosen) if self._is_audiobook() else tr("已勾选 {chosen} 期播客", chosen=chosen))
        self.download_button.configure(state="normal" if chosen and not self.downloading else "disabled")

    def download_selected(self):
        if self.downloading or self.feed is None:
            return
        selected = [ep for ep, var, disabled in self.episode_rows if not disabled and var.get()]
        if not selected:
            return
        self.downloading = True
        self.go_button.configure(state="disabled")
        self.download_button.configure(state="disabled")
        book = self._is_audiobook()
        self.status_var.set(tr("准备下载 {n} {value}…", n=len(selected), value=self._unit(len(selected))))
        feed = self.feed
        # A book's chapters are numbered by their place in the book, so the iPod plays and lists them in order.
        chapter = {id(ep): n for n, ep in enumerate(self.ordered, 1)} if book else {}
        chapters = len(self.ordered)
        show_cover_bytes = self.feed_cover_bytes
        allow_video = self.allow_video
        video_profile = self.video_profile
        messages, cancelled = self.messages, self.cancelled
        gen = self.gen

        def worker():
            downloaded = []
            errors = []
            show_cover = None
            if show_cover_bytes:
                try:
                    show_cover = Cover.from_bytes(show_cover_bytes, tr("播客封面"))
                except Exception:
                    show_cover = None
            for idx, ep in enumerate(selected, 1):
                if cancelled.is_set():
                    return
                messages.put(("dl_status", gen, tr("正在下载 {idx}/{n} · {title}…", idx=idx, n=len(selected), title=ep.title)))
                cache = None
                kept = False
                try:
                    cache = DownloadedSource(PODCAST_CACHE)
                    path = podcast_feed.download_episode(
                        ep, cache.path, index=idx, total=len(selected),
                        report=lambda text: messages.put(("dl_status", gen, text)),
                        cancelled=cancelled.is_set,
                    )
                    if path is None:
                        return
                    if id(ep) in chapter:
                        podcast_feed.set_track_number(path, chapter[id(ep)], chapters)
                    songs, scan_errs = scan_inputs(
                        [path], {}, lambda _: None, cancelled.is_set,
                        default_kind="audiobook" if book else "podcast", video_profile=video_profile,
                        allow_video=allow_video,
                    )
                    if scan_errs or not songs:
                        errors.append(tr("{title}：{value}", title=ep.title, value=scan_errs[0] if scan_errs else tr('无法读取下载的音频')))
                        continue
                    song = songs[0]
                    ep_cover = song.cover or show_cover
                    if ep_cover is None and ep.image_url and ep.image_url != feed.cover_url:
                        raw = podcast_feed.download_cover(ep.image_url)
                        if raw:
                            try:
                                ep_cover = Cover.from_bytes(raw, tr("单集封面"))
                            except Exception:
                                pass
                    kind = "video_podcast" if song.is_video else "audiobook" if book else "podcast"
                    downloaded.append(replace(
                        song,
                        title=ep.title or song.title,
                        artist=feed.author or song.artist,
                        album=feed.title or song.album,
                        cover=ep_cover,
                        media_kind=kind,
                        release_date=ep.published or song.release_date,
                        podcast_rss_url=feed.feed_url,
                        podcast_guid=ep.guid,
                        description=ep.description,
                        source_cache=cache,
                    ))
                    kept = True
                except Exception as exc:
                    errors.append(tr("{title}：{value}", title=ep.title, value=diagnostics.friendly_error(exc)))
                finally:
                    if cache is not None and not kept:
                        cache.cleanup()
            if not cancelled.is_set():
                messages.put(("dl_done", gen, downloaded, errors))

        Thread(target=worker, daemon=True).start()

    def _poll(self):
        self.timer = None
        if self.cancelled.is_set():
            return
        try:
            while True:
                msg = self.messages.get_nowait()
                kind, gen = msg[0], msg[1]
                if kind == "sub_thumb":
                    url, img = msg[2], msg[3]
                    photo = ImageTk.PhotoImage(img, master=self)
                    self.sub_photos[url] = photo
                    card = self.sub_cards.get(url)
                    if card is not None and card[1].winfo_exists():
                        cv = card[1]
                        cv.delete("all")
                        cv.create_image(self.px(18) + 1, self.px(18) + 1, image=photo)
                    continue
                if gen != self.gen:
                    continue
                if kind == "shows":
                    self.busy = False
                    self.go_button.configure(state="normal")
                    self._render_shows(msg[2])
                elif kind == "show_thumb":
                    idx, img = msg[2], msg[3]
                    cv = self.photos.get(f"cv-{idx}")
                    if cv is not None and cv.winfo_exists():
                        photo = ImageTk.PhotoImage(img, master=self)
                        self.photos[f"img-{idx}"] = photo
                        cv.delete("all")
                        cv.create_image(self.px(24) + 1, self.px(24) + 1, image=photo)
                elif kind == "feed":
                    self.busy = False
                    self.go_button.configure(state="normal")
                    self._render_feed(msg[2], msg[3])
                elif kind == "error":
                    self.busy = False
                    self.go_button.configure(state="normal")
                    self.status_var.set(tr("读取失败：{value}", value=msg[2]))
                    self._placeholder(msg[2])
                elif kind == "dl_status":
                    self.status_var.set(msg[2])
                elif kind == "dl_done":
                    downloaded, errors = msg[2], msg[3]
                    self.downloading = False
                    self.go_button.configure(state="normal")
                    if not downloaded:
                        self._update_count()
                        messagebox.showerror(tr("下载播客失败"), "\n\n".join(errors[:6]) or tr("未能下载任何单集。"), parent=self)
                        continue
                    if errors:
                        messagebox.showwarning(
                            tr("部分播客下载失败"),
                            tr("已成功下载 {n} 期，另有 {n2} 期失败：\n\n", n=len(downloaded), n2=len(errors)) + "\n".join(errors[:5]),
                            parent=self,
                        )
                    self._close()
                    self.on_ready(downloaded)
                    return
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
            self.canvas.unbind_all("<MouseWheel>")
            self.sub_canvas.unbind_all("<MouseWheel>")
        except tk.TclError:
            pass
        theme.release_tk_vars(self)
        if self.winfo_exists():
            self.destroy()
        if self.previous_grab and self.previous_grab.winfo_exists():
            self.previous_grab.grab_set()

    def cancel(self):
        self._close()
