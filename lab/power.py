"""Read AC status without system changes.

Native Linux: read /sys/class/power_supply. WSL: the Linux side shows no power
supply, so ask the Windows host (GetSystemPowerStatus) through one read-only
PowerShell helper process. Unknown power always blocks a run (D-008).
"""
import base64
from enum import Enum
import os
from pathlib import Path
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
# The script only reads. It prints one line every 0.5 s and ends when its output pipe closes.
HOST_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
trap { exit 3 }
Add-Type -Namespace LabPower -Name Host -MemberDefinition '[StructLayout(LayoutKind.Sequential)] public struct Status { public byte AC; public byte Battery; public byte Percent; public byte Saver; public int Life; public int Full; } [DllImport("kernel32.dll")] public static extern bool GetSystemPowerStatus(out Status s);'
$s = New-Object LabPower.Host+Status
$end = (Get-Date).AddHours(25)
while ((Get-Date) -lt $end) {
    if ([LabPower.Host]::GetSystemPowerStatus([ref]$s)) {
        [Console]::Out.WriteLine("power $($s.AC) $($s.Battery)")
    } else {
        [Console]::Out.WriteLine("power error")
    }
    [Console]::Out.Flush()
    Start-Sleep -Milliseconds 500
}
"""
POWERSHELL = ("powershell.exe", "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")


def host_command(executable):
    encoded = base64.b64encode(HOST_SCRIPT.encode("utf-16-le")).decode("ascii")
    return [executable, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]


def parse_host_line(line):
    """Return (ACState, battery text) from one helper line. Anything unexpected is UNKNOWN."""
    parts = line.split()
    if len(parts) != 3 or parts[0] != b"power" or not all(p.isdigit() and len(p) <= 3 for p in parts[1:]):
        return ACState.UNKNOWN, "unreadable host reading"
    ac, battery = int(parts[1]), int(parts[2])
    state = {0: ACState.OFFLINE, 1: ACState.ONLINE}.get(ac, ACState.UNKNOWN)
    if battery == 128:
        text = "no system battery"
    elif battery == 255:
        text = "battery status unknown"
    else:
        text = "battery present"
    return state, text


def _stop_helper(process):
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


class WindowsHostPower:
    """AC source for WSL: the Windows host's own power status, read continuously.

    One helper process prints a reading every 0.5 s. A call returns the newest reading.
    The first call waits up to `start_timeout` for it. A reading older than `max_age`,
    a helper that cannot start or has ended, or an unreadable line returns UNKNOWN.
    Call close() to stop the helper; the runner does this after each run.
    """
    def __init__(self, command=None, max_age=3.0, start_timeout=10.0, clock=time.monotonic):
        self.commands = [command] if command is not None else [host_command(name) for name in POWERSHELL]
        self.max_age = max_age
        self.start_timeout = start_timeout
        self.clock = clock
        self.lock = threading.Condition()
        self.reading = None  # (ACState, battery text, clock time)
        self.ended = False
        self.process = None
        self.detail = "Windows host power not read yet"
        self._finalizer = None
        self.thread = None

    def _start(self):
        for command in self.commands:
            try:
                self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                stderr=subprocess.DEVNULL, start_new_session=True)
                break
            except OSError:
                continue
        if self.process is None:
            self.ended = True
            self.detail = "cannot start powershell.exe to read Windows host power"
            return
        self._finalizer = weakref.finalize(self, _stop_helper, self.process)
        self.thread = threading.Thread(target=self._read, args=(self.process.stdout,), daemon=True)
        self.thread.start()

    def _read(self, stream):
        try:
            while True:
                line = stream.readline(128)
                if not line:
                    break
                state, text = parse_host_line(line)
                with self.lock:
                    self.reading = (state, text, self.clock())
                    self.lock.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            stream.close()
        with self.lock:
            self.ended = True
            self.lock.notify_all()

    def __call__(self):
        with self.lock:
            if self.process is None and not self.ended:
                self._start()
                deadline = self.clock() + self.start_timeout
                while self.reading is None and not self.ended and self.clock() < deadline:
                    self.lock.wait(min(0.1, max(deadline - self.clock(), 0)))
            if self.ended:
                if self.process is not None:
                    self.detail = "the Windows host power reader stopped"
                return ACState.UNKNOWN
            if self.reading is None:
                self.detail = "no Windows host power reading"
                return ACState.UNKNOWN
            state, text, when = self.reading
            if self.clock() - when > self.max_age:
                self.detail = f"the newest Windows host power reading is older than {self.max_age:g} s"
                return ACState.UNKNOWN
            self.detail = f"Windows host: AC {state.value}, {text}"
            return state

    def close(self):
        with self.lock:
            self.ended = True  # from now on every call returns UNKNOWN
        if self._finalizer is not None:
            self._finalizer()
        if self.thread is not None:
            self.thread.join(2)  # the reader sees end of file after the helper stops


def default_source():
    """Return the AC source for this computer: the Windows host under WSL, else sysfs."""
    return WindowsHostPower() if under_wsl() else read_ac


class WallPowerGuard:
    """Check source() at each callback. Keep the first failure until disposal.

    The source must return ACState promptly. It must not change system state.
    This callback never signals, polls, waits for, or reaps the child process.
    The runner owns process cleanup and calls close() after the run.
    Create a new guard for a new run. Unknown power always fails; there is no bypass.
    """
    def __init__(self, source=None):
        self.source = default_source() if source is None else source
        self.failure = None

    def __call__(self, phase, process):
        if phase not in ("before_connect", "before_launch", "poll"):
            raise ValueError("Unknown guard phase")
        if self.failure is not None:
            raise self.failure
        try:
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
    """`python3 -m lab.power`: print the AC state. Exit 0 only on wall power (check before sitl-up)."""
    source = default_source()
    try:
        state = source()
    except Exception:
        state = ACState.UNKNOWN
    finally:
        close = getattr(source, "close", None)
        if close is not None:
            close()
    detail = getattr(source, "detail", None) or "Linux /sys/class/power_supply"
    print(f"AC {state.value} ({detail})")
    return 0 if state is ACState.ONLINE else 1


if __name__ == "__main__":
    sys.exit(main())
