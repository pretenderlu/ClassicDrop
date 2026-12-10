"""Colour themes, DPI scaling and ttk styles shared by the main window and the import preview.

The colour names below are module attributes that use() replaces. Read them as theme.NAVY at the moment of
drawing, and avoid importing them by name, so that a theme change reaches every widget.
"""

import ctypes
import re
import sys
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageColor, ImageDraw, ImageTk

FONT = "PingFang SC" if sys.platform == "darwin" else "Microsoft YaHei UI"
THEMES = {"light": "浅色", "dark": "深色"}
PALETTES = {
    "light": dict(
        NAVY="#18283e", BLUE="#225eab", MUTED="#526378", LINE="#d6dfe9", SIDE="#edf2f7", SURFACE="#ffffff",
        BAR="#f5f7fa", STRIPE="#f8fafc", HOVER="#e1ebf8", FIELD_LINE="#c3cedb", FAINT="#8b99ab", HOVER_LINE="#8fb0dc",
        NAV_HOVER="#e1e8f1", SELECTED="#dbe9fb", SELECTED_TEXT="#122e53", PRESSED="#cfdcee", ACCENT_TEXT="#ffffff",
        ACCENT_HOVER="#2f72c8", ACCENT_PRESSED="#184a88", OFF_FILL="#dfe6ef", OFF_TEXT="#576985", THUMB="#c9d2de",
        THUMB_HOVER="#a3afc0", THUMB_PRESSED="#8696aa", OK_FILL="#e2f3e8", OK_TEXT="#1c6638", WARN_FILL="#fbefd3",
        WARN_TEXT="#7d5200", FLOW="#f1f4f8", FLOW_TITLE="#18283e", FLOW_DETAIL="#526378", FLOW_MIRROR=0.42,
        FLOW_SHADE=0.16, ALERT="#d92d3a"),
    "dark": dict(
        NAVY="#e4e9f0", BLUE="#3f86e6", MUTED="#9aa7b8", LINE="#2c3543", SIDE="#151a22", SURFACE="#1c222c",
        BAR="#171c25", STRIPE="#202733", HOVER="#2a3445", FIELD_LINE="#3b4758", FAINT="#6c798b", HOVER_LINE="#5b7fb5",
        NAV_HOVER="#1e2530", SELECTED="#2b4266", SELECTED_TEXT="#ffffff", PRESSED="#33415a", ACCENT_TEXT="#ffffff",
        ACCENT_HOVER="#5797ee", ACCENT_PRESSED="#3572c8", OFF_FILL="#272e3a", OFF_TEXT="#75828f", THUMB="#3c4758",
        THUMB_HOVER="#566479", THUMB_PRESSED="#6f7e96", OK_FILL="#1c3a29", OK_TEXT="#86d8a5", WARN_FILL="#3f3219",
        WARN_TEXT="#e8c27c", FLOW="#0f131a", FLOW_TITLE="#ffffff", FLOW_DETAIL="#9aa7b8", FLOW_MIRROR=0.5,
        FLOW_SHADE=0.22, ALERT="#ff6b6b"),
}
CURRENT = "light"
ICON = None  # path of the .ico file, set by the application

# The colour names, declared so that they exist for readers and for the linter. use() fills them in.
NAVY = BLUE = MUTED = LINE = SIDE = SURFACE = BAR = STRIPE = HOVER = FIELD_LINE = FAINT = HOVER_LINE = ""
NAV_HOVER = SELECTED = SELECTED_TEXT = PRESSED = ACCENT_TEXT = ACCENT_HOVER = ACCENT_PRESSED = OFF_FILL = ""
OFF_TEXT = THUMB = THUMB_HOVER = THUMB_PRESSED = OK_FILL = OK_TEXT = WARN_FILL = WARN_TEXT = ALERT = ""
FLOW = FLOW_TITLE = FLOW_DETAIL = ""
FLOW_MIRROR = FLOW_SHADE = 0.0


def use(name):
    """Switch the colours that later drawing reads. Widgets already on screen keep theirs until rebuilt."""
    global CURRENT
    CURRENT = name if name in PALETTES else "light"
    globals().update(PALETTES[CURRENT])


use(CURRENT)

