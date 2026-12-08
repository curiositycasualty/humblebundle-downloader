"""How sizes, times and names are shown, wherever they are shown"""


def _human_size(num_bytes):
    """Format a byte count the way a human would read it"""
    size = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(size) < 1024 or unit == "TiB":
            if unit == "B":
                return f"{size:.0f} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024


def plural(count, word, many=None):
    """"1 file", "3 files". `many` for a word that does not just take
    an s: plural(n, "copy", "copies")"""
    return f"{count} {word if count == 1 else many or word + 's'}"


def were(count):
    """The verb to go with plural(count, ...)"""
    return "was" if count == 1 else "were"


def _human_duration(seconds):
    """1h 02m 03s, 4m 05s or 6s"""
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {seconds:02d}s"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


def _format_clock(seconds):
    """mm:ss, or --:-- when there is nothing to go on"""
    if seconds is None or seconds < 0 or seconds != seconds:
        return "--:--"
    seconds = int(seconds)
    if seconds >= 3600:
        return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}h"
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _fit(text, width):
    """Pad or truncate to exactly `width`, keeping the tail of a name
    since that is where a file's distinguishing part usually is
    """
    if width <= 0:
        return ""
    if len(text) <= width:
        return text.ljust(width)
    if width <= 3:
        return text[:width]
    return "…" + text[-(width - 1):]
