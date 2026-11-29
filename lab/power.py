"""Read AC status without system changes.

Native Linux: read /sys/class/power_supply. WSL: the Linux side shows no power
supply, so ask the Windows host (GetSystemPowerStatus) through one read-only
PowerShell helper process. Unknown power always blocks a run (D-008).
"""
import base64
from enum import Enum
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time
import weakref

from .link import RunFailure


class ACState(Enum):
    ONLINE = "online"
    OFFLINE = "offline"
    UNKNOWN = "unknown"


def read_ac(root=Path("/sys/class/power_supply")):
    """Return ACState from Mains supplies. Fail closed on incomplete data.

    Battery status does not prove wall power. Only Mains supplies qualify.
    Read at most 128 entries and 64 bytes per attribute. Do not cache status.
    """
    def attribute(path):
        with path.open("rb") as stream:
            data = stream.read(65)
        if len(data) > 64:
            raise ValueError("Oversized power attribute")
        return data.decode("ascii").strip()

    try:
        states = []
        with os.scandir(root) as entries:
            for index, entry in enumerate(entries):
                if index >= 128:
                    return ACState.UNKNOWN
                path = Path(entry.path)
                kind = attribute(path / "type")
                if not kind:
                    return ACState.UNKNOWN
                if kind != "Mains":
                    continue
                online = attribute(path / "online")
                if online not in ("0", "1"):
                    return ACState.UNKNOWN
                states.append(online == "1")
        if not states:
            return ACState.UNKNOWN
        return ACState.ONLINE if any(states) else ACState.OFFLINE
    except (OSError, ValueError, UnicodeError):
        return ACState.UNKNOWN


def under_wsl(osrelease=Path("/proc/sys/kernel/osrelease")):
    """True on WSL 1 and WSL 2: the kernel release names Microsoft."""
    try:
        with osrelease.open("rb") as stream:
            return b"microsoft" in stream.read(256).lower()
    except OSError:
        return False


