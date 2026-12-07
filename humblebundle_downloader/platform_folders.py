"""--by-platform: a top folder per kind of thing in the library.

Humble labels each download with a platform: comics and ebooks are
"ebook", audiobooks and soundtracks "audio", videos "video", and games
and software their system ("windows", "mac", "linux", "android",
"asmjs" for those played in the browser). With --by-platform a file
goes under the folder for its platform, keeping the bundle and product
folders beneath it:

    Books/<bundle>/<product>/...
    Audio/<bundle>/<product>/...
    Video/<bundle>/<product>/...
    Software/<bundle>/<product>/...

A bundle with both books and games is split between them, item by item.
"""
import unicodedata

BY_PLATFORM = {"ebook": "Books", "audio": "Audio", "video": "Video"}
SOFTWARE = "Software"
FOLDERS = ("Books", "Audio", "Video", SOFTWARE)


def folder_for(platform):
    return BY_PLATFORM.get((platform or "").strip().lower(), SOFTWARE)


def without_platform_folder(relpath):
    """A library-relative path (forward slashes) with any platform
    folder it starts with taken off"""
    first, slash, rest = relpath.partition("/")
    return rest if slash and first in FOLDERS else relpath


def same_path(one, other):
    return unicodedata.normalize("NFC", one) == unicodedata.normalize("NFC", other)
