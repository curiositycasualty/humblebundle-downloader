import pytest

from humblebundle_downloader import auto_jobs
from humblebundle_downloader.cli import parse_args
from humblebundle_downloader.download_library import DownloadLibrary
from humblebundle_downloader.settings import Settings


def test_options_are_tidied_once():
    s = Settings(ext_include=["CBZ"], platform_include=["EBOOK", "all"],
                 prefer_format=[".PDF", "epub"], jobs="auto", retries=-2)
    assert s.ext_include == ["cbz"]
    assert s.platform_include == [], "all is the same as no filter"
    assert s.prefer_format == ["pdf", "epub"]
    assert s.auto_jobs and s.jobs == auto_jobs.MAXIMUM
    assert s.retries == 0


def test_the_engine_reads_each_option_as_an_attribute():
    dl = DownloadLibrary("x", Settings(dry_run=True, by_platform=True, jobs=3))
    assert dl.dry_run and dl.by_platform and dl.jobs == 3 and not dl.auto_jobs
    assert DownloadLibrary("x", ext_include=["PDF"]).ext_include == ["pdf"]
    with pytest.raises(TypeError):
        DownloadLibrary("x", Settings(), dry_run=True)


def test_from_the_command_line():
    args = parse_args(["-l", "lib", "-s", "cookie", "-i", "PDF", "--by-platform",
                       "--hide-skipped", "--no-verify", "--dry-run"])
    s = Settings.from_cli(args, jobs=2)
    assert (s.cookie_auth, s.ext_include, s.by_platform, s.dry_run) == ("cookie", ["pdf"], True, True)
    assert s.log_skipped is False and s.verify is False and s.jobs == 2
