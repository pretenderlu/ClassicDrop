"""The interface language. Chinese text in the code is the key; English comes from i18n_en.CATALOG.

    tr("已传入 {n} 首", n=added)

returns the text in the current language with the values filled in. With no values the text is returned as
it is, so braces in it need no escaping. An English entry may be {"one": ..., "other": ...}: the form is
picked by n (or the only whole-number value), for "1 song" against "2 songs".

Text fixed when a module is imported (tables of labels, defaults) stays Chinese in the code and is passed
through tr() where it is shown, so switching the language only needs the windows built again.
Log lines stay Chinese: they are read by the developer, not shown in the interface.
"""

import os

LANGUAGES = {"auto": "跟随系统", "zh": "简体中文", "en": "English"}
DEFAULT_LANGUAGE = "auto"

_current = "zh"
_catalog = None


def resolve(choice):
    """"zh" or "en" for a setting from LANGUAGES ("auto" asks the system)."""
    if choice in ("zh", "en"):
        return choice
    forced = os.environ.get("CLASSICDROP_LANGUAGE", "")
    if forced in ("zh", "en"):
        return forced
    try:
        import system  # here, not at the top: system shows its own messages through tr()
        return system.ui_language()
    except Exception:
        return "zh"


def use(choice):
    """Switch to a LANGUAGES setting and return the language now in effect."""
    global _current, _catalog
    _current = resolve(choice)
    if _current == "en" and _catalog is None:
        from i18n_en import CATALOG
        _catalog = CATALOG
    return _current


def current():
    return _current


def english():
    return _current == "en"


def _count(values):
    if "n" in values:
        return values["n"]
    numbers = [v for v in values.values() if isinstance(v, int) and not isinstance(v, bool)]
    return numbers[0] if len(numbers) == 1 else None


def tr(text, /, **values):
    if _current == "en":
        found = _catalog.get(text, text)
        if isinstance(found, dict):
            found = found["one"] if _count(values) == 1 else found["other"]
        text = found
    return text.format(**values) if values else text


def trc(context, text, /, **values):
    """tr() for a text that reads differently in English depending on where it is used.

    The English entry is looked up as "context|text" first, then as text: trc("noun", "播客", n=3) can be
    "podcast episodes" while tr("播客") stays the title "Podcasts".
    """
    if _current == "en":
        found = _catalog.get(f"{context}|{text}")
        if found is not None:
            if isinstance(found, dict):
                found = found["one"] if _count(values) == 1 else found["other"]
            return found.format(**values) if values else found
    return tr(text, **values)


def tr_all(mapping):
    """The same mapping with its values (labels) in the current language."""
    return {key: tr(value) for key, value in mapping.items()}


def tr_types(filetypes):
    """A file dialog's [(label, patterns)] with the labels in the current language."""
    return [(tr(label), patterns) for label, patterns in filetypes]
