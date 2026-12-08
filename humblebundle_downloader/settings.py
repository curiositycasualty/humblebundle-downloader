"""What a run is asked to do: every option the engine takes, in one
place, with what each means.

DownloadLibrary takes these as keyword arguments (or a Settings) and
reads each as self.<name>. Settings.from_cli builds them from hbd's
command line, so an option is named the same here, in the engine and,
with dashes, on the command line.
"""
from dataclasses import dataclass, field

from . import auto_jobs


@dataclass
class Settings:
    # Signing in: a cookies.txt file, or a cookie value or header
    cookie_path: str = None
    cookie_auth: str = None

    # Which files: extensions to keep or drop, platforms to keep
    # ("all" or none for every one), and formats to prefer, the first
    # with a match winning ("largest" takes the biggest)
    ext_include: list = None
    ext_exclude: list = None
    platform_include: list = None
    prefer_format: list = None
    # Only these purchases, by key; the vault, with or without the rest
    purchase_keys: list = None
    trove: bool = False
    vault: bool = False

    # What the run does: check downloaded files for updates; download
    # nothing (--dry-run); move files into the layout and download
    # nothing (--reorganize); file them under platform folders
    update: bool = False
    dry_run: bool = False
    reorganize: bool = False
    by_platform: bool = False
    # Start from an empty cache, setting the old one aside
    reset_cache: bool = False

    # Printed to stdout as they are met
    print_urls: bool = False
    print_checksums: bool = False

    # Whether a much smaller new version may replace a file on disk
    accept_smaller: bool = False
    # Check each download against the checksums Humble lists
    verify: bool = True
    # Whether every file a filter passes over is shown (it is always
    # in the run log)
    log_skipped: bool = True

    # Downloads at once, or "auto" to find the fastest number; tries
    # per download; how long a first Ctrl-C waits for transfers in
    # flight (None: download_library.SHUTDOWN_GRACE)
    jobs: object = 1
    retries: int = 5
    shutdown_grace: float = None

    # Worked out from jobs: "auto" runs as many workers as it might ever
    # want, and lets the number it has settled on download at once
    auto_jobs: bool = field(init=False, default=False)

    def __post_init__(self):
        self.ext_include = [ext.lower() for ext in self.ext_include or ()]
        self.ext_exclude = [ext.lower() for ext in self.ext_exclude or ()]
        platforms = [p.lower() for p in self.platform_include or ()]
        # "all" is the same as not filtering at all
        self.platform_include = [] if "all" in platforms else platforms
        # Ordered: the first format with a match wins, so the last entry
        # acts as the default
        self.prefer_format = [ext.lower().lstrip(".") for ext in self.prefer_format or ()]
        self.auto_jobs = isinstance(self.jobs, str) and self.jobs.lower() == "auto"
        self.jobs = auto_jobs.MAXIMUM if self.auto_jobs else max(1, int(self.jobs))
        self.retries = max(0, int(self.retries))
        self.by_platform = bool(self.by_platform)
        self.reorganize = bool(self.reorganize)

    @classmethod
    def from_cli(cls, cli_args, jobs):
        """From hbd's parsed command line. jobs as resolve_jobs gave it"""
        return cls(
            cookie_path=cli_args.cookie_file,
            cookie_auth=cli_args.session_auth,
            ext_include=cli_args.include,
            ext_exclude=cli_args.exclude,
            platform_include=cli_args.platform,
            prefer_format=cli_args.prefer_format,
            purchase_keys=cli_args.keys,
            trove=cli_args.trove,
            vault=cli_args.vault,
            update=cli_args.update,
            dry_run=cli_args.dry_run,
            reorganize=cli_args.reorganize,
            by_platform=cli_args.by_platform,
            reset_cache=cli_args.reset_cache,
            print_urls=cli_args.print_urls,
            print_checksums=cli_args.print_checksums,
            accept_smaller=cli_args.accept_smaller,
            verify=not cli_args.no_verify,
            log_skipped=not cli_args.hide_skipped,
            jobs=jobs,
            retries=cli_args.retries,
            shutdown_grace=cli_args.exit_timeout,
        )
