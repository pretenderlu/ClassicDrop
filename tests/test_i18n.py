"""English interface: every text has an English entry, and the English windows show no Chinese."""
import ast
import os
import re
import sys
import time
import tkinter as tk
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_classicdrop import FIXTURES, ROOT, mock_device

sys.path.insert(0, str(ROOT))
import i18n
from i18n_en import CATALOG

CJK = re.compile(r"[㐀-鿿]")
FIELD = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)[^{}]*\}")


def keys_in(path):
    """(key, line) of every tr("…") and trc("context", "…") in a module."""
    tree = ast.parse(path.read_text(encoding="utf8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            args = node.args
            if node.func.id == "tr" and args and isinstance(args[0], ast.Constant):
                yield args[0].value, node.lineno, None
            elif node.func.id == "trc" and len(args) > 1 and all(isinstance(a, ast.Constant) for a in args[:2]):
                yield args[1].value, node.lineno, args[0].value


class Catalog(unittest.TestCase):
    def test_every_text_shown_through_tr_has_an_english_entry(self):
        missing = []
        for path in sorted(ROOT.glob("*.py")):
            for key, line, context in keys_in(path):
                if key not in CATALOG and (context is None or f"{context}|{key}" not in CATALOG):
                    missing.append(f"{path.name}:{line} {key!r}")
        self.assertEqual(missing, [])

    def test_every_label_table_shown_through_tr_has_english(self):
        import importlib
        tables = {"audio_convert": ["LABELS", "LOSSLESS_MODES"],
                  "duplicates": ["DUPLICATE_MODES", "ITEM_ACTIONS", "REASON_LABELS"],
                  "import_dialog": ["MODE_NAMES", "MEDIA_KIND_NAMES", "AUDIO_TYPES", "VIDEO_TYPES", "ALL_MEDIA_TYPES"],
                  "library": ["WRITE_PHASE_TEXT"], "lyrics": ["LYRICS_MODES", "LYRICS_FILETYPES"],
                  "music_import": ["DRM_AUDIO_MESSAGE"], "native_covers": ["COVER_MODES"],
                  "device_backup": ["LAYOUTS", "CATEGORY_FOLDERS"],
                  "native_photos": ["PHOTO_FILETYPES"], "online_covers": ["COVER_REGIONS"],
                  "podcast_dialog": ["SOURCES"], "progress": ["BATCH_PREFIX"], "dialogs": ["SUPPORT_TIERS"],
                  "cover_dialog": ["WEB_SEARCHES"],
                  "theme": ["THEMES"],
                  "video_convert": ["VIDEO_KINDS", "VIDEO_MODE_LABELS", "VIDEO_FIT_MODES", "SUBTITLE_SIZES",
                                    "_WINDOWS_FONTS", "_MAC_FONTS", "_LINUX_FONTS"]}

        def strings(value):
            if isinstance(value, str):
                yield value
            elif isinstance(value, dict):
                for v in value.values():
                    yield from strings(v)
            elif isinstance(value, (list, tuple)):
                for v in value:
                    yield from strings(v)
        missing = [f"{module}.{name} {text!r}" for module, names in tables.items() for name in names
                   for text in strings(getattr(importlib.import_module(module), name))
                   if CJK.search(text) and text not in CATALOG]
        self.assertEqual(missing, [])

    def test_english_keeps_the_placeholders(self):
        for key, value in CATALOG.items():
            text = key.split("|", 1)[-1] if "|" in key and not key.startswith("|") else key
            want = set(FIELD.findall(text)) - {"noun"}  # the counter word already says it in English
            for form in (value.values() if isinstance(value, dict) else [value]):
                with self.subTest(key=key):
                    self.assertFalse(set(FIELD.findall(form)) - set(FIELD.findall(text)), form)
                    self.assertFalse(want - set(FIELD.findall(form)), form)
                    self.assertIsNone(CJK.search(form) if key not in ("简体中文",) and "清空" not in form else None)

    def test_tr_fills_in_values_and_picks_the_plural(self):
        self.addCleanup(i18n.use, "zh")
        i18n.use("en")
        self.assertEqual(i18n.tr("首", n=1), "song")
        self.assertEqual(i18n.tr("首", n=3), "songs")
        self.assertEqual(i18n.trc("noun", "播客"), "podcast episodes")
        self.assertEqual(i18n.tr("播客"), "Podcasts")
        self.assertEqual(i18n.tr("没有这句的译文 {x}", x=1), "没有这句的译文 1")  # falls back to the Chinese
        i18n.use("zh")
        self.assertEqual(i18n.tr("已传入 {n} 首", n=2), "已传入 2 首")
        self.assertEqual(i18n.tr("{不是占位符}"), "{不是占位符}")

    def test_the_system_language_decides_auto(self):
        with patch.dict(os.environ, {"CLASSICDROP_LANGUAGE": ""}), \
                patch("system.ui_language", return_value="en"):
            self.assertEqual(i18n.resolve("auto"), "en")
            self.assertEqual(i18n.resolve("zh"), "zh")


def texts(widget):
    """Every text a widget tree shows: labels, buttons, headings, combobox values."""
    found = []
    for name in ("text",):
        try:
            value = widget.cget(name)
        except (tk.TclError, ValueError):
            continue
        if value:
            found.append(str(value))
    if widget.winfo_class() == "TCombobox":
        found.extend(str(v) for v in widget.cget("values"))
        found.append(widget.get())
    if widget.winfo_class() == "Treeview":
        for column in ("#0", *widget.cget("columns")):
            found.append(str(widget.heading(column, "text")))
    for child in widget.winfo_children():
        found.extend(texts(child))
    return found


def menu_texts(menu):
    found = []
    end = menu.index("end")
    for i in range(0 if end is None else end + 1):
        if menu.type(i) in ("separator", "tearoff"):
            continue
        found.append(str(menu.entrycget(i, "label")))
        if menu.type(i) == "cascade":
            found.extend(menu_texts(menu.nametowidget(menu.entrycget(i, "menu"))))
    return found


class EnglishWindows(unittest.TestCase):
    def setUp(self):
        import app
        self.app_module = app
        self.addCleanup(i18n.use, "zh")
        i18n.use("en")
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.site = Path(temp.name).resolve()
        self.root = mock_device(self.site / "ipod").root
        self.window = app.TkinterDnD.Tk()
        self.addCleanup(self.window.destroy)
        self.window.geometry("1100x700+28000+28000")
        self.ui = app.App(self.window)
        patcher = patch.object(app, "BACKUPS", self.site / "backups")
        patcher.start()
        self.addCleanup(patcher.stop)

    def settle(self):
        end = time.monotonic() + 20
        while time.monotonic() < end:
            self.window.update()
            if not self.ui.busy:
                self.window.update()
                return
            time.sleep(0.01)
        self.fail("timed out")

    def chinese(self, shown, *, allowed=()):
        return sorted({t for t in shown if CJK.search(t) and not any(a in t for a in allowed)})

    def test_main_window_menus_and_settings_are_english(self):
        from transfer import transfer
        song = self.site / "Blue in Green.mp3"
        song.write_bytes((FIXTURES / "tone.mp3").read_bytes())
        from library import Device
        transfer(Device.open(self.root), [song], self.site / "backups")
        ui = self.ui
        ui.load(self.root)
        self.settle()
        user = ("测试 iPod",)  # the mock iPod's own name
        self.assertEqual(self.chinese(texts(self.window), allowed=user), [])
        for view in ("library", "audiobooks", "podcasts", "videos"):
            ui.view = view
            ui.render()
            self.window.update()
            self.assertEqual(self.chinese(texts(self.window), allowed=user), [], view)
        popped = []
        with patch.object(tk.Menu, "tk_popup", lambda menu, *a: popped.append(menu)):
            ui.tools_menu()
            ui.tree.selection_set(ui.tree.get_children()[:1])
            ui.action_menu(0, 0)
        for menu in popped:
            self.assertEqual(self.chinese(menu_texts(menu), allowed=user), [])
        dialog = ui.open_settings()
        self.window.update()
        self.assertEqual(self.chinese(texts(dialog)), ["简体中文"])  # the language's own name
        self.assertEqual(dialog.boxes["language"][0].get(), "System")
        dialog.close()

    def wait_for(self, condition):
        end = time.monotonic() + 20
        while time.monotonic() < end:
            self.window.update()
            if condition():
                return
            time.sleep(0.01)
        self.fail("timed out")

    def test_import_duplicate_cover_and_podcast_windows_are_english(self):
        import shutil
        import duplicates
        import online_covers
        import podcast_feed
        from cover_dialog import BatchCoverDialog, CoverSearchDialog
        from import_dialog import ImportDialog
        from library import Device
        from music_import import scan_inputs
        from podcast_dialog import PodcastFeedDialog
        from transfer import transfer
        files = []
        for src, name in ((FIXTURES / "tone.mp3", "Blue in Green.mp3"), (FIXTURES / "lossless.m4a", "So What.m4a")):
            files.append(self.site / name)
            shutil.copyfile(src, files[-1])
        songs, errors = scan_inputs(files, {}, lambda _: None, lambda: False)
        self.assertEqual(errors, [])

        dialog = ImportDialog(self.window, on_close=lambda _: None, initial=songs, known={})
        self.window.update()
        for rows in ([dialog.tree.get_children()[0]], dialog.tree.get_children()):
            dialog.tree.selection_set(rows)
            self.window.update()
            self.assertEqual(self.chinese(texts(dialog)), [], len(rows))
        dialog.destroy()

        transfer(Device.open(self.root), files, self.site / "backups")
        matches = duplicates.find_duplicates(Device.open(self.root), {s.key: s for s in songs})
        self.assertTrue(matches)
        dialog = duplicates.DuplicateResolutionDialog(self.window, matches=matches, on_close=lambda _: None)
        self.window.update()
        tags = ("连接测试", "测试歌手", "试听")  # the fixtures' own tags
        self.assertEqual(self.chinese(texts(dialog), allowed=tags), [])
        dialog.set_all("replace")
        self.assertEqual(set(dialog.current_decisions().values()), {"replace"})  # labels looked up as shown
        dialog.destroy()

        with patch.object(online_covers, "search_albums", return_value=[]), \
                patch.object(online_covers, "download_image", return_value=b""):
            dialog = CoverSearchDialog(self.window, artist="Miles Davis", album="Kind of Blue", title="So What",
                                       on_apply=lambda *_: None, missing_meta=False)
            self.wait_for(lambda: not dialog.searching)
            self.assertEqual(self.chinese(texts(dialog)), [])
            dialog.region_var.set(dialog.region_combo.cget("values")[2])
            dialog._region_selected()
            self.assertNotEqual(dialog.region, online_covers.DEFAULT_COVER_REGION)
            self.wait_for(lambda: not dialog.searching)
            dialog.cancel()
            batch = BatchCoverDialog(self.window, targets=[online_covers.AlbumTarget("k", "A", "B", "C", 1)],
                                     on_apply=lambda *_: None)
            self.wait_for(lambda: not batch.fetching)
            self.assertEqual(self.chinese(texts(batch)), [])
            batch.cancel()

        with TemporaryDirectory() as tmp, \
                patch.object(podcast_feed, "search_podcasts", return_value=[]), \
                patch.object(podcast_feed, "search_librivox", return_value=[]):
            dialog = PodcastFeedDialog(self.window, on_ready=lambda _: None, subscriptions_path=Path(tmp) / "p.json")
            self.window.update()
            self.assertEqual(self.chinese(texts(dialog)), [])
            dialog.source_var.set(dialog.source_box.cget("values")[1])
            dialog._source_changed()
            self.assertTrue(dialog._librivox_mode())
            self.window.update()
            self.assertEqual(self.chinese(texts(dialog)), [])
            timer = dialog.timer
            dialog.destroy()
            self.assertNotIn(timer, self.window.tk.call("after", "info"))
            self.assertTrue(dialog.cancelled.is_set())

    def test_switching_the_language_builds_the_window_again(self):
        ui = self.ui
        ui.load(self.root)
        self.settle()
        i18n.use("zh")
        ui.language = "zh"
        ui._rebuild()
        self.assertIn("所有歌曲", " ".join(texts(self.window)))
        ui.set_language("en", from_dialog=True)
        for _ in range(10):
            self.window.after(30)
            self.window.update()
        self.assertEqual((ui.language, i18n.current()), ("en", "en"))
        shown = " ".join(texts(self.window))
        self.assertIn("All Songs", shown)
        self.assertNotIn("所有歌曲", shown)


if __name__ == "__main__":
    unittest.main()
