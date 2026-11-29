"""Tests for the seeded SITL sweep (lab/sweep.py, lab/sweep_flight.py).

They never start SITL. Flights are synthetic: a fake flight class returns a made-up observation,
and hand-made telemetry values drive the touchdown tracker. No number here is a flight result.
"""
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import types
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))  # tests import m1_support by name
from lab import sweep, sweep_flight
from lab.link import RunFailure
from m1_support import wire

ROOT = Path(__file__).resolve().parents[1]
GIT = {"commit": "b" * 40, "dirty": True}
CONTAINER = "synthetic@sha256:" + "a" * 64


def suite():
    return sweep.load_suite(sweep.DEFAULT_SUITE)


def observation(**changes):
    """A synthetic observation of a clean landing 0.1 m from the pad centre."""
    obs = sweep_flight.Flight.empty()
    obs.update(armed_s=40.0, airborne_s=44.0, descent_s=60.0, touchdown_s=80.0, disarmed_s=83.0, end_s=84.0,
               max_height_m=10.0, stop="complete", modes=[[None, 0], [20.0, 3]],
               touchdown={"t_sim_s": 80.0, "north_err_m": 0.06, "east_err_m": 0.08, "radial_err_m": 0.1,
                          "speed_mps": 0.5})
    obs.update(changes)
    return obs


class SuiteTests(unittest.TestCase):
    def test_the_default_suite_has_100_registered_seeds_and_says_what_it_is(self):
        data, digest = suite()
        self.assertEqual(len(data["seeds"]), 100)
        self.assertEqual(len(set(data["seeds"])), 100)
        self.assertEqual(len(digest), 64)
        self.assertIn("not the evaluation seed set", data["purpose"])
        self.assertEqual(data["ardupilot"], "Copter-4.7.2")

    def test_conditions_are_fixed_by_the_seed(self):
        data, _ = suite()
        # Golden values: a change here changes what every registered seed means. Make a new suite version instead.
        self.assertEqual(sweep.conditions(data, 5200),
                         {"wind": {"speed_mps": 7.23, "direction_deg": 224.2, "turbulence_mps": 0.94},
                          "fault": {"kind": "gps_loss", "start_after_descent_s": 1.97, "duration_s": 2.22}})
        self.assertEqual(sweep.conditions(data, 5214),
                         {"wind": {"speed_mps": 7.2, "direction_deg": 282.7, "turbulence_mps": 0.34},
                          "fault": {"kind": "gps_glitch", "start_after_descent_s": 3.07, "duration_s": 8.55,
                                    "offset_m": 6.5, "bearing_deg": 254.4}})
        self.assertEqual(sweep.conditions(data, 5207)["fault"], {"kind": "none"})
        self.assertEqual(sweep.conditions(data, 5200), sweep.conditions(data, 5200))

    def test_conditions_stay_inside_the_registered_ranges_and_use_every_fault(self):
        data, _ = suite()
        kinds = set()
        for seed in data["seeds"]:
            cond = sweep.conditions(data, seed)
            kinds.add(cond["fault"]["kind"])
            for key, bounds in (("speed_mps", data["wind"]["speed_mps"]), ("direction_deg", data["wind"]["direction_deg"]),
                                ("turbulence_mps", data["wind"]["turbulence_mps"])):
                self.assertTrue(bounds[0] <= cond["wind"][key] <= bounds[1])
            if cond["fault"]["kind"] != "none":
                self.assertTrue(0 <= cond["fault"]["start_after_descent_s"] <= 8)
                self.assertTrue(2 <= cond["fault"]["duration_s"] <= 10)
        self.assertEqual(kinds, set(sweep.FAULT_KINDS))

    def test_bad_suites_are_refused(self):
        data, _ = suite()
        for change in ({"seeds": [1, 1]}, {"seeds": []}, {"speedup": 50}, {"extra": 1},
                       {"faults": dict(data["faults"], weights={"none": 1.0})}):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "s.json"
                path.write_text(json.dumps(dict(data, **change)))
                with self.assertRaises(ValueError, msg=change):
                    sweep.load_suite(path)

    def test_boot_parameters_set_wind_and_never_a_fault(self):
        data, _ = suite()
        cond = sweep.conditions(data, 5200)
        params = dict(sweep.boot_params(data, cond, lua=None))
        self.assertEqual(params, {"AUTO_OPTIONS": 3, "SIM_WIND_SPD": 7.23, "SIM_WIND_DIR": 224.2,
                                  "SIM_WIND_TURB": 0.94, "SIM_WIND_T": 0, "SIM_WIND_T_ALT": 10})
        with_lua = dict(sweep.boot_params(data, cond, lua="x"))
        self.assertEqual((with_lua["SCR_USER1"], with_lua["SCR_USER2"]), (20, 10))

    def test_fault_parameters(self):
        on, off = sweep_flight.fault_actions({"kind": "stale_altitude"}, -35.0)
        self.assertEqual(on, [("SIM_BARO_FREEZE", 1.0), ("SIM_BAR2_FREEZE", 1.0)])
        self.assertEqual(off, [("SIM_BARO_FREEZE", 0.0), ("SIM_BAR2_FREEZE", 0.0)])
        self.assertEqual(sweep_flight.fault_actions({"kind": "gps_loss"}, -35.0),
                         ([("SIM_GPS1_ENABLE", 0.0)], [("SIM_GPS1_ENABLE", 1.0)]))
        self.assertEqual(sweep_flight.fault_actions({"kind": "none"}, -35.0), ([], []))
        on, off = sweep_flight.fault_actions({"kind": "gps_glitch", "offset_m": 5.0, "bearing_deg": 90.0}, -35.0)
        north, east = sweep_flight.offset_m(-35.0 + on[0][1], 149.0 + on[1][1], -35.0, 149.0)
        self.assertAlmostEqual(north, 0.0, places=6)
        self.assertAlmostEqual(east, 5.0, places=6)  # bearing 90 degrees is east
        self.assertEqual(off, [("SIM_GPS1_GLTCH_X", 0.0), ("SIM_GPS1_GLTCH_Y", 0.0)])