PLAYERS = {  # body top, body bottom, edge, screen, wheel, wheel edge, centre button
    "Silver": ("#f3f5f7", "#c6ccd4", "#a3acb7", "#1d2733", "#fbfcfd", "#c3cad3", "#d5dae1"),
    "White": ("#ffffff", "#e2e6ec", "#b6bfca", "#1d2733", "#eef1f5", "#c8cfd8", "#dde2e8"),
    "Black": ("#45484e", "#191b1f", "#0c0d0f", "#07080a", "#2c2e33", "#4a4d53", "#121316"),
    "Graphite": ("#5c6068", "#2d3036", "#1a1c20", "#0e1116", "#3a3d44", "#555962", "#22252a"),
    "Space Gray": ("#727780", "#42464e", "#2b2e34", "#0e1116", "#4a4e56", "#666b74", "#32353b"),
    "Slate": ("#4e5663", "#272c35", "#16191f", "#0a0d12", "#353b45", "#515968", "#20242b"),
    "U2": ("#3a3c40", "#17181b", "#090a0c", "#07080a", "#c8232c", "#7e161b", "#141518"),
}
ANODISED = {"Blue": "#4a86c8", "Green": "#78b856", "Red": "#c2313b", "Pink": "#e0679b", "Purple": "#8559b8",
            "Orange": "#ea8730", "Yellow": "#eac53a", "Gold": "#c9a857"}
SHAPES = {  # width of an 800 tall drawing, corner radius, then optional boxes of screen, wheel and centre button
    "classic": (480, 58, (52, 54, 427, 356), (84, 426, 395, 738), (186, 528, 293, 636)),
    "mini": (450, 72, (74, 62, 376, 314), (82, 414, 368, 700), (176, 508, 274, 606)),
    "nano1": (360, 44, (50, 52, 310, 276), (62, 412, 298, 648), (140, 490, 220, 570)),
    "nano3": (600, 64, (58, 58, 541, 404), (162, 460, 438, 736), (250, 548, 350, 648)),
    "nano4": (344, 60, (38, 46, 305, 410), (54, 486, 290, 722), (130, 562, 214, 646)),
    "nano6": (760, 92, (56, 56, 704, 744), None, None),
    "nano7": (416, 62, (34, 46, 382, 650), None, (166, 686, 250, 770)),
    "shuffle1": (272, 36, None, (36, 336, 236, 536), (98, 398, 174, 474)),
    "shuffle2": (720, 80, None, (130, 170, 590, 630), (275, 315, 445, 485)),
    "shuffle3": (316, 46, None, None, None),
}


def _mix(colour, other, share):
    return tuple(round(a + (b - a) * share) for a, b in zip(ImageColor.getrgb(colour), ImageColor.getrgb(other)))


def _player_colours(finish):
    if finish in PLAYERS:
        return PLAYERS[finish]
    if finish in ANODISED:
        body = ANODISED[finish]
        return (_mix(body, "white", 0.2), _mix(body, "black", 0.14), _mix(body, "black", 0.34), "#1d2733", "#fbfcfd",
                _mix(body, "white", 0.5), _mix(body, "white", 0.72))
    return None


def player_image(height, finish=None, shape="classic"):
    """An iPod drawn in the given finish. An unknown finish gives a neutral outline, as for an absent device."""
    colours = _player_colours(finish)
    top, bottom, edge, screen, wheel, wheel_edge, centre = colours or (
        BAR, SIDE, FIELD_LINE, FIELD_LINE, SURFACE, FIELD_LINE, SIDE)
    w, radius, glass, ring, button = SHAPES.get(shape, SHAPES["classic"])
    h = 800
    ramp = Image.linear_gradient("L").resize((w, h))
    body = Image.composite(Image.new("RGBA", (w, h), bottom), Image.new("RGBA", (w, h), top), ramp)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((6, 6, w - 7, h - 7), radius=radius, fill=255)
    image = Image.new("RGBA", (w, h))
    image.paste(body, mask=mask)
    pen = ImageDraw.Draw(image)
    pen.rounded_rectangle((6, 6, w - 7, h - 7), radius=radius, outline=edge, width=12)
    if glass is not None:
        pen.rounded_rectangle(glass, radius=16, fill=screen)
        if colours:
            # A soft reflection across the glass.
            left, upper, right, lower = glass
            gloss = Image.new("RGBA", (w, h))
            ImageDraw.Draw(gloss).polygon(((left, upper), (left + round((right - left) * 0.66), upper),
                                           (left + round((right - left) * 0.18), lower), (left, lower)), fill=(255, 255, 255, 22))
            image.alpha_composite(gloss)
    if ring is not None:
        pen.ellipse(ring, fill=wheel, outline=wheel_edge, width=8)
    if button is not None:
        pen.ellipse(button, fill=centre, outline=wheel_edge, width=6)
    return image.resize((round(height * w / h), height), Image.Resampling.LANCZOS)


