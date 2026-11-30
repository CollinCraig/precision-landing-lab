"""Tests for the vehicle log reader (lab/vehicle_log.py).

Every log here is SYNTHETIC FIXTURE DATA made by tests/dataflash_support.py. No SITL starts. One test
reads the pinned ArduPilot source when it is on this computer, to check the reason numbers.
"""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))  # tests import their support modules by name
from lab import sweep_flight, vehicle_log
from dataflash_support import (AUTO, EKF_FAILSAFE, GCS_COMMAND, GUIDED, LAND, SCRIPTING, dataflash, mode_record,
                               write_log)

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get("SITL_SRC_DIR", Path.home() / "src" / "ardupilot"))
PIN = re.search(r'BUILTIN_COMMIT="([0-9a-f]{40})"', (ROOT / "scripts" / "sitl-up").read_text()).group(1)


def at_the_pin():
    try:
        head = subprocess.run(["git", "-C", str(SOURCE), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    except OSError:
        return False
    return head == PIN


class ReaderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def log(self, data, name="flight.BIN"):
        path = self.tmp / name
        path.write_bytes(data)
        return path

    def test_mode_and_parameter_records_are_read_in_order_with_their_reason(self):
        data = dataflash(modes=[(24.5, AUTO, GCS_COMMAND), (61.25, GUIDED, SCRIPTING), (70.0, LAND, EKF_FAILSAFE)],
                         params=[(24.5, "SIM_GPS1_ENABLE", 1.0), (70.211904, "SIM_GPS1_ENABLE", 0.0)])
        found = vehicle_log.read(self.log(data))
        self.assertEqual([(m["TimeUS"], m["ModeNum"], m["Rsn"]) for m in found["MODE"]],
                         [(24500000, 3, 2), (61250000, 4, 32), (70000000, 9, 6)])
        self.assertEqual([(p["TimeUS"], p["Name"], p["Value"]) for p in found["PARM"]],
                         [(24500000, "SIM_GPS1_ENABLE", 1.0), (70211904, "SIM_GPS1_ENABLE", 0.0)])
        self.assertEqual(found["skipped_bytes"], 0)
        self.assertEqual(vehicle_log.read(self.log(data), names=("MODE",)).keys(), {"MODE", "skipped_bytes"})

    def test_damage_is_skipped_and_counted_and_a_cut_off_record_is_ignored(self):
        whole = dataflash(modes=[(10.0, AUTO, GCS_COMMAND), (20.0, GUIDED, SCRIPTING)])
        cut = whole.index(mode_record(20.0, GUIDED, SCRIPTING))
        damaged = whole[:cut] + b"\x00\x01garbage\xa3" + whole[cut:]
        found = vehicle_log.read(self.log(damaged))
        self.assertEqual([m["Rsn"] for m in found["MODE"]], [2, 32], "the reader finds the next record again")
        self.assertEqual(found["skipped_bytes"], 10)
        short = vehicle_log.read(self.log(whole[:cut + 5]))  # the file ends inside the second MODE record
        self.assertEqual([m["Rsn"] for m in short["MODE"]], [2])
        self.assertEqual(vehicle_log.read(self.log(b""))["MODE"], [])
        self.assertEqual(vehicle_log.read(self.log(b"not a log at all"))["skipped_bytes"], 16)

    def test_a_run_folder_gives_its_one_log_with_a_checksum(self):
        run = self.tmp / "run"
        run.mkdir()
        nothing = vehicle_log.evidence(run)
        self.assertEqual((nothing["modes"], nothing["params"], nothing["file"]), (None, None, None))
        self.assertIn("no vehicle log", nothing["error"])
        path = write_log(run, modes=[(61.25, GUIDED, SCRIPTING)], params=[(70.2, "SIM_BARO_FREEZE", 1.0)])
        found = vehicle_log.evidence(run)
        self.assertIsNone(found["error"])
        self.assertEqual(found["file"], "sitl/logs/00000001.BIN")
        self.assertEqual((found["bytes"], len(found["sha256"])), (path.stat().st_size, 64))
        self.assertEqual(found["modes"], [[61.25, 4, 32]])
        self.assertEqual(found["params"], [[70.2, "SIM_BARO_FREEZE", 1.0]])
        write_log(run, name="00000002.BIN")  # two logs: nothing says which one is this flight
        two = vehicle_log.evidence(run)
        self.assertEqual((two["modes"], two["sha256"]), (None, None))
        self.assertIn("2 vehicle logs", two["error"])

    def test_the_reader_needs_no_package_outside_the_standard_library(self):
        text = (ROOT / "lab" / "vehicle_log.py").read_text()
        self.assertNotIn("pymavlink", text.split('"""', 2)[2])


class ReasonTests(unittest.TestCase):
    """B5: the Lua credit rests on one enum value. It must be the value of the pinned ArduPilot."""

    def test_the_rule_names_reason_32(self):
        self.assertEqual((vehicle_log.SCRIPTING, sweep_flight.SCRIPTING, SCRIPTING), (32, 32, 32))
        self.assertEqual(vehicle_log.reason_name(32), "SCRIPTING")
        self.assertEqual(vehicle_log.reason_name(2), "GCS_COMMAND")
        self.assertEqual(vehicle_log.reason_name(200), "reason 200")
        self.assertNotIn(32, vehicle_log.EXTERNAL_REASONS)
        self.assertIn("SCRIPTING (32)", sweep_flight.TAKEOVER_RULE)

    @unittest.skipUnless(at_the_pin(), "needs the ArduPilot source at the pinned commit")
    def test_the_reason_numbers_are_those_of_the_pinned_source(self):
        header = (SOURCE / "libraries" / "AP_Vehicle" / "ModeReason.h").read_text()
        pinned = {int(number): name for name, number in re.findall(r"^\s*([A-Z_0-9]+)\s*=\s*(\d+),", header, re.M)}
        self.assertEqual(pinned[32], "SCRIPTING")
        for number, name in vehicle_log.REASON_NAMES.items():
            self.assertEqual(pinned.get(number), name, number)
        for number, name in vehicle_log.EXTERNAL_REASONS.items():
            self.assertEqual(pinned.get(number), name, number)
        # A script's vehicle:set_mode() always gives this reason: the binding passes it as a literal.
        bindings = (SOURCE / "libraries/AP_Scripting/generator/description/bindings.desc").read_text()
        self.assertRegex(bindings, r"singleton AP_Vehicle method set_mode boolean uint8_t'skip_check "
                                   r"ModeReason::SCRIPTING'literal")
        layouts = (SOURCE / "libraries" / "AP_Logger" / "LogStructure.h").read_text()
        self.assertIn('"MODE", "QMBB",         "TimeUS,Mode,ModeNum,Rsn"', layouts)
        self.assertIn('"PARM", "QNff",        "TimeUS,Name,Value,Default"', layouts)


if __name__ == "__main__":
    unittest.main()
