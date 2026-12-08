"""Where files are in the library, and moving them where they belong.

--by-platform puts each file under a folder for its platform (see
platform_folders.py); turning it on or off changes where a run expects
every file to be. Rather than download what is already there, the walk
asks this mixin to move each file it meets into place (_relocate),
then the rest of each item's folder after it (_sweep_product), and to
remove the folders that leaves empty. --reorganize does only that, and
says what it could not place (_report_left_behind).

Only the platform folder at the top of a path is ever changed, never a
bundle's or item's name, and nothing is overwritten.
"""
import logging
import os
import unicodedata

from .files import _clean_name, _on_disk, _remove_quietly
from .formatting import plural, were
from .logs import to_log_file
from .platform_folders import FOLDERS, folder_for, same_path, without_platform_folder

logger = logging.getLogger("humblebundle_downloader.download_library")
# Each file moved or removed, in full
moves = to_log_file("moves")
timing = to_log_file("timing")


def _nfc(name):
    return unicodedata.normalize("NFC", name)


class LayoutPlan:
    """Where each file of one bundle goes, worked out from all its items
    at once.

    A file goes under the folder for its platform (with --by-platform),
    but Humble can list one file under several platforms, and two items
    of a bundle can have the same name, so share a folder (FTL the game
    and FTL's soundtrack). Placing item by item, each would pull the
    shared files its own way, and every run would move them back and
    forth. Here each file has one home: the first of Books, Audio,
    Video, Software among the platforms listing it.

    root_for: the root a listed file goes under
    targets: per item name, each root its files go under, with the
        extensions of the files going there (for _sweep_target)
    listed: per item name, the names of the files listed for it
    titles: the item names, in order
    """

    def __init__(self, library_path, by_platform, products):
        self.library_path = library_path
        self.by_platform = by_platform
        self.homes = {}
        self.targets = {}
        self.listed = {}
        self.titles = []
        for product in products:
            title = _clean_name(product.title)
            if title not in self.titles:
                self.titles.append(title)
            for download in product.downloads:
                folder = folder_for(download.platform)
                for entry in download.files:
                    name = getattr(entry, "filename", None)
                    if not name:
                        continue
                    key = (title, _nfc(name))
                    known = self.homes.get(key)
                    if known is None or FOLDERS.index(folder) < FOLDERS.index(known):
                        self.homes[key] = folder
        for (title, name), folder in self.homes.items():
            self.listed.setdefault(title, set()).add(name)
            exts = self.targets.setdefault(title, {}).setdefault(self._root(folder), set())
            if "." in name:
                exts.add(name.rsplit(".", 1)[-1].lower())

    def _root(self, folder):
        return os.path.join(self.library_path, folder) if self.by_platform else self.library_path

    def home_root(self, title, name):
        return self._root(self.homes[(title, _nfc(name))])

    def root_for(self, title, entry, platform):
        name = getattr(entry, "filename", None)
        folder = self.homes.get((title, _nfc(name))) if name else None
        return self._root(folder or folder_for(platform))