def blank_cover(side):
    """Stand-in for a song or album without artwork."""
    image = Image.new("RGB", (side * 4, side * 4), SIDE)
    pen = ImageDraw.Draw(image)
    unit = side / 10
    pen.ellipse([round(v * unit * 4) for v in (2.6, 5.6, 5, 8)], fill=FIELD_LINE)
    pen.rectangle([round(v * unit * 4) for v in (4.4, 2.4, 5, 6.8)], fill=FIELD_LINE)
    pen.polygon([round(v * unit * 4) for v in (4.4, 2.4, 7.4, 1.6, 7.4, 3.2, 4.4, 4)], fill=FIELD_LINE)
    return image.resize((side, side), Image.Resampling.LANCZOS)


def wrap_lines(text, measure, width):
    """Break text into lines no wider than width, as measured by measure.

    Tk only breaks a line at a space, which leaves Chinese text ragged. Here a line may also end between two
    Chinese characters, but never inside a Latin word or just before closing punctuation. The later lines of
    a bullet are indented to sit under its text.
    """
    lines = []
    for paragraph in text.split("\n"):
        bullet = re.match(r"\s*· ", paragraph)
        hang = " " * round(measure(bullet[0]) / measure(" ")) if bullet else ""
        line, wrapped = "", False
        for piece in re.findall(r"(?:[!-~]+|[^\s!-~])[，。、；：！？）」』》]*|\s+", paragraph):
            if piece.isspace():
                if not (wrapped and line == hang):  # a space that fell on the break is dropped
                    line += piece
            elif line.strip() and measure(line + piece) > width:
                lines.append(line.rstrip())
                line, wrapped = hang + piece, True
            else:
                line += piece
        lines.append(line.rstrip())
    return "\n".join(lines)


def wrap_to_width(label, start):
    """Let a label's text wrap to the width the layout gives it, instead of pushing past the window edge.

    start is the wrap width until the label has been placed (pixels); keep it below the narrowest layout.
    """
    label.configure(wraplength=start)
    label.bind("<Configure>", lambda e: label.configure(wraplength=max(e.width - 4, 40)), add="+")
    return label


def measurer(widget, font):
    """A function giving the pixel width of a text in font on widget's display.

    It asks Tk directly, so no tkinter Font object is left for a background thread to collect.
    """
    return lambda text: int(widget.tk.call("font", "measure", font, "-displayof", widget, text))


def ellipsize(text, measure, width):
    """text cut to fit width as measured by measure, with an ellipsis where it was cut."""
    if width <= 0 or measure(text) <= width:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if measure(text[:middle].rstrip() + "…") <= width:
            low = middle
        else:
            high = middle - 1
    return text[:low].rstrip() + "…"


