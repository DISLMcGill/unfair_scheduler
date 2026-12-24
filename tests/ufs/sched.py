"""The scheduler under test: loader lifecycle, health checks, kernel log."""

import errno
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import REPO

SCX_SYSFS = Path("/sys/kernel/sched_ext")
OPS_NAME = "weightedcg"
LOADER = "scx_weightedcg"

# 'sched_ext: BPF scheduler "weightedcg" disabled (runnable task stall)'
EJECT_RE = re.compile(r'sched_ext: BPF scheduler "(?P<ops>[^"]+)" disabled \((?P<why>[^)]*)\)')


def sched_ext_available() -> bool:
    return (SCX_SYSFS / "state").exists()


def state() -> str:
    try:
        return (SCX_SYSFS / "state").read_text().strip()
    except FileNotFoundError:
        return "unavailable"


def ops() -> str:
    try:
        return (SCX_SYSFS / "root" / "ops").read_text().strip()
    except (FileNotFoundError, OSError):
        return ""


class Kmsg:
    """Kernel log records written after the cursor was created (/dev/kmsg)."""

    def __init__(self):
        self.fd = os.open("/dev/kmsg", os.O_RDONLY | os.O_NONBLOCK)
        os.lseek(self.fd, 0, os.SEEK_END)
        self.lines = []

    def read(self):
        while True:
            try:
                rec = os.read(self.fd, 8192)
            except BlockingIOError:
                break
            except OSError as e:
                if e.errno == errno.EPIPE:  # records were overwritten, continue
                    continue
                raise
            if not rec:
                break
            # "prio,seq,usec,flags;message\n continuation lines"
            text = rec.decode(errors="replace")
            self.lines.append(text.split(";", 1)[-1].split("\n", 1)[0])
        return self.lines

    def ejections(self):
        return [m.groupdict() for line in self.read() if (m := EJECT_RE.search(line))]

    def close(self):
        os.close(self.fd)


class LoaderOutput:
    """The loader's stdout, line by line with arrival time, also written to a log."""

    SEQ_RE = re.compile(r"^\[SEQ\s+(\d+)")

    def __init__(self, stream, log_path: Path):
        self.lines = []  # (monotonic time, line)
        self.log_path = log_path
        self._thread = threading.Thread(target=self._pump, args=(stream,), daemon=True)
        self._thread.start()

    def _pump(self, stream):
        with open(self.log_path, "w") as log:
            for raw in iter(stream.readline, b""):
                line = raw.decode(errors="replace").rstrip("\n")
                self.lines.append((time.monotonic(), line))
                log.write(line + "\n")
                log.flush()

    def join(self, timeout=5):
        self._thread.join(timeout)

    def text(self):
        return "\n".join(line for _, line in self.lines)

    def seq_times(self, since=0.0, until=float("inf")):
        """Arrival times of the statistics blocks ("[SEQ n ...]")."""
        return [t for t, line in self.lines if since <= t <= until and self.SEQ_RE.match(line)]

    def last_block(self):
        return parse_blocks(self.text())[-1:] or [{}]


def parse_blocks(text: str):
    """Parse the loader's statistics blocks into dicts.

    "WQ         hint:     3  reuse:     1" becomes
    {"WQ": {"hint": 3, "reuse": 1}}. LOCK HINT is cumulative, the other
    lines are per interval (see scx_weightedcg.c).
    """
    blocks, cur = [], None
    for line in text.splitlines():
        m = LoaderOutput.SEQ_RE.match(line)
        if m:
            cur = {"seq": int(m.group(1))}
            blocks.append(cur)
            continue
        if cur is None or ":" not in line or line.startswith("CGRP LAT"):
            continue
        head = re.match(r"^([A-Z][A-Z ]*?)\s{2,}|^([A-Z][A-Z ]*?)\s+(?=[a-z])", line)
        if not head:
            continue
        name = (head.group(1) or head.group(2)).strip()
        fields = dict(re.findall(r"([a-z][a-z -]*?):\s*(-?\d+(?:\.\d+)?)", line[head.end():]))
        cur[name] = {k.strip(): (float(v) if "." in v else int(v)) for k, v in fields.items()}
    return blocks


