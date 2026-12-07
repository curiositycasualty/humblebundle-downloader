"""Where a run's time goes: the watcher, and the timing lines a run
writes to its log file"""
import logging

import pytest
import requests

from humblebundle_downloader import watch
from humblebundle_downloader.humble_site import SITE_TIMEOUT
from humblebundle_downloader.web import DOWNLOAD_TIMEOUT

from .test_site_downloads import FakeHumble, library, two_bundles


class Clocks:
    def __init__(self):
        self.mono = 1000.0
        self.wall = 1_800_000_000.0

    def pass_time(self, seconds, asleep=False):
        self.wall += seconds
        if not asleep:
            self.mono += seconds


@pytest.fixture
def clocks():
    return Clocks()


@pytest.fixture
def watcher(clocks):
    return watch.Watch(clock=lambda: clocks.mono, wall=lambda: clocks.wall)


@pytest.fixture
def heard(caplog):
    caplog.set_level(logging.INFO)
    return caplog


def lines(caplog, name=watch.TIMING):
    return [r.getMessage() for r in caplog.records if r.name == name]


def test_a_quiet_download_is_noted_once_and_again_when_data_returns(watcher, clocks, heard):
    flow = watcher.begin("a.pdf")
    watcher._last_report = clocks.mono
    watcher.data(flow, 1000)
    mono, wall = clocks.mono, clocks.wall
    clocks.pass_time(31)
    mono, wall = watcher.look(mono, wall)
    clocks.pass_time(20)
    watcher.look(mono, wall)
    stalls = [line for line in lines(heard) if "no data for" in line]
    assert stalls == ["a.pdf: no data for 31.0s, at 1000 B after 31.0s in flight"]
    watcher.data(flow, 2000)
    assert lines(heard)[-1] == "a.pdf: data again after 51.0s with none, at 1.95 KiB"
    assert flow.stalls == 1 and flow.stalled == pytest.approx(51.0)