def cell_tips(tree, px, text=None, font=None):
    """Show a cell's complete text in a tip while the pointer rests on a cell that cuts it off.

    Tk's Treeview clips text at the column edge without an ellipsis. text(row, column) returns what to show,
    or "" for nothing; left out, the cell's own value is shown when it is wider than the cell.
    """
    measure = measurer(tree, font or (FONT, 10))
    state = {"cell": None, "timer": None, "tip": None}

    def cut_value(row, column):
        if column == "#0":
            return ""
        value, box = str(tree.set(row, column)), tree.bbox(row, column)
        return value if value and box and measure(value) > box[2] - px(12) else ""

    def hide(_=None):
        if state["timer"] is not None:
            try:
                tree.after_cancel(state["timer"])
            except tk.TclError:
                pass
            state["timer"] = None
        if state["tip"] is not None:
            try:
                state["tip"].destroy()
            except tk.TclError:
                pass
            state["tip"] = None

    def show(row, column, x, y):
        state["timer"] = None
        if not tree.winfo_exists() or state["cell"] != (row, column) or not tree.exists(row):
            return
        shown = (text or cut_value)(row, column)
        if not shown:
            return
        tip = state["tip"] = tk.Toplevel(tree)
        tip.wm_overrideredirect(True)
        try:
            tip.wm_attributes("-topmost", True)
        except tk.TclError:
            pass
        tip.configure(bg=FIELD_LINE)
        tk.Label(tip, text=shown, bg=BAR, fg=NAVY, font=(FONT, 9), justify="left", padx=px(7), pady=px(4),
                 wraplength=px(420)).pack(padx=1, pady=1)
        tip.update_idletasks()
        left = min(x + px(12), tip.winfo_screenwidth() - tip.winfo_reqwidth() - px(4))
        tip.wm_geometry(f"+{max(0, left)}+{y + px(18)}")

    def move(event):
        row, column = tree.identify_row(event.y), tree.identify_column(event.x)
        if (row, column) == state["cell"]:
            return
        hide()
        state["cell"] = (row, column)
        if row and column:
            state["timer"] = tree.after(450, show, row, column, event.x_root, event.y_root)

    def leave(_=None):
        hide()
        state["cell"] = None

    tree.bind("<Motion>", move, add="+")
    for sequence in ("<Leave>", "<Button-1>", "<Button-2>", "<Button-3>", "<MouseWheel>", "<KeyPress>", "<Destroy>"):
        tree.bind(sequence, leave, add="+")


def scaler(widget):
    # Tk on macOS reports 72 points per inch; Windows is designed at 96 dpi.
    zoom = widget.winfo_fpixels("1i") / (72 if sys.platform == "darwin" else 96)
    def px(*units):
        scaled = tuple(round(u * zoom) for u in units)
        return scaled[0] if len(scaled) == 1 else scaled
    return px


def title_bar(window):
    """Give a window sharp icons and a title bar that matches the theme. Older systems ignore the colour request."""
    if sys.platform != "win32":
        return
    try:
        handle = int(window.wm_frame(), 16)
        user = ctypes.windll.user32
        if ICON:
            # Tk only ever picks the 16 and 32 pixel frames and lets Windows stretch them. Load the exact sizes.
            user.LoadImageW.restype = ctypes.c_void_p
            user.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
            user.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]
            for kind, metric in ((0, 49), (1, 11)):  # small for the title bar, large for the taskbar and Alt+Tab
                size = user.GetSystemMetrics(metric)
                icon = user.LoadImageW(None, str(ICON), 1, size, size, 0x10)
                if icon:
                    user.SendMessageW(handle, 0x80, kind, icon)
        dark = ctypes.c_int(CURRENT == "dark")
        ctypes.windll.dwmapi.DwmSetWindowAttribute(handle, 20, ctypes.byref(dark), ctypes.sizeof(dark))
    except (AttributeError, OSError, ValueError, tk.TclError):
        pass


def flat_button(style, name, *, padding, fill, edge, hover, text=None, off_fill=None, off_text=None, **extra):
    off_fill = fill if off_fill is None else off_fill
    off_edge = off_fill if edge in (fill, BLUE) else LINE
    pressed = ACCENT_PRESSED if fill == BLUE else PRESSED
    style.configure(name, padding=padding, width=0, background=fill, bordercolor=edge, lightcolor=fill,
                    darkcolor=fill, foreground=text or NAVY, focuscolor=fill, **extra)
    fills = [("disabled", off_fill), ("pressed", pressed), ("active", hover)]
    style.map(name, background=fills, lightcolor=fills, darkcolor=fills, focuscolor=fills,
              bordercolor=[("disabled", off_edge), ("focus", BLUE), ("pressed", pressed if edge == fill else BLUE),
                           ("active", hover if edge == fill else HOVER_LINE if edge != BLUE else hover)],
              foreground=[("disabled", off_text or FAINT)])


