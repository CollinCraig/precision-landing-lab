import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch


from lab.link import RunFailure
from lab import power
from lab.power import ACState, WallPowerGuard, WindowsHostPower, parse_host_line, read_ac
from lab.run import main, run, stop_child
from lab.supervise import AC_LOST, REFUSED, main as supervise_main, supervise
from test_runner import Fake, metadata, packet, RECEIVE_TWO, SUCCESS


def helper(*answers, then="repeat", ready=True, delay=0.0):
    """A stand-in for the PowerShell helper (same protocol): print "ready", then answer each
    request "q <n>" with "power <n> <answer>". After the last answer: repeat it, go silent, or exit.
    An answer that contains "<n>" is printed as it is, with <n> replaced. `delay` holds back each answer."""
    code = (
        "import sys, time\n"
        f"answers, then, delay = {list(answers)!r}, {then!r}, {delay!r}\n"
        f"if {ready!r}:\n    print('ready', flush=True)\n"
        "index = 0\n"
        "for line in sys.stdin:\n"
        "    n = line.split()[1]\n"
        "    if index >= len(answers) and then == 'exit':\n        sys.exit(0)\n"
        "    if index >= len(answers) and then == 'silent':\n        time.sleep(60)\n"
        "    answer = answers[min(index, len(answers) - 1)]\n"
        "    index += 1\n"
        "    time.sleep(delay)\n"
        "    sys.stdout.write((answer.replace('<n>', n) if '<n>' in answer else f'power {n} {answer}') + '\\n')\n"
        "    sys.stdout.flush()\n")
    return [sys.executable, "-u", "-c", code]


DESKTOP = "1 128"  # AC online, no system battery
LAPTOP_AC = "1 8"  # AC online, battery charging
LAPTOP_BATTERY = "0 1"  # AC offline: the laptop runs on its battery
UNKNOWN = "255 255"
FAST = dict(interval=0.02, max_age=1.0)  # test timing: one request every 20 ms


