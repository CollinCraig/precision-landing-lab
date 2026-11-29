"""Reserve the local MAVLink UDP port of one SITL before anything binds it. See docs/sweep.md.

A reader (the sweep, the opt-in hello test) does three things in this order:

1. It takes the reservation lock of the port (`sitl-endpoint-PORT.lock`). Two readers never share a port.
2. It checks that no launcher already owns the port (the lock of scripts/sitl-up). While the
   reservation is held, a launcher refuses to start on the port unless the holder started it.
3. Only then it binds the port, without SO_REUSEADDR. That bind fails when any other socket has
   the port, also a silent one, and no later socket can share it.

Nothing here reads telemetry or starts SITL.
"""
import fcntl
import os
import socket
from pathlib import Path

from .link import RunFailure

RESERVED_ENV = "SITL_ENDPOINT_RESERVED"  # tells scripts/sitl-up that its caller holds the reservation


def lock_dir():
    return Path(os.environ.get("XDG_RUNTIME_DIR") or Path.home() / ".cache")


def launcher_lock_path(port):
    """The lock file that scripts/sitl-up takes for this SERIAL0 port (same rule as the script)."""
    if os.environ.get("SITL_LOCK_FILE"):
        return Path(os.environ["SITL_LOCK_FILE"])
    return lock_dir() / ("sitl-up.lock" if port == 14550 else f"sitl-up-{port}.lock")


def reservation_lock_path(port):
    if os.environ.get("SITL_ENDPOINT_LOCK_FILE"):
        return Path(os.environ["SITL_ENDPOINT_LOCK_FILE"])
    return lock_dir() / f"sitl-endpoint-{port}.lock"


def _try_lock(path):
    """Open `path` and take an exclusive lock without waiting. Return the fd, or None when it is held."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


class Reservation:
    """Own UDP port `port` on 127.0.0.1 from now until release(). Raise RunFailure when it is taken.

    Take it before any socket binds the port and keep it until the last SITL of the batch has
    stopped. It is a context manager.
    """

    def __init__(self, port):
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("port must be 1024..65535")
        self.port, self.path = port, reservation_lock_path(port)
        self.fd = _try_lock(self.path)
        if self.fd is None:
            raise RunFailure("connection_failed", f"UDP port {port} is reserved by another sweep or test "
                                                  f"(lock: {self.path}). Use --port with a free port")
        launcher = launcher_lock_path(port)
        probe = _try_lock(launcher)
        if probe is None:
            self.release()
            raise RunFailure("connection_failed", f"a SITL launcher already owns UDP port {port} "
                                                  f"(lock: {launcher}). Use --port with a free port")
        os.close(probe)  # the launcher that this reader starts takes it; nobody else can (see sitl-up)

    def child_env(self):
        """Environment for the launcher that the holder starts."""
        return dict(os.environ, **{RESERVED_ENV: "1"})

    def release(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


def bind_exclusive(port):
    """Bind 127.0.0.1:port without SO_REUSEADDR. Raise RunFailure when another socket has the port."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("127.0.0.1", port))
    except OSError as exc:
        sock.close()
        raise RunFailure("connection_failed", f"UDP port {port} on 127.0.0.1 is in use ({exc.strerror}). "
                                              "Nothing was read from it. Use --port with a free port") from exc
    return sock


def open_exclusive(port):
    """Return a pymavlink UDP receiver on 127.0.0.1:port that no other socket shares. Never start SITL here.

    pymavlink's own `udpin` sets SO_REUSEADDR before it binds, so a second reader would take the
    traffic of the first. This receiver gets a socket that bind_exclusive() already bound.
    """
    os.environ.setdefault("MAVLINK20", "1")
    sock = bind_exclusive(port)
    try:
        from pymavlink import mavutil

        class ExclusiveUdp(mavutil.mavudp):
            def __init__(self):  # the body of mavudp.__init__ for input=True, minus socket creation and bind
                self.port = sock
                self.udp_server, self.broadcast = True, False
                sock.setblocking(False)
                self.last_address, self.timeout = None, 0
                self.clients, self.clients_last_alive = set(), {}
                self.resolved_destination_addr = None
                mavutil.mavfile.__init__(self, sock.fileno(), f"127.0.0.1:{port}", source_system=255,
                                         source_component=190, input=True)

        return ExclusiveUdp()
    except Exception as exc:
        sock.close()
        raise RunFailure("connection_failed", f"Opening transport: {type(exc).__name__}: {exc}") from exc
