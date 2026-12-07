"""hbd --fix-garbled-names: undo what a decoding bug did to the library.

Until 0.6.0's fix, titles from Humble's site were decoded as Latin-1
instead of UTF-8, so a title with any character outside ASCII came out
garbled ("Türkiye" as "TÃrkiye") and its files went into a second,
wrongly named folder, beside the correctly named one older runs had
made, and were downloaded again.

For every bundle and product title, this works out the folder name
the bug made from it, and where that folder is on disk beside the
right one, merges it in:

- a file the right folder lacks is moved across
- a file there already, at the same size, is a copy and is removed
- a file there already at a different size is left alone and reported

then removes the folders left empty, and points cache entries that
recorded the garbled path at the right one. Garbled names are worked
out from the right ones, never the other way: the bug lost characters
that cannot be got back from what it left.
"""
import json
import logging
import os
import shutil
import unicodedata
from dataclasses import dataclass, field

from .platform_folders import FOLDERS
from .files import _clean_name
from .formatting import _human_size

logger = logging.getLogger("humblebundle_downloader.download_library")
# Every file moved or removed, in full: for the run log file
moves = logging.getLogger("humblebundle_downloader.timing.moves")

# Parts of a library that are hbd's own, and never merged or moved
_SKIP = (".part", ".part.json")


def garbled(title):
    """The folder name the bug made from a title, or None when the
    title was safe from it (nothing outside ASCII)"""
    try:
        misread = title.encode("utf-8").decode("latin-1")
    except UnicodeError:
        return None
    if misread == title:
        return None
    name = _clean_name(misread)
    return name if name and name != _clean_name(title) else None


@dataclass
class Plan:
    merges: list = field(default_factory=list)       # (garbled folder, right folder)
    moves: list = field(default_factory=list)         # (from, to, size)
    copies: list = field(default_factory=list)        # (path, size), removed
    conflicts: list = field(default_factory=list)     # (garbled file, right file)

    @property
    def freed(self):
        return sum(size for _, size in self.copies)


def _listing(folder):
    """Names in a folder, by their NFC form"""
    try:
        return {unicodedata.normalize("NFC", n): n for n in os.listdir(folder)}
    except OSError:
        return {}


def find(library_path, titles):
    """(garbled folder, right folder) pairs on disk.

    titles: (bundle title, [product titles]) as Humble gives them. A
    garbled bundle folder is merged whole; within the right bundle a
    garbled product folder is merged into its right one
    """
    pairs = []
    # With --by-platform, bundles sit one folder further down
    for root in [library_path] + [
        os.path.join(library_path, folder) for folder in FOLDERS
        if os.path.isdir(os.path.join(library_path, folder))
    ]:
        for pair in _find_in(root, titles):
            if pair not in pairs:
                pairs.append(pair)
    return pairs


def _find_in(library_path, titles):
    pairs = []
    top = _listing(library_path)
    for bundle, products in titles:
        right_bundle = _clean_name(bundle)
        bundle_dirs = []
        if right_bundle in top:
            bundle_dirs.append(os.path.join(library_path, top[right_bundle]))
        wrong_bundle = garbled(bundle)
        if wrong_bundle and wrong_bundle in top:
            source = os.path.join(library_path, top[wrong_bundle])
            target = os.path.join(library_path, top.get(right_bundle, right_bundle))
            if os.path.isdir(source) and source != target:
                pairs.append((source, target))
        for folder in bundle_dirs:
            inside = _listing(folder)
            for product in products:
                wrong, right = garbled(product), _clean_name(product)
                if wrong and wrong in inside:
                    # Merged into the right folder, or renamed to it
                    # when there is none
                    source = os.path.join(folder, inside[wrong])
                    target = os.path.join(folder, inside.get(right, right))
                    if os.path.isdir(source) and source != target and (source, target) not in pairs:
                        pairs.append((source, target))
    return pairs