class Scheduler:
    """Runs the loader (scx_weightedcg) as a child of the test driver.

    The loader is time-sensitive wherever it runs, so it keeps printing statistics
    under time-sensitive saturation.
    """

    def __init__(self, artifacts: Path, args=(), repo: Path = REPO):
        self.repo = Path(repo)
        self.args = list(args)
        self.artifacts = artifacts
        self.proc = None
        self.out = None
        self.kmsg = None
        self.starts = 0  # each start gets its own loader-N.log and kmsg-N.log

    @property
    def binary(self):
        return self.repo / LOADER

    def start(self, timeout=30.0):
        if not self.binary.exists():
            raise RuntimeError(f"{self.binary} not built: run 'make build loader'")
        if state() != "disabled":
            raise RuntimeError(f"sched_ext is {state()!r} (ops {ops()!r}): another scheduler is loaded")
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.starts += 1
        self.kmsg = Kmsg()
        # SIGINT when the driver dies: the scheduler is unloaded, background runs again
        deathsig = ["setpriv", "--pdeathsig", "INT", "--"] if shutil.which("setpriv") else []
        self.proc = subprocess.Popen(
            [*deathsig, str(self.binary), *self.args],
            cwd=self.repo,  # the loader runs ./clear_traces.sh
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # a ^C of the test run is handled by stop()
        )
        self.out = LoaderOutput(self.proc.stdout, self.artifacts / f"loader-{self.starts}.log")
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                self.out.join()
                raise RuntimeError(f"loader exited with {self.proc.returncode}:\n{self.out.text()}")
            if state() == "enabled" and ops() == OPS_NAME:
                return self
            time.sleep(0.05)
        raise RuntimeError(f"scheduler not enabled after {timeout}s (state {state()!r}):\n{self.out.text()}")

    def problems(self):
        """Why the scheduler is not healthy, or [] if it is (or was stopped on purpose)."""
        if self.proc is None:
            return []
        why = []
        if self.proc is not None and self.proc.poll() is not None:
            why.append(f"loader exited with {self.proc.returncode}")
        if state() != "enabled" or ops() != OPS_NAME:
            why.append(f"sched_ext state {state()!r}, ops {ops()!r}")
        if self.kmsg is not None:
            for e in self.kmsg.ejections():
                why.append(f'kernel: scheduler "{e["ops"]}" disabled ({e["why"]})')
        return why

    def assert_healthy(self, context=""):
        why = self.problems()
        assert not why, f"scheduler ejected{' ' + context if context else ''}: {'; '.join(why)}\n{self.exit_report()}"

    def counters(self, timeout=10.0):
        """The next complete statistics block of the loader (printed every 2 s).
        LOCK HINT is cumulative since the scheduler was loaded."""
        n0 = len(self.out.seq_times())
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            blocks = parse_blocks(self.out.text())
            # complete once it has every counter line of the block before it
            if len(blocks) > max(n0, 1) and blocks[-2].keys() <= blocks[-1].keys():
                return blocks[-1]
            time.sleep(0.1)
        raise RuntimeError(f"no statistics from the loader within {timeout}s:\n{self.out.text()[-2000:]}")

    def exit_report(self):
        """The loader's exit message and the kernel log around the ejection."""
        lines = []
        if self.out is not None:
            lines += [line for _, line in self.out.lines if "EXIT" in line or "sched_ext" in line or "Error" in line]
        if self.kmsg is not None:
            lines += [line for line in self.kmsg.read() if "sched_ext" in line]
        return "\n".join(lines[-60:])

    def stop(self, timeout=15.0):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.out.join()
        end = time.monotonic() + timeout
        while state() not in ("disabled", "unavailable") and time.monotonic() < end:
            time.sleep(0.05)
        if self.kmsg is not None:
            (self.artifacts / f"kmsg-{self.starts}.log").write_text("\n".join(self.kmsg.read()) + "\n")
            self.kmsg.close()
            self.kmsg = None
        self.proc = None

    def restart(self):
        self.stop()
        return self.start()
