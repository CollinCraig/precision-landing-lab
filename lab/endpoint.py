"""Reserve the local MAVLink UDP port of one SITL before anything binds it. See docs/sweep.md.

A reader (the sweep, the opt-in hello test) does three things in this order:

1. It takes the reservation lock of the port (`sitl-endpoint-PORT.lock`) and the lock of the SITL
   instance on this network (`sitl-instance-NETWORK-N.lock`). Two readers never share a port, and
   two readers on different ports never share the other SITL ports (RC input, UDP 5501). It also
   checks that no simulator of that instance is still alive (`sitl-instance-NETWORK-N.live.lock`,
   held by every launcher until its SITL process is gone), so an earlier batch whose teardown was
   not confirmed keeps the instance.
2. It checks that no launcher already owns the port (the lock of scripts/sitl-up). While the
   reservation is held, a launcher refuses to start on the port unless the holder started it.
3. Only then it binds the port, without SO_REUSEADDR. That bind fails when any other socket has
   the port, also a silent one, and no later socket can share it.

The canonical lock files in the lock folder are always used. SITL_LOCK_FILE and
SITL_ENDPOINT_LOCK_FILE name extra lock files of the caller: they never replace the canonical ones.

Nothing here reads telemetry or starts SITL.
"""
import fcntl
import os
import secrets
import socket
from pathlib import Path

from .link import RunFailure

# Tells scripts/sitl-up that its caller holds the reservation. The value is the token that the
# holder wrote into its lock files, so the claim of any other process is refused.
RESERVED_ENV = "SITL_ENDPOINT_RESERVED"


def lock_dir():
    return Path(os.environ.get("XDG_RUNTIME_DIR") or Path.home() / ".cache")


def _with_extra(canonical, variable):
    extra = os.environ.get(variable)
    if extra and os.path.realpath(extra) != os.path.realpath(canonical):
        return [canonical, Path(extra)]
    return [canonical]


def launcher_lock_path(port):
    """The canonical lock file that scripts/sitl-up always holds for this SERIAL0 port."""
    return lock_dir() / ("sitl-up.lock" if port == 14550 else f"sitl-up-{port}.lock")


def launcher_lock_paths(port):
    """Every lock that a launcher on this port holds: the canonical one, and SITL_LOCK_FILE when set."""
    return _with_extra(launcher_lock_path(port), "SITL_LOCK_FILE")


def reservation_lock_path(port):
    return lock_dir() / f"sitl-endpoint-{port}.lock"


def reservation_lock_paths(port):
    return _with_extra(reservation_lock_path(port), "SITL_ENDPOINT_LOCK_FILE")


def network_id():
    """The network namespace of this process (the same rule as scripts/sitl-up). UDP ports are per network."""
    try:
        return "".join(c for c in os.readlink("/proc/self/ns/net") if c.isdigit()) or "0"
    except OSError:
        return "0"


def instance_lock_path(instance=0):
    """The lock of SITL instance N on this network. Instance N binds RC input on UDP 5501 + 10 * N."""
    return lock_dir() / f"sitl-instance-{network_id()}-{instance}.lock"


def instance_live_lock_path(instance=0):
    """The lock that every launcher of SITL instance N holds itself, from its start until its SITL
    process is gone (B2). The kernel frees it only when the last process of that launcher has exited.

    A reader holds the instance lock for its batch, so its own launcher cannot take that one. Without
    this second lock the instance would be free the moment the reader lets go, also after a teardown
    that nobody could confirm, when the simulator may still run."""
    return lock_dir() / f"sitl-instance-{network_id()}-{instance}.live.lock"


def _try_lock(path):
    """Open `path` and take an exclusive lock without waiting. Return the fd, or None when it is held.

    The owner's folder is never a lock destination, also not through a link: the check comes before
    the folder or the file is made.
    """
    from .sweep import refuse_protected  # here, not at the top: lab.sweep imports this module
    try:
        refuse_protected(path, "the lock file")
    except ValueError as exc:
        raise RunFailure("connection_failed", str(exc)) from exc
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
    """Own UDP port `port` on 127.0.0.1 and SITL instance `instance` of this network from now until
    release(). Raise RunFailure when either is taken.

    Take it before any socket binds the port and keep it until the last SITL of the batch has
    stopped. It is a context manager.
    """

    def __init__(self, port, instance=0):
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("port must be 1024..65535")
        self.port, self.path = port, reservation_lock_path(port)
        self.token = secrets.token_hex(16)
        self.fds = []
        try:
            for path in reservation_lock_paths(port):
                self._hold(path, f"UDP port {port} is reserved by another sweep or test "
                                 f"(lock: {path}). Use --port with a free port")
            for launcher in launcher_lock_paths(port):
                probe = _try_lock(launcher)
                if probe is None:
                    raise RunFailure("connection_failed", f"a SITL launcher already owns UDP port {port} "
                                                          f"(lock: {launcher}). Use --port with a free port")
                os.close(probe)  # the launcher that this reader starts takes it; nobody else can (see sitl-up)
            path = instance_lock_path(instance)
            self._hold(path, f"SITL instance {instance} already runs on this network, or another sweep or test "
                             f"reserved it (lock: {path}). Two simulators with one instance number share the RC "
                             f"input port (UDP {5501 + 10 * instance}). Wait for it, or use a private network namespace")
            # The instance lock was free, but a simulator that an earlier holder started may have
            # outlived it (a teardown that could not be confirmed). Its launcher still holds this lock.
            live = instance_live_lock_path(instance)
            probe = _try_lock(live)
            if probe is None:
                raise RunFailure("connection_failed",
                                 f"a simulator of SITL instance {instance} from an earlier sweep, test or hand start "
                                 f"is still alive on this network (lock: {live}). Its teardown was not confirmed. "
                                 f"Find the leftover arducopter process and stop it; the lock frees when it is gone")
            os.close(probe)  # the launcher that this reader starts takes it; an outsider fails on the instance lock
        except BaseException:
            self.release()
            raise

    def _hold(self, path, taken):
        fd = _try_lock(path)
        if fd is None:
            raise RunFailure("connection_failed", taken)
        self.fds.append(fd)
        os.ftruncate(fd, 0)  # the token names this holder to the launcher that it starts
        os.pwrite(fd, (self.token + "\n").encode(), 0)

    def child_env(self):
        """Environment for the launcher that the holder starts: it carries the token of this reservation."""
        return dict(os.environ, **{RESERVED_ENV: self.token})

    def release(self):
        while self.fds:
            fd = self.fds.pop()
            try:
                os.ftruncate(fd, 0)
            finally:
                os.close(fd)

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
                                              "Nothing was read from it. Use another port (--port, or --endpoint of lab.run)") from exc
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
