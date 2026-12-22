"""Focused tests for scripts/sitl-up and requirements-m1.lock.

The tests use a fake source tree. They never start SITL and never install packages.
"""
import hashlib
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from lab import endpoint as lab_endpoint
from lab.link import RunFailure

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "sitl-up"
LOCK = ROOT / "requirements-m1.lock"
GIT = ["git", "-c", "user.name=t", "-c", "user.useConfigOnly=false"]
GIT_ENV = dict(os.environ, GIT_AUTHOR_EMAIL="t" + chr(64) + "x", GIT_COMMITTER_EMAIL="t" + chr(64) + "x")


class SitlUpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = Path(self.tmp.name) / "ardupilot"
        (self.src / "build/sitl/bin").mkdir(parents=True)
        (self.src / "Tools/autotest/default_params").mkdir(parents=True)
        self.binary = self.src / "build/sitl/bin/arducopter"
        self.binary.write_bytes(b"#!/bin/sh\nexit 0\n")
        self.binary.chmod(0o755)
        self.parm = self.src / "Tools/autotest/default_params/copter.parm"
        self.parm.write_text("FRAME_CLASS 1\n")
        (self.src / "README").write_text("x\n")
        subprocess.run(["git", "init", "-q", str(self.src)], check=True)
        subprocess.run(["git", "-C", str(self.src), "add", "README", "Tools"], check=True)
        subprocess.run(GIT + ["-C", str(self.src), "commit", "-q", "-m", "x"], check=True, env=GIT_ENV)
        self.commit = subprocess.run(["git", "-C", str(self.src), "rev-parse", "HEAD"],
                                     check=True, capture_output=True, text=True).stdout.strip()
        self.sha = hashlib.sha256(self.binary.read_bytes()).hexdigest()
        self.workdir = Path(self.tmp.name) / "work"
        self.lock = Path(self.tmp.name) / "lock" / "sitl-up.lock"
        self.rec = Path(self.tmp.name) / "record.txt"

    def env(self, **env):
        e = dict(os.environ, SITL_SRC_DIR=str(self.src), SITL_SRC_COMMIT=self.commit,
                 SITL_BIN_SHA256=self.sha, SITL_WORKDIR=str(self.workdir),
                 SITL_LOCK_FILE=str(self.lock), REC=str(self.rec),
                 # Every lock of these tests is in the temporary folder, never in the real runtime folder.
                 SITL_ENDPOINT_LOCK_FILE=str(Path(self.tmp.name) / "lock" / "endpoint.lock"),
                 XDG_RUNTIME_DIR=str(Path(self.tmp.name) / "runtime"))
        e.pop("SITL_ENDPOINT_RESERVED", None)
        e.pop("SITL_EXTRA_PROTECTED_DIR", None)
        e.update(env)
        return {key: value for key, value in e.items() if value is not None}

    def hold(self, path, seconds="30"):
        """A fake process that holds a lock file, as a running launcher or sweep does. Return when it holds it."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        ready = Path(self.tmp.name) / f"ready-{path.name}"
        holder = subprocess.Popen(["sh", "-c", 'exec 9>>"$0"; flock -n 9 || exit 1; touch "$1"; exec sleep "$2"',
                                   str(path), str(ready), seconds])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.terminate)
        deadline = time.time() + 5
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(ready.exists(), "the fake lock holder did not start")
        return holder

    def run_script(self, *args, cwd=None, **env):
        return subprocess.run([str(SCRIPT), *args], capture_output=True, text=True,
                              env=self.env(**env), timeout=30, cwd=cwd)

    def install_fake(self, body):
        self.binary.write_text("#!/bin/sh\n" + body)
        self.binary.chmod(0o755)
        self.sha = hashlib.sha256(self.binary.read_bytes()).hexdigest()

    def record_fake(self):
        self.install_fake('pwd > "$REC"\nfor a in "$@"; do echo "$a" >> "$REC"; done\n')

    def test_print_command_uses_binary_directly(self):
        r = self.run_script("--print")
        self.assertEqual(r.returncode, 0, r.stderr)
        line = " ".join(shlex.split(r.stdout.strip().splitlines()[-1]))
        self.assertTrue(line.startswith(str(self.binary)))
        for part in ["--model +", "--speedup 1", "--sysid 1", "--serial0 udpclient:127.0.0.1:14550", "--serial1 none",
                     "--serial2 none", "--wipe",
                     "--home -35.363261,149.165230,584,353", "--defaults " + str(self.src / "Tools/autotest/default_params/copter.parm")]:
            self.assertIn(part, line)
        self.assertNotIn("tcp:", line)
        self.assertNotIn("mavproxy", r.stdout.lower())
        self.assertFalse(self.workdir.exists(), "--print must not create the work directory")

    def test_udp_out_and_no_wipe(self):
        r = self.run_script("--print", "--udp-out", "127.0.0.1:14551", "--no-wipe")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--serial1 udpclient:127.0.0.1:14551", r.stdout)
        self.assertIn("--serial2 none", r.stdout)
        self.assertNotIn("--wipe", r.stdout)

    def test_rejects_bad_udp_out(self):
        for bad in ["0.0.0.0:14550", "localhost:14550", "127.0.0.1:80", "127.0.0.1:99999", "127.0.0.1:14550;id",
                    "127.0.0.1:14550"]:
            r = self.run_script("--print", "--udp-out", bad)
            self.assertEqual(r.returncode, 2, bad)
            self.assertEqual(r.stdout, "")

    def test_lua_option_adds_the_scripting_parameters_and_the_scripts_link(self):
        lua = Path(self.tmp.name) / "my scripts"
        lua.mkdir()
        r = self.run_script("--print", "--lua", str(lua))
        self.assertEqual(r.returncode, 0, r.stderr)
        link, command = [shlex.split(line) for line in r.stdout.strip().splitlines()[-2:]]
        self.assertEqual(link, ["ln", "-sfn", str(lua), str(self.workdir / "scripts")])
        defaults = command[command.index("--defaults") + 1].split(",")
        self.assertEqual(defaults, [str(self.parm), str(ROOT / "sitl" / "lua-scripting.parm")])
        self.assertFalse(self.workdir.exists(), "--print must not create the link")
        plain = self.run_script("--print")
        self.assertNotIn("lua-scripting.parm", plain.stdout)
        self.assertNotIn("ln -sfn", plain.stdout)

    def test_lua_start_links_the_folder_and_replaces_only_a_link(self):
        self.record_fake()
        first, second = Path(self.tmp.name) / "a", Path(self.tmp.name) / "b"
        first.mkdir()
        second.mkdir()
        (first / "x.lua").write_text("-- synthetic\n")
        for folder in (first, second):
            r = self.run_script("--lua", str(folder))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(os.readlink(self.workdir / "scripts"), str(folder))
        self.assertTrue((first / "x.lua").is_file(), "a new link never touches the old folder")
        # Kept parameters could load the scripts of the earlier start again: refuse.
        r = self.run_script("--no-wipe")
        self.assertEqual(r.returncode, 2)
        self.assertIn("earlier Lua start", r.stderr)
        self.assertEqual(self.run_script().returncode, 0, "with a wipe, scripting is off and the link is harmless")
        os.unlink(self.workdir / "scripts")
        (self.workdir / "scripts").mkdir()
        r = self.run_script("--lua", str(first))
        self.assertEqual(r.returncode, 2)
        self.assertIn("not a link made by sitl-up", r.stderr)
        self.assertTrue((self.workdir / "scripts").is_dir())

    def test_a_parameter_file_cannot_switch_scripting_on_without_lua(self):
        """The scripts link of an earlier Lua start stays in the work directory, also after a wipe. With
        SCR_ENABLE from a parameter file, those stale scripts would load."""
        self.record_fake()
        lua = Path(self.tmp.name) / "lua"
        lua.mkdir()
        self.assertEqual(self.run_script("--lua", str(lua)).returncode, 0)
        self.assertTrue((self.workdir / "scripts").is_symlink())
        self.rec.unlink()
        extra, wind = Path(self.tmp.name) / "extra.parm", Path(self.tmp.name) / "wind.parm"
        wind.write_text("SIM_WIND_SPD 3\n")
        files = ["--param-file", str(wind), "--param-file", str(extra)]
        # Spellings that AP_Param::parse_param_line reads (a line goes on as a new line after 99 bytes). One line
        # that switches scripting on is enough for the refusal, also when a later line switches it off again.
        for text in ("SCR_ENABLE 1\n", "SCR_ENABLE,1", "SCR_ENABLE\t1\r\n", " \tSCR_ENABLE = 1.0 # on\n",
                     "scr_enable 2\n", "SCR_ENABLE 0\nSCR_ENABLE 1\n", "SCR_ENABLE 1\nSCR_ENABLE 0\n",
                     "# a comment\r\nX 1\r\nSCR_ENABLE,1,@READONLY\r\n", "X 1\rSCR_ENABLE 1\r", "SCR_ENABLE 0x1\n",
                     "#" + "x" * 98 + "SCR_ENABLE 1\n"):
            with self.subTest(text=text):
                extra.write_bytes(text.encode())
                r = self.run_script(*files)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn("switches Lua scripting on", r.stderr)
                self.assertIn("Use --lua DIR", r.stderr)
                self.assertFalse(self.rec.exists(), "SITL must not start")
        for option in ("--no-wipe", "--print"):
            r = self.run_script(option, *files)
            self.assertEqual((r.returncode, r.stdout), (2, ""), option)
            self.assertIn("switches Lua scripting on", r.stderr)
        self.assertEqual(self.run_script("--print", "--lua", str(lua), *files).returncode, 0)
        for text in ("SCR_ENABLE 0\n", "SCR_ENABLE,0.0\r\n", "# SCR_ENABLE 1\n", "SCR_ENABLE\n",
                     "SCR_HEAP_SIZE 300000\n"):
            with self.subTest(text=text):
                extra.write_bytes(text.encode())
                r = self.run_script(*files)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertTrue(self.rec.exists())
                self.rec.unlink()

    def test_lua_needs_an_existing_folder(self):
        for arguments in (["--lua"], ["--lua", "--print"], ["--lua", str(Path(self.tmp.name) / "missing")]):
            r = self.run_script("--print", *arguments)
            self.assertEqual(r.returncode, 2, arguments)
            self.assertEqual(r.stdout, "")

    def test_speedup_port_and_param_files(self):
        extra = Path(self.tmp.name) / "run.parm"
        extra.write_text("SIM_WIND_SPD 3\n")
        r = self.run_script("--print", "--speedup", "10", "--port", "14720", "--param-file", str(extra),
                            "--udp-out", "127.0.0.1:14550")
        self.assertEqual(r.returncode, 0, r.stderr)
        command = shlex.split(r.stdout.strip().splitlines()[-1])
        self.assertEqual(command[command.index("--speedup") + 1], "10")
        self.assertEqual(command[command.index("--serial0") + 1], "udpclient:127.0.0.1:14720")
        self.assertEqual(command[command.index("--defaults") + 1], f"{self.parm},{extra}")
        for bad in (["--speedup", "0"], ["--speedup", "21"], ["--speedup", "2.5"], ["--speedup", "x"],
                    ["--port", "80"], ["--port", "70000"], ["--port", "14720;id"],
                    ["--port", "14720", "--udp-out", "127.0.0.1:14720"],
                    ["--param-file", str(Path(self.tmp.name) / "missing.parm")]):
            r = self.run_script("--print", *bad)
            self.assertEqual(r.returncode, 2, bad)
            self.assertEqual(r.stdout, "")
        comma = Path(self.tmp.name) / "a,b.parm"
        comma.write_text("X 1\n")
        self.assertEqual(self.run_script("--print", "--param-file", str(comma)).returncode, 2)

    def test_each_port_has_its_own_lock(self):
        self.install_fake("sleep 3\n")
        env = self.env()
        del env["SITL_LOCK_FILE"]
        env["XDG_RUNTIME_DIR"] = str(Path(self.tmp.name) / "runtime")
        first = subprocess.Popen([str(SCRIPT), "--port", "14720"], env=env, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(first.wait)
        self.addCleanup(first.terminate)
        deadline = time.time() + 5
        while not (Path(env["XDG_RUNTIME_DIR"]) / "sitl-up-14720.lock").exists() and time.time() < deadline:
            time.sleep(0.05)
        same = subprocess.run([str(SCRIPT), "--port", "14720"], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(same.returncode, 2)
        self.assertIn("another sitl-up already runs", same.stderr)
        self.install_fake("exit 0\n")  # the first process keeps its open binary; new starts use this one
        # B2: another port, but the same work directory as the running start: refused.
        second = [str(SCRIPT), "--port", "14721", "--instance", "1"]  # a second SITL has its own instance number
        shared = subprocess.run(second, env=dict(env, SITL_BIN_SHA256=self.sha),
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(shared.returncode, 2)
        self.assertIn("already uses the work directory", shared.stderr)
        # The same directory under another name (a link) meets the same lock.
        alias = Path(self.tmp.name) / "alias-of-work"
        alias.symlink_to(self.workdir)
        linked = subprocess.run(second + ["--workdir", str(alias)],
                                env=dict(env, SITL_BIN_SHA256=self.sha), capture_output=True, text=True, timeout=30)
        self.assertEqual(linked.returncode, 2)
        self.assertIn("already uses the work directory", linked.stderr)
        other = subprocess.run(second + ["--workdir", str(Path(self.tmp.name) / "work-2")],
                               env=dict(env, SITL_BIN_SHA256=self.sha), capture_output=True, text=True, timeout=30)
        self.assertEqual(other.returncode, 0, other.stderr)

    def test_each_port_has_its_own_default_work_directory(self):
        """B2: two ports no longer meet in one default work directory."""
        home = Path(self.tmp.name) / "home"
        home.mkdir()
        lines = {}
        for port in ("14550", "14720", "14721"):
            r = self.run_script("--print", "--port", port, SITL_WORKDIR=None, HOME=str(home), SITL_LOCK_FILE=None)
            self.assertEqual(r.returncode, 0, r.stderr)
            lines[port] = shlex.split(r.stdout.splitlines()[0])
        self.assertEqual(lines, {"14550": ["cd", str(home / "sitl-run")], "14720": ["cd", str(home / "sitl-run-14720")],
                                 "14721": ["cd", str(home / "sitl-run-14721")]})
        r = self.run_script("--print", "--port", "14720", SITL_WORKDIR=str(self.workdir))
        self.assertEqual(shlex.split(r.stdout.splitlines()[0]), ["cd", str(self.workdir)], "an explicit choice wins")

    def test_a_reserved_port_admits_only_the_launcher_of_its_holder(self):
        """B1: a sweep or test holds the port reservation. A launcher from anyone else stays out."""
        self.record_fake()
        endpoint = Path(self.tmp.name) / "lock" / "endpoint.lock"
        # Nobody holds the reservation: a hand start works, a false claim does not.
        self.assertEqual(self.run_script().returncode, 0)
        r = self.run_script(SITL_ENDPOINT_RESERVED="1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("nobody holds the reservation", r.stderr)
        self.rec.unlink()
        holder = self.hold(endpoint)
        r = self.run_script()
        self.assertEqual(r.returncode, 2)
        self.assertIn("reserved by a running sweep or test", r.stderr)
        # Round 2: the flag alone proves only that somebody holds the reservation. It admits nobody.
        r = self.run_script(SITL_ENDPOINT_RESERVED="1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("reserved by a running sweep or test", r.stderr)
        self.assertFalse(self.rec.exists(), "SITL did not start")
        holder.terminate()
        holder.wait()
        # A real reservation: only the launcher that carries the holder's token starts.
        with self.reader_environment():
            reservation = lab_endpoint.Reservation(14550)
            self.addCleanup(reservation.release)
            token = reservation.child_env()["SITL_ENDPOINT_RESERVED"]
        for claim in (None, "1", "0" * 32):
            r = self.run_script(SITL_ENDPOINT_RESERVED=claim)
            self.assertEqual(r.returncode, 2, claim)
            self.assertIn("reserved by a running sweep or test", r.stderr)
        self.assertFalse(self.rec.exists(), "SITL did not start")
        r = self.run_script(SITL_ENDPOINT_RESERVED=token)  # the holder's own launcher
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.rec.exists())
        reservation.release()
        r = self.run_script(SITL_ENDPOINT_RESERVED=token)  # the token of a reservation that ended
        self.assertEqual(r.returncode, 2)
        self.assertIn("nobody holds the reservation", r.stderr)

    def reader_environment(self):
        """The environment of a sweep or test with the default settings: the lock folder of these tests,
        no lock file of its own."""
        clean = {k: v for k, v in os.environ.items() if k not in ("SITL_LOCK_FILE", "SITL_ENDPOINT_LOCK_FILE")}
        return mock.patch.dict(os.environ, dict(clean, XDG_RUNTIME_DIR=str(Path(self.tmp.name) / "runtime")), clear=True)

    def start_held(self, *args, **env):
        """Start a launcher whose fake SITL stays alive until the test releases it. Return when SITL runs."""
        if not hasattr(self, "started"):
            self.hold_fake()
        process = subprocess.Popen([str(SCRIPT), *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   env=self.env(STARTED=str(self.started), RELEASE=str(self.release), **env))
        self.addCleanup(process.wait)
        self.addCleanup(self.release.write_text, "go")
        before = len(self.started.read_text().split()) if self.started.exists() else 0
        deadline = time.time() + 10
        while time.time() < deadline and process.poll() is None and not (
                self.started.exists() and len(self.started.read_text().split()) > before):
            time.sleep(0.02)
        self.assertIsNone(process.poll(), "the fake SITL did not start")
        return process

    def test_a_launcher_with_its_own_lock_file_still_owns_the_port(self):
        """B1, round 2: a hand start with SITL_LOCK_FILE (as other jobs use it) is quiet at first. A reader
        with the default settings must still find it, in either start order, and so must a second launcher."""
        own = Path(self.tmp.name) / "lock" / "my-own.lock"
        self.start_held("--port", "14733", SITL_LOCK_FILE=str(own))
        with self.reader_environment():
            with self.assertRaisesRegex(RunFailure, "a SITL launcher already owns UDP port 14733"):
                lab_endpoint.Reservation(14733)
            self.assertEqual(lab_endpoint.launcher_lock_path(14733), Path(self.tmp.name) / "runtime" / "sitl-up-14733.lock")
        # A second launcher with the default lock, or with another lock file of its own, stays out too.
        for lock in (None, str(Path(self.tmp.name) / "lock" / "another.lock")):
            r = self.run_script("--port", "14733", "--instance", "1", "--workdir", str(Path(self.tmp.name) / "work-b"),
                                SITL_LOCK_FILE=lock)
            self.assertEqual(r.returncode, 2, lock)
            self.assertIn("another sitl-up already runs", r.stderr)
        # The --udp-out port of a third launcher meets the same lock of the port.
        r = self.run_script("--port", "14734", "--instance", "2", "--udp-out", "127.0.0.1:14733",
                            "--workdir", str(Path(self.tmp.name) / "work-c"))
        self.assertEqual(r.returncode, 2)
        self.assertIn("belongs to another sitl-up", r.stderr)

    def test_two_simulators_on_two_ports_never_share_an_instance(self):
        """B2, round 2: the instance number fixes RC input (UDP 5501 + 10 * N), whatever the MAVLink port is.
        One network holds one SITL for each instance number, also when a sweep reserved it."""
        self.start_held("--port", "14720")
        self.record_fake()  # the held process keeps running its loop; new starts use this fake
        work = ["--workdir", str(Path(self.tmp.name) / "work-2")]
        r = self.run_script("--port", "14721", *work, SITL_LOCK_FILE=None)
        self.assertEqual(r.returncode, 2)
        self.assertIn("SITL instance 0 already runs on this network", r.stderr)
        self.assertIn("UDP 5501", r.stderr)
        self.assertFalse(self.rec.exists(), "the second SITL did not start")
        self.assertFalse((Path(self.tmp.name) / "work-2").exists())
        r = self.run_script("--port", "14721", "--instance", "1", *work, SITL_LOCK_FILE=None)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--instance", self.rec.read_text().split())
        self.rec.unlink()
        # A sweep on a third port holds instance 3 for its whole batch: an outside launcher on any port stays out.
        with self.reader_environment():
            reservation = lab_endpoint.Reservation(14722, instance=3)
            self.addCleanup(reservation.release)
        r = self.run_script("--port", "14723", "--instance", "3", *work, SITL_LOCK_FILE=None)
        self.assertEqual(r.returncode, 2)
        self.assertIn("SITL instance 3 already runs on this network", r.stderr)
        self.assertFalse(self.rec.exists())
        r = self.run_script("--port", "14722", "--instance", "3", *work, SITL_LOCK_FILE=None,
                            SITL_ENDPOINT_RESERVED=reservation.child_env()["SITL_ENDPOINT_RESERVED"])
        self.assertEqual(r.returncode, 0, r.stderr)  # the launcher that the holder started

    def test_the_instance_stays_taken_until_the_simulator_of_the_holder_is_gone(self):
        """B2, round 3: a sweep reserves instance 0 and starts its launcher. The teardown cannot be
        confirmed, the sweep ends and releases its locks, and the simulator is still alive. No reader and
        no launcher on another port may take instance 0 until that process is gone."""
        with self.reader_environment():
            first = lab_endpoint.Reservation(14724)
            self.addCleanup(first.release)
            token = first.child_env()["SITL_ENDPOINT_RESERVED"]
        simulator = self.start_held("--port", "14724", SITL_LOCK_FILE=None, SITL_ENDPOINT_LOCK_FILE=None,
                                    SITL_ENDPOINT_RESERVED=token)
        first.release()  # the batch of the first sweep is over; its simulator still runs
        with self.reader_environment():
            with self.assertRaisesRegex(RunFailure, "SITL instance 0.*still alive on this network"):
                lab_endpoint.Reservation(14725)
            lab_endpoint.Reservation(14726, instance=1).release()  # another instance number is free
        self.record_fake()  # the held process keeps running its loop; new starts use this fake
        work = ["--workdir", str(Path(self.tmp.name) / "work-2")]
        r = self.run_script("--port", "14725", *work, SITL_LOCK_FILE=None, SITL_ENDPOINT_LOCK_FILE=None)
        self.assertEqual(r.returncode, 2)
        self.assertIn("SITL of instance 0 from an earlier start is still alive", r.stderr)
        self.assertFalse(self.rec.exists(), "no second simulator started")
        self.assertFalse((Path(self.tmp.name) / "work-2").exists())
        self.release.write_text("go")  # the first simulator ends: the kernel frees its lock
        simulator.wait(10)
        with self.reader_environment():
            second = lab_endpoint.Reservation(14725)
            self.addCleanup(second.release)
        r = self.run_script("--port", "14725", *work, SITL_LOCK_FILE=None, SITL_ENDPOINT_LOCK_FILE=None,
                            SITL_ENDPOINT_RESERVED=second.child_env()["SITL_ENDPOINT_RESERVED"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.rec.exists(), "the launcher of the second sweep starts")

    def test_a_hand_start_holds_the_live_lock_too(self):
        """B2: every launcher holds the live lock, also one that nobody reserved for."""
        self.start_held("--port", "14727", SITL_LOCK_FILE=None, SITL_ENDPOINT_LOCK_FILE=None)
        with self.reader_environment():
            live = lab_endpoint.instance_live_lock_path(0)
            self.assertEqual(live.name, f"sitl-instance-{lab_endpoint.network_id()}-0.live.lock")
            self.assertTrue(live.is_file())
            with self.assertRaisesRegex(RunFailure, "SITL instance 0 already runs"):  # the instance lock comes first
                lab_endpoint.Reservation(14728)
        self.assertIn("sitl-instance-${NETWORK:-0}-$INSTANCE.live.lock", SCRIPT.read_text())

    def test_no_lock_file_goes_into_the_owners_folder(self):
        """S5, round 2: the lock folder itself can point into the owner's folder (a temporary stand-in). The
        locks of the port, of the instance and of the --udp-out port are refused like the caller's own."""
        self.record_fake()
        owner = Path(self.tmp.name) / "owner"
        owner.mkdir()
        (Path(self.tmp.name) / "alias").symlink_to(owner)
        for runtime in (owner, Path(self.tmp.name) / "alias" / "run"):
            for arguments in ([], ["--udp-out", "127.0.0.1:14731"]):
                for mode in ([], ["--print"]):
                    r = self.run_script(*mode, *arguments, SITL_EXTRA_PROTECTED_DIR=str(owner),
                                        XDG_RUNTIME_DIR=str(runtime))
                    self.assertEqual(r.returncode, 2, (runtime, arguments, mode))
                    self.assertIn("the owner's", r.stderr)
        self.assertEqual(list(owner.iterdir()), [], "nothing was created in the owner's folder")
        self.assertFalse(self.rec.exists())

    def test_the_second_output_port_is_locked_like_a_first_port(self):
        """B2: SERIAL1 of one SITL never sends to the port of another SITL or of a sweep."""
        self.record_fake()
        runtime = Path(self.tmp.name) / "runtime"
        r = self.run_script("--udp-out", "127.0.0.1:14731")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((runtime / "sitl-up-14731.lock").exists())
        holder = self.hold(runtime / "sitl-up-14731.lock")  # another launcher has SERIAL0 on 14731
        r = self.run_script("--udp-out", "127.0.0.1:14731")
        self.assertEqual(r.returncode, 2)
        self.assertIn("belongs to another sitl-up", r.stderr)
        holder.terminate()
        holder.wait()
        self.hold(runtime / "sitl-endpoint-14731.lock")      # a sweep reserved 14731
        r = self.run_script("--udp-out", "127.0.0.1:14731")
        self.assertEqual(r.returncode, 2)
        self.assertIn("reserved by a running sweep or test", r.stderr)

    def test_the_owners_folder_is_never_a_write_destination(self):
        """S5, with a temporary stand-in for lua/landing: not as a work directory or a lock file, also not through a link."""
        self.record_fake()
        owner = Path(self.tmp.name) / "owner"
        owner.mkdir()
        (Path(self.tmp.name) / "alias").symlink_to(owner)
        cases = ((["--workdir", str(owner / "run")], {}), (["--workdir", str(Path(self.tmp.name) / "alias" / "x" / "run")], {}),
                 (["--workdir", str(owner)], {}), ([], {"SITL_LOCK_FILE": str(owner / "sitl-up.lock")}),
                 ([], {"SITL_ENDPOINT_LOCK_FILE": str(Path(self.tmp.name) / "alias" / "e.lock")}))
        for arguments, env in cases:
            for mode in ([], ["--print"]):
                r = self.run_script(*mode, *arguments, SITL_EXTRA_PROTECTED_DIR=str(owner), **env)
                self.assertEqual(r.returncode, 2, (arguments, env))
                self.assertIn("the owner's", r.stderr)
        self.assertEqual(list(owner.iterdir()), [], "nothing was created in the owner's folder")
        self.assertFalse(self.rec.exists())
        self.assertIn('PROTECTED=("$REPO/lua/landing")', SCRIPT.read_text())

    def test_instance_number(self):
        """B2: a second SITL on one network gets its own instance, which moves the RC input port."""
        r = self.run_script("--print", "--instance", "2")
        self.assertEqual(r.returncode, 0, r.stderr)
        command = shlex.split(r.stdout.strip().splitlines()[-1])
        self.assertEqual(command[command.index("--instance") + 1], "2")
        self.assertNotIn("--instance", self.run_script("--print").stdout)
        for bad in ("10", "-1", "x", "1;id"):
            self.assertEqual(self.run_script("--print", "--instance", bad).returncode, 2, bad)

    def test_rejects_unknown_option(self):
        r = self.run_script("--print", "--bogus")
        self.assertEqual(r.returncode, 2)
        self.assertIn("unknown option", r.stderr)

    def test_binary_hash_mismatch_refuses(self):
        r = self.run_script("--print", SITL_BIN_SHA256="0" * 64)
        self.assertEqual(r.returncode, 2)
        self.assertIn("sha256", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_source_commit_mismatch_refuses(self):
        r = self.run_script("--print", SITL_SRC_COMMIT="1" * 40)
        self.assertEqual(r.returncode, 2)
        self.assertIn("commit", r.stderr)

    def test_missing_binary_refuses(self):
        self.binary.unlink()
        r = self.run_script("--print")
        self.assertEqual(r.returncode, 2)
        self.assertIn("binary not found", r.stderr)

    def test_pin_override_prints_warning(self):
        r = self.run_script("--print")
        self.assertIn("WARNING", r.stderr)  # the test pins differ from the built-in pins
        r = self.run_script("--print", SITL_SRC_COMMIT="", SITL_BIN_SHA256="")
        self.assertNotIn("WARNING", r.stderr)

    def test_missing_defaults_file_refuses(self):
        self.parm.unlink()
        r = self.run_script("--print")
        self.assertEqual(r.returncode, 2)
        self.assertIn("defaults file not found", r.stderr)

    def test_changed_defaults_file_refuses(self):
        self.parm.write_text("FRAME_CLASS 2\n")
        r = self.run_script("--print")
        self.assertEqual(r.returncode, 2)
        self.assertIn("defaults file differs", r.stderr)

    def test_dirty_source_tree_refuses(self):
        (self.src / "README").write_text("changed\n")
        r = self.run_script("--print")
        self.assertEqual(r.returncode, 2)
        self.assertIn("uncommitted changes", r.stderr)

    def test_options_without_value_refuse(self):
        for opt, text in [("--udp-out", "needs HOST:PORT"), ("--workdir", "needs DIR")]:
            r = self.run_script(opt)
            self.assertEqual(r.returncode, 2, opt)
            self.assertIn(text, r.stderr)

    def test_workdir_before_print_refuses(self):
        r = self.run_script("--workdir", "--print")
        self.assertEqual(r.returncode, 2)
        self.assertIn("not an option", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_print_quotes_workdir(self):
        r = self.run_script("--print", "--workdir", str(self.workdir) + " x;y")
        self.assertEqual(r.returncode, 0, r.stderr)
        first = shlex.split(r.stdout.splitlines()[0])
        self.assertEqual(first, ["cd", str(self.workdir) + " x;y"])

    def test_real_start_path_runs_in_workdir_with_args(self):
        self.record_fake()
        r = self.run_script()
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = self.rec.read_text().splitlines()
        self.assertEqual(Path(lines[0]).resolve(), self.workdir.resolve())
        args = lines[1:]
        self.assertEqual(args[args.index("--serial0") + 1], "udpclient:127.0.0.1:14550")
        self.assertEqual(args[args.index("--serial1") + 1], "none")
        self.assertEqual(args[args.index("--serial2") + 1], "none")
        self.assertIn("--wipe", args)
        self.assertEqual(args[args.index("--defaults") + 1], str(self.parm))

    def test_relative_paths_are_made_absolute(self):
        self.record_fake()
        r = self.run_script("--workdir", "rel-work", cwd=self.tmp.name,
                            SITL_SRC_DIR="ardupilot", SITL_LOCK_FILE="rel-lock")
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = self.rec.read_text().splitlines()
        self.assertEqual(Path(lines[0]).resolve(), (Path(self.tmp.name) / "rel-work").resolve())
        defaults = lines[1:][lines.index("--defaults") ]
        self.assertTrue(os.path.isabs(defaults), defaults)

    def hold_fake(self):
        self.started = Path(self.tmp.name) / "started"
        self.release = Path(self.tmp.name) / "release"
        self.install_fake('echo $$ >> "$STARTED"\nwhile [ ! -e "$RELEASE" ]; do sleep 0.1; done\n')

    def test_concurrent_starts_only_one_runs(self):
        self.hold_fake()
        env = self.env(STARTED=str(self.started), RELEASE=str(self.release))
        procs = [subprocess.Popen([str(SCRIPT)], env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) for _ in range(4)]
        try:
            deadline = time.time() + 20
            while time.time() < deadline and sum(p.poll() is not None for p in procs) < 3:
                time.sleep(0.05)
            self.assertEqual(sum(p.poll() is not None for p in procs), 3)
            self.release.write_text("go")
            results = [p.communicate(timeout=20) + (p.returncode,) for p in procs]
        finally:
            self.release.write_text("go")
            for p in procs:
                p.kill()
        codes = sorted(r[2] for r in results)
        self.assertEqual(codes, [0, 2, 2, 2], results)
        self.assertEqual(len(self.started.read_text().split()), 1)
        self.assertTrue(any("already runs" in r[1] for r in results))

    def test_default_pins_name_the_p2_build(self):
        text = SCRIPT.read_text()
        self.assertIn("fb773567896014da007bca58358704d4a0d8516f", text)
        self.assertIn("4caa3e509113eb1622383fa55f11a0078f2526042481095c056a22d04c1b9b95", text)

    def test_script_has_no_mavproxy_or_absolute_home(self):
        text = SCRIPT.read_text()
        self.assertNotRegex(text, r"sim_vehicle|mavproxy\.py")
        self.assertNotRegex(text, r"/home/[a-z]")


class LockTests(unittest.TestCase):
    def blocks(self):
        text = LOCK.read_text()
        lines = [l for l in text.splitlines() if re.match(r"^[A-Za-z0-9._-]+==", l)]
        return text, lines

    def test_every_requirement_is_pinned_and_hashed(self):
        text, reqs = self.blocks()
        self.assertGreaterEqual(len(reqs), 10)
        self.assertIn("mavproxy==", text)
        self.assertIn("pymavlink==", text)
        blocks = re.split(r"(?m)^(?=[A-Za-z0-9._-]+==)", text)[1:]  # drop the header before the first package
        self.assertEqual(len(blocks), len(reqs))
        for block in blocks:
            self.assertRegex(block, r"--hash=sha256:[0-9a-f]{64}", block[:40])

    def test_no_unsafe_entries(self):
        text = LOCK.read_text()
        self.assertNotRegex(text, r"(?m)^\s*(-e|git\+|https?://|file:)")
        self.assertNotRegex(text, r"/home/|/tmp/")

    def test_input_pins_mavproxy(self):
        self.assertRegex((ROOT / "requirements-m1.in").read_text(), r"(?m)^MAVProxy==\d")


if __name__ == "__main__":
    unittest.main()