class LayoutMixin:
    """Moving files into the layout this run uses. Mixed into
    DownloadLibrary, whose state (library_path, by_platform, dry_run,
    the cache) it reads"""

    def _relocate(self, cache_file_key, cache_file_info, local_file):
        """Move a file into where this run puts it, when it is in the
        library under the other layout: inside a platform folder when
        --by-platform is off, or outside one when it is on. Its partial
        download, if that is what there is, moves too. Nothing else
        about a path is changed, so a bundle Humble has renamed is not
        moved by this.

        Returns whether something was (or, in a dry run, would be) moved
        """
        rel = self._library_relpath(local_file)
        recorded = cache_file_info.get("path")
        if recorded and same_path(recorded, rel) and not self.reorganize:
            # Where the cache says it is already: no disk access needed.
            # --reorganize looks anyway: files moved by hand, or by an
            # older hbd, are not where the cache says
            return False
        if os.path.lexists(local_file) or os.path.lexists(local_file + ".part"):
            return False
        rest = without_platform_folder(rel)
        candidates = []
        if recorded and same_path(without_platform_folder(recorded), rest):
            candidates.append(recorded)
        candidates.append(rest)
        candidates += [folder + "/" + rest for folder in self._platform_folders_present()]
        for candidate in candidates:
            if same_path(candidate, rel):
                continue
            old = _on_disk(self.library_path, os.path.join(self.library_path, *candidate.split("/")))
            pending = [(old, local_file)] if os.path.isfile(old) else []
            if not pending and os.path.isfile(old + ".part"):
                pending = [(old + ".part", local_file + ".part")]
                if os.path.isfile(old + ".part.json"):
                    pending.append((old + ".part.json", local_file + ".part.json"))
            if not pending:
                continue
            if self.dry_run:
                logger.info(f"Would move {os.path.abspath(old)} to {os.path.abspath(local_file)}")
                # So the sweep of its product does not count it again
                with self._claim_lock:
                    self._would_move.update(source for source, _ in pending)
            else:
                os.makedirs(os.path.dirname(local_file), exist_ok=True)
                moves_made = pending
                for source, target in moves_made:
                    os.replace(source, target)
                for source, target in moves_made:
                    moves.info(f"Moved {os.path.abspath(source)} to {os.path.abspath(target)}")
                if cache_file_info:
                    cache_file_info["path"] = rel
                    self._update_cache_data(cache_file_key, cache_file_info)
                self._prune_empty(os.path.dirname(old))
            with self._claim_lock:
                self.relocated_count += 1
            return True
        return False

    def _plan_layout(self, products):
        """Where every file of a bundle goes, settled before any is
        placed (see LayoutPlan)"""
        return LayoutPlan(self.library_path, self.by_platform, products)

    def _sweep_product(self, bundle_title, product_title, plan):
        """Move what is left of an item's folder in the other layout to
        where its files went: older versions --update kept, formats
        --prefer-format passed over, anything else in it. An item split
        between platform folders (a book with its audiobook) has each
        leftover go where files of its extension went, and one that
        matches none of them stays. A file the bundle lists (a format
        not chosen this run, say) goes to its home in the plan, the same
        place _relocate would put it. Nothing is overwritten
        """
        targets = plan.targets.get(product_title)
        if not targets or not (self.by_platform or self._platform_folders_present()):
            return
        listed = plan.listed.get(product_title, set())
        rest = os.path.join(bundle_title, product_title)
        roots = [self.library_path] + [
            os.path.join(self.library_path, folder) for folder in self._platform_folders_present()]
        for root in roots:
            if root in targets:
                continue
            old = _on_disk(self.library_path, os.path.join(root, rest))
            if not os.path.isdir(old):
                continue
            moved = 0
            for here, _dirs, names in os.walk(old):
                for name in names:
                    if name == ".DS_Store":
                        continue
                    source = os.path.join(here, name)
                    if source in self._would_move:
                        continue
                    if _nfc(name) in listed and here == old:
                        target_root = plan.home_root(product_title, name)
                    else:
                        target_root = self._sweep_target(targets, name)
                    if target_root is None:
                        continue
                    target = os.path.join(
                        _on_disk(self.library_path, os.path.join(target_root, rest)),
                        os.path.relpath(source, old))
                    if os.path.lexists(target):
                        continue
                    moved += 1
                    if self.dry_run:
                        logger.info(f"Would move {os.path.abspath(source)} to {os.path.abspath(target)}")
                        continue
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    os.replace(source, target)
                    moves.info(f"Moved {os.path.abspath(source)} to {os.path.abspath(target)}")
            if moved:
                with self._claim_lock:
                    self.relocated_count += moved
                if not self.dry_run:
                    for here, _dirs, _names in sorted(os.walk(old), key=lambda w: -len(w[0])):
                        self._prune_empty(here)

    @staticmethod
    def _sweep_target(targets, name):
        if len(targets) == 1:
            return next(iter(targets))
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        matching = [root for root, exts in targets.items() if ext in exts]
        return matching[0] if len(matching) == 1 else None

    def _platform_folders_present(self):
        """Platform folders at the top of the library, looked up once"""
        if self._platform_folders is None:
            self._platform_folders = [
                folder for folder in FOLDERS
                if os.path.isdir(os.path.join(self.library_path, folder))
            ]
        return self._platform_folders

    def _prune_empty(self, folder):
        """Remove folders a move left empty, up to the library's top"""
        top = os.path.abspath(self.library_path)
        folder = os.path.abspath(folder)
        while folder != top and folder.startswith(top + os.sep):
            try:
                names = os.listdir(folder)
            except OSError:
                return
            if any(name != ".DS_Store" for name in names):
                return
            _remove_quietly(os.path.join(folder, ".DS_Store"))
            try:
                os.rmdir(folder)
            except OSError:
                return
            moves.info(f"Removed the emptied folder {folder}")
            folder = os.path.dirname(folder)

    def _report_left_behind(self):
        """After --reorganize: what is still in the other layout, which
        is what Humble does not list under the same bundle and item names
        any more. Counted per top folder, each listed in the run log"""
        top = self.library_path
        if self.by_platform:
            roots = [os.path.join(top, name) for name in sorted(os.listdir(top))
                     if name not in FOLDERS and not name.startswith(".")
                     and os.path.isdir(os.path.join(top, name))]
        else:
            roots = []
            for folder in FOLDERS:
                path = os.path.join(top, folder)
                if os.path.isdir(path):
                    roots += [os.path.join(path, name) for name in sorted(os.listdir(path))
                              if os.path.isdir(os.path.join(path, name))]
        counts = []
        for root in roots:
            count = sum(1 for _, _, names in os.walk(root) for name in names if name != ".DS_Store")
            if count:
                counts.append((root, count))
        if not counts:
            return
        total = sum(count for _, count in counts)
        logger.info(
            "{files} in {folders} {were} left where {they}: Humble no longer lists "
            "{them} under the same bundle and item names (bundles or items renamed since, or "
            "versions it no longer lists). The folders are listed in the run log".format(
                files=plural(total, "file"), folders=plural(len(counts), "folder"),
                were=were(total), they="it is" if total == 1 else "they are",
                them="it" if total == 1 else "them"))
        for root, count in counts:
            timing.info(f"Left behind: {plural(count, 'file')} in {root}")
