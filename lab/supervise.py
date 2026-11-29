"""Run SITL only on wall power (D-008, A4): python3 -m lab.supervise -- scripts/sitl-up [options]

The supervisor starts the command in a new session and process group that it owns.
It starts the command only after the wall-power guard admits it (WSL: 3 consecutive
fresh AC-online readings from the Windows host). Then it checks power every 0.1 s.
On AC loss, unknown power or a lost reading, it stops that whole group: SIGTERM, a
grace time, SIGKILL, then it reaps the group leader. It never signals other processes.
SIGINT (Ctrl-C), SIGTERM and SIGHUP (terminal closed) stop the group in the same way.

Exit status: the status of the command when it ends by itself; 3 when power refuses
the start; 4 when AC loss stopped the command; 5 when cleanup cannot be confirmed;
128 + the signal number after SIGINT, SIGTERM or SIGHUP.
If the supervisor itself is killed with SIGKILL, it cannot stop the group. It prints
the group ID at the start: stop the group with `kill -- -<group ID>`.
"""
import argparse
import signal
import subprocess
import sys
import threading
import time

from .link import RunFailure
from .power import WallPowerGuard
from .run import child_status, stop_child

REFUSED, AC_LOST, CLEANUP_FAILED = 3, 4, 5
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class _Stopped(Exception):
    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def supervise(command, *, guard=None, period=0.1, grace=1.0, out=None, popen=None):
    """Run `command` under the wall-power guard. Return the exit status (see the module text)."""
    out = sys.stderr if out is None else out
    popen = subprocess.Popen if popen is None else popen
    guard = WallPowerGuard() if guard is None else guard
    process = None
    code = None
    launching = False
    pending = None
    previous = {}

    def say(text):
        print(f"supervise: {text}", file=out, flush=True)

    def stop(signum, frame):
        nonlocal pending
        if launching:
            pending = signum
            return
        raise _Stopped(signum)

    try:
        if threading.current_thread() is threading.main_thread():
            for sig in SIGNALS:
                previous[sig] = signal.signal(sig, stop)
        guard("before_launch", None)
        launching = True
        try:
            process = popen(command, stdin=subprocess.DEVNULL, start_new_session=True)
        finally:
            launching = False
        say(f"started process group {process.pid}; it stops on AC loss. Stop it with Ctrl-C")
        if pending is not None:
            raise _Stopped(pending)
        while True:
            guard("poll", process)
            status = child_status(process)
            if status is not None:
                code = status if status >= 0 else 128 - status
                break
            time.sleep(period)
    except RunFailure as exc:
        if process is None:
            say(f"refused to start: {exc.code}: {exc.detail}")
            code = REFUSED
        else:
            say(f"stopping process group {process.pid}: {exc.code}: {exc.detail}")
            code = AC_LOST
    except _Stopped as exc:
        code = 128 + exc.signum
    except KeyboardInterrupt:
        code = 128 + signal.SIGINT
    except Exception as exc:
        say(f"error: {type(exc).__name__}: {exc}")
        code = CLEANUP_FAILED if process is not None else REFUSED
    finally:
        for sig in previous:
            signal.signal(sig, signal.SIG_IGN)  # finish the cleanup first
        try:
            if process is not None:
                try:
                    stop_child(process, grace=grace)  # the group, then reap the leader
                except Exception as exc:
                    say(f"cannot confirm that process group {process.pid} stopped: {exc}")
                    code = CLEANUP_FAILED
            close = getattr(guard, "close", None)
            if close is not None:
                try:
                    close()
                except Exception as exc:
                    say(f"power reader cleanup failed: {exc}")
                    code = CLEANUP_FAILED
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs=argparse.REMAINDER, help="the command after --, for example scripts/sitl-up")
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("give the command after --, for example: python3 -m lab.supervise -- scripts/sitl-up")
    return supervise(command, guard=WallPowerGuard())


if __name__ == "__main__":
    raise SystemExit(main())