# GetSystemPowerStatus (kernel32): ACLineStatus 0 = offline, 1 = online, 255 = unknown.
# BatteryFlag 128 = no system battery (desktop), 255 = unknown; other values describe a battery.
# The script only reads. It prints "ready", then answers each request "q <n>" with one
# reading "power <n> <ACLineStatus> <BatteryFlag>". It ends when its input pipe closes.
HOST_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
trap { exit 3 }
Add-Type -Namespace LabPower -Name Host -MemberDefinition '[StructLayout(LayoutKind.Sequential)] public struct Status { public byte AC; public byte Battery; public byte Percent; public byte Saver; public int Life; public int Full; } [DllImport("kernel32.dll")] public static extern bool GetSystemPowerStatus(out Status s);'
$s = New-Object LabPower.Host+Status
$in = [Console]::In
$out = [Console]::Out
$out.WriteLine('ready')
$out.Flush()
while ($true) {
    $q = $in.ReadLine()
    if ($null -eq $q) { exit 0 }
    if ($q -notmatch '^q [0-9]{1,9}$') { exit 4 }
    $n = $q.Substring(2)
    if ([LabPower.Host]::GetSystemPowerStatus([ref]$s)) {
        $out.WriteLine("power $n $($s.AC) $($s.Battery)")
    } else {
        $out.WriteLine("power $n error")
    }
    $out.Flush()
}
"""
# The supported WSL setup mounts C: at /mnt/c. Only this absolute path is used: a program
# named powershell.exe earlier on the search path must not supply the reading (review round 2).
POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
INTERVAL = 0.5  # seconds between requests
MAX_AGE = 2.0  # an answer counts only when it is accepted at most this long after its request
STABLE_COUNT = 3  # admission needs this many consecutive AC-online answers
WINDOW = (STABLE_COUNT - 1) * INTERVAL  # they must span 1 s or more, first to last accepted answer
LINE_LIMIT = 64  # bytes in one helper line, line feed included


def host_command(executable=POWERSHELL):
    encoded = base64.b64encode(HOST_SCRIPT.encode("utf-16-le")).decode("ascii")
    return [executable, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]


def parse_host_line(line, seq):
    """Return (ACState, text) from the answer to request `seq`. Anything unexpected is UNKNOWN.

    The line must be complete (it ends in a line feed), at most LINE_LIMIT bytes, answer
    request `seq`, and hold two status bytes (0..255).
    """
    if not line.endswith(b"\n") or len(line) > LINE_LIMIT:
        return ACState.UNKNOWN, "incomplete or oversized host reading"
    parts = line.split()
    if len(parts) < 2 or parts[0] != b"power" or parts[1] != str(seq).encode():
        return ACState.UNKNOWN, "unreadable host reading or an answer to another request"
    if parts[2:] == [b"error"]:
        return ACState.UNKNOWN, "GetSystemPowerStatus failed"
    if len(parts) != 4 or not all(p.isdigit() and len(p) <= 3 for p in parts[2:]):
        return ACState.UNKNOWN, "unreadable host reading"
    ac, battery = int(parts[2]), int(parts[3])
    if ac > 255 or battery > 255:
        return ACState.UNKNOWN, "host reading out of range"
    state = {0: ACState.OFFLINE, 1: ACState.ONLINE}.get(ac, ACState.UNKNOWN)
    if battery == 128:
        text = "no system battery"
    elif battery == 255:
        text = "battery status unknown"
    else:
        text = "battery present"
    return state, text


class PowerReaderError(RuntimeError):
    """close() cannot confirm that the helper process and its reader thread stopped."""


class _Bad(Exception):
    def __init__(self, state, detail):
        super().__init__(detail)
        self.state = state
        self.detail = detail


def _stop_helper(process):
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


class WindowsHostPower:
    """AC source for WSL: the Windows host's own power status, by request and answer.

    One reader thread sends a numbered request and waits for the matching answer. It sends
    the next request `interval` after it accepted the previous answer. Freshness uses this
    object's monotonic clock, read under the lock when the answer is counted: an answer
    counts only when it is accepted at most `max_age` after its request, and at most
    `max_age` after the request of the previous accepted answer (no gap without a fresh
    reading). So neither a delayed answer nor a delayed reader can pass as fresh.
    The first problem (an offline or unknown answer, a late or missing answer, garbage, a
    stopped helper) is kept until close(): a later online answer never erases it.
    admit() returns ONLINE only after `stable` consecutive AC-online answers that span at
    least (stable - 1) * interval from the first to the last accepted answer, the newest
    one requested after admit() began. A call returns the current state.
    Call close() to stop the helper; it raises PowerReaderError when it cannot confirm that.
    """
    def __init__(self, command=None, max_age=MAX_AGE, start_timeout=10.0, interval=INTERVAL,
                 stable=STABLE_COUNT, clock=time.monotonic):
        self.command = host_command() if command is None else command
        self.max_age = max_age
        self.start_timeout = start_timeout
        self.interval = interval
        self.stable = stable
        self.clock = clock
        self.lock = threading.Condition()
        self.answers = 0  # consecutive AC-online answers since the start
        self.newest = None  # request time of the newest AC-online answer
        self.first_accepted = None  # guard-clock time when the first AC-online answer was accepted
        self.last_accepted = None  # ... and when the newest one was accepted
        self.bad = None  # (ACState, detail) of the first problem, kept until close()
        self.closed = False
        self.process = None
        self.thread = None
        self.detail = "Windows host power not read yet"
        self._stop = threading.Event()
        self._finalizer = None

    def _fail(self, state, detail):  # call with the lock held
        if self.bad is None:
            self.bad = (state, detail)
        self.lock.notify_all()

    def _accept(self, sent, text):
        """Count one AC-online answer to the request sent at `sent`. Return the acceptance time.
        Raise _Bad when the answer is late, or when the previous reading expired before it."""
        with self.lock:
            now = self.clock()
            if now - sent > self.max_age:
                raise _Bad(ACState.UNKNOWN, f"a Windows host power answer was accepted {now - sent:.3f} s "
                                            f"after its request (limit {self.max_age:g} s)")
            if self.newest is not None and now - self.newest > self.max_age:
                raise _Bad(ACState.UNKNOWN, f"no fresh Windows host power reading for {now - self.newest:.3f} s "
                                            f"(limit {self.max_age:g} s)")
            self.answers += 1
            self.newest = sent
            if self.first_accepted is None:
                self.first_accepted = now
            self.last_accepted = now
            self.detail = f"Windows host: AC online, {text}"
            self.lock.notify_all()
            return now

    def _admissible(self, begin):  # call with the lock held
        return (self.answers >= self.stable and self.newest is not None and self.newest >= begin
                and self.last_accepted - self.first_accepted >= (self.stable - 1) * self.interval)

    def _start(self):  # call with the lock held
        try:
            self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            self._fail(ACState.UNKNOWN, f"cannot start {self.command[0]} to read Windows host power")
            return
        self._finalizer = weakref.finalize(self, _stop_helper, self.process)
        self.thread = threading.Thread(target=self._poll, daemon=True)
        self.thread.start()

    def _poll(self):
        """Reader thread. It alone uses the helper pipes, and it closes them when it ends."""
        process = self.process
        output = process.stdout.fileno()
        buffer = b""

        def line_by(deadline):
            nonlocal buffer
            while b"\n" not in buffer:
                if len(buffer) >= LINE_LIMIT:
                    raise _Bad(ACState.UNKNOWN, "oversized Windows host power line")
                left = deadline - self.clock()
                if left <= 0 or self._stop.is_set():
                    return None
                if select.select([output], [], [], min(left, 0.1))[0]:
                    chunk = os.read(output, 256)
                    if not chunk:
                        raise _Bad(ACState.UNKNOWN, "the Windows host power reader stopped")
                    buffer += chunk
            line, _, buffer = buffer.partition(b"\n")
            return line + b"\n"

        try:
            ready = line_by(self.clock() + self.start_timeout)
            if ready is None and self._stop.is_set():
                return
            if ready is None or ready.strip() != b"ready":
                raise _Bad(ACState.UNKNOWN, "no ready line from the Windows host power helper")
            seq = 0
            while not self._stop.is_set():
                seq += 1
                sent = self.clock()
                process.stdin.write(f"q {seq}\n".encode("ascii"))
                process.stdin.flush()
                line = line_by(sent + self.max_age)
                if self._stop.is_set():
                    return
                if line is None:
                    raise _Bad(ACState.UNKNOWN, f"no Windows host power answer within {self.max_age:g} s")
                state, text = parse_host_line(line, seq)
                if buffer:
                    raise _Bad(ACState.UNKNOWN, "unrequested Windows host power output")
                if state is not ACState.ONLINE:
                    raise _Bad(state, f"Windows host: AC {state.value}, {text}")
                accepted = self._accept(sent, text)
                self._stop.wait(max(accepted + self.interval - self.clock(), 0))
        except _Bad as exc:
            with self.lock:
                self._fail(exc.state, exc.detail)
        except (OSError, ValueError) as exc:
            with self.lock:
                self._fail(ACState.UNKNOWN, f"the Windows host power reader stopped ({type(exc).__name__})")
        finally:
            for stream in (process.stdin, process.stdout):
                try:
                    stream.close()  # the helper ends when its input closes
                except OSError:
                    pass
            with self.lock:
                if not self.closed:
                    self._fail(ACState.UNKNOWN, "the Windows host power reader stopped")

    def _state(self):  # call with the lock held
        if self.closed:
            self.detail = "the Windows host power reader is closed"
            return ACState.UNKNOWN
        if self.bad is not None:
            self.detail = self.bad[1]
            return self.bad[0]
        if self.newest is None:
            self.detail = "no Windows host power reading"
            return ACState.UNKNOWN
        if self.clock() - self.newest > self.max_age:
            self._fail(ACState.UNKNOWN, f"the newest Windows host power reading is older than {self.max_age:g} s")
            self.detail = self.bad[1]
            return ACState.UNKNOWN
        return ACState.ONLINE

    def __call__(self):
        """Return the current state. The first call starts the helper and waits for one answer."""
        with self.lock:
            if self.process is None and self.bad is None and not self.closed:
                self._start()
                deadline = self.clock() + self.start_timeout
                while self.newest is None and self.bad is None and self.clock() < deadline:
                    self.lock.wait(min(0.1, max(deadline - self.clock(), 0)))
            return self._state()

    def admit(self, timeout=None, cancel=None):
        """Return ONLINE only after `stable` consecutive AC-online answers that span at least
        (stable - 1) * interval, the newest one requested after this call began. Wait at most
        `timeout` (capped by start_timeout). Return UNKNOWN at once when `cancel()` is true."""
        timeout = self.start_timeout if timeout is None else max(min(timeout, self.start_timeout), 0)
        with self.lock:
            begin = self.clock()
            deadline = begin + timeout
            if self.process is None and self.bad is None and not self.closed:
                self._start()
            while not self.closed and self.bad is None:
                if cancel is not None and cancel():
                    self.detail = "the admission check stopped: a stop was requested"
                    return ACState.UNKNOWN
                if self._admissible(begin):
                    break
                left = deadline - self.clock()
                if left <= 0:
                    self.detail = (f"no {self.stable} consecutive AC-online Windows host readings over "
                                   f"{(self.stable - 1) * self.interval:g} s within {timeout:g} s")
                    return ACState.UNKNOWN
                self.lock.wait(min(0.1, left))
            return self._state()

    def close(self):
        """Stop the helper and the reader thread. Raise PowerReaderError when not confirmed."""
        with self.lock:
            self.closed = True  # from now on every call returns UNKNOWN
            self.lock.notify_all()
        self._stop.set()
        problems = []
        if self.thread is not None:
            self.thread.join(3)
            if self.thread.is_alive():
                problems.append("the power reader thread still runs")
        if self.process is not None:
            try:
                self.process.wait(timeout=1)  # it ends when the reader thread closes its input
            except subprocess.TimeoutExpired:
                self.process.kill()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    problems.append(f"the power helper (PID {self.process.pid}) did not exit")
        if self._finalizer is not None and not problems:
            self._finalizer.detach()
        if problems:
            raise PowerReaderError("; ".join(problems))


def default_source():
    """Return the AC source for this computer: the Windows host under WSL, else sysfs."""
    return WindowsHostPower() if under_wsl() else read_ac


class WallPowerGuard:
    """Check the source at each callback. Keep the first failure until disposal.

    Admission phases (before_connect, before_launch) use source.admit(timeout) when the
    source type has it (the Windows host reader: stable, fresh answers); else they call
    source(). `deadline` (monotonic) limits an admission wait; the runner sets it to the
    end of the run budget. `cancel` (None, or a function without arguments) ends an
    admission wait at once when it returns true; the supervisor sets it for a stop signal.
    The source must not change system state.
    This callback never signals, polls, waits for, or reaps the child process.
    The runner owns process cleanup and calls close() after the run.
    Create a new guard for a new run. Unknown power always fails; there is no bypass.
    """
    def __init__(self, source=None):
        self.source = default_source() if source is None else source
        self.failure = None
        self.deadline = None
        self.cancel = None

    def __call__(self, phase, process):
        if phase not in ("before_connect", "before_launch", "poll"):
            raise ValueError("Unknown guard phase")
        if self.failure is not None:
            raise self.failure
        try:
            admit = getattr(type(self.source), "admit", None)
            if phase != "poll" and admit is not None:
                left = None if self.deadline is None else max(self.deadline - time.monotonic(), 0)
                state = admit(self.source, left, cancel=self.cancel)
            else:
                state = self.source()
        except Exception:
            state = ACState.UNKNOWN
        if state is ACState.ONLINE:
            return
        status = "offline" if state is ACState.OFFLINE else "unknown"
        code = "ac_lost" if phase == "poll" else "ac_unavailable"
        source = getattr(self.source, "detail", None)
        source = f" ({source})" if isinstance(source, str) else ""
        self.failure = RunFailure(code, f"AC source is {status} at {phase}{source}. "
                                        "Start a new run after AC checks pass.")
        raise self.failure

    def close(self):
        close = getattr(self.source, "close", None)
        if close is not None:
            close()


def main():
    """`python3 -m lab.power`: print the AC state. Exit 0 only on wall power (stable, fresh readings)."""
    source = default_source()
    try:
        admit = getattr(type(source), "admit", None)
        state = admit(source) if admit is not None else source()
    except Exception:
        state = ACState.UNKNOWN
    finally:
        close = getattr(source, "close", None)
        if close is not None:
            try:
                close()
            except Exception as exc:
                print(f"AC check cleanup failed: {exc}")
                state = ACState.UNKNOWN
    detail = getattr(source, "detail", None) or "Linux /sys/class/power_supply"
    print(f"AC {state.value} ({detail})")
    return 0 if state is ACState.ONLINE else 1


if __name__ == "__main__":
    sys.exit(main())
