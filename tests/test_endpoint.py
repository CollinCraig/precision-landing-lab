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

sys.path.insert(0, str(Path(__file__).resolve().parent))  # tests import test_runner by name
from lab import endpoint
from lab.link import RunFailure, open_link
from lab.run import run
from test_runner import RECEIVE_TWO, SUCCESS, metadata, packet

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
        other = endpoint.Reservation(private_port(), instance=1)  # another port and another SITL instance are free
        other.release()
        first.release()
        with endpoint.Reservation(self.port) as again:
            # The launcher of the holder gets the token that is in the lock files, not a bare flag.
            self.assertEqual(len(again.token), 32)
            self.assertEqual(again.child_env()["SITL_ENDPOINT_RESERVED"], again.token)
            for path in (endpoint.reservation_lock_path(self.port), endpoint.instance_lock_path(0)):
                self.assertEqual(path.read_text(), again.token + "\n")
        self.assertEqual(endpoint.reservation_lock_path(self.port).read_text(), "", "a released lock names nobody")

    def test_two_readers_on_two_ports_never_share_a_sitl_instance(self):
        """B2, round 2: another MAVLink port does not move RC input (UDP 5501). Both would start instance 0."""
        with endpoint.Reservation(self.port):
            with self.assertRaisesRegex(RunFailure, "SITL instance 0 already runs.*UDP 5501"):
                endpoint.Reservation(private_port())
        self.assertEqual(endpoint.instance_lock_path(0).name, f"sitl-instance-{endpoint.network_id()}-0.lock")
        self.assertRegex(endpoint.network_id(), r"^\d+$")
        endpoint.Reservation(private_port()).release()  # free again after the release

    def test_a_simulator_that_outlived_its_reader_keeps_the_instance(self):
        """B2, round 3: the earlier reader has gone (its instance lock is free), but the simulator that it
        started still holds the live lock of the instance. A new reader on any port stays out until that
        process is gone. Each instance number has its own live lock."""
        endpoint.Reservation(self.port).release()
        live = endpoint.instance_live_lock_path(0)
        self.assertEqual(live.name, f"sitl-instance-{endpoint.network_id()}-0.live.lock")
        leftover = self.hold(live)
        for port in (self.port, private_port()):
            with self.assertRaisesRegex(RunFailure, "SITL instance 0 .* is still alive on this network"):
                endpoint.Reservation(port)
        endpoint.Reservation(private_port(), instance=1).release()
        leftover.terminate()
        leftover.wait()
        with endpoint.Reservation(private_port()):
            pass  # the refused attempts left nothing held, and the instance is free again
        self.assertIn("sitl-instance-${NETWORK:-0}-$INSTANCE.live.lock", (ROOT / "scripts" / "sitl-up").read_text())

    def test_a_readers_own_lock_file_never_replaces_the_lock_of_the_port(self):
        """B1, round 2: SITL_LOCK_FILE is an extra lock. A launcher that holds the lock of the port is
        still seen by a reader that has its own lock file, and the other way round."""
        launcher = self.hold(endpoint.launcher_lock_path(self.port))
        own = self.runtime / "own" / "my-sitl.lock"
        with mock.patch.dict(os.environ, SITL_LOCK_FILE=str(own), SITL_ENDPOINT_LOCK_FILE=str(own) + ".endpoint"):
            self.assertEqual(endpoint.launcher_lock_paths(self.port), [endpoint.launcher_lock_path(self.port), own])
            with self.assertRaisesRegex(RunFailure, "a SITL launcher already owns UDP port"):
                endpoint.Reservation(self.port)
            launcher.terminate()
            launcher.wait()
            held = endpoint.Reservation(self.port)  # it holds the reservation of the port and its own
        with self.assertRaisesRegex(RunFailure, "reserved by another sweep or test"):
            endpoint.Reservation(self.port, instance=1)  # a reader with the default settings
        held.release()

    def test_a_lock_file_never_goes_into_the_owners_folder(self):
        """S5, round 2, with a temporary stand-in for lua/landing: not directly and not through a link."""
        from lab import sweep
        owner = self.runtime.parent / "owner"
        owner.mkdir()
        (self.runtime.parent / "alias").symlink_to(owner)
        cases = ({"XDG_RUNTIME_DIR": str(owner)}, {"XDG_RUNTIME_DIR": str(self.runtime.parent / "alias" / "run")},
                 {"SITL_ENDPOINT_LOCK_FILE": str(owner / "e.lock")}, {"SITL_LOCK_FILE": str(owner / "l.lock")})
        with mock.patch.object(sweep, "PROTECTED", [owner]):
            for env in cases:
                with mock.patch.dict(os.environ, env):
                    with self.assertRaisesRegex(RunFailure, "the owner's", msg=env):
                        endpoint.Reservation(self.port)
        self.assertEqual(list(owner.iterdir()), [], "nothing was created in the owner's folder")
        endpoint.Reservation(self.port).release()  # the refused attempts left nothing held

    def test_simultaneous_entrants_get_one_winner(self):
        go = time.time() + 1.0
        entrants = [subprocess.Popen([sys.executable, "-c", ENTRANT, str(self.port), str(go)], cwd=ROOT,
                                     stdout=subprocess.PIPE, text=True) for _ in range(6)]
        results = [process.communicate(timeout=30)[0].split()[0] for process in entrants]
        self.assertEqual(sorted(results), ["lost:"] * 5 + ["won"], results)

    def hold(self, path):
        """A fake launcher process: one process that holds the lock on fd 9, as sitl-up and its SITL do."""
        path.parent.mkdir(parents=True, exist_ok=True)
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
        return launcher

    def test_a_quiet_launcher_that_owns_the_port_keeps_a_reader_out(self):
        """A SITL that started by hand holds the launcher lock. It may send nothing yet: silence proves nothing."""
        launcher = self.hold(endpoint.launcher_lock_path(self.port))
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

    def test_the_runner_link_refuses_a_port_that_another_socket_has(self):
        incumbent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(incumbent.close)
        incumbent.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as pymavlink's own udpin does
        incumbent.bind(("127.0.0.1", self.port))
        with self.assertRaisesRegex(RunFailure, "is in use") as caught:
            open_link(f"udpin:127.0.0.1:{self.port}")
        self.assertEqual(caught.exception.code, "connection_failed")

    @unittest.skipUnless(importlib.util.find_spec("pymavlink"), "needs pymavlink")
    def test_two_runners_never_share_one_port(self):
        """The second runner joined the port of the first, and the kernel gave one of them all the telemetry."""
        child = [sys.executable, "-u", "-c", RECEIVE_TWO + SUCCESS]
        name = f"udpin:127.0.0.1:{self.port}"
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sender.close)
        second = []

        def guard(phase, process):
            if phase == "before_launch":  # the first runner has its link
                second.append(run(root, metadata("second"), child, endpoint=name, timeout=5,
                                  guard=lambda phase, process: None)[1])
                for data in (packet(0), packet(33)):
                    sender.sendto(data, ("127.0.0.1", self.port))
        with tempfile.TemporaryDirectory() as root:
            _, first = run(root, metadata("first"), child, endpoint=name, timeout=10, guard=guard)
        self.assertEqual(second[0]["failure_reason"]["code"], "connection_failed")
        self.assertIn("is in use", second[0]["failure_reason"]["detail"])
        self.assertTrue(first["success"], first)

    def test_the_runner_link_refuses_impossible_ports(self):
        for scheme in ("udpin", "udpout"):
            for port in (0, 65536, 99999):
                with self.subTest(scheme=scheme, port=port), \
                        self.assertRaisesRegex(RunFailure, r"port must be 1\.\.65535") as caught:
                    open_link(f"{scheme}:127.0.0.1:{port}").close()
                self.assertEqual(caught.exception.code, "connection_failed")

    def test_the_runner_link_keeps_udpout_as_it_was(self):
        mavutil = mock.Mock()
        with mock.patch.dict(sys.modules, {"pymavlink": mock.Mock(mavutil=mavutil)}):
            link = open_link(f"udpout:127.0.0.1:{self.port}")
        self.assertIs(link, mavutil.mavlink_connection.return_value)
        mavutil.mavlink_connection.assert_called_once_with(f"udpout:127.0.0.1:{self.port}",
                                                           source_system=255, source_component=190)

    def test_bad_ports_are_refused(self):
        for port in (80, 70000, "14720", 14720.0):
            with self.assertRaises(ValueError):
                endpoint.Reservation(port)


if __name__ == "__main__":
    unittest.main()
