"""Where a run's time goes, for the log file.

The ordinary log says what happened: a file finished, a connection was
reset, a run stopped. This says why it took as long as it did, so a
slow or stop-start run can be explained from its log alone:

- each file's time split into waiting for a free slot, connecting,
  transferring (and how much of that was stalled, with no data), and
  finishing (moving it into place and recording it in the cache)
- downloads that go quiet, and when they get going again
- when the computer was asleep, which stalls every download at once
- what the server answered each time a download picked back up
- how long writing the cache took, and who waited on it
- once a minute, how fast everything in flight is going

All of it goes to the timing logger, which only the run's log file
hears: the terminal and the interface stay as they were. Being asleep
is the exception, worth a line wherever the log is shown.
"""
import datetime
import logging
import threading
import time
from dataclasses import dataclass, field

from .formatting import _human_duration, _human_size

TIMING = "humblebundle_downloader.timing"
timing = logging.getLogger(TIMING)
logger = logging.getLogger("humblebundle_downloader.download_library")

# Seconds between the watcher's looks
TICK = 5.0
# A download with no data for this long is stalled
STALL_AFTER = 30.0
# Seconds between throughput reports
REPORT_EVERY = 60.0
# The clocks drifting apart by more than this between two looks means
# the computer was asleep, not just busy
ASLEEP_AFTER = 20.0


class FileOnly(logging.Filter):
    """For every handler but the log file's: keeps timing lines out"""

    def filter(self, record):
        return not record.name.startswith(TIMING)


@dataclass
class Flow:
    """One download in flight"""

    name: str
    started: float
    queued_wait: float = 0.0
    connect: float = 0.0
    bytes: int = 0
    # Bytes and time at the latest (re)connection, to say how far a
    # connection got before it broke
    since_bytes: int = 0
    since: float = 0.0
    last_data: float = 0.0
    stalled_since: object = None
    stalls: int = 0
    stalled: float = 0.0
    resets: int = 0
    # Seconds spent waiting for the network, and writing to the drive
    network: float = 0.0
    disk: float = 0.0
    samples: list = field(default_factory=list)