class ClassifyTests(unittest.TestCase):
    def check(self, expected, baseline=True, **changes):
        cls, detail = sweep.classify(observation(**changes), suite()[0], baseline)
        self.assertEqual(cls, expected, detail)
        self.assertIn(cls, sweep.CLASSES)
        return detail

    def test_classes(self):
        self.check("landed_on_pad")
        far = {"t_sim_s": 80.0, "north_err_m": 1.0, "east_err_m": 0.0, "radial_err_m": 1.0, "speed_mps": 0.5}
        self.check("landed_off_pad", touchdown=far)
        self.check("crash", touchdown=dict(far, speed_mps=3.0))
        self.check("crash", statustext=[[70.0, 0, "Crash: Disarming: AngErr=40>30, Accel=0.1<3.0"]])
        self.check("timeout", stop="timeout", stop_detail="simulation-time limit", disarmed_s=None)
        self.check("not_armed", armed_s=None, stop="readiness_failed", stop_detail="not armed", touchdown=None)
        self.check("failsafe", statustext=[[70.0, 2, "EKF Failsafe: changed to LAND Mode"]])
        self.check("failsafe", modes=[[None, 0], [20.0, 3], [70.0, 9]])
        self.check("no_touchdown", touchdown=None)
        self.check("abort", statustext=[[70.0, 5, "PLL-ABORT target lost"]])
        for code in ("connection_failed", "ac_unavailable", "ac_lost", "interrupted", "runner_error"):
            self.assertIn(code, self.check("infrastructure", stop=code, stop_detail="x"))

    def test_a_lua_controller_may_change_the_mode(self):
        self.check("landed_on_pad", baseline=False, modes=[[None, 0], [20.0, 3], [70.0, 4]])

    def test_schema_1_failure_mapping(self):
        self.assertIsNone(sweep.v1_failure("landed_on_pad", "x", "complete"))
        self.assertEqual(sweep.v1_failure("timeout", "x", "timeout").code, "timeout")
        self.assertEqual(sweep.v1_failure("not_armed", "x", "readiness_failed").code, "readiness_failed")
        self.assertEqual(sweep.v1_failure("infrastructure", "x", "ac_lost").code, "ac_lost")
        failure = sweep.v1_failure("landed_off_pad", "1.0 m", "complete")
        self.assertEqual(failure.code, "mission_exception")
        self.assertIn("sweep outcome landed_off_pad", failure.detail)

    def test_wilson_interval(self):
        self.assertIsNone(sweep.wilson(0, 0))
        low, high = sweep.wilson(8, 10)
        self.assertAlmostEqual(low, 0.4902, places=3)
        self.assertAlmostEqual(high, 0.9433, places=3)
        self.assertAlmostEqual(sweep.wilson(10, 10)[1], 1.0)


