import sys

import pytest

from humblebundle_downloader.cli import parse_args, resolve_jobs


def test_old_action_format():
    with pytest.raises(DeprecationWarning):
        _ = parse_args(["download", "-l", "some_path", "-c", "fake_cookie"])


def test_no_action():
    args = parse_args(["-l", "some_path", "-c", "fake_cookie"])
    assert args.library_path == "some_path"
    assert args.cookie_file == "fake_cookie"


def test_no_args():
    with pytest.raises(SystemExit) as ex:
        parse_args([])
    assert ex.value.code == 2


def test_dry_run_defaults_off():
    args = parse_args(["-l", "some_path", "-c", "fake_cookie"])
    assert args.dry_run is False
    assert args.print_urls is False


def test_dry_run_flags():
    args = parse_args(
        ["-l", "some_path", "-c", "fake_cookie", "--dry-run", "--print-urls"]
    )
    assert args.dry_run is True
    assert args.print_urls is True


def test_dry_run_short_flag():
    args = parse_args(["-l", "some_path", "-c", "fake_cookie", "-n"])
    assert args.dry_run is True


def test_jobs_defaults_to_four():
    args = parse_args(["-l", "some_path", "-c", "fake_cookie"])
    assert args.jobs == 4
    assert args.no_parallel is False
    assert resolve_jobs(args) == 4


def test_jobs_can_be_set():
    args = parse_args(["-l", "some_path", "-c", "fake_cookie", "-j", "12"])
    assert resolve_jobs(args) == 12


def test_no_parallel_overrides_jobs():
    args = parse_args(
        ["-l", "some_path", "-c", "fake_cookie", "-j", "12", "--no-parallel"]
    )
    assert args.jobs == 12
    assert resolve_jobs(args) == 1


def test_exit_timeout_defaults_to_unset():
    args = parse_args(["-l", "some_path", "-c", "fake_cookie"])
    assert args.exit_timeout is None


def test_exit_timeout_accepts_a_fraction():
    args = parse_args(
        ["-l", "some_path", "-c", "fake_cookie", "--exit-timeout", "2.5"]
    )
    assert args.exit_timeout == 2.5


def test_exit_timeout_accepts_zero():
    args = parse_args(
        ["-l", "some_path", "-c", "fake_cookie", "--exit-timeout", "0"]
    )
    assert args.exit_timeout == 0


def test_skip_lines_are_shown_by_default():
    args = parse_args(["-l", "some_path", "-c", "fake_cookie"])
    assert args.hide_skipped is False


def test_skip_lines_can_be_hidden():
    args = parse_args(
        ["-l", "some_path", "-c", "fake_cookie", "--hide-skipped"]
    )
    assert args.hide_skipped is True


@pytest.mark.parametrize("error_name", ["NotSignedIn", "SiteError"])
def test_site_errors_exit_with_the_message_not_a_traceback(monkeypatch, error_name):
    from humblebundle_downloader import cli as cli_module
    from humblebundle_downloader import download_library, humble_site

    error = getattr(humble_site, error_name)("sign in again, the cookie expired")

    def refuse(self):
        raise error

    monkeypatch.setattr(download_library.DownloadLibrary, "start", refuse)
    monkeypatch.setattr(
        cli_module.sys, "argv", ["hbd", "-s", "x", "-l", "lib", "-n"]
    )
    with pytest.raises(SystemExit) as stopped:
        cli_module.cli()
    assert str(stopped.value.code) == "sign in again, the cookie expired"


def test_keys_help_points_at_the_library_page():
    import contextlib
    import io

    out = io.StringIO()
    with contextlib.redirect_stdout(out), pytest.raises(SystemExit):
        parse_args(["--help"])
    assert "/home/library/<id>" in " ".join(out.getvalue().split())


def test_a_connection_failure_is_one_line(monkeypatch, capsys):
    import requests

    from humblebundle_downloader import cli as cli_module

    class Library:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            try:
                raise OSError("Tunnel connection failed: 403 Forbidden")
            except OSError as inner:
                raise requests.exceptions.ConnectionError("Max retries exceeded") from inner

    monkeypatch.setattr("humblebundle_downloader.download_library.DownloadLibrary", Library)
    monkeypatch.setattr("humblebundle_downloader.tui.can_run", lambda: False)
    monkeypatch.setattr(sys, "argv", ["hbd", "-l", "x", "-s", "y"])
    with pytest.raises(SystemExit) as stopped:
        cli_module.cli()
    assert stopped.value.code == "Could not reach Humble Bundle: Tunnel connection failed: 403 Forbidden"


def test_tests_cannot_reach_the_network():
    import requests

    from tests.conftest import NetworkUsed

    with pytest.raises((NetworkUsed, requests.exceptions.ConnectionError)):
        requests.get("https://www.humblebundle.com/", timeout=2)


@pytest.mark.parametrize("flags, says", [
    (["--verify", "--diagnose"], "--verify and --diagnose cannot go together"),
    (["--reorganize", "--fix-garbled-names"], "--fix-garbled-names and --reorganize cannot go together"),
    (["--verify", "--reorganize", "--diagnose"], "--verify, --diagnose and --reorganize cannot go together"),
    (["--reset-cache", "--verify"], "--reset-cache cannot go with --verify"),
    (["--reset-cache", "--reorganize"], "--reset-cache cannot go with --reorganize"),
])
def test_run_modes_go_one_at_a_time(flags, says, capsys):
    from humblebundle_downloader.cli import parse_args

    with pytest.raises(SystemExit):
        parse_args(["-l", "x", "-s", "y"] + flags)
    assert says in capsys.readouterr().err


def test_modes_take_their_modifiers():
    from humblebundle_downloader.cli import parse_args

    assert parse_args(["-l", "x", "-s", "y", "--reorganize", "--by-platform", "--dry-run"]).reorganize
    assert parse_args(["-l", "x", "-s", "y", "--fix-garbled-names", "--dry-run"]).fix_garbled_names
    assert parse_args(["-l", "x", "-s", "y", "--reset-cache"]).reset_cache
