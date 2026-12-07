"""DownloadLibrary: one run over a Humble library.

This module holds the run's lifecycle: setting up, the download workers,
-j auto, stopping, and the summary at the end. The rest of the class is
in mixins, one per concern:

- walk.py: going through the library bundle by bundle
- selection.py: which files are wanted
- transfer.py: downloading one file, resuming and checking it
- cache.py: .cache.json

and the helpers they share are in errors.py, files.py and web.py.
"""
import itertools
import logging
import os
import platform
import queue
import signal
import sys
import threading
import time
import http.cookiejar

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from . import auto_jobs
from .platform_folders import FOLDERS
from .auto_jobs import JobGate, JobTuner
from .cache import CacheMixin
from .errors import (
    FAILED_EXIT_CODE,
    INTERRUPT_EXIT_CODE,
    ChecksumMismatch,
    Interrupted,
    LibraryPathError,
    RepeatedMismatch,
    RunStopped,
)
from .cache import CACHE_FLUSH_SECONDS
from .events import Listener
from .files import _file_size, _mount_hint, _remove_quietly, _write_fd
from .formatting import plural, were, _human_duration, _human_size
from .humble_site import HumbleSite, SiteError, UrlSigner
from .selection import SelectionMixin
from .transfer import TransferMixin
from .walk import WalkMixin
from .watch import Watch, timing
from .web import DOWNLOAD_TIMEOUT, RETRY_STATUSES, SITE_HOST, USER_AGENT, _jar_from_header, _looks_like_cookie_header

logger = logging.getLogger(__name__)

# What embedding code imports from here. The errors live in errors.py
# now, and stay importable from here as they always were
__all__ = [
    "DownloadLibrary",
    "ChecksumMismatch",
    "FAILED_EXIT_CODE",
    "INTERRUPT_EXIT_CODE",
    "Interrupted",
    "LibraryPathError",
    "RepeatedMismatch",
    "RunStopped",
]

# How many failed files the end of a run names, before "and N more"
FAILURES_LISTED = 20
# How long a first Ctrl-C waits for transfers to wind themselves up.
# Ordinary transfers stop at their next chunk, well inside a second, so
# this is only ever spent on one stuck somewhere it cannot notice
SHUTDOWN_GRACE = 300


