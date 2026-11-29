"""Lua scripting checks. The static tests run everywhere. The SITL test is opt-in (LUA_RUN_SITL=1).

The owner writes the landing controller by hand. These tests keep the platform out of that folder
and keep the only platform Lua script (lua/hello/hello.lua) inert.
"""
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
LANDING = ROOT / "lua" / "landing"
HELLO = ROOT / "lua" / "hello" / "hello.lua"
MARK = "pll-hello: Lua scripting works (3/3)"


def tracked(path):
    out = subprocess.run(["git", "ls-files", "--", str(path)], cwd=ROOT, capture_output=True, text=True, check=True)
    return sorted(out.stdout.split())


class LandingFolderTests(unittest.TestCase):
    def test_the_landing_folder_holds_only_its_readme(self):
        self.assertEqual(tracked(LANDING), ["lua/landing/README.md"])
        text = (LANDING / "README.md").read_text()
        for phrase in ("Collin", "by hand", "No agent writes", "docs/lua-api-cheatsheet.md", "docs/lua-scripting.md"):
            self.assertIn(phrase, text)

    def test_git_ignores_scripts_in_the_landing_folder(self):
        """The owner's script belongs to his repository. A copy dropped here must never be committed."""
        done = subprocess.run(["git", "check-ignore", "-q", "lua/landing/my-controller.lua"], cwd=ROOT)
        self.assertEqual(done.returncode, 0)
        done = subprocess.run(["git", "check-ignore", "-q", "lua/landing/README.md"], cwd=ROOT)
        self.assertEqual(done.returncode, 1)

    def test_the_platform_tracks_one_lua_script_and_it_is_inert(self):
        self.assertEqual([p for p in tracked(ROOT) if p.endswith(".lua")], ["lua/hello/hello.lua"])
        code = "\n".join(line.split("--")[0] for line in HELLO.read_text().splitlines())
        code = re.sub(r'"[^"]*"', '""', code)  # text inside string literals is not code
        # The only binding it may use is gcs:send_text. Everything else on this list reads or commands the vehicle.
        used = set(re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*[:.]\s*[A-Za-z_]", code)) - {"string"}
        self.assertEqual(used, {"gcs"})
        self.assertEqual(set(re.findall(r"gcs:([a-z_]+)", code)), {"send_text"})
        for word in ("vehicle", "ahrs", "arming", "param", "SRV_Channels", "rc", "mission", "gps", "precland"):
            self.assertNotRegex(code, rf"\b{word}\b")

    def test_the_cheat_sheet_holds_no_script(self):
        """The cheat sheet is a reference: names and one-line meanings, no control loop to copy."""
        text = (ROOT / "docs" / "lua-api-cheatsheet.md").read_text()
        blocks = re.findall(r"```(?:lua)?\n(.*?)```", text, flags=re.S)
        for block in blocks:
            self.assertLessEqual(len(block.strip().splitlines()), 8, block)
            for name in ("set_target_", "set_mode", "arming:"):
                self.assertNotIn(name, block)

    def test_the_opt_in_sitl_test_reserves_its_port_before_it_binds(self):
        """B1: no reusable `udpin` socket here either, and the reservation comes first."""
        text = Path(__file__).read_text()
        body = text[text.index("class HelloInSitlTests"):]
        self.assertNotIn("mavlink_" + "connection", body)
        self.assertNotIn("udp" + "in:", body)
        self.assertLess(body.index("endpoint.Reservation(port)"), body.index("endpoint.open_exclusive(port)"))
        self.assertLess(body.index("endpoint.open_exclusive(port)"), body.index("subprocess.Popen("))

    def test_the_parameter_file_enables_scripting(self):
        lines = [line.split() for line in (ROOT / "sitl" / "lua-scripting.parm").read_text().splitlines()
                 if line.strip() and not line.startswith("#")]
        self.assertEqual(dict(lines), {"SCR_ENABLE": "1", "SCR_HEAP_SIZE": "307200"})


@unittest.skipUnless(os.environ.get("LUA_RUN_SITL") == "1", "the SITL test needs LUA_RUN_SITL=1 (docs/lua-scripting.md)")
class HelloInSitlTests(unittest.TestCase):
    def test_the_hello_script_loads_and_runs_in_sitl(self):
        """Start the pinned SITL under the power supervisor with lua/hello and wait for its third message."""
        from lab import endpoint
        port = int(os.environ.get("LUA_SITL_PORT", "14550"))
        with tempfile.TemporaryDirectory() as tmp:
            # Reserve the port first, then bind an exclusive receiver (lab/endpoint.py). A taken port
            # fails here, before anything is read from it: set LUA_SITL_PORT to a free port.
            reservation = endpoint.Reservation(port)
            self.addCleanup(reservation.release)
            link = endpoint.open_exclusive(port)
            self.addCleanup(link.close)
            time.sleep(0.5)
            self.assertIsNone(link.recv_match(blocking=False), "another SITL already sends to this port: set LUA_SITL_PORT")
            log = open(Path(tmp) / "sitl.log", "wb")
            self.addCleanup(log.close)
            supervisor = subprocess.Popen(
                [sys.executable, "-m", "lab.supervise", "--", "scripts/sitl-up", "--lua", "lua/hello",
                 "--port", str(port), "--workdir", str(Path(tmp) / "sitl")],
                cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, env=reservation.child_env())
            texts, armed, modes = [], False, set()
            try:
                deadline = time.monotonic() + 90
                beat = 0.0
                while time.monotonic() < deadline and MARK not in texts:
                    self.assertIsNone(supervisor.poll(), "the supervisor stopped: " + (Path(tmp) / "sitl.log").read_text())
                    if time.monotonic() - beat >= 1.0:
                        # The autopilot sends text messages only to a link that it has heard from.
                        beat = time.monotonic()
                        link.mav.heartbeat_send(6, 8, 0, 0, 0)  # ground station heartbeat: it commands nothing
                    message = link.recv_match(blocking=False)
                    if message is None:
                        time.sleep(0.01)
                    elif message.get_type() == "STATUSTEXT":
                        texts.append(message.text.rstrip("\0"))
                    elif message.get_type() == "HEARTBEAT" and message.get_srcSystem() == 1:
                        armed = armed or bool(message.base_mode & 128)
                        modes.add(message.custom_mode)
            finally:
                supervisor.send_signal(signal.SIGINT)  # only the supervisor that this test started
                supervisor.wait(20)
            self.assertIn(MARK, texts, texts)
            self.assertEqual([t for t in texts if t.startswith("pll-hello")],
                             [f"pll-hello: Lua scripting works ({n}/3)" for n in (1, 2, 3)])
            self.assertFalse(armed, "the hello script must not arm the vehicle")
            self.assertEqual(modes, {0}, "the hello script must not change the flight mode")
            self.assertFalse([t for t in texts if "Lua:" in t and "error" in t.lower()], texts)


if __name__ == "__main__":
    unittest.main()