class StubEvidence:
    def __init__(self):
        self.events = []

    def event(self, kind, source="runner"):
        self.events.append((kind, source))


class TrackerTests(unittest.TestCase):
    """Hand-made SIM_STATE and GLOBAL_POSITION_INT values. Not flight data."""

    def flight(self):
        data, _ = suite()
        f = sweep_flight.Flight(None, StubEvidence(), sweep.conditions(data, 5207), data)
        f.ground = (-35.0, 149.0, 584.0)
        dlat, dlon = sweep_flight.shift_deg(20, 10, -35.0)
        f.pad = (-35.0 + dlat, 149.0 + dlon)
        return f

    def feed(self, f, t, height, north=20.0, east=10.0, vd=0.0, armed=True):
        dlat, dlon = sweep_flight.shift_deg(north, east, -35.0)
        lat, lon = -35.0 + dlat, 149.0 + dlon
        f.handle("GLOBAL_POSITION_INT", types.SimpleNamespace(time_boot_ms=int(t * 1000), lat=int(lat * 1e7),
                                                              lon=int(lon * 1e7), relative_alt=int(height * 1000)))
        f.handle("HEARTBEAT", types.SimpleNamespace(base_mode=128 if armed else 0, custom_mode=3))
        f.handle("SIM_STATE", types.SimpleNamespace(lat_int=int(round(lat * 1e7)), lon_int=int(round(lon * 1e7)),
                                                    alt=584.0 + height, vd=vd))

    def test_touchdown_point_speed_and_events(self):
        f = self.flight()
        self.feed(f, 1.0, 0.0, north=0, east=0, armed=False)
        self.feed(f, 2.0, 0.0, north=0, east=0)
        for i, h in enumerate((2.0, 6.0, 10.0)):
            self.feed(f, 3.0 + i, h, north=0, east=0, vd=-2.0)
        self.assertEqual(f.obs["airborne_s"], 3.0)
        self.assertIsNone(f.obs["descent_s"])
        self.feed(f, 10.0, 8.5, north=20.3, east=10.4, vd=0.5)
        self.assertEqual(f.obs["descent_s"], 10.0)
        self.feed(f, 20.0, 0.3, north=20.3, east=10.4, vd=0.7)
        self.assertIsNone(f.obs["touchdown"])
        self.feed(f, 20.2, 0.02, north=20.3, east=10.4, vd=0.6)
        touchdown = f.obs["touchdown"]
        self.assertAlmostEqual(touchdown["north_err_m"], 0.3, delta=0.02)
        self.assertAlmostEqual(touchdown["east_err_m"], 0.4, delta=0.02)
        self.assertAlmostEqual(touchdown["radial_err_m"], 0.5, delta=0.02)
        self.assertEqual(touchdown["speed_mps"], 0.7)  # the fastest descent in the last 0.5 s
        self.feed(f, 23.0, 0.0, north=20.3, east=10.4, armed=False)
        self.assertEqual(f.obs["disarmed_s"], 23.0)
        self.assertEqual([kind for kind, _ in f.evidence.events],
                         ["armed", "airborne", "descent_started", "touchdown", "disarmed"])

    def test_a_low_hop_is_not_a_descent(self):
        f = self.flight()
        self.feed(f, 1.0, 0.0, armed=False)
        for t, h in ((2.0, 0.0), (3.0, 2.0), (4.0, 0.0)):
            self.feed(f, t, h)
        self.assertIsNone(f.obs["touchdown"])


class FakeFlight:
    """A synthetic flight: it records two synthetic packets and returns a made-up observation."""
    result = None

    def __init__(self, mav, evidence, cond, suite, *, alive):
        self.evidence, self.alive, self.sim_t = evidence, alive, 0.0

    empty = staticmethod(sweep_flight.Flight.empty)

    def run(self):
        self.alive()
        self.evidence.record(wire(0, struct.pack("<IBBBBB", 3, 2, 3, 129, 4, 3)))
        self.evidence.record(wire(33, struct.pack("<IiiiihhhH", 1000, 0, 0, 0, 0, 0, 0, 0, 0)))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeProcess:
    pid = 0

    def __init__(self, code=None):
        self.code = code

    def poll(self):
        return self.code


class FakeMav:
    def recv_match(self, blocking=False):
        return None

    def close(self):
        self.closed = True


class RunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "sweep"
        self.started, self.stopped = [], []
        FakeFlight.result = observation()

    def run_one(self, seed=5207, process=None, **options):
        data, digest = suite()

        def start(run_path, suite_data, lua, log, port):
            self.assertTrue((run_path / "conditions.parm").is_file(), "the parameter file exists before the start")
            self.started.append((run_path, lua, port))
            return process or FakeProcess()

        def run(*args, **kwargs):
            return sweep.run_one(*args, version="synthetic-not-SITL", start=start, stop=self.stopped.append,
                                 connect=lambda endpoint: FakeMav(), flight_class=FakeFlight,
                                 **{"git": GIT, "container": CONTAINER, **kwargs})
        self.runner = run
        return run(data, digest, seed, self.out, **options)

    def test_a_run_writes_schema_1_files_and_the_sweep_record(self):
        record = self.run_one()
        path = self.out / "dev-sweep-v1-baseline-s5207"
        self.assertEqual(sorted(p.name for p in path.iterdir()),
                         ["aux.tlog", "conditions.parm", "flight.tlog", "manifest.json", "result.json", "sitl.log",
                          "sweep-run.json"])
        self.assertEqual(json.loads((path / "sweep-run.json").read_text()), record)
        self.assertEqual(record["format"], "pll-sweep-run")
        self.assertEqual(record["controller"]["kind"], "baseline")
        self.assertIn("Not the owner's controller", record["controller"]["label"])
        self.assertEqual(record["outcome"]["class"], "landed_on_pad")
        self.assertEqual(record["conditions"], sweep.conditions(suite()[0], 5207))
        self.assertIn("SIM_WIND_SPD 0.61\n", (path / "conditions.parm").read_text())
        manifest = json.loads((path / "manifest.json").read_text())
        self.assertEqual(manifest["scenario"], {"name": "dev-sweep-v1-baseline"})
        self.assertEqual((manifest["mode"], manifest["seed"]), ("truth", 5207))
        self.assertTrue(json.loads((path / "result.json").read_text())["success"])
        self.assertEqual(len(self.stopped), 1, "the supervisor that the run started is stopped once")
        self.assertEqual(self.started[0][2], 14550)

    @unittest.skipUnless(os.environ.get("PLV"), "plv end-to-end needs PLV=<path to plv>")
    def test_plv_accepts_the_run_folder(self):
        self.run_one()
        FakeFlight.result = observation(touchdown=None)
        self.run_one(seed=5206)
        for name, status in (("dev-sweep-v1-baseline-s5207", 0), ("dev-sweep-v1-baseline-s5206", 1)):
            done = subprocess.run([os.environ["PLV"], "check", str(self.out / name)], capture_output=True, text=True)
            self.assertEqual(done.returncode, status, done.stdout + done.stderr)

    def test_without_a_container_the_run_is_an_equipment_check(self):
        self.run_one(container=None)
        manifest = json.loads((self.out / "dev-sweep-v1-baseline-s5207" / "manifest.json").read_text())
        self.assertEqual((manifest["versions"]["container"], manifest["host"]), (None, "equipment-check"))

    def test_a_failed_flight_is_still_recorded_and_sitl_is_stopped(self):
        FakeFlight.result = RunFailure("timeout", "run wall-time limit (240 s)")
        record = self.run_one()
        self.assertEqual(record["outcome"]["class"], "not_armed")  # nothing armed before the limit
        self.assertFalse(record["schema1_success"])
        self.assertEqual(len(self.stopped), 1)
        FakeFlight.result = ValueError("boom")
        record = self.run_one(seed=5206)
        self.assertEqual(record["outcome"]["class"], "infrastructure")
        self.assertIn("ValueError: boom", record["outcome"]["detail"])

    def test_a_lost_supervisor_is_an_infrastructure_failure(self):
        record = self.run_one(process=FakeProcess(code=4))
        self.assertEqual(record["outcome"]["class"], "infrastructure")
        self.assertIn("ac_lost", record["outcome"]["detail"])

    def test_a_busy_port_stops_the_run_before_sitl_starts(self):
        data, digest = suite()

        class Busy(FakeMav):
            def recv_match(self, blocking=False):
                return object()
        record = sweep.run_one(data, digest, 5207, self.out, version="synthetic-not-SITL", git=GIT, container=CONTAINER,
                               start=lambda *a: self.fail("SITL must not start"), stop=self.stopped.append,
                               connect=lambda endpoint: Busy(), flight_class=FakeFlight)
        self.assertEqual(record["outcome"]["class"], "infrastructure")
        self.assertIn("another SITL already sends", record["outcome"]["detail"])

    def test_lua_runs_are_labelled_with_the_script_hash(self):
        with tempfile.TemporaryDirectory() as lua:
            with self.assertRaises(ValueError):
                self.run_one(lua=lua)  # no script: refuse, never fall back to the baseline silently
            (Path(lua) / "mine.lua").write_text("-- synthetic test file\n")
            record = self.run_one(lua=lua, port=14720)
        self.assertEqual(record["run_id"], "dev-sweep-v1-lua-s5207")
        self.assertEqual(record["controller"]["kind"], "lua")
        self.assertEqual([f["name"] for f in record["controller"]["files"]], ["mine.lua"])
        self.assertEqual(len(record["controller"]["files"][0]["sha256"]), 64)
        self.assertEqual(record["boot_params"]["SCR_USER1"], 20)
        self.assertEqual(self.started[-1][1:], (lua, 14720))

    def test_the_sweep_counts_every_seed_and_keeps_its_time_budget(self):
        self.run_one()  # builds self.runner; its own folder is not reused below
        data, digest = suite()
        ticks = iter(range(0, 100000, 100))  # each clock reading is 100 s later
        lines = []
        summary, status = sweep.sweep(data, digest, data["seeds"][:5], self.out.parent / "budget", max_minutes=12,
                                      say=lines.append, run=self.runner, clock=lambda: next(ticks))
        self.assertEqual(status, 1)
        self.assertEqual(len(summary["runs"]) + len(summary["not_run_seeds"]), 5)
        self.assertTrue(summary["not_run_seeds"])
        self.assertIn("budget", summary["stopped_early"])
        self.assertEqual(summary["controller"], "baseline")
        self.assertEqual(json.loads((self.out.parent / "budget" / "sweep-summary.json").read_text()), summary)
        summary, status = sweep.sweep(data, digest, data["seeds"][:3], self.out.parent / "full", max_minutes=110,
                                      say=lines.append, run=self.runner)
        self.assertEqual((status, summary["counts"]["landed_on_pad"], summary["on_pad_rate"]), (0, 3, 1.0))
        self.assertIsNone(summary["stopped_early"])
        with self.assertRaises(FileExistsError):  # an earlier sweep folder is never reused
            sweep.sweep(data, digest, data["seeds"][:1], self.out.parent / "full", max_minutes=110, run=self.runner)

    def test_the_command_refuses_unknown_seeds_and_empty_lua_folders(self):
        # Every case here stops in the argument check. None of them may reach a SITL start: the empty
        # folder is a temporary one, never lua/landing (the owner can have a script there).
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        for arguments in (["--seed", "1"], ["--limit", "0"], ["--lua", empty.name], ["--port", "80"]):
            done = subprocess.run([sys.executable, "-m", "lab.sweep", *arguments, "--out", str(self.out / "never")],
                                  cwd=ROOT, capture_output=True, text=True,
                                  env=dict(os.environ, SITL_SRC_DIR=empty.name))  # no SITL build to start
            self.assertEqual(done.returncode, 2, arguments)
            self.assertFalse((self.out / "never").exists())


class SourceTests(unittest.TestCase):
    def test_the_sweep_code_starts_sitl_only_through_the_supervisor(self):
        text = (ROOT / "lab" / "sweep.py").read_text()
        self.assertIn('"-m", "lab.supervise", "--", str(REPO / "scripts" / "sitl-up")', text)
        self.assertNotIn("arducopter\"]", text)
        self.assertNotIn("pkill", text + (ROOT / "lab" / "sweep_flight.py").read_text())
        self.assertNotIn("killall", text)

    def test_the_flight_code_sends_no_position_or_velocity_setpoints(self):
        """The platform flies ArduPilot's own mission. Setpoint control is the owner's work."""
        text = (ROOT / "lab" / "sweep_flight.py").read_text().lower()
        for name in ("set_position_target", "set_attitude_target", "landing_target", "rc_channels_override"):
            self.assertNotIn(name, text)
        self.assertTrue(math.isclose(sweep_flight.M_PER_DEG, 111319.49))


if __name__ == "__main__":
    unittest.main()