class Watch:
    """Keeps an eye on the downloads in flight. Safe from every thread;
    data() is called once per chunk, so it does next to nothing"""

    def __init__(self, tick=TICK, stall_after=STALL_AFTER, report_every=REPORT_EVERY,
                 asleep_after=ASLEEP_AFTER, clock=time.monotonic, wall=time.time):
        self.tick = tick
        self.stall_after = stall_after
        self.report_every = report_every
        self.asleep_after = asleep_after
        self.clock = clock
        self.wall = wall
        self.flows = {}
        self._lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()
        self.sleeps = []                 # (seconds, when it began)
        self.stall_count = 0
        self.reset_count = 0
        self._last_report = None
        self._report_bytes = {}
        self._report_waits = {}
        # Paused by hand: quiet then is not a stall
        self.paused = False
        # What the run is waiting on when nothing downloads: a function
        # the engine supplies, returning a sentence
        self.describe_idle = None
        self._idle_since = None

    def set_paused(self, paused):
        self.paused = paused
        if not paused:
            now = self.clock()
            with self._lock:
                for flow in self.flows.values():
                    flow.stalled_since = None
                    flow.last_data = now

    # -- each download ---------------------------------------------

    def begin(self, name, queued_wait=0.0, connect=0.0, already=0):
        now = self.clock()
        flow = Flow(name, now, queued_wait, connect, already, already, now, now)
        with self._lock:
            self.flows[name] = flow
            self._idle_since = None
        return flow

    def data(self, flow, total):
        """Bytes arrived: total is what the part file now holds"""
        now = self.clock()
        if flow.stalled_since is not None:
            # stalled_since is when the data stopped, not when the
            # watcher noticed
            quiet = now - flow.stalled_since
            flow.stalled += quiet
            flow.stalled_since = None
            timing.info("{0}: data again after {1} with none, at {2}".format(
                flow.name, _seconds(quiet), _human_size(total)))
        flow.bytes = total
        flow.last_data = now

    def reconnected(self, flow, already, how):
        """A connection broke and another took its place"""
        now = self.clock()
        flow.resets += 1
        with self._lock:
            self.reset_count += 1
        timing.info(
            "{name}: reconnected at {at} ({how}); the connection before got "
            "{got} in {secs}".format(
                name=flow.name, at=_human_size(already), how=how,
                got=_human_size(max(0, flow.bytes - flow.since_bytes)),
                secs=_seconds(now - flow.since)))
        if flow.stalled_since is not None:
            flow.stalled += now - flow.stalled_since
            flow.stalled_since = None
        flow.since, flow.since_bytes, flow.bytes, flow.last_data = now, already, already, now

    def end(self, name):
        with self._lock:
            flow = self.flows.pop(name, None)
            if not self.flows:
                self._idle_since = self.clock()
        if flow is not None and flow.stalled_since is not None:
            flow.stalled += self.clock() - flow.stalled_since
            flow.stalled_since = None
        return flow

    def finished(self, flow, size, finishing, cache_wait, ok=True, how="downloaded"):
        """The one line that accounts for a file's whole time"""
        if flow is None:
            return
        transfer = max(0.0, flow.last_data - flow.started)
        parts = [
            "waited for a slot {0}".format(_seconds(flow.queued_wait)),
            "connected in {0}".format(_seconds(flow.connect)),
            "transfer {0}".format(_seconds(transfer)),
        ]
        if flow.network or flow.disk:
            parts[-1] += " ({0} waiting on the network, {1} writing to the drive)".format(
                _seconds(flow.network), _seconds(flow.disk))
        if flow.stalls:
            parts[-1] += " ({0} stall{1}, {2} with no data)".format(
                flow.stalls, "" if flow.stalls == 1 else "s", _seconds(flow.stalled))
        if flow.resets:
            parts.append("{0} reconnection{1}".format(flow.resets, "" if flow.resets == 1 else "s"))
        if ok:
            parts.append("finishing {0}{1}".format(
                _seconds(finishing),
                " (waiting for the cache {0})".format(_seconds(cache_wait)) if cache_wait >= 0.05 else ""))
        timing.info("{name} {how}, {size}: {parts}".format(
            name=flow.name, how=how, size=_human_size(size), parts=", ".join(parts)))

    # -- the watcher ---------------------------------------------------

    def start(self):
        if self._thread is not None:
            return
        self._stop.clear()
        self._last_report = self.clock()
        self._idle_since = self._last_report
        self._thread = threading.Thread(target=self._run, name="hbd-watch", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def _run(self):
        mono, wall = self.clock(), self.wall()
        while not self._stop.wait(self.tick):
            mono, wall = self.look(mono, wall)

    def look(self, last_mono, last_wall):
        """One look: returns the clocks' readings for the next"""
        now, wall = self.clock(), self.wall()
        self._check_asleep(now - last_mono, wall - last_wall, last_wall)
        self._check_stalls(now)
        if now - self._last_report >= self.report_every:
            self._report(now)
        return now, wall

    def _check_asleep(self, mono_gap, wall_gap, since):
        # The monotonic clock stops while the computer sleeps; the wall
        # clock does not. Asleep shows as the wall clock racing ahead
        missed = wall_gap - mono_gap
        if missed < self.asleep_after:
            return
        began = datetime.datetime.fromtimestamp(since).strftime("%H:%M")
        self.sleeps.append((missed, began))
        logger.warning(
            "The computer was asleep for {0}, from about {1}: downloads in "
            "flight lost their connections and will pick back up".format(
                _human_duration(missed), began))
        # Nothing was stalled while asleep: start every clock afresh
        now = self.clock()
        with self._lock:
            for flow in self.flows.values():
                flow.stalled_since = None
                flow.last_data = now

    def _check_stalls(self, now):
        if self.paused:
            return
        with self._lock:
            flows = list(self.flows.values())
        for flow in flows:
            if flow.stalled_since is None and now - flow.last_data >= self.stall_after:
                flow.stalled_since = flow.last_data
                flow.stalls += 1
                with self._lock:
                    self.stall_count += 1
                timing.info("{0}: no data for {1}, at {2} after {3} in flight".format(
                    flow.name, _seconds(now - flow.last_data), _human_size(flow.bytes),
                    _seconds(now - flow.started)))

    def _report(self, now):
        elapsed = now - self._last_report
        self._last_report = now
        with self._lock:
            flows = list(self.flows.values())
            idle_since = self._idle_since
        if not flows:
            self._report_bytes = {}
            self._report_waits = {}
            # Nothing downloading for a while is worth saying, on screen
            # too: silence while the run does not end is what makes a
            # wait look like a hang
            if idle_since is not None and now - idle_since >= self.report_every and self.describe_idle:
                try:
                    said = self.describe_idle()
                except Exception:
                    said = None
                if said:
                    logger.info("Nothing has downloaded for {0}: {1}".format(
                        _human_duration(now - idle_since), said))
            return
        if elapsed <= 0:
            return
        rates = []
        network = disk = 0.0
        for flow in flows:
            before = self._report_bytes.get(flow.name, flow.since_bytes)
            rates.append(((flow.bytes - before) / elapsed, flow))
            net_before, disk_before = self._report_waits.get(flow.name, (0.0, 0.0))
            network += flow.network - net_before
            disk += flow.disk - disk_before
        self._report_bytes = {flow.name: flow.bytes for flow in flows}
        self._report_waits = {flow.name: (flow.network, flow.disk) for flow in flows}
        total = sum(max(0, rate) for rate, _ in rates)
        rates.sort(key=lambda item: item[0])
        stalled = sum(1 for _, flow in rates if flow.stalled_since is not None)
        slowest_rate, slowest = rates[0]
        fastest_rate, fastest = rates[-1]
        busy = network + disk
        timing.info(
            "In the last {secs}: {n} in flight at {total}/s in all{stalled}; slowest "
            "{slow} at {slow_rate}/s, fastest {fast} at {fast_rate}/s{split}".format(
                secs=_seconds(elapsed), n=len(flows), total=_human_size(total),
                stalled=", {0} stalled".format(stalled) if stalled else "",
                slow=slowest.name, slow_rate=_human_size(max(0, slowest_rate)),
                fast=fastest.name, fast_rate=_human_size(max(0, fastest_rate)),
                split="; of the downloads' time, {0:.0f}% went waiting on the network "
                      "and {1:.0f}% writing to the drive".format(
                          100 * network / busy, 100 * disk / busy) if busy > 0 else ""))

    def summary(self):
        if not (self.sleeps or self.stall_count or self.reset_count):
            timing.info("No stalls, reconnections or sleeps this run")
            return
        timing.info("This run: {stalls} stall{s1}, {resets} reconnection{s2}, {sleeps}".format(
            stalls=self.stall_count, s1="" if self.stall_count == 1 else "s",
            resets=self.reset_count, s2="" if self.reset_count == 1 else "s",
            sleeps=("asleep {0} time{1}, {2} in all".format(
                len(self.sleeps), "" if len(self.sleeps) == 1 else "s",
                _human_duration(sum(s for s, _ in self.sleeps)))
                if self.sleeps else "never asleep")))


def _seconds(value):
    if value < 60:
        return "{0:.1f}s".format(value)
    return _human_duration(value)