def test_sleep_is_told_apart_from_a_stall(watcher, clocks, heard):
    flow = watcher.begin("a.pdf")
    watcher._last_report = clocks.mono
    mono, wall = clocks.mono, clocks.wall
    clocks.pass_time(5 * 3600, asleep=True)
    clocks.pass_time(5)
    watcher.look(mono, wall)
    warnings = [r.getMessage() for r in heard.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and warnings[0].startswith("The computer was asleep for 5h 00m")
    # Not counted as a stall: the computer, not the download, stopped
    assert flow.stalls == 0 and watcher.stall_count == 0
    assert watcher.sleeps and watcher.sleeps[0][0] == pytest.approx(5 * 3600)


def test_each_minute_says_how_fast_everything_goes(watcher, clocks, heard):
    a, b = watcher.begin("a.pdf"), watcher.begin("b.pdf")
    watcher._last_report = clocks.mono
    mono, wall = clocks.mono, clocks.wall
    clocks.pass_time(60)
    watcher.data(a, 60 * 1024 * 1024)
    watcher.data(b, 60 * 1024)
    watcher.look(mono, wall)
    assert lines(heard)[-1] == (
        "In the last 1m 00s: 2 in flight at 1.00 MiB/s in all; slowest b.pdf at "
        "1.00 KiB/s, fastest a.pdf at 1.00 MiB/s")


def test_a_files_time_is_accounted_for_in_one_line(watcher, clocks, heard):
    flow = watcher.begin("a.pdf", queued_wait=2.0, connect=0.5)
    clocks.pass_time(10)
    watcher.data(flow, 100)
    watcher.reconnected(flow, 100, "after ReadTimeout: the server sent the rest from 100 B (http 206)")
    clocks.pass_time(5)
    watcher.data(flow, 300)
    watcher.finished(watcher.end("a.pdf"), 300, finishing=3.2, cache_wait=3.0)
    assert lines(heard)[-2].startswith("a.pdf: reconnected at 100 B (after ReadTimeout")
    assert lines(heard)[-1] == (
        "a.pdf downloaded, 300 B: waited for a slot 2.0s, connected in 0.5s, "
        "transfer 15.0s, 1 reconnection, finishing 3.2s (waiting for the cache 3.0s)")


def test_the_terminal_never_sees_timing_lines():
    from humblebundle_downloader.logs import FileOnly

    keep = FileOnly()

    def make(name):
        return logging.LogRecord(name, logging.INFO, __file__, 1, "x", None, None)

    assert not keep.filter(make(watch.TIMING))
    assert keep.filter(make("humblebundle_downloader.download_library"))


###
# In a run
###
class TimedHumble(FakeHumble):
    """Records each request's timeout, and can cut a file's first
    transfer short the way a connection that went quiet ends"""

    def __init__(self, *args, cut=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.timeouts = []
        self.cut = dict(cut or {})

    def get(self, url, headers=None, stream=False, **kwargs):
        self.timeouts.append((url.split("?")[0], kwargs.get("timeout")))
        response = super().get(url, headers=headers, stream=stream, **kwargs)
        name = url.split("?")[0].rsplit("/", 1)[-1]
        if name in self.cut and url.startswith("https://cdn.example/"):
            after = self.cut.pop(name)
            whole = response.iter_content

            def cut_short(chunk_size=4096):
                # The first `after` bytes, then the connection goes
                for piece in whole(chunk_size):
                    yield piece[:after]
                    raise requests.exceptions.ConnectionError("Read timed out.")

            response.iter_content = cut_short
        return response


def test_every_request_has_a_timeout(tmp_path):
    fake = TimedHumble(*two_bundles())
    library(tmp_path, fake, jobs=2).start()
    cdn = {t for url, t in fake.timeouts if url.startswith("https://cdn.example/")}
    site = {t for url, t in fake.timeouts if not url.startswith("https://cdn.example/")}
    assert cdn == {DOWNLOAD_TIMEOUT}
    assert site == {SITE_TIMEOUT}


def test_a_run_accounts_for_each_files_time(tmp_path, heard):
    library(tmp_path, TimedHumble(*two_bundles()), jobs=2).start()
    timing = lines(heard)
    assert timing[0].startswith("Timing log for this run: 2 at once, giving up on a connection after 30s")
    finished = [line for line in timing if " downloaded, " in line]
    assert len(finished) == 4
    assert all("waited for a slot" in line and "finishing" in line for line in finished)
    assert "No stalls, reconnections or sleeps this run" in timing


def test_a_broken_connection_says_why_it_reconnected(tmp_path, heard):
    from .test_site_downloads import BODIES

    fake = TimedHumble(*two_bundles(), cut={"one.pdf": 8})
    dl = library(tmp_path, fake, jobs=1, retries=2)
    dl.start()
    assert (tmp_path / "lib/Bundle One/Book One/one.pdf").read_bytes() == BODIES["one.pdf"]
    timing = lines(heard)
    (reconnect,) = [line for line in timing if "reconnected" in line]
    assert reconnect.startswith("one.pdf: reconnected at ")
    assert "after ConnectionError: the server sent the rest from" in reconnect and "(http 206)" in reconnect
    assert any("one.pdf downloaded" in line and "1 reconnection" in line for line in timing)
    assert any(line.startswith("This run: 0 stalls, 1 reconnection") for line in timing)


def test_timing_goes_to_the_log_file_and_not_the_terminal(tmp_path, monkeypatch, capsys):
    import sys

    from humblebundle_downloader import cli as cli_module

    class Library:
        failed_files = []

        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            logging.getLogger("humblebundle_downloader.download_library").info("an ordinary line")
            watch.timing.info("a timing line")

    root = logging.getLogger()
    handler = logging.StreamHandler(sys.stderr)
    root.addHandler(handler)
    level = root.level
    root.setLevel(logging.INFO)
    monkeypatch.setattr("humblebundle_downloader.download_library.DownloadLibrary", Library)
    monkeypatch.setattr("humblebundle_downloader.tui.can_run", lambda: False)
    monkeypatch.setattr(sys, "argv", ["hbd", "-l", str(tmp_path), "-s", "x"])
    try:
        cli_module.cli()
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
        for h in list(root.handlers):
            if isinstance(h, logging.FileHandler):
                root.removeHandler(h)
                h.close()
    screen = capsys.readouterr().err
    assert "an ordinary line" in screen and "a timing line" not in screen
    (log_file,) = (tmp_path / ".hbd-logs").iterdir()
    text = log_file.read_text()
    assert "an ordinary line" in text and "a timing line" in text


def test_a_pause_is_not_a_stall(watcher, clocks, heard):
    flow = watcher.begin("a.pdf")
    watcher._last_report = clocks.mono
    watcher.set_paused(True)
    mono, wall = clocks.mono, clocks.wall
    clocks.pass_time(120)
    mono, wall = watcher.look(mono, wall)
    watcher.set_paused(False)
    clocks.pass_time(10)
    watcher.look(mono, wall)
    assert flow.stalls == 0 and not [line for line in lines(heard) if "no data" in line]


def test_time_is_split_between_the_network_and_the_drive(watcher, clocks, heard):
    a = watcher.begin("a.pdf")
    watcher._last_report = clocks.mono
    mono, wall = clocks.mono, clocks.wall
    clocks.pass_time(60)
    a.network, a.disk = 45.0, 15.0
    watcher.data(a, 60 * 1024 * 1024)
    watcher.look(mono, wall)
    assert lines(heard)[-1].endswith(
        "of the downloads' time, 75% went waiting on the network and 25% writing to the drive")
    watcher.finished(watcher.end("a.pdf"), 1, 0.1, 0.0)
    assert "(45.0s waiting on the network, 15.0s writing to the drive)" in lines(heard)[-1]


def test_downloads_read_64_kib_at_a_time_and_say_where_the_time_went(tmp_path, heard):
    from humblebundle_downloader.web import CHUNK_SIZE

    sizes = []
    fake = TimedHumble(*two_bundles())
    original = fake.get

    def get(url, headers=None, stream=False, **kwargs):
        response = original(url, headers=headers, stream=stream, **kwargs)
        if url.startswith("https://cdn.example/"):
            whole = response.iter_content

            def noted(chunk_size=4096):
                sizes.append(chunk_size)
                return whole(chunk_size)

            response.iter_content = noted
        return response

    fake.get = get
    library(tmp_path, fake, jobs=2).start()
    assert CHUNK_SIZE == 64 * 1024 and set(sizes) == {CHUNK_SIZE}
    finished = [line for line in lines(heard) if " downloaded, " in line]
    assert finished and all("waiting on the network" in line and "writing to the drive" in line
                            for line in finished)


def test_a_minute_with_nothing_downloading_says_what_the_run_waits_on(watcher, clocks, heard):
    watcher.describe_idle = lambda: "3 files waiting to start, 0 download slots in use"
    watcher._last_report = clocks.mono
    watcher._idle_since = clocks.mono
    mono, wall = clocks.mono, clocks.wall
    clocks.pass_time(61)
    watcher.look(mono, wall)
    said = [r.getMessage() for r in heard.records if r.name != watch.TIMING]
    assert said[-1] == "Nothing has downloaded for 1m 01s: 3 files waiting to start, 0 download slots in use"


def test_a_busy_minute_says_nothing_of_the_kind(watcher, clocks, heard):
    watcher.describe_idle = lambda: "should not be said"
    flow = watcher.begin("a.pdf")
    watcher._last_report = clocks.mono
    mono, wall = clocks.mono, clocks.wall
    clocks.pass_time(61)
    watcher.data(flow, 100)
    watcher.look(mono, wall)
    assert not [r for r in heard.records if "Nothing has downloaded" in r.getMessage()]