class WindowsHostPowerTests(unittest.TestCase):
    """WSL shows no power supply. The guard reads the Windows host instead (no physical unplug needed:
    the helper stand-in gives the same answers that GetSystemPowerStatus gives on each kind of host)."""

    def host(self, command, **kwargs):
        source = WindowsHostPower(command, **{**FAST, **kwargs})
        self.addCleanup(source.close)
        return source

    def test_parse_host_line(self):
        cases = ((b"power 7 1 128\r\n", ACState.ONLINE, "no system battery"), (b"power 7 1 8\n", ACState.ONLINE, "battery present"),
                 (b"power 7 0 1\n", ACState.OFFLINE, "battery present"), (b"power 7 255 255\n", ACState.UNKNOWN, "battery status unknown"),
                 (b"power 7 error\n", ACState.UNKNOWN, "failed"), (b"power 7 1\n", ACState.UNKNOWN, None),
                 (b"power 7 -1 128\n", ACState.UNKNOWN, None), (b"power 7 1 1280\n", ACState.UNKNOWN, None),
                 (b"power 7 1 999\n", ACState.UNKNOWN, "out of range"), (b"power 7 256 128\n", ACState.UNKNOWN, "out of range"),
                 (b"power 6 1 128\n", ACState.UNKNOWN, "another request"), (b"power 1 128\n", ACState.UNKNOWN, None),
                 (b"power 7 1 128", ACState.UNKNOWN, "incomplete"), (b"power 7 1 128 " + b" " * 60 + b"\n", ACState.UNKNOWN, "oversized"),
                 (b"\xff\n", ACState.UNKNOWN, None), (b"", ACState.UNKNOWN, None))
        for line, state, text in cases:
            with self.subTest(line=line):
                got, got_text = parse_host_line(line, 7)
                self.assertIs(got, state)
                if text:
                    self.assertIn(text, got_text)

    def test_desktop_without_battery_passes(self):
        guard = WallPowerGuard(self.host(helper(DESKTOP)))
        for phase in ("before_connect", "before_launch", "poll", "poll"):
            guard(phase, None)
        self.assertIn("no system battery", guard.source.detail)

    def test_laptop_on_ac_passes(self):
        for line in (LAPTOP_AC, "1 1"):
            with self.subTest(line=line):
                guard = WallPowerGuard(self.host(helper(line)))
                guard("before_connect", None)
                guard("poll", object())

    def test_laptop_on_battery_blocks(self):
        guard = WallPowerGuard(self.host(helper(LAPTOP_BATTERY)))
        with self.assertRaises(RunFailure) as caught:
            guard("before_connect", None)
        self.assertEqual(caught.exception.code, "ac_unavailable")
        self.assertIn("AC source is offline", caught.exception.detail)
        self.assertIn("Windows host: AC offline, battery present", caught.exception.detail)

    def test_unknown_power_blocks_with_and_without_the_old_opt_in(self):
        for env in ({}, {"LAB_POWER_DESKTOP": "1"}):  # the variable no longer exists: it changes nothing
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                guard = WallPowerGuard(self.host(helper(UNKNOWN)))
                with self.assertRaises(RunFailure) as caught:
                    guard("before_connect", None)
                self.assertEqual(caught.exception.code, "ac_unavailable")
                self.assertIn("unknown", caught.exception.detail)
        with patch.dict(os.environ, {"LAB_POWER_DESKTOP": "1"}), patch("lab.power.under_wsl", return_value=False), \
                patch("lab.power.read_ac", return_value=ACState.UNKNOWN):
            with self.assertRaises(RunFailure):  # native Linux with no supply: unknown, still blocked
                WallPowerGuard(lambda: power.read_ac())("before_connect", None)

    def test_unplug_during_a_run_is_ac_lost(self):
        guard = WallPowerGuard(self.host(helper(*[LAPTOP_AC] * 10, LAPTOP_BATTERY)))
        guard("before_connect", None)
        deadline = time.monotonic() + 3
        with self.assertRaises(RunFailure) as caught:
            while time.monotonic() < deadline:
                guard("poll", object())
                time.sleep(0.01)
        self.assertEqual(caught.exception.code, "ac_lost")
        self.assertIn("offline at poll", caught.exception.detail)

    def test_lost_host_readings_fail(self):
        cases = (("helper ended", helper(DESKTOP, DESKTOP, DESKTOP, then="exit"), "stopped"),
                 ("helper silent", helper(DESKTOP, DESKTOP, DESKTOP, then="silent"), "no Windows host power answer|older than"))
        for name, command, text in cases:
            with self.subTest(name):
                guard = WallPowerGuard(self.host(command, max_age=0.3))
                guard("before_connect", None)
                deadline = time.monotonic() + 3
                with self.assertRaises(RunFailure) as caught:
                    while time.monotonic() < deadline:
                        guard("poll", object())
                        time.sleep(0.02)
                self.assertEqual(caught.exception.code, "ac_lost")
                self.assertRegex(caught.exception.detail, text)

    def test_no_first_reading_blocks(self):
        cases = (("cannot start", ["/nonexistent/powershell.exe"], "cannot start"),
                 ("no output", [sys.executable, "-c", "import time; time.sleep(60)"], "unknown"),
                 ("no ready line", helper(DESKTOP, ready=False), "unknown"),
                 ("garbage", helper("<n> hello"), "unreadable"),
                 ("out of range", helper("1 999"), "out of range"),
                 ("oversized", helper("power <n> 1 128" + " " * 60), "oversized"))
        for name, command, text in cases:
            with self.subTest(name):
                start = time.monotonic()
                guard = WallPowerGuard(self.host(command, start_timeout=0.5))
                with self.assertRaises(RunFailure) as caught:
                    guard("before_connect", None)
                self.assertLess(time.monotonic() - start, 2)
                self.assertEqual(caught.exception.code, "ac_unavailable")
                self.assertIn(text, caught.exception.detail)

    def test_delayed_answer_is_not_fresh(self):
        """Review round 2, finding 2: a delayed reader renewed an old online sample after the age limit."""
        source = self.host(helper(DESKTOP, delay=0.8), max_age=0.25)
        start = time.monotonic()
        self.assertIs(source.admit(), ACState.UNKNOWN)
        self.assertLess(time.monotonic() - start, 0.8)  # refused at the age limit, not at the late answer
        self.assertIn("no Windows host power answer within 0.25 s", source.detail)
        time.sleep(1)  # the late answer arrives now: it must not count
        self.assertIs(source(), ACState.UNKNOWN)
        guard = WallPowerGuard(self.host(helper(DESKTOP, delay=0.8), max_age=0.25))
        with self.assertRaises(RunFailure):
            guard("before_connect", None)

    def test_recovery_between_checks_does_not_erase_a_loss(self):
        """Review round 2, finding 2: online, offline, unknown, online between two checks let the run go on."""
        sequence = (DESKTOP, DESKTOP, DESKTOP, LAPTOP_BATTERY, UNKNOWN, DESKTOP)
        for phase, code in (("before_launch", "ac_unavailable"), ("poll", "ac_lost")):
            with self.subTest(phase):
                source = self.host(helper(*sequence))
                guard = WallPowerGuard(source)
                guard("before_connect", None)
                deadline = time.monotonic() + 2
                while source.bad is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                time.sleep(0.2)  # the helper would answer online again now
                with self.assertRaises(RunFailure) as caught:
                    guard(phase, object())
                self.assertEqual(caught.exception.code, code)
                self.assertIn("AC source is offline", caught.exception.detail)  # the first problem stays
                self.assertIs(source(), ACState.OFFLINE)

    def test_admission_needs_consecutive_fresh_online_readings(self):
        """3 consecutive AC-online answers (0.5 s apart in use), the newest requested after the call began."""
        for first in (UNKNOWN, LAPTOP_BATTERY):
            with self.subTest(first=first):
                source = self.host(helper(first, DESKTOP))
                self.assertIsNot(source.admit(1), ACState.ONLINE)  # no recovery inside one reader
        source = self.host(helper(DESKTOP), interval=0.2)
        start = time.monotonic()
        self.assertIs(source.admit(), ACState.ONLINE)
        self.assertGreaterEqual(time.monotonic() - start, 0.4)  # three answers, 0.2 s apart
        self.assertGreaterEqual(source.answers, power.STABLE_COUNT)
        begin = time.monotonic()
        self.assertIs(source.admit(), ACState.ONLINE)
        self.assertGreaterEqual(source.newest, begin)  # a new answer for each admission
        self.assertEqual((power.STABLE_COUNT, power.INTERVAL), (3, 0.5))
        guard = WallPowerGuard(self.host(helper(DESKTOP, DESKTOP, UNKNOWN, DESKTOP)))
        with self.assertRaises(RunFailure):
            guard("before_connect", None)

    def test_admission_wait_stays_inside_the_run_budget(self):
        """Review round 2, finding 6: a silent helper used the full start wait on a short run."""
        silent = [sys.executable, "-c", "import time; time.sleep(60)"]
        guard = WallPowerGuard(self.host(silent, start_timeout=10))
        guard.deadline = time.monotonic() + 0.5
        start = time.monotonic()
        with self.assertRaises(RunFailure):
            guard("before_connect", None)
        self.assertLess(time.monotonic() - start, 1)  # the admission wait ends at the run deadline
        source = self.host(silent, start_timeout=10)
        start = time.monotonic()
        factory = Mock()
        with tempfile.TemporaryDirectory() as root:
            _, result = run(Path(root), metadata("budget"), ["unused"], factory=factory,
                            guard=WallPowerGuard(source), timeout=0.5)
        factory.assert_not_called()
        self.assertLess(time.monotonic() - start, 3)  # 0.5 s budget, plus at most 1 s to stop a silent helper
        self.assertEqual(result["failure_reason"]["code"], "ac_unavailable")

    def test_close_stops_the_helper(self):
        source = self.host(helper(DESKTOP))
        self.assertIs(source(), ACState.ONLINE)
        process = source.process
        source.close()
        self.assertIsNotNone(process.poll())
        self.assertFalse(source.thread.is_alive())
        self.assertIs(source(), ACState.UNKNOWN)  # a closed reader never reports wall power

    def test_close_reports_unconfirmed_cleanup_and_the_run_keeps_its_failure(self):
        """Review round 2, finding 6: cleanup ignored a timeout and never checked the reader thread."""
        source = self.host(helper(DESKTOP))
        self.assertIs(source(), ACState.ONLINE)
        real = source.process
        stuck = Mock(wraps=real, pid=real.pid)
        stuck.wait.side_effect = subprocess.TimeoutExpired("helper", 1)
        source.process = stuck
        with self.assertRaises(power.PowerReaderError) as caught:
            source.close()
        self.assertIn("did not exit", str(caught.exception))
        source.process = real  # the cleanup at the end of the test uses the real process
        real.kill()
        real.wait()

        class Failing(WallPowerGuard):
            def close(self):
                raise power.PowerReaderError("the power reader thread still runs")

        with tempfile.TemporaryDirectory() as root:
            _, result = run(Path(root), metadata("cleanup"), ["unused"], factory=lambda _: Fake(),
                            guard=Failing(lambda: ACState.OFFLINE))
        self.assertEqual(result["failure_reason"]["code"], "ac_unavailable")  # the original failure stays
        self.assertIn("Guard close: the power reader thread still runs", result["failure_reason"]["detail"])

    def test_only_the_absolute_system_powershell_is_used(self):
        """Review round 2, finding 5: a powershell.exe earlier on the search path must not answer."""
        self.assertEqual(power.POWERSHELL, "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
        self.assertEqual(WindowsHostPower().command[0], power.POWERSHELL)

    def test_default_source(self):
        with tempfile.TemporaryDirectory() as root:
            release = Path(root) / "osrelease"
            for text, expected in (("6.18.58.1-microsoft-standard-WSL2\n", True), ("4.4.0-19041-Microsoft\n", True),
                                   ("6.8.0-49-generic\n", False)):
                release.write_text(text)
                self.assertIs(power.under_wsl(release), expected, text)
            self.assertFalse(power.under_wsl(Path(root) / "missing"))
        with patch("lab.power.under_wsl", return_value=True):
            source = power.default_source()
            self.addCleanup(source.close)
            self.assertIsInstance(source, WindowsHostPower)
            self.assertIsNone(source.process)  # nothing starts before the first check
        with patch("lab.power.under_wsl", return_value=False):
            self.assertIs(power.default_source(), read_ac)
            self.assertIs(WallPowerGuard().source, read_ac)

    def test_run_refuses_on_battery_and_stops_on_unplug(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            source = self.host(helper(LAPTOP_BATTERY))
            self.assertIs(source(), ACState.OFFLINE)  # start the helper before Popen is patched below
            with patch("lab.run.subprocess.Popen") as launch:
                factory = Mock()
                _, result = run(root, metadata("battery"), ["unused"], factory=factory, guard=WallPowerGuard(source))
                factory.assert_not_called()
                launch.assert_not_called()
            self.assertEqual(result["failure_reason"]["code"], "ac_unavailable")
            self.assertIsNotNone(source.process.poll())  # run() closed the guard and its helper

            source = self.host(helper(*[LAPTOP_AC] * 25, LAPTOP_BATTERY))
            fake = Fake()
            start = time.monotonic()
            _, result = run(root, metadata("unplug"), [sys.executable, "-c", "import time; time.sleep(30)"],
                            factory=lambda _: fake, guard=WallPowerGuard(source), timeout=10)
            self.assertLess(time.monotonic() - start, 4)
            self.assertIn("AC source is offline at poll", result["failure_reason"]["detail"])
            self.assertTrue(fake.closed)
            self.assertIsNotNone(source.process.poll())

    def test_cli_check(self):
        for state, code in ((ACState.ONLINE, 0), (ACState.OFFLINE, 1), (ACState.UNKNOWN, 1)):
            with self.subTest(state=state), patch("lab.power.default_source", return_value=lambda: state), \
                    patch("builtins.print") as shown:
                self.assertEqual(power.main(), code)
                self.assertIn(state.value, shown.call_args.args[0])
        for answer, code in ((DESKTOP, 0), (UNKNOWN, 1), (LAPTOP_BATTERY, 1)):
            with self.subTest(answer=answer), patch("builtins.print") as shown, \
                    patch("lab.power.default_source", return_value=WindowsHostPower(helper(answer), **FAST)):
                self.assertEqual(power.main(), code)
                self.assertIn("Windows host", shown.call_args.args[0])

    @unittest.skipUnless(power.under_wsl() and os.path.exists(power.POWERSHELL), "needs WSL with Windows interop")
    def test_real_windows_host_reading(self):
        """Host compatibility, separate from guard correctness: the CLI must agree with the reading.
        This test passes on a host that reports unknown power; then the CLI must refuse."""
        source = WindowsHostPower()
        self.addCleanup(source.close)
        state = source.admit()
        print(f"\n  real host: AC {state.value} ({source.detail})", file=sys.stderr)
        process = source.process
        source.close()
        self.assertIsNotNone(process.poll())
        self.assertFalse(source.thread.is_alive())
        with patch("builtins.print"):
            self.assertEqual(power.main() == 0, state is ACState.ONLINE)


class SuperviseTests(unittest.TestCase):
    """Review round 2, finding 1: after AC loss, SITL must stop too. lab.supervise owns its process group.
    The tests use a harmless stand-in command, not SITL."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def stand_in(self, marker, exit_code=None):
        """A leader that ignores SIGTERM and starts a descendant that ignores it too (both write their PIDs)."""
        descendant = ('import json,os,signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); '
                      f'open({str(marker) + ".tmp"!r},"w").write(json.dumps([os.getppid(),os.getpid()])); '
                      f'os.replace({str(marker) + ".tmp"!r},{str(marker)!r}); time.sleep(30)')
        code = ('import os,subprocess,sys,signal,time\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\n'
                f'subprocess.Popen([sys.executable,"-c",{descendant!r}])\n'
                f'while not os.path.exists({str(marker)!r}):\n    time.sleep(0.01)\n')
        code += f"sys.exit({exit_code})\n" if exit_code is not None else "time.sleep(30)\n"
        return [sys.executable, "-c", code]

    def assert_stopped(self, marker):
        for pid in json.loads(marker.read_text()):
            stat = Path(f"/proc/{pid}/stat")
            deadline = time.monotonic() + 1
            while stat.exists() and stat.read_text().split()[2] != "Z" and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(not stat.exists() or stat.read_text().split()[2] == "Z", f"Process {pid} still executes")

    def test_refuses_to_start_without_wall_power(self):
        for state in (ACState.OFFLINE, ACState.UNKNOWN):
            with self.subTest(state=state):
                launch = Mock()
                out = io.StringIO()
                self.assertEqual(supervise(["unused"], guard=WallPowerGuard(lambda: state), popen=launch, out=out),
                                 REFUSED)
                launch.assert_not_called()
                self.assertIn("refused to start: ac_unavailable", out.getvalue())

    def test_ac_loss_stops_the_whole_group(self):
        marker = self.root / "pids.json"
        source = Mock(side_effect=lambda: ACState.OFFLINE if marker.exists() else ACState.ONLINE)
        source.close = Mock()
        out = io.StringIO()
        start = time.monotonic()
        code = supervise(self.stand_in(marker), guard=WallPowerGuard(source), grace=0.2, out=out)
        self.assertEqual(code, AC_LOST)
        self.assertLess(time.monotonic() - start, 5)
        self.assert_stopped(marker)
        leader = json.loads(marker.read_text())[0]
        with self.assertRaises(ChildProcessError):
            os.waitpid(leader, os.WNOHANG)  # reaped
        self.assertIn("stopping process group", out.getvalue())
        self.assertIn("ac_lost", out.getvalue())
        source.close.assert_called_once_with()

    def test_host_reader_loss_stops_the_group(self):
        marker = self.root / "pids.json"
        source = WindowsHostPower(helper(*[DESKTOP] * 20, LAPTOP_BATTERY), **FAST)
        code = supervise(self.stand_in(marker), guard=WallPowerGuard(source), grace=0.2, out=io.StringIO())
        self.assertEqual(code, AC_LOST)
        self.assert_stopped(marker)
        self.assertIsNotNone(source.process.poll())  # the helper stopped too
        self.assertFalse(source.thread.is_alive())

    def test_group_members_stop_when_the_leader_ends(self):
        marker = self.root / "pids.json"
        code = supervise(self.stand_in(marker, exit_code=7), guard=WallPowerGuard(lambda: ACState.ONLINE),
                         grace=0.2, out=io.StringIO())
        self.assertEqual(code, 7)
        self.assert_stopped(marker)  # the descendant did not outlive the supervisor

    def test_signal_stops_the_group(self):
        marker = self.root / "pids.json"
        timer = threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGTERM))
        timer.start()
        self.addCleanup(timer.cancel)
        code = supervise(self.stand_in(marker), guard=WallPowerGuard(lambda: ACState.ONLINE), grace=0.2,
                         out=io.StringIO())
        self.assertEqual(code, 128 + signal.SIGTERM)
        self.assert_stopped(marker)
        self.assertIsNot(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)  # handlers restored

    def test_cli_installs_guard(self):
        with patch("lab.supervise.WallPowerGuard", return_value=WallPowerGuard(lambda: ACState.UNKNOWN)) as constructor, \
                patch("lab.supervise.subprocess.Popen") as launch, patch("sys.stderr", io.StringIO()):
            self.assertEqual(supervise_main(["--", "scripts/sitl-up"]), REFUSED)
        constructor.assert_called_once_with()
        launch.assert_not_called()
        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            supervise_main([])


class PowerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def supply(self, name="AC", kind="Mains", online="1"):
        path = self.root / name
        path.mkdir()
        (path / "type").write_text(kind + "\n")
        if online is not None:
            (path / "online").write_text(online + "\n")
        return path

    def test_missing_sources_are_unknown(self):
        self.assertIs(read_ac(self.root / "missing"), ACState.UNKNOWN)
        self.assertIs(read_ac(self.root), ACState.UNKNOWN)
        self.supply(kind="Battery")
        self.assertIs(read_ac(self.root), ACState.UNKNOWN)

    def test_malformed_sources_are_unknown(self):
        path = self.supply(online=None)
        self.assertIs(read_ac(self.root), ACState.UNKNOWN)
        for data in (b"", b"yes\n", b"2", b"1\n0", b"\xff", b"1" * 65):
            with self.subTest(data=data):
                (path / "online").write_bytes(data)
                self.assertIs(read_ac(self.root), ACState.UNKNOWN)
        (path / "type").unlink()
        self.assertIs(read_ac(self.root), ACState.UNKNOWN)
        with patch("lab.power.os.scandir", side_effect=PermissionError):
            self.assertIs(read_ac(self.root), ACState.UNKNOWN)

    def test_online_offline_and_multiple_sources(self):
        path = self.supply(online="0")
        self.assertIs(read_ac(self.root), ACState.OFFLINE)
        (path / "online").write_text("1\n")
        self.assertIs(read_ac(self.root), ACState.ONLINE)
        self.supply("AC2", online="0")
        self.supply("BAT0", kind="Battery", online=None)
        self.assertIs(read_ac(self.root), ACState.ONLINE)
        (self.root / "AC2/online").write_text("bad")
        self.assertIs(read_ac(self.root), ACState.UNKNOWN)

    def test_guard_phases_and_sticky_failure(self):
        for phase in ("before_connect", "before_launch", "poll"):
            for state in (ACState.OFFLINE, ACState.UNKNOWN, None, True):
                with self.subTest(phase=phase, state=state):
                    source = Mock(side_effect=[state, ACState.ONLINE])
                    guard = WallPowerGuard(source)
                    with self.assertRaises(RunFailure) as first:
                        guard(phase, object())
                    self.assertEqual(first.exception.code, "ac_lost" if phase == "poll" else "ac_unavailable")
                    with self.assertRaises(RunFailure) as second:
                        guard("before_connect", object())
                    self.assertIs(first.exception, second.exception)
                    source.assert_called_once_with()

    def test_callback_does_not_touch_process(self):
        class Untouchable:
            def __getattribute__(self, name):
                raise AssertionError("Guard touched the child")
        source = Mock(return_value=ACState.ONLINE)
        guard = WallPowerGuard(source)
        for phase in ("before_connect", "before_launch", "poll"):
            guard(phase, Untouchable())
        self.assertEqual(source.call_count, 3)
        with self.assertRaises(ValueError):
            guard("invalid", Untouchable())
        broken = WallPowerGuard(Mock(side_effect=OSError("source failed")))
        with self.assertRaises(RunFailure) as caught:
            broken("poll", Untouchable())
        self.assertIn("unknown", caught.exception.detail)

    def test_refusal_does_not_open_transport_or_launch(self):
        for index, state in enumerate((ACState.OFFLINE, ACState.UNKNOWN)):
            with patch("lab.run.subprocess.Popen") as launch:
                factory = Mock()
                path, result = run(self.root, metadata(str(index)), ["unused"], factory=factory,
                                   guard=WallPowerGuard(lambda: state))
                factory.assert_not_called()
                launch.assert_not_called()
                self.assertEqual(result["failure_reason"]["code"], "ac_unavailable")
                self.assertIn(state.value, result["failure_reason"]["detail"])
                self.assertEqual((path / "flight.tlog").read_bytes(), b"")

    def test_loss_before_launch_closes_transport(self):
        source = Mock(side_effect=[ACState.ONLINE, ACState.OFFLINE])
        fake = Fake()
        with patch("lab.run.subprocess.Popen") as launch:
            _, result = run(self.root, metadata(), ["unused"], factory=lambda _: fake,
                            guard=WallPowerGuard(source))
            launch.assert_not_called()
        self.assertTrue(fake.closed)
        self.assertIn("before_launch", result["failure_reason"]["detail"])

    def test_online_fake_run_preserves_success(self):
        source = Mock(return_value=ACState.ONLINE)
        fake = Fake([packet(0), packet(33)])
        _, result = run(self.root, metadata(), [sys.executable, "-u", "-c", RECEIVE_TWO + SUCCESS],
                        factory=lambda _: fake, guard=WallPowerGuard(source), timeout=2)
        self.assertTrue(result["success"])
        self.assertTrue(fake.closed)
        self.assertGreater(source.call_count, 2)

    def test_ac_loss_interrupts_receive(self):
        state = [ACState.ONLINE]
        fake = Fake()
        def receive(blocking=False):
            state[0] = ACState.OFFLINE
            return None
        fake.recv_match = receive
        child = ('import sys; sys.stdin.readline(); '
                 'print(\'{"op":"receive","type":null,"timeout":5}\',flush=True); '
                 'sys.stdin.readline()')
        start = time.monotonic()
        _, result = run(self.root, metadata(), [sys.executable, "-u", "-c", child],
                        factory=lambda _: fake, guard=WallPowerGuard(lambda: state[0]), timeout=3)
        self.assertLess(time.monotonic() - start, 2)
        self.assertIn("ac_lost", result["failure_reason"]["detail"])
        self.assertIn("AC source is offline", result["failure_reason"]["detail"])
        self.assertTrue(fake.closed)

    def test_ac_loss_stops_child_and_descendant(self):
        for index, telemetry in enumerate((False, True)):
            with self.subTest(telemetry=telemetry):
                marker = self.root / f"pids-{index}.json"
                descendant = ('import json,os,signal,time; '
                              'signal.signal(signal.SIGTERM,signal.SIG_IGN); '
                              f'open({str(marker) + ".tmp"!r},"w").write(json.dumps([os.getppid(),os.getpid()])); '
                              f'os.replace({str(marker) + ".tmp"!r},{str(marker)!r}); '
                              'time.sleep(30)')
                child = (RECEIVE_TWO if telemetry else "") + (
                    'import subprocess,sys,signal,time\n'
                    'signal.signal(signal.SIGTERM,signal.SIG_IGN)\n'
                    f'subprocess.Popen([sys.executable,"-c",{descendant!r}])\n')
                if telemetry:
                    child += ('print(\'{"op":"receive","type":null,"timeout":5}\',flush=True)\n'
                              'sys.stdin.readline()\n')
                child += 'time.sleep(30)\n'
                source = lambda: ACState.OFFLINE if marker.exists() and marker.stat().st_size else ACState.ONLINE
                fake = Fake([packet(0), packet(33)] if telemetry else [])
                start = time.monotonic()
                path, result = run(self.root, metadata(str(index)), [sys.executable, "-u", "-c", child],
                                   factory=lambda _: fake, guard=WallPowerGuard(source), timeout=3)
                self.assertLess(time.monotonic() - start, 2)
                reason = result["failure_reason"]
                self.assertEqual(reason["code"], "ac_lost" if telemetry else "runner_error")
                self.assertIn("AC source is offline at poll", reason["detail"])
                if not telemetry:
                    self.assertIn("ac_lost", reason["detail"])
                self.assertEqual(json.loads((path / "result.json").read_text()), result)
                self.assertTrue(fake.closed)
                leader, descendant_pid = json.loads(marker.read_text())
                for pid in (leader, descendant_pid):
                    stat = Path(f"/proc/{pid}/stat")
                    deadline = time.monotonic() + 0.5
                    while stat.exists() and stat.read_text().split()[2] != "Z" and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(not stat.exists() or stat.read_text().split()[2] == "Z",
                                    f"Process {pid} still executes")
                with self.assertRaises(ChildProcessError):
                    os.waitpid(leader, os.WNOHANG)

    def test_cleanup_retains_group_identity_until_kill(self):
        process = Mock(pid=12345, returncode=None)
        events = Mock()
        events.attach_mock(process.wait, "wait")
        with patch("lab.run.os.killpg", events.signal):
            stop_child(process, grace=0)
        self.assertEqual(events.mock_calls, [call.signal(12345, signal.SIGTERM),
                                            call.signal(12345, signal.SIGKILL), call.wait()])
        process.returncode = 0
        with patch("lab.run.os.killpg") as kill:
            stop_child(process, grace=0)
            kill.assert_not_called()

    def test_default_live_path_installs_guard(self):
        with patch("lab.run.WallPowerGuard", return_value=WallPowerGuard(lambda: ACState.UNKNOWN)) as constructor:
            _, result = run(self.root, metadata(), ["unused"])
        constructor.assert_called_once_with()
        self.assertEqual(result["failure_reason"]["code"], "ac_unavailable")

    def test_cli_installs_guard(self):
        args = ["--runs", str(self.root), "--run-id", "cli", "--seed", "0", "--scenario", "synthetic",
                "--mode", "offline", "--input-source", "runner", "--input-source", "autopilot",
                "--ardupilot-version", "synthetic", "--container", "synthetic@sha256:" + "a" * 64, "--", "unused"]
        with patch("lab.run.WallPowerGuard", return_value=WallPowerGuard(lambda: ACState.UNKNOWN)) as constructor, patch("builtins.print"):
            self.assertEqual(main(args), 1)
        constructor.assert_called_once_with()
        result = json.loads((self.root / "cli/result.json").read_text())
        self.assertEqual(result["failure_reason"]["code"], "ac_unavailable")


if __name__ == "__main__":
    unittest.main()
