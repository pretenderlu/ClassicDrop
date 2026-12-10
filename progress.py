"""Status lines that carry how far along the work is, and the cancellation of long work.

Long jobs report through a plain callable that receives one line of text at a time. The window used to work
out the progress bar from that text with regular expressions, so a song called "100%" filled the bar. A
Progress is still a str, so every caller that only shows or compares the text keeps working, and the window
reads the numbers from its attributes instead.
"""

from i18n import tr


class Cancelled(Exception):
    """The user stopped the work at a point where nothing had been committed to the device."""


def check(cancelled):
    """Raise Cancelled when the cancelled callable (or None) says so."""
    if cancelled is not None and cancelled():
        raise Cancelled(tr("已取消。"))


class Progress(str):
    """text, plus how far along: step out of total (1-based) or a fraction from 0 to 1 of the work done.

    done_bytes and total_bytes, when known, let the window show a speed. committing marks the point after which
    the work can no longer be cancelled; cancellable marks where it can be again, as when the next batch of a
    send split into several begins.
    """

    step: int | None
    total: int | None
    fraction: float | None
    done_bytes: int | None
    total_bytes: int | None
    committing: bool
    cancellable: bool

    def __new__(cls, text, *, step=None, total=None, fraction=None, done_bytes=None, total_bytes=None,
                committing=False, cancellable=False):
        line = super().__new__(cls, text)
        line.step = step if total else None
        line.total = total or None
        line.fraction = None if fraction is None else max(0.0, min(1.0, float(fraction)))
        line.done_bytes = done_bytes if total_bytes else None
        line.total_bytes = total_bytes or None
        line.committing = committing
        line.cancellable = cancellable
        return line


def counted(text, step, total):
    """text for item step of total: the bar stands halfway through that item."""
    return Progress(text, step=step, total=total)


def share(text, done, total):
    """text for done out of total units, such as bytes, when the total is known."""
    return Progress(text, fraction=done / total) if total else Progress(text)


def percent(text, value):
    """text for a job that reports a percentage itself."""
    return Progress(text, fraction=value / 100)


def copied(text, step, total, done_bytes, total_bytes):
    """text for copying item step of total, done_bytes of total_bytes into the whole batch."""
    return Progress(text, step=step, total=total, done_bytes=done_bytes, total_bytes=total_bytes,
                    fraction=done_bytes / total_bytes if total_bytes else None)


def committing(text, note=None):
    """text for the step from which there is no going back. note is what the transfer panel says meanwhile
    (by default that the library is being committed)."""
    line = Progress(text, committing=True)
    line.note = note
    return line


BATCH_PREFIX = "第 {part}/{parts} 批 · "


def in_batch(line, part, parts, *, first=False):
    """line of batch part out of parts, with the batch in front; first lines make the work cancellable again."""
    text = tr(BATCH_PREFIX, part=part, parts=parts) + str(line)
    made = Progress(text, step=getattr(line, "step", None), total=getattr(line, "total", None),
                    fraction=getattr(line, "fraction", None), done_bytes=getattr(line, "done_bytes", None),
                    total_bytes=getattr(line, "total_bytes", None),
                    committing=getattr(line, "committing", False), cancellable=first)
    made.batch = (part, parts)  # the window tells the steps of one batch from the next by these
    made.inner = str(line)
    return made