def plan(pairs):
    out = Plan()
    for source, target in pairs:
        out.merges.append((source, target))
        for root, dirs, files in os.walk(source):
            dirs.sort()
            rel_root = os.path.relpath(root, source)
            for name in sorted(files):
                if name.endswith(_SKIP):
                    continue
                here = os.path.join(root, name)
                there = _existing(target, os.path.normpath(os.path.join(rel_root, name)))
                size = os.path.getsize(here)
                if there is None:
                    out.moves.append((here, os.path.join(target, rel_root, name), size))
                elif os.path.getsize(there) == size:
                    out.copies.append((here, size))
                else:
                    out.conflicts.append((here, there))
    return out


def _existing(root, rel):
    """rel under root, as spelled on disk, or None if it is not there"""
    current = root
    for part in rel.split(os.sep):
        if part in ("", "."):
            continue
        names = _listing(current)
        found = names.get(unicodedata.normalize("NFC", part))
        if found is None:
            return None
        current = os.path.join(current, found)
    return current


def apply(library_path, the_plan):
    """Carry the plan out. Returns the number of folders removed"""
    for source, target, _ in the_plan.moves:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.move(source, target)
        moves.info("Moved {0} to {1}".format(os.path.abspath(source), os.path.abspath(target)))
    for path, _ in the_plan.copies:
        os.remove(path)
        moves.info("Removed {0}, a copy of the file in the right folder".format(os.path.abspath(path)))
    removed = 0
    for source, _ in the_plan.merges:
        # Bottom up, so a folder emptied by its children goes too
        for root, _dirs, _files in os.walk(source, topdown=False):
            leftovers = [f for f in os.listdir(root) if f not in (".DS_Store",)]
            if not leftovers:
                ds = os.path.join(root, ".DS_Store")
                if os.path.exists(ds):
                    os.remove(ds)
                os.rmdir(root)
                moves.info("Removed the emptied folder {0}".format(os.path.abspath(root)))
                removed += 1
    _repoint_cache(library_path, the_plan.merges)
    return removed


def _repoint_cache(library_path, merges):
    cache_file = os.path.join(library_path, ".cache.json")
    try:
        with open(cache_file) as handle:
            cache = json.load(handle)
    except (OSError, ValueError):
        return 0
    swaps = [(os.path.relpath(s, library_path).replace(os.sep, "/") + "/",
              os.path.relpath(t, library_path).replace(os.sep, "/") + "/") for s, t in merges]
    changed = 0
    for entry in cache.values():
        path = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(path, str):
            continue
        for old, new in swaps:
            if unicodedata.normalize("NFC", path).startswith(unicodedata.normalize("NFC", old)):
                entry["path"] = new + path[len(old):]
                changed += 1
                break
    if changed:
        temp = cache_file + ".tmp"
        with open(temp, "w") as handle:
            json.dump(cache, handle, sort_keys=True, indent=4)
        os.replace(temp, cache_file)
    return changed


def report(the_plan, library_path, dry_run):
    def shown(path):
        return os.path.relpath(path, library_path)

    if not the_plan.merges:
        logger.info("No garbled folder names found: nothing to fix")
        return
    verb = "Would merge" if dry_run else "Merged"
    for source, target in the_plan.merges:
        logger.info("{verb} {wrong} into {right}".format(verb=verb, wrong=shown(source), right=shown(target)))
    logger.info(
        "{moves} file{s1} {moved}, {copies} cop{s2} {removed} ({freed}), "
        "{conflicts} left alone because they differ from the file already there".format(
            moves=len(the_plan.moves), s1="" if len(the_plan.moves) == 1 else "s",
            moved="to move" if dry_run else "moved",
            copies=len(the_plan.copies), s2="y" if len(the_plan.copies) == 1 else "ies",
            removed="to remove" if dry_run else "removed",
            freed=_human_size(the_plan.freed),
            conflicts=len(the_plan.conflicts)))
    for here, there in the_plan.conflicts:
        logger.warning("Differs, left where it is: {0} (the right folder has {1})".format(
            os.path.abspath(here), os.path.abspath(there)))
    if dry_run:
        for source, target, _ in the_plan.moves:
            logger.info("Would move {0} to {1}".format(os.path.abspath(source), os.path.abspath(target)))
        for path, _ in the_plan.copies:
            logger.info("Would remove {0}, a copy of the file in the right folder".format(os.path.abspath(path)))
        logger.info("Nothing was changed: run again without --dry-run to do it")
    else:
        logger.info("Each file moved or removed is listed in the run log")