class DownloadLibrary(WalkMixin, SelectionMixin, TransferMixin, CacheMixin):
    def __init__(
        self,
        library_path,
        cookie_path=None,
        cookie_auth=None,
        ext_include=None,
        ext_exclude=None,
        platform_include=None,
        prefer_format=None,
        purchase_keys=None,
        trove=False,
        vault=False,
        update=False,
        dry_run=False,
        print_urls=False,
        print_checksums=False,
        accept_smaller=False,
        jobs=1,
        retries=5,
        verify=True,
        shutdown_grace=None,
        log_skipped=True,
        listener=None,
        reset_cache=False,
        by_platform=False,
        reorganize=False,
    ):
        self.library_path = library_path
        # "auto" runs as many workers as it might ever want, and a gate
        # lets the number it has settled on download at once
        self.auto_jobs = isinstance(jobs, str) and jobs.lower() == "auto"
        self.jobs = auto_jobs.MAXIMUM if self.auto_jobs else max(1, int(jobs))
        self._gate = JobGate(auto_jobs.START if self.auto_jobs else self.jobs)
        self._tuner = JobTuner() if self.auto_jobs else None
        self._tuner_thread = None
        self._tuner_stop = threading.Event()
        # Set once the walk has queued everything: a worker that finds
        # the queue empty after that is done. Not left to the sentinels
        # alone, which cannot be delivered into a full queue
        self._no_more_jobs = threading.Event()
        self._walk_done = False
        # Every byte any worker writes, for the tuner to measure with
        self._bytes_moved = 0
        # Downloaded, failed its checksum and fetched again
        self._bytes_discarded = 0
        self._bytes_lock = threading.Lock()
        # Part files being re-read before carrying on: name -> (read, size)
        self._rereading = {}
        # Ties between files of one size go to the first queued
        self._job_seq = itertools.count()
        self.retries = max(0, int(retries))
        # Checked against what the api says, when it says anything
        self.verify = verify
        # Whether every file a filter passes over is announced
        self.log_skipped = log_skipped
        # Start from an empty cache, setting the old one aside
        self.reset_cache = reset_cache
        # How long a first Ctrl-C waits for transfers in flight. Read
        # from the module default when not given, so it stays one place
        # to change for anyone embedding this
        self.shutdown_grace = max(
            0.0,
            float(SHUTDOWN_GRACE if shutdown_grace is None else shutdown_grace),
        )
        # Whoever is showing the run. The engine only ever tells it what
        # happened (see events.py); how that looks is up to it
        self.events = listener if listener is not None else Listener()

        self._queue = None
        self._workers = []
        self._downloads_announced = False
        self._stop = threading.Event()
        self._paused = threading.Event()
        # Only ever waited on, for a short sleep that a stop can cut off
        self._paused_wake = threading.Event()
        self._skipping = set()
        self._cache_lock = threading.Lock()
        # The cache is written at most every CACHE_FLUSH_SECONDS, and
        # once more when the run ends, rather than after every file
        self._cache_dirty = False
        self._cache_written_at = 0.0
        self._cache_stats = {"writes": 0, "total": 0.0, "longest": 0.0}
        # Where the run's time goes, for the log file (see watch.py)
        self.watch = Watch()
        self.watch.describe_idle = self._describe_idle
        self._thread_local = threading.local()

        # A 429 seen by any one worker pauses all of them: retrying per
        # request just means the other workers keep hammering while one
        # of them politely backs off
        self._cooldown_until = 0.0
        self._cooldown_lock = threading.Lock()
        self._throttled_count = 0

        self._notice_lock = threading.Lock()
        self._range_unsupported = False
        # Set by a worker when something has gone wrong that every
        # remaining file would hit too, so the run stops rather than
        # repeating the same error once per file
        self._fatal = None

        # Destinations already handed out this run. A repeated purchase
        # key would otherwise queue the same file twice, and in parallel
        # that means two workers writing one .part at the same time
        self._claimed = set()
        self._claim_lock = threading.Lock()

        self.ext_include = (
            [] if ext_include is None else list(map(str.lower, ext_include))
        )
        self.ext_exclude = (
            [] if ext_exclude is None else list(map(str.lower, ext_exclude))
        )

        if platform_include is None or "all" in platform_include:
            # if 'all', then do not need to use this check
            platform_include = []
        self.platform_include = list(map(str.lower, platform_include))

        # Ordered: the first format with a match wins, so the last entry
        # acts as the default
        self.prefer_format = (
            []
            if prefer_format is None
            else [ext.lower().lstrip(".") for ext in prefer_format]
        )

        self.purchase_keys = purchase_keys
        self.trove = trove
        self.vault = vault
        self.update = update
        self.dry_run = dry_run
        self.print_urls = print_urls
        self.print_checksums = print_checksums
        # Whether a much smaller new version may replace a file on disk
        self.accept_smaller = accept_smaller
        # (path, size before, size now, "downloaded" or "kept") for every
        # file much smaller than it was, for the end of the run
        self.smaller_files = []
        self._checksum_header_done = False

        # Tally of everything a real run would fetch, filled in by
        # _record_pending_download while self.dry_run is True
        self.pending_downloads = []
        self.unexpanded_asmjs = 0
        self.skipped_orders = []
        self._current_bundle = ""
        # Files already on disk at the expected size that the cache did
        # not know about, which is every file after the site rebuild:
        # bundles are keyed by new ids, so no old cache entry matches
        self.adopted_count = 0
        # Files moved into (or out of) platform folders, for --by-platform
        self.by_platform = bool(by_platform)
        self.relocated_count = 0
        # --reorganize: only move files into this run's layout
        self.reorganize = bool(reorganize)
        if self.reorganize:
            # Nothing is meant to download, so "nothing has downloaded
            # for a minute" says nothing
            self.watch.describe_idle = None
        self._platform_folders = None
        # Dry runs: files already counted as to be moved
        self._would_move = set()
        # Files Humble has replaced without updating its listing
        self.stale_listings = 0
        # (path, why) for every file this run gave up on, so the run can
        # say which, and exit non-zero rather than look like a success
        self.failed_files = []

        # The library as the rebuilt website presents it. Built in
        # start(), once the session has its cookies
        self.site = None
        self._signer = None

        self.session = self._configure_session(requests.Session())
        if cookie_path:
            try:
                cookie_jar = http.cookiejar.MozillaCookieJar(cookie_path)
                # Session cookies, which is what a sign in usually is,
                # are exported with no expiry or an expiry of 0. By
                # default the first are discarded and the second count
                # as expired, so the cookie that matters never loads.
                # A cookie that really is stale is just refused upstream
                cookie_jar.load(ignore_discard=True, ignore_expires=True)
                self.session.cookies = cookie_jar
            except http.cookiejar.LoadError:
                # Still support the original cookie method
                with open(cookie_path, "r") as f:
                    _jar_from_header(self.session.cookies, f.read().strip())
        elif cookie_auth:
            if _looks_like_cookie_header(cookie_auth):
                # A whole cookie header, name=value pairs and all, which
                # is how a cookie other than _simpleauth_sess gets in
                _jar_from_header(self.session.cookies, cookie_auth.strip())
            else:
                self.session.cookies.set(
                    "_simpleauth_sess", cookie_auth.strip(), domain=SITE_HOST
                )

    def _can_write(self, path):
        """Actually write something, rather than ask about permissions.

        os.access answers from the posix bits, which network shares,
        read only mounts and macOS access controls can all disagree with
        """
        probe = os.path.join(path, ".hbd-write-check")
        try:
            with open(probe, "w"):
                pass
        except OSError:
            return False
        finally:
            _remove_quietly(probe)
        return True

    def _check_library_path(self):
        """Confirm the library is usable before going near the network.

        Without this the first sign of trouble is an error from a worker
        thread, a few hundred files into a run, repeated once per file.
        """
        path = self.library_path
        shown = os.path.abspath(path)

        if os.path.exists(path) and not os.path.isdir(path):
            raise LibraryPathError(
                "Library path is not a folder: {shown}".format(shown=shown)
            )

        if not os.path.isdir(path):
            if self.dry_run is True:
                # A dry run writes nothing, so this is worth saying but
                # not worth stopping for
                logger.warning(
                    "Library path does not exist yet: {shown}".format(shown=shown)
                )
                return
            try:
                os.makedirs(path, exist_ok=True)
            except OSError as error:
                raise LibraryPathError(
                    self._path_problem(shown, error.strerror or error)
                ) from error
            logger.info("Created library folder {shown}".format(shown=shown))
            return

        if self.dry_run is not True and not self._can_write(path):
            raise LibraryPathError(
                self._path_problem(shown, "cannot write to it")
            )

    @staticmethod
    def _path_problem(shown, reason):
        message = "Cannot use library path {shown}: {reason}".format(
            shown=shown, reason=reason
        )
        hint = _mount_hint(shown)
        if hint:
            message += " ({hint})".format(hint=hint)
        return message

    def start(self):
        began = time.monotonic()
        # The thread running the walk uses self.session; every other
        # thread gets one of its own (see _session)
        self._owner = threading.current_thread()
        try:
            self._run()
        finally:
            self._close_size_pool()
            # Last, however the run ended: finished, failed or interrupted
            self._log_runtime(time.monotonic() - began)

    def _log_runtime(self, seconds):
        line = "Took {0}".format(_human_duration(seconds))
        moved = self._bytes_moved
        if moved:
            line += ", downloading {0}".format(_human_size(moved))
            if seconds >= 1:
                line += " at {0}/s on average".format(_human_size(moved / seconds))
        if self._bytes_discarded:
            line += "; {0} that failed a checksum was thrown away and downloaded again".format(
                _human_size(self._bytes_discarded))
        logger.info(line)

    def _run(self):
        self._check_library_path()

        self.cache_file = os.path.join(self.library_path, ".cache.json")
        if self.reset_cache:
            self.cache_data = self._reset_cache(self.cache_file)
        else:
            self.cache_data = self._load_cache_data(self.cache_file)
        if self.purchase_keys:
            self.purchase_keys = self._dedupe_keys(self.purchase_keys)

        if self.site is None:
            self.site = HumbleSite(
                self.session, session_factory=lambda: self._new_session()
            )
        if self._signer is None:
            self._signer = UrlSigner(self.site)

        previous_handler = self._install_interrupt_handler()
        try:
            # One handler for the whole run, not just the walk: a Ctrl-C
            # is at least as likely to land while waiting on the workers
            # as during traversal, and it has to be caught either way
            try:
                self._start_workers()
                if self.dry_run is not True:
                    self._downloads_announced = True
                    self.events.downloads_started(self._gate.limit)
                    self._log_run_settings()
                    self.watch.start()

                for order_id, order in self._all_orders():
                    if self._stop.is_set():
                        # Interrupted, or something a worker found that
                        # the rest of the run would hit too
                        break
                    self._process_order(order_id, order)

                # Everything is queued, so the totals have a real
                # denominator now and can show a bar
                self.events.traversal_finished()
                self._walk_done = True

                # A stop asked for from outside gets the same bounded
                # wait as a Ctrl-C: transfers stop at their next chunk,
                # and one that will not is left behind
                self._stop_workers(
                    timeout=self.shutdown_grace if self._stop.is_set() else None
                )

                if isinstance(self._fatal, Exception):
                    raise self._fatal
                if self._fatal:
                    raise LibraryPathError(self._fatal)

                if self._stop.is_set():
                    # Asked to stop from outside, or a sequential transfer
                    # was interrupted
                    logger.warning("Stopped, nothing further was downloaded")
                    raise RunStopped()
            except SiteError:
                # Reading the library failed partway, usually an expired
                # cookie. Downloads in flight get to finish their chunk
                self._stop.set()
                self._stop_workers(timeout=self.shutdown_grace)
                raise
            except KeyboardInterrupt:
                self._stop.set()
                # Bounded: transfers check the stop flag between chunks,
                # so this is quick, and anything that will not stop gets
                # left behind rather than holding the run open
                self._stop_workers(timeout=self.shutdown_grace)
                logger.warning("Interrupted, nothing further was downloaded")
                raise RunStopped() from None
        finally:
            # However the run ends, what it learned is kept
            try:
                self._flush_cache()
            except Exception as error:
                logger.error("Could not save the cache: {0}".format(error))
            self._restore_interrupt_handler(previous_handler)

        self.events.run_ending()
        if self.dry_run and not self.reorganize:
            # What a real run would have downloaded
            self._log_dry_run_summary()

        if self._tuner is not None and self._tuner.best:
            rate, limit = self._tuner.best
            logger.info(
                "Finished at {now} downloads at once. The fastest seen was "
                "{rate}/s, with {limit}: -j {limit} is a good fixed "
                "setting for this connection".format(
                    now=self._gate.limit, rate=_human_size(rate), limit=limit
                )
            )

        if self.failed_files:
            logger.error(
                "{files} could not be downloaded, and will be tried "
                "again next run:".format(files=plural(len(self.failed_files), "file"))
            )
            for local_file, reason in self.failed_files[:FAILURES_LISTED]:
                logger.error(
                    "  {path} ({reason})".format(
                        path=os.path.relpath(local_file, self.library_path),
                        reason=reason,
                    )
                )
            if len(self.failed_files) > FAILURES_LISTED:
                logger.error(
                    "  ...and {more} more".format(
                        more=len(self.failed_files) - FAILURES_LISTED
                    )
                )

        self._report_smaller()

        if self.stale_listings:
            logger.warning(
                "{files} {were} a different version from the one Humble "
                "lists, so did not match its checksums, and {were} kept, with "
                "{its} own checksums recorded in the cache".format(
                    files=plural(self.stale_listings, "file"),
                    were=were(self.stale_listings),
                    its="its" if self.stale_listings == 1 else "their",
                )
            )

        if self.reorganize:
            self._report_left_behind()
        if self.reorganize and not self.relocated_count:
            logger.info(
                "Nothing to move: every file on disk is already where "
                "--by-platform {state} puts it".format(
                    state="on" if self.by_platform else "off")
            )
        if self.relocated_count:
            logger.info(
                "{files} {verb} {how} the {folders} folders, as "
                "--by-platform is {state}{listed}".format(
                    listed="" if self.dry_run else ". Each is listed in this run's log",
                    files=plural(self.relocated_count, "file"),
                    verb="would be moved" if self.dry_run else were(self.relocated_count) + " moved",
                    how="into" if self.by_platform else "out of",
                    folders=", ".join(FOLDERS),
                    state="on" if self.by_platform else "off",
                )
            )

        if self.adopted_count:
            logger.info(
                "{files} {were} already on disk at the right size, so "
                "recorded in the cache rather than downloaded again".format(
                    files=plural(self.adopted_count, "file"), were=were(self.adopted_count))
            )

        if self._throttled_count:
            logger.warning(
                "Throttled {times} during this run. Lower --jobs "
                "if it keeps happening".format(times=plural(self._throttled_count, "time"))
            )

        if self.skipped_orders:
            logger.warning(
                "{orders} {were} skipped and nothing from {them} was "
                "checked: {keys}".format(
                    orders=plural(len(self.skipped_orders), "order"),
                    were=were(len(self.skipped_orders)),
                    them="it" if len(self.skipped_orders) == 1 else "them",
                    keys=" ".join(self.skipped_orders),
                )
            )

    def _hard_exit(self):
        """Leave now, without waiting on anything that might be stuck.

        os._exit skips interpreter shutdown, which is the point: nothing
        it would wait for can keep us here. Part files are left where
        they are and the next run truncates them.
        """
        try:
            self._flush_cache(wait=2)
        except Exception:
            pass
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
        os._exit(INTERRUPT_EXIT_CODE)

    def request_stop(self):
        """Stop as tidily as a first Ctrl-C does: start nothing new, let
        transfers in flight stop at their next chunk, keep their part
        files to resume from, and save the cache. Safe from any thread.
        start() then raises RunStopped"""
        if self._stop.is_set():
            return
        self._stop.set()
        self.events.stopping()
        logger.warning("Stopping. Waiting for downloads in flight")

    # -- live controls, for the interface -----------------------------

    def set_jobs(self, limit):
        """Download `limit` files at once from now on, starting more
        workers if there are not enough. Taking over from -j auto stops
        it changing the number. Returns the number now in force, or None
        when the run is not downloading in parallel (-j 1, a dry run)"""
        if self._queue is None:
            return None
        limit = max(1, min(auto_jobs.MAXIMUM, int(limit)))
        if self._tuner_thread is not None:
            # Set by hand: -j auto no longer has a say
            self._tuner_stop.set()
            logger.info("-j auto stopped: the number at once is now set by hand")
        while len(self._workers) < limit:
            worker = threading.Thread(target=self._worker, daemon=True)
            worker.start()
            self._workers.append(worker)
        old = self._gate.limit
        self._gate.set_limit(limit)
        if limit != old:
            logger.info("Now downloading {new} at once, was {old}".format(new=limit, old=old))
            self.events.jobs_changed(limit)
        return limit

    @property
    def jobs_now(self):
        return self._gate.limit

    def pause(self):
        """Hold every transfer where it is, and start no new ones.
        Connections may time out while paused; each picks up where it
        was once resumed, as after any dropped connection"""
        if not self._paused.is_set():
            self._paused.set()
            self.watch.set_paused(True)
            logger.info("Paused")
            self.events.paused(True)

    def resume(self):
        if self._paused.is_set():
            self._paused.clear()
            self.watch.set_paused(False)
            logger.info("Resumed")
            self.events.paused(False)

    @property
    def is_paused(self):
        return self._paused.is_set()

    def skip(self, name):
        """Give up on the download of `name` (as the interface shows it)
        for this run. What it has is kept for the next run to carry on
        from, and it does not count as a failure"""
        with self._notice_lock:
            self._skipping.add(name)

    def _wait_while_paused(self, name=None):
        while self._paused.is_set() and not self._stop.is_set():
            if name is not None and name in self._skipping:
                return
            self._paused_wake.wait(0.2)

    def force_stop(self):
        """Leave now, as a second Ctrl-C does"""
        self._hard_exit()

    def _install_interrupt_handler(self):
        """First Ctrl-C asks for a tidy stop, second one insists.

        Signal handlers only run on the main thread, so this is where
        both presses are seen no matter which thread is transferring.
        """
        if threading.current_thread() is not threading.main_thread():
            return None

        def handler(signum, frame):
            self._stop.set()
            # The second press is the operating system's, not ours. A
            # Python handler only runs when the main thread gets to it,
            # and quitting from one meant taking the terminal lock and
            # writing through sys.stderr, either of which another thread
            # can be holding at the time. Then the press that was meant
            # to quit whatever state things are in would wait on them
            # instead. With the default action, the kernel ends the
            # process the moment it arrives
            try:
                signal.signal(signal.SIGINT, signal.SIG_DFL)
            except (ValueError, OSError):
                pass
            # Straight to the descriptor: no locks, no buffer another
            # thread might be in the middle of. The block is drawn afresh
            # below this rather than over it
            self.events.stopping()
            _write_fd(
                2,
                "\nStopping. Waiting for downloads in flight, press "
                "Ctrl-C again to quit immediately.\n",
            )
            # Same as the default handler, so anything the main thread
            # is blocked on unwinds exactly as it used to
            raise KeyboardInterrupt

        try:
            return signal.signal(signal.SIGINT, handler)
        except ValueError:
            # Not the main thread of the main interpreter
            return None

    def _restore_interrupt_handler(self, previous):
        if previous is None:
            return
        try:
            signal.signal(signal.SIGINT, previous)
        except (ValueError, TypeError):
            pass

    def _configure_session(self, session):
        """Transport level retries, plus a user agent that says who we
        are. The default python-requests one gets treated more harshly
        by a lot of edge configurations
        """
        session.headers.update({"User-Agent": USER_AGENT})

        if self.retries == 0:
            return session

        retry_args = dict(
            total=self.retries,
            connect=self.retries,
            read=self.retries,
            status=self.retries,
            backoff_factor=1,
            status_forcelist=RETRY_STATUSES,
            respect_retry_after_header=True,
            raise_on_status=False,
        )
        try:
            retry = Retry(allowed_methods=frozenset(["GET", "HEAD"]), **retry_args)
        except TypeError:
            # urllib3 < 1.26 spelled it differently
            retry = Retry(method_whitelist=frozenset(["GET", "HEAD"]), **retry_args)

        adapter = HTTPAdapter(
            max_retries=retry,
            pool_maxsize=max(10, self.jobs),
        )
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        return session


    def _start_workers(self):
        if self.jobs == 1 or self.dry_run is True:
            # Nothing to parallelise: a dry run makes no downloads
            return

        if self.auto_jobs:
            logger.info(
                "Downloading {start} at a time to begin with, finding the "
                "best number as it goes (up to {most})".format(
                    start=self._gate.limit, most=self.jobs
                )
            )
        else:
            logger.info(
                "Downloading with {jobs} parallel jobs".format(jobs=self.jobs)
            )

        self._no_more_jobs.clear()
        # Bounded, so traversal cannot run far ahead of the downloads.
        # Smallest first, among what is waiting: a few big files would
        # otherwise hold every slot while hundreds of small ones wait
        self._queue = queue.PriorityQueue(maxsize=self.jobs * 4)
        for _ in range(self.jobs):
            worker = threading.Thread(target=self._worker, daemon=True)
            worker.start()
            self._workers.append(worker)

        if self.auto_jobs:
            self._tuner_stop.clear()
            self._tuner_thread = threading.Thread(target=self._tune, daemon=True)
            self._tuner_thread.start()

    def _count_bytes(self, count):
        with self._bytes_lock:
            self._bytes_moved += count

    def _count_discarded(self, count):
        with self._bytes_lock:
            self._bytes_discarded += count

    def _tune(self, interval=None, tick=1.0):
        """Measure total speed every so often and let the tuner move the
        number of downloads at once. A measurement only counts when every
        slot had something to download most of the time: a slow library
        read is no reason to think more at once would not help
        """
        interval = auto_jobs.INTERVAL if interval is None else interval
        started = time.time()
        with self._bytes_lock:
            moved = self._bytes_moved
        throttled = self._throttled_count
        samples = busy = 0

        while not self._tuner_stop.wait(tick):
            samples += 1
            if self._gate.active >= self._gate.limit:
                busy += 1
            now = time.time()
            if now - started < interval:
                continue

            with self._bytes_lock:
                total = self._bytes_moved
            rate = (total - moved) / (now - started)
            old = self._gate.limit
            new, reason = self._tuner.observe(
                rate,
                busy=busy >= 0.8 * samples,
                throttled=self._throttled_count > throttled,
            )
            if new != old:
                self._gate.set_limit(new)
                logger.info(
                    "Now downloading {new} at once, was {old}: {reason} "
                    "({rate}/s in total)".format(
                        new=new, old=old, reason=reason,
                        rate=_human_size(rate),
                    )
                )
            self.events.jobs_changed(new)

            started, moved = now, total
            throttled = self._throttled_count
            samples = busy = 0

    def _stop_workers(self, timeout=None):
        self._tuner_stop.set()
        if self._tuner_thread is not None:
            self._tuner_thread.join(timeout=2)
            self._tuner_thread = None
        if self._queue is None:
            self._announce_downloads_finished()
            return

        # Everything is queued. A worker stops at the first empty get()
        # from now on, sentinel or no: when the walk ends the queue is
        # usually full, a sentinel put then fails, and a worker left
        # without one used to wait for work forever, holding the run
        # open with nothing happening and nothing said
        self._no_more_jobs.set()
        for _ in self._workers:
            try:
                self._queue.put_nowait(self._queue_item(None))
            except queue.Full:
                pass

        deadline = None if timeout is None else time.time() + timeout
        for worker in self._workers:
            if deadline is None:
                worker.join()
            else:
                worker.join(timeout=max(0, deadline - time.time()))

        stubborn = [worker for worker in self._workers if worker.is_alive()]

        self._workers = []
        self._queue = None

        self._announce_downloads_finished()

        if stubborn:
            # A transfer is wedged somewhere uninterruptible. The user
            # asked to stop, so stop
            logger.warning(
                "{downloads} did not stop within {grace}s, "
                "quitting anyway".format(
                    downloads=plural(len(stubborn), "download"), grace=timeout
                )
            )
            self._hard_exit()

    def _queue_item(self, job):
        """What goes on the queue for a job: smallest first, files of
        unknown size and the end-of-work marker last, ties in order"""
        size = None if job is None else job.get("listed_size")
        key = size if isinstance(size, int) and size >= 0 else float("inf")
        return (key, next(self._job_seq), job)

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
            timing.info("Left behind: {0} in {1}".format(plural(count, "file"), root))

    @property
    def downloads(self):
        """Whether this run downloads, and so makes folders for what it
        will download: not with --dry-run, nor with --reorganize, which
        only moves what is there. Whether it changes anything on disk at
        all is just `not self.dry_run`"""
        return not self.dry_run and not self.reorganize

    def _describe_idle(self):
        """What the run is waiting on, when nothing is downloading"""
        waiting = self._queue.qsize() if self._queue is not None else 0
        workers = sum(1 for worker in self._workers if worker.is_alive())
        parts = [
            plural(waiting, "file") + " waiting to start",
            plural(self._gate.active, "download slot") + " in use",
            plural(workers, "worker") + " running",
        ]
        if self._walk_done:
            parts.append("the library walk is done")
        else:
            parts.append("the library walk is checking {0}".format(
                getattr(self, "_current_bundle", None) or "the library"))
        with self._notice_lock:
            rereading = list(self._rereading.values())
        if rereading:
            parts.append("re-reading {files} to check {them} ({done} of {size})".format(
                files=plural(len(rereading), "partly downloaded file"),
                them="it" if len(rereading) == 1 else "them",
                done=_human_size(sum(r[0] for r in rereading)),
                size=_human_size(sum(r[1] for r in rereading))))
        if self._paused.is_set():
            parts.append("paused (press p to carry on)")
        if self._cooldown_until_text():
            parts.append(self._cooldown_until_text())
        return ", ".join(parts)

    def _cooldown_until_text(self):
        until = getattr(self, "_cooldown_until", 0) or 0
        left = until - time.time()
        return "held off by Humble for {0:.0f}s more".format(left) if left > 0 else ""

    def _announce_downloads_finished(self):
        if self._downloads_announced:
            self._downloads_announced = False
            self.watch.stop()
            self.watch.summary()
            stats = self._cache_stats
            if stats["writes"]:
                timing.info(
                    "The cache was saved {n} times, {total} in all, the longest "
                    "{longest:.1f}s".format(
                        n=stats["writes"], total=_human_duration(stats["total"]),
                        longest=stats["longest"]))
            self.events.downloads_finished()

    def _log_run_settings(self):
        """What a run's timings depend on, at the top of its log file"""
        timing.info(
            "Timing log for this run: {jobs} at once{auto}, giving up on a "
            "connection after {connect}s to connect or {read}s with no data, "
            "{retries} retries; cache {size} with {n:,} entries, saved at most "
            "every {flush:.0f}s; Python {py} on {system}".format(
                jobs=self._gate.limit,
                auto=" (-j auto)" if self._tuner is not None else "",
                connect=DOWNLOAD_TIMEOUT[0], read=DOWNLOAD_TIMEOUT[1],
                retries=self.retries,
                size=_human_size(_file_size(self.cache_file)) if os.path.exists(self.cache_file) else "none yet",
                n=len(self.cache_data), flush=CACHE_FLUSH_SECONDS,
                py=platform.python_version(), system=platform.system() or sys.platform,
            )
        )

    def _worker(self):
        while True:
            try:
                # Time limited so a shutdown is noticed even when the
                # sentinel cannot be delivered past a full queue
                job = self._queue.get(timeout=0.25)[-1]
            except queue.Empty:
                if self._stop.is_set() or self._no_more_jobs.is_set():
                    return
                continue

            try:
                if job is None:
                    return
                if self._stop.is_set():
                    continue
                # Paused: nothing new starts until resumed
                self._wait_while_paused()
                if not self._gate.acquire(self._stop):
                    continue
                try:
                    self._run_download_job(job)
                finally:
                    self._gate.release()
            except Exception as error:
                logger.exception(
                    "Failed to download {remote_file}".format(
                        remote_file=job.get("remote_file")
                    )
                )
                self._record_failure(
                    os.path.join(job.get("local_folder", ""), job.get("local_filename", "")),
                    str(error) or type(error).__name__,
                )
            finally:
                self._queue.task_done()

    def _session(self):
        """requests.Session is not documented as thread safe, so every
        thread but the one running the walk gets its own, built from the
        authenticated one: download workers, and the threads that size
        up an item's formats side by side
        """
        if threading.current_thread() is getattr(self, "_owner", None) or (
            self._queue is None and getattr(self, "_owner", None) is None
        ):
            return self.session

        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = self._new_session()
            self._thread_local.session = session
        return session

    def _new_session(self):
        session = self._configure_session(requests.Session())
        session.headers.update(self.session.headers)
        session.cookies.update(self.session.cookies)
        return session


