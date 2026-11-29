"""Tests for the port reservation of a SITL reader (lab/endpoint.py). Review blocker B1.

They never start SITL and never touch UDP port 14550. Every socket uses a private test port that
the kernel hands out on 127.0.0.1, and every lock file is in a temporary folder. The "incumbents"
are fake processes and silent sockets.
"""
import fcntl
import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from lab import endpoint
from lab.link import RunFailure

ROOT = Path(__file__).resolve().parents[1]
ENTRANT = """
import sys, time
from lab import endpoint
from lab.link import RunFailure
port, go = int(sys.argv[1]), float(sys.argv[2])
time.sleep(max(0.0, go - time.time()))  # every entrant tries at the same moment
try:
    held = endpoint.Reservation(port)
except RunFailure as failure:
    print("lost:", failure.detail)
else:
    print("won", flush=True)
    time.sleep(1.5)
    held.release()
"""


def private_port():
    """A UDP port on 127.0.0.1 that was free a moment ago. Never 14550."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert port != 14550
    return port


class ReservationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.runtime = Path(tmp.name) / "runtime"
        clean = {k: v for k, v in os.environ.items() if k not in ("SITL_LOCK_FILE", "SITL_ENDPOINT_LOCK_FILE")}
        patch = mock.patch.dict(os.environ, dict(clean, XDG_RUNTIME_DIR=str(self.runtime)), clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.port = private_port()

    def test_lock_names_match_the_launcher(self):
        self.assertEqual(endpoint.launcher_lock_path(14550), self.runtime / "sitl-up.lock")
        self.assertEqual(endpoint.launcher_lock_path(14720), self.runtime / "sitl-up-14720.lock")
        self.assertEqual(endpoint.reservation_lock_path(14720), self.runtime / "sitl-endpoint-14720.lock")
        script = (ROOT / "scripts" / "sitl-up").read_text()
        for text in ("sitl-up.lock", "sitl-up-%s.lock", "sitl-endpoint-$PORT.lock", "SITL_ENDPOINT_RESERVED"):
            self.assertIn(text, script)

    def test_two_readers_never_share_a_port(self):
        first = endpoint.Reservation(self.port)
        with self.assertRaisesRegex(RunFailure, "reserved by another sweep or test"):
            endpoint.Reservation(self.port)
        other = endpoint.Reservation(private_port())  # another port is free
        other.release()
        first.release()
        with endpoint.Reservation(self.port) as again:
            self.assertEqual(again.child_env()["SITL_ENDPOINT_RESERVED"], "1")

    def test_simultaneous_entrants_get_one_winner(self):
        go = time.time() + 1.0
        entrants = [subprocess.Popen([sys.executable, "-c", ENTRANT, str(self.port), str(go)], cwd=ROOT,
                                     stdout=subprocess.PIPE, text=True) for _ in range(6)]
        results = [process.communicate(timeout=30)[0].split()[0] for process in entrants]
        self.assertEqual(sorted(results), ["lost:"] * 5 + ["won"], results)

    def test_a_quiet_launcher_that_owns_the_port_keeps_a_reader_out(self):
        """A SITL that started by hand holds the launcher lock. It may send nothing yet: silence proves nothing."""
        path = endpoint.launcher_lock_path(self.port)
        path.parent.mkdir(parents=True)
        # A fake launcher process: one process that holds the lock on fd 9, as sitl-up and its SITL do.
        launcher = subprocess.Popen(["sh", "-c", 'exec 9>"$0"; flock -n 9 || exit 1; exec sleep 30', str(path)])
        self.addCleanup(launcher.wait)
        self.addCleanup(launcher.terminate)
        deadline = time.time() + 5
        while time.time() < deadline:  # wait until the fake launcher holds its lock
            fd = os.open(path, os.O_RDWR | os.O_CREAT)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                break
            finally:
                os.close(fd)
            time.sleep(0.05)
        with self.assertRaisesRegex(RunFailure, "a SITL launcher already owns UDP port"):
            endpoint.Reservation(self.port)
        launcher.terminate()
        launcher.wait()
        endpoint.Reservation(self.port).release()  # the failed attempt left no reservation behind

    def test_a_quiet_socket_on_the_port_stops_the_bind(self):
        """pymavlink's udpin sets SO_REUSEADDR. A reader that binds the same way would take its traffic."""
        incumbent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(incumbent.close)
        incumbent.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        incumbent.bind(("127.0.0.1", self.port))  # silent: it sends and receives nothing
        with self.assertRaisesRegex(RunFailure, "is in use"):
            endpoint.bind_exclusive(self.port)
        with self.assertRaisesRegex(RunFailure, "is in use"):
            endpoint.open_exclusive(self.port)

    def test_no_later_socket_can_share_the_exclusive_receiver(self):
        ours = endpoint.bind_exclusive(self.port)
        self.addCleanup(ours.close)
        self.assertEqual(ours.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR), 0)
        late = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(late.close)
        late.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with self.assertRaises(OSError):
            late.bind(("127.0.0.1", self.port))

    @unittest.skipUnless(importlib.util.find_spec("pymavlink"), "needs pymavlink")
    def test_the_exclusive_receiver_is_a_working_pymavlink_link(self):
        link = endpoint.open_exclusive(self.port)
        self.addCleanup(link.close)
        self.assertEqual(link.port.getsockname(), ("127.0.0.1", self.port))
        self.assertEqual(link.port.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR), 0)
        self.assertIsNone(link.recv_match(blocking=False))
        from pymavlink.dialects.v20 import common as mavlink
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sender.close)
        packer = mavlink.MAVLink(None, srcSystem=1, srcComponent=1)
        sender.sendto(packer.heartbeat_encode(2, 3, 0, 0, 4).pack(packer), ("127.0.0.1", self.port))
        deadline = time.time() + 2
        message = None
        while message is None and time.time() < deadline:
            message = link.recv_match(blocking=False)
        self.assertEqual(message.get_type(), "HEARTBEAT")
        link.mav.heartbeat_send(6, 8, 0, 0, 0)  # the reply goes to the sender's address, as with udpin
        sender.settimeout(2)
        self.assertGreater(len(sender.recv(64)), 8)

    def test_bad_ports_are_refused(self):
        for port in (80, 70000, "14720", 14720.0):
            with self.assertRaises(ValueError):
                endpoint.Reservation(port)


if __name__ == "__main__":
    unittest.main()