def _scale_art(px, background):
    """Pictures for a slider on the given background: the rail, then the knob at rest, under the pointer and off."""
    fine, height = 4, px(16)  # drawn large and shrunk, so the round edges stay smooth
    rail = Image.new("RGB", (height * fine, height * fine), background)
    thick = px(4) * fine
    ImageDraw.Draw(rail).rounded_rectangle(
        (0, (height * fine - thick) // 2, height * fine - 1, (height * fine + thick) // 2 - 1),
        radius=thick // 2, fill=LINE)
    art = [rail]
    for fill in (BLUE, ACCENT_HOVER, THUMB):
        knob = Image.new("RGB", (height * fine, height * fine), background)
        size = px(13) * fine
        edge = (height * fine - size) // 2
        ImageDraw.Draw(knob).ellipse((edge, edge, edge + size - 1, edge + size - 1), fill=fill)
        art.append(knob)
    return [image.resize((height, height), Image.Resampling.LANCZOS) for image in art]


def _flat_scales(root, style, px):
    """Sliders as a thin rail with a round knob, in place of clam's bevelled trough and ridged handle.

    Tk draws image elements opaque, so there is one set per background a slider sits on: the default style on
    the window's own colour and Bar.Horizontal.TScale on the bars. The pictures are repainted when the theme
    changes; elements cannot be created twice.
    """
    first = not hasattr(root, "scale_pictures")
    if first:
        root.scale_pictures = {}
    for prefix, background in (("", SURFACE), ("Bar.", BAR)):
        art = _scale_art(px, background)
        if first:
            rail, knob, hover, off = root.scale_pictures[prefix] = [ImageTk.PhotoImage(a, master=root) for a in art]
            style.element_create(prefix + "Flat.Scale.trough", "image", rail, border=(px(6), 0), sticky="we")
            style.element_create(prefix + "Flat.Scale.slider", "image", knob, ("disabled", off), ("active", hover),
                                 sticky="")
        else:
            for picture, image in zip(root.scale_pictures[prefix], art):
                picture.paste(image)
        style.layout(prefix + "Horizontal.TScale", [(prefix + "Flat.Scale.trough", {"sticky": "we", "children": [
            (prefix + "Flat.Scale.slider", {"side": "left", "sticky": ""})]})])
        style.configure(prefix + "Horizontal.TScale", background=background)


def apply(root, px):
    """Configure every ttk style for the current theme. Safe to call again after use()."""
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", font=(FONT, 10), background=SURFACE, foreground=NAVY)
    flat_button(style, "TButton", padding=px(11, 5), fill=SURFACE, edge=FIELD_LINE, hover=HOVER)
    flat_button(style, "Tool.TButton", padding=px(9, 5), fill=SURFACE, edge=SURFACE, hover=HOVER)
    flat_button(style, "Picked.Tool.TButton", padding=px(9, 5), fill=SELECTED, edge=SELECTED, hover=SELECTED,
                text=SELECTED_TEXT)
    flat_button(style, "Accent.TButton", padding=px(17, 6), fill=BLUE, edge=BLUE, hover=ACCENT_HOVER,
                text=ACCENT_TEXT, off_fill=OFF_FILL, off_text=OFF_TEXT, font=(FONT, 10, "bold"))
    for field in ("TEntry", "TCombobox"):
        style.configure(field, padding=px(5, 3), fieldbackground=SURFACE, foreground=NAVY, bordercolor=FIELD_LINE,
                        lightcolor=SURFACE, darkcolor=SURFACE, insertcolor=NAVY, selectbackground=BLUE,
                        selectforeground=ACCENT_TEXT)
        style.map(field, bordercolor=[("focus", BLUE)], lightcolor=[("focus", SURFACE)],
                  fieldbackground=[("disabled", BAR)], foreground=[("disabled", FAINT)])
    style.configure("TCombobox", background=SURFACE, arrowcolor=MUTED, arrowsize=px(13))
    style.map("TCombobox", background=[("disabled", BAR), ("active", HOVER)], arrowcolor=[("disabled", FAINT)],
              fieldbackground=[("disabled", BAR), ("readonly", SURFACE)],
              selectbackground=[("readonly", SURFACE)], selectforeground=[("readonly", NAVY)])
    root.option_add("*TCombobox*Listbox.background", SURFACE)
    root.option_add("*TCombobox*Listbox.foreground", NAVY)
    root.option_add("*TCombobox*Listbox.selectBackground", SELECTED)
    root.option_add("*TCombobox*Listbox.selectForeground", SELECTED_TEXT)
    style.layout("Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
        ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
    style.configure("Vertical.TScrollbar", troughcolor=SURFACE, background=THUMB, bordercolor=SURFACE,
                    lightcolor=THUMB, darkcolor=THUMB, gripcount=0, arrowsize=px(9), relief="flat")
    thumb = [("disabled", SURFACE), ("pressed", THUMB_PRESSED), ("active", THUMB_HOVER)]
    style.map("Vertical.TScrollbar", background=thumb, lightcolor=thumb, darkcolor=thumb)
    # The same scrollbar on the sidebar's own colour.
    style.configure("Side.Vertical.TScrollbar", troughcolor=SIDE, bordercolor=SIDE)
    side_thumb = [("disabled", SIDE), ("pressed", THUMB_PRESSED), ("active", THUMB_HOVER)]
    style.map("Side.Vertical.TScrollbar", background=side_thumb, lightcolor=side_thumb, darkcolor=side_thumb)
    style.configure("Treeview", background=SURFACE, fieldbackground=SURFACE, foreground=NAVY,
                    rowheight=px(32), borderwidth=0, bordercolor=LINE, lightcolor=SURFACE, darkcolor=SURFACE)
    style.map("Treeview", background=[("selected", SELECTED)], foreground=[("selected", SELECTED_TEXT)],
              bordercolor=[("focus", FIELD_LINE)])
    # Tk fills an image element by tiling it, so a tiny image makes every repaint slow. Keep it large.
    if not hasattr(root, "heading_underline"):
        # Tk on macOS takes the image height as the heading's minimum height.
        root.heading_underline = tk.PhotoImage(master=root, width=512, height=4 if sys.platform == "darwin" else 64)
        style.element_create("Underline.heading", "image", root.heading_underline, border=(0, 0, 0, 1), sticky="nsew")
        def point(event):
            if isinstance(event.widget, ttk.Button):
                event.widget.configure(cursor="" if event.widget.instate(["disabled"]) else "hand2")
        root.bind_class("TButton", "<Enter>", point, add="+")
    height = root.heading_underline.height()
    root.heading_underline.put(SURFACE, to=(0, 0, 512, height - 1))
    root.heading_underline.put(LINE, to=(0, height - 1, 512, height))
    style.layout("Treeview.Heading", [("Underline.heading", {"sticky": "nswe"}), ("Treeheading.padding", {
        "sticky": "nswe", "children": [("Treeheading.text", {"sticky": "we"})]})])
    style.configure("Treeview.Heading", foreground=MUTED, font=(FONT, 9, "bold"), padding=px(7, 6))
    style.layout("Nav.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    style.layout("Nav.Treeview.Item", [("Treeitem.padding", {"sticky": "nswe", "children": [
        ("Treeitem.text", {"sticky": "we"})]})])
    style.configure("Nav.Treeview", background=SIDE, fieldbackground=SIDE, rowheight=px(30))
    style.configure("Nav.Treeview.Item", padding=px(9, 0))
    style.layout("Group.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
    style.layout("Group.Treeview.Item", [("Treeitem.padding", {"sticky": "nswe", "children": [
        ("Treeitem.image", {"side": "left", "sticky": ""}), ("Treeitem.text", {"sticky": "we"})]})])
    style.configure("Group.Treeview", background=SURFACE, fieldbackground=SURFACE, rowheight=px(52))
    style.configure("Group.Treeview.Item", padding=px(7, 0))
    style.configure("TProgressbar", troughcolor=LINE, background=BLUE, bordercolor=LINE, lightcolor=BLUE,
                    darkcolor=BLUE, thickness=px(6))
    style.configure("TSeparator", background=LINE, lightcolor=LINE, darkcolor=LINE, bordercolor=LINE)
    _flat_scales(root, style, px)
    return style


def hover_rows(tree, colour):
    """Tint the row under the pointer. Selected rows keep the selection colour."""
    tree.tag_configure("hover", background=colour)
    def move(event=None):
        row = tree.identify_row(event.y) if event else ""
        for item in tree.tag_has("hover"):
            if item != row:
                tree.item(item, tags=[t for t in tree.item(item, "tags") if t != "hover"])
        if row and not tree.tag_has("hover", row) and "group" not in tree.item(row, "tags"):
            tree.item(row, tags=(*tree.item(row, "tags"), "hover"))
        tree.configure(cursor="hand2" if row and "group" not in tree.item(row, "tags") else "")
    tree.bind("<Motion>", move, add="+")
    tree.bind("<Leave>", lambda _: move(), add="+")


def stripe(tree):
    tree.tag_configure("odd", background=STRIPE)
    for index, item in enumerate(tree.get_children()):
        tree.item(item, tags=("odd",) if index % 2 else ())


class Placeholder:
    """Hint text shown inside an empty, unfocused entry. The entry's own value stays empty."""

    def __init__(self, entry, variable, text, px):
        self.variable, self.focused = variable, False
        self.label = ttk.Label(entry, text=text, foreground=FAINT, background=SURFACE, cursor="xterm")
        self.inset = px(7)
        self.label.bind("<Button-1>", lambda _: entry.focus_set())
        entry.bind("<FocusIn>", lambda _: self.update(True), add="+")
        entry.bind("<FocusOut>", lambda _: self.update(False), add="+")
        watch = variable.trace_add("write", lambda *_: self.update())
        # The variable outlives the entry when the window is rebuilt for another theme.
        self.label.bind("<Destroy>", lambda _: variable.trace_remove("write", watch))
        self.update()

    def update(self, focused=None):
        if focused is not None:
            self.focused = focused
        if self.variable.get() or self.focused:
            self.label.place_forget()
        else:
            self.label.place(x=self.inset, rely=0.5, anchor="w")


def safe_photo(image, master, fallback=None):
    """Build an ImageTk.PhotoImage safely after validating dimensions so corrupt covers cannot crash Tk."""
    if image is None:
        return fallback
    try:
        w, h = image.size
        if not (1 <= w <= 4096 and 1 <= h <= 4096):
            return fallback
        if image.mode not in ("RGB", "RGBA", "L", "1"):
            image = image.convert("RGBA")
        return ImageTk.PhotoImage(image, master=master)
    except Exception:
        return fallback


def release_tk_vars(owner):
    """Unset Tk Variables synchronously on the UI thread so background-thread GC never hits _tkinter stalls."""
    seen = set()

    def _walk(obj):
        oid = id(obj)
        if oid in seen:
            return
        seen.add(oid)
        if isinstance(obj, tk.Variable):
            tk_app = getattr(obj, "_tk", None)
            if tk_app is not None:
                try:
                    if tk_app.getboolean(tk_app.call("info", "exists", obj._name)):
                        tk_app.globalunsetvar(obj._name)
                    if obj._tclCommands is not None:
                        for name in obj._tclCommands:
                            tk_app.deletecommand(name)
                        obj._tclCommands = None
                except tk.TclError:
                    pass
                obj._tk = None
        elif isinstance(obj, dict):
            for v in list(obj.values()):
                if isinstance(v, (tk.Variable, dict, list, tuple)):
                    _walk(v)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                if isinstance(v, (tk.Variable, dict, list, tuple)):
                    _walk(v)

    for v in list(getattr(owner, "__dict__", {}).values()):
        _walk(v)


def create_root_window():
    """Create a TkinterDnD root window, cleanly falling back to plain tk.Tk if tkdnd fails to load."""
    try:
        from tkinterdnd2 import TkinterDnD
        return TkinterDnD.Tk()
    except (ImportError, RuntimeError, OSError, tk.TclError) as exc:
        import diagnostics
        diagnostics.log.warning("拖拽插件 tkdnd 加载失败，已回退标准窗口模式（可正常使用添加按钮）：%s", exc)
        # Clean up any half-initialized root left behind when TkinterDnD._require() raises.
        stale = getattr(tk, "_default_root", None)
        if stale is not None:
            try:
                stale.destroy()
            except tk.TclError:
                pass
        return tk.Tk()


def enable_file_drop(widgets, callback):
    """Register file drag-and-drop on widgets when tkdnd is active; safely no-op on fallback windows."""
    try:
        from tkinterdnd2 import DND_FILES
    except ImportError:
        return False
    ok = True
    for widget in widgets:
        try:
            root = widget._root()
        except Exception:
            return False
        if not getattr(root, "TkdndVersion", None) or not hasattr(widget, "drop_target_register"):
            return False
        try:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", callback)
        except (RuntimeError, tk.TclError):
            ok = False
    return ok
