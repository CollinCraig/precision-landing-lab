"""Tests for the seeded SITL sweep (lab/sweep.py, lab/sweep_flight.py).

They never start SITL, never open a network socket and never use lua/landing. Flights are synthetic:
a fake flight class returns a made-up observation, and hand-made telemetry values drive the
touchdown tracker. No number here is a flight result.
"""
import copy
import hashlib
import io
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # tests import m1_support by name
from lab import sweep, sweep_flight
from lab.link import RunFailure
from dataflash_support import AUTO, EKF_FAILSAFE, GCS_COMMAND, GUIDED, LAND, SCRIPTING, write_log
from m1_support import wire

ROOT = Path(__file__).resolve().parents[1]
GIT = {"commit": "b" * 40, "dirty": True}
CONTAINER = "synthetic@sha256:" + "a" * 64
# Golden digests of the registered suite dev-sweep v1 (B4). They may never change: a new suite gets a new version.
V1_FILE_SHA256 = "999ffcb7788a329b9d76b666ba93abb87bdb0ed101035dd78c83476834189d39"
V1_PLAN_SHA256 = "a613a0fa0f44973ea45ecee9f6dbb19edf42a1ca27586ccb04d7c03a27cc497e"


def suite():
    return sweep.load_suite(sweep.DEFAULT_SUITE)


def suite_id():
    return sweep.suite_identity(*suite())


def observation(**changes):
    """A synthetic observation of a clean landing 0.1 m from the pad centre."""
    obs = sweep_flight.Flight.empty()
    obs.update(armed_s=40.0, airborne_s=44.0, descent_s=60.0, touchdown_s=80.0, disarmed_s=83.0, end_s=84.0,
               max_height_m=10.0, stop="complete", modes=[[None, 0], [20.0, 3]],
               touchdown={"t_sim_s": 80.0, "north_err_m": 0.06, "east_err_m": 0.08, "radial_err_m": 0.1,
                          "speed_mps": 0.5})
    obs.update(changes)
    return obs


def event(kind, text, t=70.0, phase="after_arming"):
    return [t, kind, phase, text]


def states(exposure):
    """The three state fields of an exposure and its `complete` flag."""
    return {key: exposure[key] for key in ("assigned", "injected", "cleared", "complete")}


class SuiteTests(unittest.TestCase):
    def test_the_default_suite_has_100_registered_seeds_and_says_what_it_is(self):
        data, digest = suite()
        self.assertEqual(len(data["seeds"]), 100)
        self.assertEqual(len(set(data["seeds"])), 100)
        self.assertIn("not the evaluation seed set", data["purpose"])
        self.assertEqual(data["ardupilot"], "Copter-4.7.2")

    def test_the_registered_suite_is_frozen_by_two_digests(self):
        """B4: the file hash and the digest of the whole ordered seed-to-condition mapping are pinned."""
        data, digest = suite()
        self.assertEqual(digest, V1_FILE_SHA256)
        self.assertEqual(sweep.plan_digest(data), V1_PLAN_SHA256)
        entry = json.loads(sweep.REGISTRY.read_text())["suites"][0]
        self.assertEqual((entry["suite"], entry["version"], entry["file_sha256"], entry["plan_sha256"], entry["seeds"]),
                         ("dev-sweep", 1, V1_FILE_SHA256, V1_PLAN_SHA256, 100))
        self.assertEqual(suite_id(), {"name": "dev-sweep", "version": 1, "sha256": V1_FILE_SHA256,
                                      "plan_sha256": V1_PLAN_SHA256, "registered": True, "seeds_in_suite": 100})

    def test_the_git_attributes_ask_for_lf_line_endings(self):
        """The registry pins file bytes. Git for Windows writes CRLF unless .gitattributes says otherwise,
        and then the sweep refuses its own default suite. This checks the policy, not the bytes on disk: a
        checkout from before the policy keeps its line endings (docs/setup-wsl.md)."""
        done = subprocess.run(["git", "check-attr", "eol", "--", "evals/suites/dev-sweep-v1.json", "scripts/sitl-up"],
                              cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual([line.rsplit(": ", 1)[1] for line in done.stdout.splitlines()], ["lf", "lf"])

    def test_a_changed_suite_under_the_same_version_is_refused(self):
        """B4: other seeds, another fault assignment or another scoring rule need a new version."""
        data, _ = suite()
        changes = ({"seeds": data["seeds"] + [6000]}, {"seeds": data["seeds"][:-1]},
                   {"seeds": list(reversed(data["seeds"]))},
                   {"scoring": dict(data["scoring"], pad_radius_m=0.5)},
                   {"faults": dict(data["faults"], weights={"none": 0.7, "stale_altitude": 0.1, "gps_glitch": 0.1,
                                                            "gps_loss": 0.1})},
                   {"wind": dict(data["wind"], speed_mps=[0, 12])})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dev-sweep-v1.json"
            for change in changes:
                path.write_text(json.dumps(dict(data, **change), indent=1))
                changed, digest = sweep.load_suite(path)  # still a well-formed suite
                with self.assertRaisesRegex(ValueError, "never changes: make a new version", msg=list(change)):
                    sweep.suite_identity(changed, digest)
                done = subprocess.run([sys.executable, "-m", "lab.sweep", "--suite", str(path), "--limit", "1",
                                       "--out", str(Path(tmp) / "never")], cwd=ROOT, capture_output=True, text=True)
                self.assertEqual(done.returncode, 2, list(change))
                self.assertIn("never changes", done.stderr)
                self.assertFalse((Path(tmp) / "never").exists())
            # The same change under a new version is a new, unregistered suite: development only.
            path.write_text(json.dumps(dict(data, version=2, seeds=data["seeds"] + [6000])))
            changed, digest = sweep.load_suite(path)
            self.assertFalse(sweep.suite_identity(changed, digest)["registered"])
            done = subprocess.run([sys.executable, "-m", "lab.sweep", "--suite", str(path), "--limit", "1",
                                   "--out", str(Path(tmp) / "never")], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(done.returncode, 2)
            self.assertIn("--allow-unregistered", done.stderr)

    def test_a_changed_draw_under_the_same_suite_file_is_refused(self):
        """B4: the suite file is unchanged, but the code now gives a seed another fault."""
        data, digest = suite()
        real = sweep.conditions

        def other(suite_data, seed):
            cond = real(suite_data, seed)
            if seed == 5299:
                cond["fault"] = {"kind": "none"}
            return cond
        with mock.patch.object(sweep, "conditions", other):
            with self.assertRaisesRegex(ValueError, "draw code changed"):
                sweep.suite_identity(data, digest)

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

    def test_a_malformed_suite_stops_before_the_reservation(self):
        """--allow-unregistered takes any file, so a wrong shape or a value that is not finite must end as a
        usage error. It must never reach a simulator parameter."""
        data, _ = suite()

        def nested(section, **change):
            return {section: dict(data[section], **change)}
        changes = [{section: None} for section in ("limits", "mission", "scoring", "wind", "faults", "seeds", "suite")]
        changes += [{"seeds": [[1]]}, {"suite": "../outside"}, {"version": "1"},
                    {"suite": "dev.v2"}, {"suite": "d" * 120}, {"version": 10 ** 130},  # no valid run ID (lab/link.py)
                    {"ardupilot": "Copter" * 200}, nested("faults", weights=None),
                    nested("limits", run_wall_s="240"), nested("limits", flight_sim_s=math.nan),
                    nested("mission", takeoff_alt_m=0), nested("mission", hold_s=None),
                    nested("scoring", pad_radius_m=True), nested("scoring", crash_speed_mps=10 ** 400)]
        changes += [nested("mission", **{key: bad}) for key in ("pad_north_m", "pad_east_m")
                    for bad in (math.nan, -math.inf, "20")]
        changes += [nested(section, **{key: bad}) for section, key in (
                        ("wind", "speed_mps"), ("wind", "direction_deg"), ("wind", "turbulence_mps"),
                        ("faults", "start_after_descent_s"), ("faults", "duration_s"), ("faults", "gps_glitch_m"))
                    for bad in ([0, math.nan], [0, math.inf], [5, 1], [0], None)]
        changes += [nested("wind", full_strength_alt_m=math.inf)]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.json"
            for text in [json.dumps({**data, "version": 99, **change}) for change in changes] + ["[]", "null"]:
                path.write_text(text)
                with self.subTest(text=text[:60]), mock.patch.object(sweep, "sweep") as started, \
                        mock.patch("sys.stderr", io.StringIO()) as stderr:
                    started.return_value = ({"counts": {}, "runs": [], "not_run_seeds": []}, 0)
                    with self.assertRaises(SystemExit) as stop, mock.patch("sys.stdout", io.StringIO()):
                        sweep.main(["--suite", str(path), "--allow-unregistered", "--out", str(Path(tmp) / "never")])
                    self.assertEqual(stop.exception.code, 2, stderr.getvalue())
                    started.assert_not_called()  # the reservation is the first step of sweep.sweep()
            path.write_text(json.dumps(dict(data, version=99, mission=dict(data["mission"], pad_north_m=-20.5))))
            self.assertEqual(sweep.load_suite(path)[0]["mission"]["pad_north_m"], -20.5)  # south of home is fine
            # The longest name that passes gives a run ID of exactly 128 characters, the limit of the evidence writer.
            # A real sweep adds its attempt token, so the limit counts it.
            fixed = len(sweep.run_name(dict(data, suite=""), "baseline", max(data["seeds"]), "0" * 8))
            path.write_text(json.dumps(dict(data, suite="d" * (128 - fixed))))
            longest = sweep.run_name(sweep.load_suite(path)[0], "baseline", max(data["seeds"]), "0" * 8)
            self.assertEqual((len(longest), sweep.valid_run_id(longest)), (128, True))
            # One character more fits without the token, and not in a sweep.
            path.write_text(json.dumps(dict(data, suite="d" * (129 - fixed))))
            with self.assertRaisesRegex(ValueError, "run ID of 129 characters"):
                sweep.load_suite(path)

    def test_bad_suites_are_refused(self):
        data, _ = suite()
        for change in ({"seeds": [1, 1]}, {"seeds": []}, {"speedup": 50}, {"extra": 1},
                       {"faults": dict(data["faults"], weights={"none": 1.0})},
                       {"faults": dict(data["faults"], weights={"none": 1.5, "stale_altitude": -0.5, "gps_glitch": 0,
                                                                "gps_loss": 0})},
                       # NaN passes json.loads, and a comparison with NaN is never true: no crash would ever count.
                       {"scoring": dict(data["scoring"], crash_speed_mps=math.nan)},
                       {"scoring": dict(data["scoring"], pad_radius_m=math.nan)},
                       {"scoring": dict(data["scoring"], pad_radius_m=0)}):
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

    def test_the_owners_folder_is_never_a_write_destination(self):
        """S5, with a temporary stand-in for lua/landing. Also through a link and for a path that does not exist yet."""
        with tempfile.TemporaryDirectory() as tmp:
            owner = Path(tmp) / "owner"
            owner.mkdir()
            (Path(tmp) / "alias").symlink_to(owner)
            for path in (owner, owner / "sweep", Path(tmp) / "alias" / "deep" / "sweep"):
                with self.assertRaisesRegex(ValueError, "the owner's", msg=path):
                    sweep.refuse_protected(path, "the sweep folder", roots=[owner])
            sweep.refuse_protected(Path(tmp) / "owner-2" / "sweep", "the sweep folder", roots=[owner])
            with mock.patch.object(sweep, "PROTECTED", [owner]):
                with self.assertRaises(SystemExit) as stop, mock.patch.object(sys, "stderr"):
                    sweep.main(["--limit", "1", "--out", str(Path(tmp) / "alias" / "sweep")])
                self.assertEqual(stop.exception.code, 2)
                with self.assertRaises(ValueError):  # the library entry refuses too, before the port and the folder
                    sweep.sweep(*suite_and_id(), [5207], owner / "sweep", max_minutes=1,
                                reserve=lambda port: self.fail("nothing may be reserved"))
            self.assertEqual(list(owner.iterdir()), [])
        self.assertEqual(sweep.PROTECTED, [ROOT / "lua" / "landing"])


def suite_and_id():
    data, digest = suite()
    return data, sweep.suite_identity(data, digest)


class ClassifyTests(unittest.TestCase):
    def check(self, expected, baseline=True, **changes):
        cls, detail, observed = sweep.classify(observation(**changes), suite()[0], baseline)
        self.assertEqual(cls, expected, detail)
        self.assertIn(cls, sweep.CLASSES)
        self.observed = observed
        return detail

    def test_classes(self):
        self.check("landed_on_pad")
        far = {"t_sim_s": 80.0, "north_err_m": 1.0, "east_err_m": 0.0, "radial_err_m": 1.0, "speed_mps": 0.5}
        self.check("landed_off_pad", touchdown=far)
        self.check("crash", touchdown=dict(far, speed_mps=3.0))
        self.check("crash", events=[event("crash", "Crash: Disarming: AngErr=40>30, Accel=0.1<3.0")])
        self.check("timeout", stop="timeout", stop_detail="simulation-time limit", disarmed_s=None)
        self.check("not_armed", armed_s=None, stop="readiness_failed", stop_detail="not armed", touchdown=None)
        self.check("failsafe", events=[event("failsafe", "EKF Failsafe: changed to LAND Mode")])
        self.check("failsafe", modes=[[None, 0], [20.0, 3], [70.0, 9]])
        self.check("no_touchdown", touchdown=None)
        self.check("abort", events=[event("abort", "PLL-ABORT target lost")])
        for code in ("connection_failed", "ac_unavailable", "ac_lost", "interrupted", "runner_error"):
            self.assertIn(code, self.check("infrastructure", stop=code, stop_detail="x"))

    def test_a_lua_controller_may_change_the_mode(self):
        self.check("landed_on_pad", baseline=False, modes=[[None, 0], [20.0, 3], [70.0, 4]])

    def test_thresholds_use_unrounded_measurements(self):
        """S2: 0.2504 m is off the pad and 2.0004 m/s is a crash, although both round to the limit."""
        def touch(radius, speed=0.5):
            return {"t_sim_s": 80.0, "north_err_m": radius, "east_err_m": 0.0, "radial_err_m": radius, "speed_mps": speed}
        self.check("landed_on_pad", touchdown=touch(0.2496))
        self.check("landed_on_pad", touchdown=touch(0.25))       # equality is on the pad
        self.check("landed_off_pad", touchdown=touch(0.2504))
        self.check("landed_on_pad", touchdown=touch(0.1, 1.9996))
        self.check("landed_on_pad", touchdown=touch(0.1, 2.0))   # equality is not a crash
        self.assertIn("2.0004", self.check("crash", touchdown=touch(0.1, 2.0004)))

    def test_only_real_flight_events_classify(self):
        """S4: the classifier reads named events after arming, never free text and never the display list."""
        for text, kind in (("Crash: Disarming: AngErr=40>30", "crash"), ("EKF Failsafe: changed to LAND Mode", "failsafe"),
                           ("EKF variance", "failsafe"), ("Radio Failsafe - Continuing Landing", "failsafe"),
                           ("PLL-ABORT target lost", "abort"), ("Lua: /scripts/x.lua:3: attempt to index nil", "lua_error"),
                           ("PreArm: Battery failsafe on", None), ("Radio Failsafe Cleared", None),
                           ("no crash and no failsafe here", None), ("my script: failsafe logic armed", None),
                           ("Flight plan received", None)):
            self.assertEqual(sweep_flight.text_event(text), kind, text)
        # A text in the display list alone, or an event before arming, changes nothing.
        self.check("landed_on_pad", statustext=[[70.0, 2, "EKF Failsafe: changed to LAND Mode"]],
                   events=[event("failsafe", "Failsafe test text", t=5.0, phase="before_arming")])

    def test_a_timeout_does_not_hide_what_else_was_seen(self):
        """S4: the class is the first rule that matches; the other observations stay in the record."""
        far = {"t_sim_s": 80.0, "north_err_m": 2.2, "east_err_m": 0.0, "radial_err_m": 2.2, "speed_mps": 0.5}
        self.check("timeout", stop="timeout", stop_detail="limit", disarmed_s=None, touchdown=far,
                   events=[event("abort", "PLL-ABORT wind"), event("failsafe", "EKF variance")])
        self.assertEqual(self.observed, {"crash_text": None, "abort": "PLL-ABORT wind", "failsafe": "EKF variance",
                                         "disarmed": False, "touchdown": "off_pad"})

    def test_setup_and_infrastructure_causes_are_not_flown_failures(self):
        """S1: a refused mission upload is not a never-armed flight."""
        detail = self.check("infrastructure", armed_s=None, stop="command_rejected", touchdown=None,
                            stop_detail="mission upload refused (MISSION_ACK type 4)")
        self.assertIn("mission upload refused", detail)
        self.check("infrastructure", armed_s=None, stop="ac_lost", stop_detail="x", touchdown=None)
        self.check("not_armed", armed_s=None, stop="timeout", stop_detail="pre-arm checks", touchdown=None)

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
    """Hand-made SIM_STATE, GLOBAL_POSITION_INT, HEARTBEAT and PARAM_VALUE values. Not flight data."""

    def flight(self, seed=5207):
        data, _ = suite()
        self.sent = []
        mav = types.SimpleNamespace(mav=types.SimpleNamespace(param_set_send=lambda *args: self.sent.append(args)))
        f = sweep_flight.Flight(mav, StubEvidence(), sweep.conditions(data, seed), data)
        f.ground = (-35.0, 149.0, 584.0)
        dlat, dlon = sweep_flight.shift_deg(20, 10, -35.0)
        f.pad = (-35.0 + dlat, 149.0 + dlon)
        return f

    def feed(self, f, t, height, north=20.0, east=10.0, vd=0.0, armed=True, mode=3):
        dlat, dlon = sweep_flight.shift_deg(north, east, -35.0)
        lat, lon = -35.0 + dlat, 149.0 + dlon
        f.handle("GLOBAL_POSITION_INT", types.SimpleNamespace(time_boot_ms=int(t * 1000), lat=int(lat * 1e7),
                                                              lon=int(lon * 1e7), relative_alt=int(height * 1000)))
        f.handle("HEARTBEAT", types.SimpleNamespace(base_mode=128 if armed else 0, custom_mode=mode))
        f.handle("SIM_STATE", types.SimpleNamespace(lat_int=int(round(lat * 1e7)), lon_int=int(round(lon * 1e7)),
                                                    alt=584.0 + height, vd=vd))

    @staticmethod
    def reply(f, name, value):
        f.handle("PARAM_VALUE", types.SimpleNamespace(param_id=name + "\0\0", param_value=value))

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
        self.assertEqual(touchdown["radial_err_m"], math.hypot(touchdown["north_err_m"], touchdown["east_err_m"]),
                         "the record keeps the unrounded values (S2)")
        self.assertEqual(touchdown["speed_mps"], 0.7)  # the fastest descent in the last 0.5 s
        self.feed(f, 23.0, 0.0, north=20.3, east=10.4, armed=False)
        self.assertEqual(f.obs["disarmed_s"], 23.0)
        self.assertEqual([kind for kind, _ in f.evidence.events],
                         ["armed", "airborne", "descent_started", "touchdown", "disarmed"])
        self.assertIsNone(f.obs["takeover"])

    def test_a_low_hard_return_is_a_touchdown_without_the_nominal_descent(self):
        """S3: 3 m up on the 10 m mission and down hard, with no crash message. It is scored as a crash."""
        f = self.flight()
        self.feed(f, 1.0, 0.0, armed=False)
        for t, h, vd in ((2.0, 0.0, 0.0), (3.0, 3.0, -1.0), (3.8, 1.0, 3.5), (4.0, 0.05, 3.2)):
            self.feed(f, t, h, vd=vd)
        self.assertIsNone(f.obs["descent_s"], "the fault schedule still needs the nominal descent")
        self.assertEqual((f.obs["touchdown_s"], f.obs["touchdown"]["speed_mps"]), (4.0, 3.5))
        self.feed(f, 5.0, 0.0, armed=False)
        cls, detail, _ = sweep.classify(dict(f.obs, stop="complete"), suite()[0], baseline=True)
        self.assertEqual(cls, "crash", detail)

    def test_a_touch_and_go_is_not_the_landing(self):
        """The vehicle touches the pad, climbs again and leaves. The last touchdown is scored, or none."""
        def touch_and_go():
            f = self.flight()
            self.feed(f, 1.0, 0.0, armed=False)
            for t, h in ((2.0, 0.0), (3.0, 10.0), (9.0, 0.5), (10.0, 0.02), (11.0, 0.6), (12.0, 5.0)):
                self.feed(f, t, h, vd=0.5)
            self.assertIsNone(f.obs["touchdown_s"], "airborne again")
            return f
        f = touch_and_go()
        self.feed(f, 20.0, 0.02, north=28.0, vd=0.5)
        self.feed(f, 23.0, 0.0, north=28.0, armed=False)
        cls, detail, _ = sweep.classify(dict(f.obs, stop="complete"), suite()[0], baseline=True)
        self.assertEqual((cls, f.obs["touchdown_s"]), ("landed_off_pad", 20.0), detail)
        f = touch_and_go()
        self.feed(f, 13.0, 5.0, armed=False)
        cls, detail, _ = sweep.classify(dict(f.obs, stop="complete"), suite()[0], baseline=True)
        self.assertEqual(cls, "no_touchdown", detail)

    def classed(self, f):
        cls, detail, observed = sweep.classify(dict(f.obs, stop="complete"), suite()[0], baseline=True)
        return cls, detail, observed["touchdown"]

    def test_a_bounce_does_not_hide_a_hard_impact(self):
        """A2: 3.5 m/s into the pad, a bounce above 1 m, then a soft touchdown on the pad. It is a crash."""
        for impact, expected in ((3.5, "crash"), (0.5, "landed_on_pad")):
            f = self.flight()
            self.feed(f, 1.0, 0.0, armed=False)
            for t, h, vd in ((2.0, 0.0, 0.0), (3.0, 10.0, 0.0), (9.0, 0.5, impact), (9.1, 0.05, impact),
                             (9.6, 1.5, -1.0), (12.0, 0.4, 0.4), (13.0, 0.02, 0.4)):
                self.feed(f, t, h, vd=vd)
            self.feed(f, 15.0, 0.0, armed=False)
            self.assertEqual((f.obs["touchdown_s"], f.obs["touchdown"]["speed_mps"]), (13.0, 0.4), "the final touchdown")
            cls, detail, _ = self.classed(f)
            self.assertEqual(cls, expected, detail)
            self.assertEqual(f.obs["max_impact_mps"], impact)
            if expected == "crash":
                self.assertIn("3.5000 m/s", detail)

    def test_a_contact_after_the_disarm_is_no_landing(self):
        """A3: disarmed in the air at 14.0 s, on the pad at 14.2 s. Soft is no touchdown, hard is a crash."""
        for vd, expected in ((0.8, "no_touchdown"), (3.5, "crash")):
            f = self.flight()
            self.feed(f, 1.0, 0.0, armed=False)
            for t, h in ((2.0, 0.0), (3.0, 10.0), (13.0, 0.8)):
                self.feed(f, t, h, vd=0.5)
            self.feed(f, 14.0, 0.3, vd=vd, armed=False)
            self.feed(f, 14.2, 0.02, vd=vd, armed=False)
            self.assertEqual(f.obs["disarmed_s"], 14.0)
            self.assertEqual(self.classed(f)[::2], (expected, None))
            self.assertIsNone(f.obs["touchdown_s"])
        # The usual order still lands: contact first, then the disarm.
        f = self.flight()
        self.feed(f, 1.0, 0.0, armed=False)
        for t, h in ((2.0, 0.0), (3.0, 10.0), (13.0, 0.4), (14.0, 0.02)):
            self.feed(f, t, h, vd=0.5)
        self.feed(f, 14.2, 0.0, armed=False)
        self.assertEqual(self.classed(f)[::2], ("landed_on_pad", "on_pad"))

    def test_a_nonfinite_speed_does_not_hide_a_hard_impact(self):
        """A2: a NaN or Inf speed before two 3.5 m/s samples, a bounce and a soft touchdown. It is a crash."""
        for bad in (math.nan, math.inf, -math.inf):
            f = self.flight()
            self.feed(f, 1.0, 0.0, armed=False)
            for t, h, vd in ((2.0, 0.0, 0.0), (3.0, 10.0, 0.0), (8.9, 0.8, bad), (9.0, 0.5, 3.5), (9.1, 0.05, 3.5),
                             (9.6, 1.5, -1.0), (12.0, 0.4, 0.4), (13.0, 0.02, 0.4)):
                self.feed(f, t, h, vd=vd)
            self.feed(f, 15.0, 0.0, armed=False)
            self.assertEqual(f.obs["max_impact_mps"], 3.5, bad)
            self.assertEqual(f.obs["touchdown"]["speed_mps"], 0.4)
            cls, detail, _ = self.classed(f)
            self.assertEqual(cls, "crash", detail)

    def test_an_infinite_speed_is_not_an_impact(self):
        f = self.flight()
        self.feed(f, 1.0, 0.0, armed=False)
        for t, h, vd in ((2.0, 0.0, 0.0), (3.0, 10.0, 0.0), (12.8, 0.4, math.inf), (13.0, 0.02, 0.4)):
            self.feed(f, t, h, vd=vd)
        self.feed(f, 15.0, 0.0, armed=False)
        self.assertEqual(f.obs["max_impact_mps"], 0.4)
        self.assertEqual(self.classed(f)[0], "landed_on_pad")

    def test_a_contact_without_any_usable_speed_is_not_scored_as_soft(self):
        """Every speed before the contact is NaN: the impact is unknown, so the run is no landing and no crash."""
        f = self.flight()
        self.feed(f, 1.0, 0.0, armed=False)
        for t, h, vd in ((2.0, 0.0, 0.0), (3.0, 10.0, 0.0), (12.0, 0.8, math.nan), (13.0, 0.02, math.nan)):
            self.feed(f, t, h, vd=vd)
        self.feed(f, 15.0, 0.0, armed=False)  # at rest, with a usable speed again
        self.assertIsNone(f.obs["touchdown"]["speed_mps"])
        cls, detail, _ = self.classed(f)
        self.assertEqual(cls, "infrastructure", detail)
        self.assertIn("speed", detail)
        json.dumps(f.obs, allow_nan=False)
        # A hard contact that was measured is still a crash.
        f.obs["max_impact_mps"] = 3.5
        self.assertEqual(self.classed(f)[0], "crash")

    def test_a_nonfinite_height_is_never_a_contact(self):
        """A3: NaN height at 13.9 s, disarmed at 14.0 s, on the pad at 14.2 s. The vehicle fell: no landing."""
        for bad in (math.nan, math.inf, -math.inf):
            f = self.flight()
            self.feed(f, 1.0, 0.0, armed=False)
            for t, h in ((2.0, 0.0), (3.0, 10.0), (13.0, 0.8)):
                self.feed(f, t, h, vd=0.5)
            self.unusable_height(f, 13.9, bad)
            self.assertIsNone(f.obs["touchdown_s"], bad)
            self.feed(f, 14.0, 0.3, vd=0.5, armed=False)
            self.feed(f, 14.2, 0.02, vd=0.5, armed=False)
            self.assertEqual(self.classed(f)[::2], ("no_touchdown", None))
            self.assertEqual((f.obs["touchdown_s"], f.obs["max_height_m"]), (None, 10.0))
        # Without the disarm in the air the next usable height is the touchdown.
        f = self.flight()
        self.feed(f, 1.0, 0.0, armed=False)
        for t, h in ((2.0, 0.0), (3.0, 10.0), (13.0, 0.8)):
            self.feed(f, t, h, vd=0.5)
        self.unusable_height(f, 13.9, math.nan)
        self.feed(f, 14.0, 0.02, vd=0.5)
        self.feed(f, 14.2, 0.0, armed=False)
        self.assertEqual((self.classed(f)[0], f.obs["touchdown_s"]), ("landed_on_pad", 14.0))

    def test_an_impact_during_unusable_heights_counts(self):
        """The heights go NaN for longer than the 0.5 s speed window while the vehicle hits at 3.5 m/s."""
        f = self.flight()
        self.feed(f, 1.0, 0.0, armed=False)
        for t, h in ((2.0, 0.0), (3.0, 10.0), (13.0, 0.8)):
            self.feed(f, t, h, vd=0.5)
        self.unusable_height(f, 13.1, math.nan, vd=3.5)
        self.unusable_height(f, 13.8, math.nan, vd=0.0)
        self.feed(f, 14.0, 0.02, vd=0.0)
        self.feed(f, 15.0, 0.0, armed=False)
        cls, detail, _ = self.classed(f)
        self.assertEqual(cls, "crash", detail)

    def blind_impact(self, samples, vd=3.5):
        """In flight at 0.8 m, then unusable heights at 20 Hz: one sample at `vd`, `samples` at rest. Return (f, end)."""
        f = self.flight()
        self.feed(f, 1.0, 0.0, armed=False)
        for t, h in ((2.0, 0.0), (3.0, 10.0), (13.0, 0.8)):
            self.feed(f, t, h, vd=0.5)
        self.unusable_height(f, 13.05, math.nan, vd=vd)
        for i in range(samples):
            self.unusable_height(f, 13.1 + 0.05 * i, math.nan, vd=0.0)
        return f, 13.1 + 0.05 * samples

    def test_a_long_run_of_unusable_heights_does_not_evict_the_impact(self):
        """A2: 3.5 m/s, then more resting samples than the speed window holds, then the contact. It is a crash."""
        for samples in (62, 63, 64, 500):
            f, end = self.blind_impact(samples)
            self.feed(f, end, 0.02, vd=0.0)
            self.feed(f, end + 1.0, 0.0, armed=False)
            cls, detail, _ = self.classed(f)
            self.assertEqual((cls, f.obs["max_impact_mps"]), ("crash", 3.5), (samples, detail))
        # A usable height below 1 m starts no new flight phase, so the impact still counts at the next contact.
        f, end = self.blind_impact(63)
        self.feed(f, end, 0.3, vd=0.0)
        self.feed(f, end + 5.0, 0.02, vd=0.2)
        self.assertEqual(self.classed(f)[0], "crash")

    def test_a_fast_descent_at_unusable_heights_is_no_impact_once_airborne(self):
        """A usable height above 1 m shows that the vehicle still flies: the soft landing after it is a landing."""
        f, end = self.blind_impact(63)
        self.feed(f, end, 5.0, vd=0.5)
        self.feed(f, end + 9.0, 0.02, vd=0.4)
        self.feed(f, end + 11.0, 0.0, armed=False)
        self.assertEqual((self.classed(f)[0], f.obs["max_impact_mps"]), ("landed_on_pad", 0.4))

    def test_an_earlier_speed_does_not_measure_a_later_contact(self):
        """A soft speed from unusable heights is no measurement of a contact whose own speeds are all NaN."""
        f, end = self.blind_impact(63, vd=0.4)
        self.feed(f, end, 0.8, vd=0.4)
        self.feed(f, end + 5.0, 0.02, vd=math.nan)
        self.assertIsNone(f.obs["touchdown"]["speed_mps"])
        self.assertEqual(self.classed(f)[0], "infrastructure")

    def test_nonfinite_heights_start_no_flight_phase_and_stay_out_of_the_record(self):
        for bad in (math.nan, math.inf, -math.inf):
            f = self.flight()
            self.feed(f, 1.0, 0.0, armed=False)
            self.feed(f, 2.0, 0.0)
            self.unusable_height(f, 2.5, bad)
            self.assertIsNone(f.obs["airborne_s"], bad)
            self.feed(f, 3.0, 10.0)
            self.unusable_height(f, 4.0, bad)
            self.assertIsNone(f.obs["descent_s"], bad)
            self.assertEqual(f.height(), f.obs["max_height_m"])
            self.assertAlmostEqual(f.height(), 10.0)
        # The ground reference waits for a usable height too.
        f = self.flight()
        self.unusable_height(f, 1.0, math.nan)
        self.assertIsNone(f.truth)

    def unusable_height(self, f, t, height, vd=0.5):
        f.handle("GLOBAL_POSITION_INT", types.SimpleNamespace(time_boot_ms=int(t * 1000), lat=f.pad[0] * 1e7,
                                                              lon=f.pad[1] * 1e7, relative_alt=800))
        f.handle("SIM_STATE", types.SimpleNamespace(lat_int=f.pad[0] * 1e7, lon_int=f.pad[1] * 1e7, alt=height, vd=vd))

    def test_a_reply_to_the_clear_request_never_confirms_the_fault(self):
        """B3: the switch-on request is lost. The switch-off reply confirms only the switch-off."""
        f = self.flight(5200)  # this seed has a GPS loss: on is SIM_GPS1_ENABLE 0, off is 1
        fault = f.cond["fault"]
        self.assertEqual(fault["kind"], "gps_loss")
        f.sim_t = 70.0
        f.set_param("SIM_GPS1_ENABLE", 0.0, "on")
        f.sim_t = 72.0
        f.set_param("SIM_GPS1_ENABLE", 1.0, "off")
        f.sim_t = 72.1
        self.reply(f, "SIM_GPS1_ENABLE", 1.0)
        on, off = f.obs["fault_actions"]
        self.assertEqual((on["phase"], on["value"], on["confirmed"], on["confirmed_t_sim_s"]), ("on", 0.0, False, None))
        self.assertEqual((off["phase"], off["confirmed"], off["confirmed_t_sim_s"]), ("off", True, 72.1))
        self.assertEqual(states(sweep_flight.exposure(fault, f.obs["fault_actions"])),
                         {"assigned": "gps_loss", "injected": "unconfirmed", "cleared": "confirmed", "complete": False})
        self.reply(f, "SIM_GPS1_ENABLE", 1.0)  # a repeated clear reply changes nothing
        self.assertFalse(on["confirmed"])
        self.reply(f, "SIM_GPS1_ENABLE", 0.0)  # only a reply with the switch-on value confirms it
        self.assertTrue(on["confirmed"])
        self.assertEqual(sweep_flight.exposure(fault, f.obs["fault_actions"])["injected"], "confirmed")
        self.assertEqual(len(self.sent), 2)

    def test_exposure_tells_assigned_from_applied(self):
        """B3: a disarm before the switch-on, an open request and a half-confirmed pair are not injections."""
        def action(phase, param, value, confirmed):
            return {"t_sim_s": 70.0, "param": param, "value": value, "phase": phase, "confirmed": confirmed}
        loss, baro = {"kind": "gps_loss"}, {"kind": "stale_altitude"}
        nothing = sweep_flight.exposure({"kind": "none"}, [])
        self.assertEqual(states(nothing), {"assigned": "none", "injected": "none", "cleared": "none", "complete": True})
        self.assertEqual((nothing["duration"]["status"], nothing["evidence"]), ("none", "none"))
        unsent = sweep_flight.exposure(loss, [])  # the vehicle disarmed before the fault time
        self.assertEqual(states(unsent),
                         {"assigned": "gps_loss", "injected": "not_sent", "cleared": "not_sent", "complete": False})
        self.assertEqual(unsent["duration"]["status"], "unknown")
        self.assertEqual(states(sweep_flight.exposure(loss, [action("on", "SIM_GPS1_ENABLE", 0.0, True)])),  # landed during the fault
                         {"assigned": "gps_loss", "injected": "confirmed", "cleared": "not_sent", "complete": False})
        half = [action("on", "SIM_BARO_FREEZE", 1.0, True), action("on", "SIM_BAR2_FREEZE", 1.0, False)]
        self.assertEqual(sweep_flight.exposure(baro, half)["injected"], "unconfirmed")
        self.assertEqual(sweep_flight.exposure(baro, half[:1])["injected"], "unconfirmed", "one of two requests is missing")
        full = [action("on", "SIM_BARO_FREEZE", 1.0, True), action("on", "SIM_BAR2_FREEZE", 1.0, True),
                action("off", "SIM_BARO_FREEZE", 0.0, True), action("off", "SIM_BAR2_FREEZE", 0.0, True)]
        replied = sweep_flight.exposure(baro, full)
        # B3: four replies prove that the fault went on and off. They do not measure how long it lasted.
        self.assertEqual(states(replied),
                         {"assigned": "stale_altitude", "injected": "confirmed", "cleared": "confirmed", "complete": False})
        self.assertEqual((replied["duration"]["status"], replied["duration"]["seconds"], replied["evidence"]),
                         ("bound", None, "replies"))

    def test_one_reply_confirms_one_request(self):
        f = self.flight()
        f.sim_t = 70.0
        f.set_param("SIM_BARO_FREEZE", 1.0, "on")
        f.set_param("SIM_BAR2_FREEZE", 1.0, "on")
        self.reply(f, "SIM_BARO_FREEZE", 1.0)
        self.assertEqual([a["confirmed"] for a in f.obs["fault_actions"]], [True, False])

    def test_guided_is_noted_only_while_armed_and_airborne(self):
        """B5: GUIDED in telemetry is a hint that something took the mode. It is never credit by itself."""
        f = self.flight()
        self.feed(f, 1.0, 0.0, armed=False, mode=4)   # GUIDED on the ground, disarmed: nothing
        self.feed(f, 2.0, 0.0, mode=4)                # armed, not airborne: nothing
        self.feed(f, 3.0, 5.0, mode=3)
        self.feed(f, 4.0, 10.0, mode=9)               # LAND (for example a failsafe): nothing
        self.assertIsNone(f.obs["takeover"])
        self.feed(f, 5.0, 10.0, mode=4)
        self.assertEqual(f.obs["takeover"], {"t_sim_s": 5.0, "mode": 4})
        self.feed(f, 6.0, 9.0, mode=4)
        self.assertEqual(f.obs["takeover"]["t_sim_s"], 5.0)

    def test_guided_after_the_touchdown_is_no_takeover(self):
        """B5, round 2: "airborne" ends at the touchdown. An armed GUIDED heartbeat on the ground after the
        landing earns no Lua controller credit."""
        f = self.flight()
        self.feed(f, 1.0, 0.0, armed=False)
        for t, h in ((2.0, 0.0), (2.5, 5.0), (2.8, 3.0), (3.0, 0.05)):  # up and down again in AUTO
            self.feed(f, t, h)
        self.assertEqual(f.obs["touchdown_s"], 3.0)
        self.feed(f, 4.0, 0.0, mode=4)   # still armed, on the ground, GUIDED
        self.feed(f, 5.0, 0.0, mode=4)
        self.assertIsNone(f.obs["takeover"])
        self.feed(f, 6.0, 0.0, armed=False, mode=4)
        self.assertIsNone(f.obs["takeover"])

    def test_guided_through_the_takeoff_is_a_takeover(self):
        """B5, round 2: the mode was GUIDED when truth crossed the airborne height, and the next heartbeat
        says AUTO. The crossing itself is the evidence: it does not wait for a later heartbeat."""
        f = self.flight()
        self.feed(f, 1.0, 0.0, armed=False)
        self.feed(f, 1.5, 0.5, mode=4)   # armed and GUIDED, below the airborne height: nothing yet
        self.assertIsNone(f.obs["takeover"])
        self.feed(f, 2.0, 1.5, mode=4)   # truth crosses the airborne height in GUIDED
        self.feed(f, 2.2, 3.0, mode=3)
        self.assertEqual((f.obs["airborne_s"], f.obs["takeover"]), (2.0, {"t_sim_s": 2.0, "mode": 4}))

    @staticmethod
    def loss_action(phase, sent, confirmed):
        return {"t_sim_s": sent, "param": "SIM_GPS1_ENABLE", "value": 0.0 if phase == "on" else 1.0, "phase": phase,
                "confirmed": confirmed is not None, "confirmed_t_sim_s": confirmed}

    def test_a_delayed_reply_never_measures_the_fault_duration(self):
        """B3, the review's first case: a 3 s fault. The switch-on is sent at 10.0 s and its reply comes at
        12.9 s. The switch-off is sent at 13.0 s and confirmed at 13.1 s. Two replies 0.2 s apart are not a
        whole 3 s fault: without the vehicle log the duration is a bound, and nothing claims the whole one."""
        loss = {"kind": "gps_loss", "start_after_descent_s": 2.0, "duration_s": 3.0}
        actions = [self.loss_action("on", 10.0, 12.9), self.loss_action("off", 13.0, 13.1)]
        seen = sweep_flight.exposure(loss, actions, 30.0)
        self.assertEqual((seen["injected"], seen["cleared"]), ("confirmed", "confirmed"))
        self.assertFalse(seen["complete"], "delayed replies do not confirm the whole duration")
        self.assertEqual(seen["evidence"], "replies")
        duration = seen["duration"]
        self.assertEqual((duration["status"], duration["seconds"], duration["assigned_s"]), ("bound", None, 3.0))
        # A reply time is no limit of the change that it reports (round 1 review): the only limits that
        # telemetry proves are zero and the time from the switch-on request to the end of the flight.
        self.assertEqual((duration["basis"], duration["at_least_s"]), ("telemetry", 0.0))
        self.assertAlmostEqual(duration["at_most_s"], 20.0)
        self.assertEqual((seen["on_s"], seen["off_s"]), (None, None), "telemetry gives no switch time")
        # The vehicle log settles it. The autopilot applied the switch-on late, at 12.85 s: a 0.2 s fault.
        log = [[5.0, "SIM_GPS1_ENABLE", 1.0], [12.85, "SIM_GPS1_ENABLE", 0.0], [13.05, "SIM_GPS1_ENABLE", 1.0]]
        short = sweep_flight.exposure(loss, actions, 30.0, log)
        self.assertEqual((short["duration"]["status"], short["evidence"]), ("measured", "vehicle_log"))
        self.assertAlmostEqual(short["duration"]["seconds"], 0.2)
        self.assertEqual((short["on_s"], short["off_s"]), (12.85, 13.05))
        self.assertFalse(short["complete"], "0.2 s of an assigned 3 s is not the whole duration")
        # The same requests with the switch-on applied at once: the log shows the whole 3 s.
        log[1][0] = 10.02
        whole = sweep_flight.exposure(loss, actions, 30.0, log)
        self.assertAlmostEqual(whole["duration"]["seconds"], 3.03)
        self.assertTrue(whole["complete"])

    def test_a_missing_switch_off_reply_gives_a_bound_and_never_a_measured_duration(self):
        """B3, the review's second case: the switch-off reply never comes and the vehicle lands at 30.0 s.
        The earlier code reported 17.1 s as measured. The real clearing time is unknown: the switch-off may
        have been applied at 13.0 s, or never."""
        loss = {"kind": "gps_loss", "start_after_descent_s": 2.0, "duration_s": 3.0}
        actions = [self.loss_action("on", 10.0, 12.9), self.loss_action("off", 13.0, None)]
        for log in (None, [[12.85, "SIM_GPS1_ENABLE", 0.0]]):  # replies only, and a log that has no switch-off
            seen = sweep_flight.exposure(loss, actions, 30.0, log)
            duration = seen["duration"]
            self.assertEqual((seen["injected"], seen["cleared"], seen["complete"]), ("confirmed", "unconfirmed", False))
            self.assertEqual((duration["status"], duration["seconds"]), ("bound", None), "never a measured value")
            self.assertAlmostEqual(duration["at_least_s"], 0.0 if log is None else 0.15)
            self.assertAlmostEqual(duration["at_most_s"], 20.0 if log is None else 17.15)
            self.assertEqual(duration["basis"], "telemetry" if log is None else "vehicle_log_and_requests")
            self.assertIsNone(seen["off_s"])
        # No end of the flight is known either (a timeout in the air): nothing limits the duration.
        open_end = sweep_flight.exposure(loss, actions, None)["duration"]
        self.assertEqual((open_end["status"], open_end["at_most_s"]), ("bound", None))
        # A lost reply does not hide a switch-off that the vehicle log holds.
        logged = sweep_flight.exposure(loss, actions, 30.0, [[10.0, "SIM_GPS1_ENABLE", 0.0], [13.0, "SIM_GPS1_ENABLE", 1.0]])
        self.assertEqual((logged["cleared"], logged["duration"]["status"], logged["complete"]), ("confirmed", "measured", True))

    def test_replies_alone_never_measure_or_complete_a_fault(self):
        """B3, round 1 review: a request and its reply carry the time of the latest position sample, so
        they can share one time. The earlier code took two equal limits for a logged time: with the
        vehicle log withheld, 44 of the 67 saved faults came out measured and complete. Seed 5209 had
        2.65 s from replies (measured, complete) where its log holds 2.679761 s."""
        loss = {"kind": "gps_loss", "start_after_descent_s": 2.0, "duration_s": 2.65}
        actions = [self.loss_action("on", 70.0, 70.0), self.loss_action("off", 72.65, 72.65)]
        for log in (None, []):  # no readable log, and a log without any record of the fault
            seen = sweep_flight.exposure(loss, actions, 90.0, log)
            duration = seen["duration"]
            self.assertEqual((seen["injected"], seen["evidence"]), ("confirmed", "replies"))
            self.assertEqual((duration["status"], duration["seconds"]), ("bound", None), "replies alone never measure")
            self.assertFalse(seen["complete"], "replies alone never give the whole duration")
            self.assertEqual(duration["basis"], "telemetry")
            self.assertEqual((seen["on_s"], seen["off_s"]), (None, None))
            self.assertEqual((duration["at_least_s"], duration["at_most_s"]), (0.0, 20.0))
        # The fault was still on at the touchdown by the replies: also a bound, never a duration to the end.
        landed = sweep_flight.exposure(loss, actions[:1], 71.0)
        self.assertEqual((landed["duration"]["status"], landed["duration"]["seconds"]), ("bound", None))
        late = sweep_flight.exposure(loss, [actions[0], self.loss_action("off", 95.0, 95.0)], 71.0)
        self.assertEqual((late["duration"]["status"], late["duration"]["seconds"]), ("bound", None))
        # Two parts, one in the log and one known from its reply only: still nothing measured.
        baro = {"kind": "stale_altitude", "duration_s": 2.0}
        parts = [{"t_sim_s": 70.0, "param": name, "value": value, "phase": phase, "confirmed": True, "confirmed_t_sim_s": t}
                 for phase, value, t in (("on", 1.0, 70.0), ("off", 0.0, 72.0)) for name in ("SIM_BARO_FREEZE", "SIM_BAR2_FREEZE")]
        for part in parts[2:]:
            part["t_sim_s"] = 72.0
        half = sweep_flight.exposure(baro, parts, 90.0, [[70.01, "SIM_BARO_FREEZE", 1.0], [72.01, "SIM_BARO_FREEZE", 0.0]])
        self.assertEqual((half["injected"], half["duration"]["status"], half["duration"]["basis"], half["complete"]),
                         ("confirmed", "bound", "telemetry", False))
        # The reply of seed 5200 came with 88.637 s, and the log put the change at 88.649526 s: the log decides.
        real = sweep_flight.exposure(loss, [self.loss_action("on", 88.6, 88.637), self.loss_action("off", 91.25, 91.3)], 99.0,
                                     [[88.649526, "SIM_GPS1_ENABLE", 0.0], [91.31, "SIM_GPS1_ENABLE", 1.0]])
        self.assertEqual((real["on_s"], real["duration"]["status"], real["duration"]["basis"]), (88.649526, "measured", "vehicle_log"))
        self.assertTrue(real["complete"])

    def test_a_logged_clearing_that_the_sweep_did_not_request_ends_the_fault(self):
        """B3, round 1 review: the switch-on is logged at 10 s, the log holds a switch-off at 11 s that
        the sweep never requested, and the vehicle lands at 30 s. The earlier code said 20 s to the end
        of the flight. The parameter was on for 1 s."""
        loss = {"kind": "gps_loss", "duration_s": 3.0}
        log = [[5.0, "SIM_GPS1_ENABLE", 1.0], [10.0, "SIM_GPS1_ENABLE", 0.0], [11.0, "SIM_GPS1_ENABLE", 1.0]]
        seen = sweep_flight.exposure(loss, [self.loss_action("on", 9.98, 10.0)], 30.0, log)
        self.assertEqual((seen["duration"]["status"], seen["duration"]["seconds"], seen["off_s"]), ("measured", 1.0, 11.0))
        self.assertEqual((seen["cleared"], seen["complete"]), ("not_sent", False))
        # The same before the sweep's own, later switch-off: the first end in the log counts.
        both = sweep_flight.exposure(loss, [self.loss_action("on", 9.98, 10.0), self.loss_action("off", 13.0, 13.1)], 30.0,
                                     log + [[13.05, "SIM_GPS1_ENABLE", 1.0]])
        self.assertEqual((both["duration"]["status"], both["duration"]["seconds"]), ("measured", 1.0))
        # One part of a two-part fault left its value before the other part went on: the whole fault was
        # never shown on, so nothing is measured.
        baro = {"kind": "stale_altitude", "duration_s": 2.0}
        on = [{"t_sim_s": 10.0, "param": name, "value": 1.0, "phase": "on", "confirmed": True, "confirmed_t_sim_s": 10.1}
              for name in ("SIM_BARO_FREEZE", "SIM_BAR2_FREEZE")]
        split = sweep_flight.exposure(baro, on, 30.0, [[10.0, "SIM_BARO_FREEZE", 1.0], [10.2, "SIM_BARO_FREEZE", 0.0],
                                                       [10.4, "SIM_BAR2_FREEZE", 1.0]])
        self.assertEqual((split["duration"]["status"], split["duration"]["seconds"], split["duration"]["at_least_s"]),
                         ("bound", None, 0.0))
        # A real log repeats the whole vector when one part changes (seed 5225 of the 100 run Lua sweep):
        # the second part shows its old value after the first part went on. That is no end of the fault.
        glitch = {"kind": "gps_glitch", "duration_s": 4.6, "offset_m": 5.33, "bearing_deg": 9.9}
        x, y = 4.716723646869874e-05, 1.0094432770016977e-05
        requests = [{"t_sim_s": t, "param": "SIM_GPS1_GLTCH_" + axis, "value": value, "phase": phase, "confirmed": True,
                     "confirmed_t_sim_s": t} for phase, t, pair in (("on", 69.597, (x, y)), ("off", 74.199, (0.0, 0.0)))
                    for axis, value in zip("XY", pair)]
        vector = [[69.64713, "SIM_GPS1_GLTCH_X", x], [69.647963, "SIM_GPS1_GLTCH_X", x], [69.647963, "SIM_GPS1_GLTCH_Y", 0.0],
                  [69.647963, "SIM_GPS1_GLTCH_Z", 0.0], [69.649629, "SIM_GPS1_GLTCH_Y", y], [69.650462, "SIM_GPS1_GLTCH_Y", y],
                  [74.219467, "SIM_GPS1_GLTCH_X", 0.0], [74.2203, "SIM_GPS1_GLTCH_X", 0.0], [74.2203, "SIM_GPS1_GLTCH_Y", y],
                  [74.2203, "SIM_GPS1_GLTCH_Z", 0.0], [74.221966, "SIM_GPS1_GLTCH_Y", 0.0]]
        whole = sweep_flight.exposure(glitch, requests, 82.999, vector)
        self.assertEqual((whole["duration"]["status"], whole["on_s"], whole["off_s"], whole["complete"]),
                         ("measured", 69.649629, 74.219467, True))
        self.assertAlmostEqual(whole["duration"]["seconds"], 4.569838)

    def test_the_log_start_never_counts_as_a_parameter_request(self):
        """The log lists every parameter once at its start. That list holds the switch-off value of each
        fault parameter, before any request: it never confirms a later switch-off."""
        loss = {"kind": "gps_loss", "duration_s": 3.0}
        actions = [self.loss_action("on", 10.0, None), self.loss_action("off", 13.0, None)]
        log = [[5.0, "SIM_GPS1_ENABLE", 1.0], [10.01, "SIM_GPS1_ENABLE", 0.0], [10.011, "SIM_GPS1_ENABLE", 0.0]]
        seen = sweep_flight.exposure(loss, actions, 30.0, log)
        self.assertEqual((seen["injected"], seen["cleared"], seen["on_s"]), ("confirmed", "unconfirmed", 10.01))
        self.assertEqual(sweep_flight.exposure(loss, actions, 30.0, [[5.0, "SIM_GPS1_ENABLE", 1.0]])["injected"], "unconfirmed")
        other = [[10.01, "SIM_GPS2_ENABLE", 0.0], [10.01, "SIM_GPS1_ENABLE", 0.5]]  # another name, another value
        self.assertEqual(sweep_flight.exposure(loss, actions, 30.0, other)["injected"], "unconfirmed")

    def test_exposure_ends_with_the_flight(self):
        """B3, round 2: a switch-on at or after the end of the flight is no injection, and a fault that was
        still on at the touchdown lasted until the touchdown, whatever came later."""
        action = self.loss_action
        loss = {"kind": "gps_loss", "start_after_descent_s": 2.0, "duration_s": 3.0}
        exposure = sweep_flight.exposure
        after = [action("on", 50.0, 50.1), action("off", 53.0, 53.1)]  # touchdown at 12, both sent at the disarm
        self.assertEqual(states(exposure(loss, after, 12.0)),
                         {"assigned": "gps_loss", "injected": "after_flight", "cleared": "confirmed", "complete": False})
        self.assertEqual(exposure(loss, after, 12.0)["duration"]["status"], "unknown")
        late_reply = [action("on", 11.9, 12.0)]  # sent in flight, confirmed only at the touchdown
        self.assertEqual(exposure(loss, late_reply, 12.0)["injected"], "after_flight")
        late_log = [[12.0, "SIM_GPS1_ENABLE", 0.0]]  # the vehicle log puts it at the touchdown too
        self.assertEqual(exposure(loss, [action("on", 11.9, None)], 12.0, late_log)["injected"], "after_flight")
        log = [[70.05, "SIM_GPS1_ENABLE", 0.0], [73.1, "SIM_GPS1_ENABLE", 1.0]]
        whole = exposure(loss, [action("on", 70.0, 70.1), action("off", 73.0, 73.2)], 80.0, log)
        self.assertEqual(states(whole),
                         {"assigned": "gps_loss", "injected": "confirmed", "cleared": "confirmed", "complete": True})
        self.assertAlmostEqual(whole["duration"]["seconds"], 3.05)
        # The flight ended at 71.5 s, before the switch-off request at 73.0 s: the fault lasted to the touchdown.
        landed_first = exposure(loss, [action("on", 70.0, 70.1), action("off", 73.0, 73.2)], 71.5, log)
        self.assertEqual((landed_first["duration"]["status"], landed_first["complete"]), ("until_flight_end", False))
        self.assertAlmostEqual(landed_first["duration"]["seconds"], 1.45)
        never_off = exposure(loss, [action("on", 70.0, 70.1)], 71.5, log[:1])
        self.assertEqual(never_off["duration"]["status"], "until_flight_end")
        self.assertAlmostEqual(never_off["duration"]["seconds"], 1.45)
        # The same landing with a reply only: the switch-on time is not exact, so the time is a bound.
        replied = exposure(loss, [action("on", 70.0, 70.1)], 71.5)["duration"]
        self.assertEqual((replied["status"], replied["seconds"]), ("bound", None))
        self.assertAlmostEqual(replied["at_least_s"], 0.0)
        self.assertAlmostEqual(replied["at_most_s"], 1.5)
        self.assertEqual(exposure(loss, [action("on", 70.0, None)], 71.5)["duration"]["status"], "unknown")  # never confirmed
        obs = observation()
        self.assertEqual(sweep_flight.flight_end(obs), 80.0)
        self.assertEqual(sweep_flight.flight_end(dict(obs, touchdown_s=None)), 83.0)  # no touchdown seen: the disarm
        self.assertIsNone(sweep_flight.flight_end(dict(obs, touchdown_s=None, disarmed_s=None)))

    def test_status_texts_become_events_with_their_phase(self):
        f = self.flight()
        self.feed(f, 1.0, 0.0, armed=False)
        f.handle("STATUSTEXT", types.SimpleNamespace(severity=4, text="EKF Failsafe: pre-flight test\0"))
        self.feed(f, 2.0, 0.0)
        for _ in range(400):
            f.handle("STATUSTEXT", types.SimpleNamespace(severity=6, text="chatter\0"))
        f.handle("STATUSTEXT", types.SimpleNamespace(severity=2, text="EKF Failsafe: changed to LAND Mode\0"))
        self.assertEqual(len(f.obs["statustext"]), 300, "the display list is capped")
        self.assertEqual(f.obs["events"], [[1.0, "failsafe", "before_arming", "EKF Failsafe: pre-flight test"],
                                           [2.0, "failsafe", "after_arming", "EKF Failsafe: changed to LAND Mode"]],
                         "a real event after 300 texts is still captured")


class AttributionTests(unittest.TestCase):
    """B5: who requested the mode. Made-up MODE records (time s, mode, reason), as lab.vehicle_log gives them."""

    TIMELINE = {"armed_s": 40.0, "airborne_s": 44.0, "touchdown_s": 80.0, "disarmed_s": 83.0, "end_s": 84.0}
    START = [[24.5, AUTO, GCS_COMMAND], [40.2, AUTO, GCS_COMMAND]]  # the driver's own AUTO request, before the takeoff

    def who(self, modes, guided_s=None, scripts=True, **timeline):
        return sweep_flight.attribution(scripts, dict(self.TIMELINE, **timeline), guided_s, modes)

    def test_guided_alone_never_earns_lua_credit(self):
        """The round-3 finding: GUIDED in flight plus any supplied script made the run a Lua run. A ground
        station can request GUIDED too, and then the vehicle log names it as the requester."""
        by_gcs = self.who(self.START + [[61.0, GUIDED, GCS_COMMAND]], guided_s=61.2)
        self.assertEqual((by_gcs["kind"], by_gcs["observed"], by_gcs["evidence"]), ("unattributed", False, None))
        self.assertIn("mode 4 with reason GCS_COMMAND at 61.000 s", by_gcs["detail"])
        self.assertIn("names no script as the requester", by_gcs["detail"])
        no_log = self.who(None, guided_s=61.2)  # no vehicle log: the mode is all there is
        self.assertEqual((no_log["kind"], no_log["vehicle_log_read"]), ("unattributed", False))
        self.assertIn("No vehicle log could be read", no_log["detail"])
        # A mode request from outside in flight is unattributed also when telemetry missed the mode.
        self.assertEqual(self.who(self.START + [[61.0, LAND, GCS_COMMAND]])["kind"], "unattributed")

    def test_a_scripting_mode_request_in_flight_is_the_lua_evidence(self):
        took = self.who(self.START + [[61.0, GUIDED, SCRIPTING], [75.0, LAND, SCRIPTING]], guided_s=61.2)
        self.assertEqual((took["kind"], took["observed"], took["t_sim_s"]), ("lua", True, 61.0))
        self.assertEqual(took["evidence"], {"source": "vehicle log, MODE record", "reason": 32, "reason_name": "SCRIPTING",
                                            "mode": GUIDED, "t_log_s": 61.0, "records": 2})
        self.assertEqual(took["mode_changes_in_flight"], [[40.2, AUTO, GCS_COMMAND], [61.0, GUIDED, SCRIPTING],
                                                          [75.0, LAND, SCRIPTING]])
        # The evidence does not need GUIDED, and it does not need telemetry to have seen the mode.
        self.assertEqual(self.who(self.START + [[61.0, LAND, SCRIPTING]])["kind"], "lua")
        # A script that took the mode before the takeoff and still had it at the takeoff counts from the takeoff.
        early = self.who([[24.5, AUTO, GCS_COMMAND], [41.0, GUIDED, SCRIPTING]])
        self.assertEqual((early["kind"], early["t_sim_s"], early["evidence"]["t_log_s"]), ("lua", 44.0, 41.0))

    def test_scripting_requests_outside_the_flight_earn_nothing(self):
        on_ground_before = [[24.5, AUTO, GCS_COMMAND], [30.0, GUIDED, SCRIPTING], [35.0, AUTO, GCS_COMMAND]]
        self.assertEqual(self.who(on_ground_before)["kind"], "baseline")
        after_touchdown = self.START + [[80.0, GUIDED, SCRIPTING]]  # at the touchdown and later: on the ground
        self.assertEqual(self.who(after_touchdown)["kind"], "baseline")
        self.assertEqual(self.who(self.START + [[61.0, GUIDED, SCRIPTING]], airborne_s=None)["kind"], "baseline")
        # No touchdown seen: the flight ends at the disarm.
        self.assertEqual(self.who(self.START + [[82.0, GUIDED, SCRIPTING]], touchdown_s=None)["kind"], "lua")
        self.assertEqual(self.who(self.START + [[83.5, GUIDED, SCRIPTING]], touchdown_s=None)["kind"], "baseline")

    def test_a_scripting_request_after_the_disarm_earns_nothing(self):
        """B5, round 1 review: airborne at 5 s, disarm at 10 s, a GUIDED request by a script at 12 s and a
        touchdown recorded at 20 s. The earlier code ended the flight at the touchdown and gave Lua credit.
        The credit ends at the first of the disarm and the touchdown."""
        late = {"armed_s": 2.0, "airborne_s": 5.0, "disarmed_s": 10.0, "touchdown_s": 20.0, "end_s": 21.0}
        modes = [[1.0, AUTO, GCS_COMMAND], [12.0, GUIDED, SCRIPTING]]
        after_disarm = sweep_flight.attribution(True, late, None, modes)
        self.assertEqual((after_disarm["kind"], after_disarm["observed"], after_disarm["evidence"]), ("baseline", False, None))
        self.assertEqual(after_disarm["mode_changes_in_flight"], [[1.0, AUTO, GCS_COMMAND]])
        self.assertEqual(sweep_flight.credit_end(late), 10.0)
        # At the disarm itself: no credit. Just before it: credit.
        self.assertEqual(sweep_flight.attribution(True, late, None, modes[:1] + [[10.0, GUIDED, SCRIPTING]])["kind"], "baseline")
        self.assertEqual(sweep_flight.attribution(True, late, None, modes[:1] + [[9.9, GUIDED, SCRIPTING]])["kind"], "lua")
        # GUIDED seen in telemetry does not turn the late request into credit: the run is unattributed.
        self.assertEqual(sweep_flight.attribution(True, late, 12.1, modes)["kind"], "unattributed")
        # The usual order (touchdown, then disarm) is unchanged, and a request after the touchdown earns nothing.
        usual = dict(self.TIMELINE)
        self.assertEqual(sweep_flight.credit_end(usual), 80.0)
        self.assertEqual(self.who(self.START + [[81.0, GUIDED, SCRIPTING]])["kind"], "baseline")
        self.assertEqual(sweep_flight.credit_end({"touchdown_s": None, "disarmed_s": None, "end_s": 84.0}), 84.0)

    def test_an_empty_or_open_ended_flight_window_earns_no_lua_credit(self):
        """B5, round 2 review: a SCRIPTING request at 61 s with the takeoff and the disarm both at 61.5 s
        earned Lua credit, although the window from the takeoff to the disarm is empty. So did a timeline
        that held only the takeoff time. A window needs an end after its start."""
        modes = [[24.5, AUTO, GCS_COMMAND], [61.0, GUIDED, SCRIPTING]]
        empty = self.who(modes, airborne_s=61.5, disarmed_s=61.5)
        self.assertEqual((empty["kind"], empty["observed"], empty["evidence"]), ("baseline", False, None))
        self.assertEqual(empty["mode_changes_in_flight"], [])
        self.assertEqual(self.who(modes, guided_s=61.2, airborne_s=61.5, disarmed_s=61.5)["kind"], "unattributed")
        self.assertEqual(self.who(modes, airborne_s=61.5, disarmed_s=61.0)["kind"], "baseline", "an end before the start")
        # One hundredth of a second of flight under the request is a window.
        self.assertEqual(self.who(modes, airborne_s=61.5, disarmed_s=61.51)["kind"], "lua")
        # A timeline without any end: nothing places the request in the flight, and nothing shows a clean baseline.
        for timeline in ({"airborne_s": 44.0}, {"airborne_s": 44.0, "touchdown_s": None, "disarmed_s": None, "end_s": None}):
            open_ended = sweep_flight.attribution(True, timeline, None, modes)
            self.assertEqual((open_ended["kind"], open_ended["observed"], open_ended["evidence"]), ("unattributed", False, None))
            self.assertIn("no end", open_ended["detail"])
            self.assertEqual(sweep_flight.attribution(True, timeline, None, None)["kind"], "unattributed")
            self.assertEqual(sweep_flight.attribution(False, timeline, None, modes)["kind"], "baseline", "no scripts supplied")
        # The end of the observation still closes the window when neither a touchdown nor a disarm was seen.
        self.assertEqual(self.who(modes, touchdown_s=None, disarmed_s=None)["kind"], "lua")
        self.assertEqual(self.who(modes[:1] + [[84.0, GUIDED, SCRIPTING]], touchdown_s=None, disarmed_s=None)["kind"], "baseline")

    def test_a_failsafe_or_no_change_is_a_baseline_run_and_no_scripts_is_always_baseline(self):
        failsafe = self.who(self.START + [[70.0, LAND, EKF_FAILSAFE]])
        self.assertEqual(failsafe["kind"], "baseline")
        self.assertIn("no mode request by a script", failsafe["detail"])
        self.assertEqual(self.who(self.START)["kind"], "baseline")
        self.assertEqual(self.who(None)["kind"], "baseline")
        self.assertEqual(self.who(self.START + [[61.0, GUIDED, SCRIPTING]], scripts=False)["kind"], "baseline")
        self.assertEqual(self.who(None, guided_s=61.0, scripts=False)["kind"], "baseline")


class Message(types.SimpleNamespace):
    """One made-up MAVLink message of the scripted vehicle."""

    def get_type(self):
        return self.kind

    def get_srcSystem(self):
        return 1

    def get_srcComponent(self):
        return 1

    def get_msgbuf(self):
        return b"synthetic"


class ScriptedVehicle:
    """A made-up vehicle for the real Flight.run() loop. Not SITL and not flight data.

    It accepts the mission, takes AUTO and the arm command, climbs to 10 m, holds for 2 s and comes
    down in under one second. Then it stays armed on the ground for `ground_s` seconds in
    `ground_mode` and disarms. It confirms every parameter request at once.
    """

    def __init__(self, ground_s=10.0, ground_mode=3, descent_vd=(), blind_s=(math.inf, math.inf), path=None):
        self.path = path  # another height in metres, from the seconds after the arming
        self.blind_s = blind_s  # from and to, in seconds after the arming: the truth heights are NaN
        self.descent_vd = list(descent_vd)  # the downward speeds of the descent samples, then 0.5 m/s again
        self.t, self.queue, self.mode, self.armed, self.armed_at = 0.0, [], 0, False, None
        self.ground_s, self.ground_mode, self.param_requests = ground_s, ground_mode, []
        self.mav = types.SimpleNamespace(
            heartbeat_send=lambda *args: None, mission_item_int_send=lambda *args: None,
            command_long_send=self.command, param_set_send=self.param_set,
            mission_count_send=lambda *args: self.queue.append(Message(kind="MISSION_ACK", type=0)))

    def command(self, system, component, command, confirmation, *params):
        if command == sweep_flight.CMD_SET_MODE:
            self.mode = int(params[1])
        elif command == sweep_flight.CMD_ARM and params[0] == 1 and self.armed_at is None:
            self.armed, self.armed_at = True, self.t

    def param_set(self, system, component, name, value, kind):
        self.param_requests.append((self.t, name.decode(), value))
        self.queue.append(Message(kind="PARAM_VALUE", param_id=name.decode(), param_value=value))

    def height(self):
        if self.armed_at is None:
            return 0.0
        since = self.t - self.armed_at
        if self.path:
            return self.path(since)
        return 2.0 * since if since < 5.0 else 10.0 if since < 7.0 else max(0.0, 10.0 - 12.0 * (since - 7.0))

    def recv_match(self, blocking=False):
        if self.queue:
            return self.queue.pop(0)
        self.t += 0.25  # one telemetry batch for each read loop of the flight
        if self.armed_at is not None and self.t - self.armed_at > 8.0:  # after the batch of the touchdown
            self.mode = self.ground_mode
            self.armed = self.t - self.armed_at < 8.0 + self.ground_s
        height = self.height()
        falling = self.armed_at is not None and self.t - self.armed_at > 7.0
        vd = self.descent_vd.pop(0) if falling and self.descent_vd else 0.5
        blind = self.armed_at is not None and self.blind_s[0] <= self.t - self.armed_at < self.blind_s[1]
        self.queue += [
            Message(kind="GLOBAL_POSITION_INT", time_boot_ms=int(round(self.t * 1000)), lat=-350000000, lon=1490000000,
                    relative_alt=int(height * 1000)),
            Message(kind="HEARTBEAT", base_mode=128 if self.armed else 0, custom_mode=self.mode),
            Message(kind="SYS_STATUS", onboard_control_sensors_health=sweep_flight.PREARM_OK),
            Message(kind="SIM_STATE", lat_int=-350000000, lon_int=1490000000, alt=math.nan if blind else 584.0 + height, vd=vd)]
        return None


class ScriptedFlightTests(unittest.TestCase):
    """The real Flight.run() loop, with its fault scheduler, on the scripted vehicle."""

    class Evidence(StubEvidence):
        def record(self, packet):
            return 1

        def record_aux(self, packet):
            return 1

    def fly(self, seed=5200, **vehicle):
        data, _ = suite()
        cond = sweep.conditions(data, seed)
        ticks = iter(range(10 ** 9))
        self.vehicle = ScriptedVehicle(**vehicle)
        flight = sweep_flight.Flight(self.vehicle, self.Evidence(), cond, data, wall=lambda: next(ticks) * 0.001,
                                     sleep=lambda seconds: None)
        return cond, flight.run()

    def test_a_fault_is_never_first_sent_after_the_touchdown(self):
        """B3, round 2: seed 5200 switches its GPS loss on 1.97 s after the descent start. This vehicle is
        on the ground 0.75 s after it, and stays armed there for 10 s. The scheduler sends nothing: a
        switch-on after the landing would be recorded as a confirmed in-flight fault."""
        cond, obs = self.fly()
        self.assertEqual((cond["fault"]["kind"], cond["fault"]["start_after_descent_s"]), ("gps_loss", 1.97))
        self.assertEqual(obs["stop"], "complete", obs["stop_detail"])
        self.assertAlmostEqual(obs["touchdown_s"] - obs["descent_s"], 0.75)
        self.assertAlmostEqual(obs["disarmed_s"] - obs["touchdown_s"], 10.0)
        self.assertEqual(self.vehicle.param_requests, [], "no fault request after the flight ended")
        self.assertEqual(obs["fault_actions"], [])
        self.assertEqual(sweep_flight.exposure(cond["fault"], obs["fault_actions"])["injected"], "not_sent")
        self.assertIsNone(obs["takeover"])

    def test_a_truth_sample_that_is_not_finite_hides_no_crash_in_the_real_loop(self):
        """max(NaN, 3.2) is NaN and max(3.2, NaN) is 3.2: a NaN before a hard touchdown hid the crash."""
        _, obs = self.fly(seed=5207, descent_vd=(0.5, 1.0, 3.2, 3.2))
        self.assertEqual(sweep.classify(obs, suite()[0], baseline=True)[0], "crash")
        for bad in (math.nan, math.inf):
            _, obs = self.fly(seed=5207, descent_vd=(0.5, bad, 3.2, 3.2))
            self.assertEqual((obs["stop"], obs["max_impact_mps"]), ("complete", 3.2))
            self.assertEqual(sweep.classify(obs, suite()[0], baseline=True)[0], "crash")
            json.dumps(obs, allow_nan=False)  # the evidence can be written

    def test_a_flight_that_ends_at_unusable_heights_is_not_scored(self):
        """The heights go NaN at 1 m and never come back, so the contact and the 3.2 m/s before it are not seen.
        Without this rule the run was no_touchdown, or a landing when the heights went NaN after a touchdown."""
        for start, touched in ((7.6, False), (8.1, True)):
            _, obs = self.fly(seed=5207, descent_vd=(0.5, 0.5, 0.5, 0.5, 3.2), blind_s=(start, math.inf))
            self.assertEqual((obs["stop"], obs["touchdown"] is not None), ("complete", touched))
            cls, detail, _ = sweep.classify(obs, suite()[0], baseline=True)
            self.assertEqual(cls, "infrastructure", detail)
        # Usable heights again before the end: the contact is seen, with the speeds of the gap.
        for vd, expected in ((3.2, "crash"), (0.5, "landed_off_pad")):
            _, obs = self.fly(seed=5207, descent_vd=(0.5, 0.5, vd), blind_s=(7.6, 9.0))
            self.assertEqual(obs["max_impact_mps"], vd)
            self.assertEqual(sweep.classify(obs, suite()[0], baseline=True)[0], expected)
        # The takeoff itself was not seen: at 0.5 s the vehicle is not yet at 1 m. It flew, so this is no
        # no_touchdown, also when the heights come back after the vehicle is on the ground again.
        for end in (math.inf, 9.0):
            _, obs = self.fly(seed=5207, blind_s=(0.5, end))
            self.assertEqual((obs["stop"], obs["airborne_s"]), ("complete", None))
            self.assertGreater(obs["armed_s"], 0)
            cls, detail, _ = sweep.classify(obs, suite()[0], baseline=True)
            self.assertEqual(cls, "infrastructure", detail)
            obs["max_impact_mps"] = 3.2
            self.assertEqual(sweep.classify(obs, suite()[0], baseline=True)[0], "crash", "a measured crash stays one")
        # A gap on the ground before the takeoff says nothing about the flight.
        _, obs = self.fly(seed=5207, blind_s=(0.0, 0.3))
        self.assertFalse(obs["impact_unmeasured"])

    def test_unusable_heights_after_the_disarm_on_the_ground_change_no_result(self):
        """The scripted vehicle disarms 18 s after the arming. The run watches it for a moment longer."""
        def ground(since):
            return 0.0

        def hover(since):
            return min(5.0, 2.0 * since)
        for path, start, hidden, expected in (
                (ground, math.inf, False, "no_touchdown"),   # armed on the ground, never airborne
                (ground, 18.5, False, "no_touchdown"),       # every height while armed was usable
                (ground, 17.0, True, "infrastructure"),      # still armed: a takeoff would not be seen
                (None, math.inf, False, "landed_off_pad"),
                (None, 18.5, False, "landed_off_pad"),       # landed and disarmed before the gap
                (None, 17.0, True, "infrastructure"),        # still armed: a new takeoff would not be seen
                (hover, math.inf, False, "no_touchdown"),
                (hover, 18.5, True, "infrastructure")):      # disarmed in the air: nobody saw the fall
            with self.subTest(path=path and path.__name__, start=start):
                _, obs = self.fly(seed=5207, path=path, blind_s=(start, math.inf))
                self.assertGreater(obs["end_s"], obs["armed_s"] + 18.5, "the gap is a part of the run")
                self.assertEqual((obs["stop"], obs["impact_unmeasured"]), ("complete", hidden))
                self.assertEqual(sweep.classify(obs, suite()[0], baseline=True)[0], expected)
        _, obs = self.fly(seed=5207, path=ground, blind_s=(5.0, 6.0))  # a gap while armed, then usable heights again
        self.assertEqual(sweep.classify(obs, suite()[0], baseline=True)[0], "infrastructure")
        for start in (8.1, 18.5):  # a measured crash stays one
            _, obs = self.fly(seed=5207, descent_vd=(0.5, 0.5, 3.2, 3.2), blind_s=(start, math.inf))
            self.assertEqual(sweep.classify(obs, suite()[0], baseline=True)[0], "crash")

    def test_a_gap_after_a_disarm_in_the_air_below_1_m_is_not_scored(self):
        """Last seen at 0.75 m, disarmed: the fall was not seen, although the vehicle never counted as airborne."""
        for start, expected in ((18.5, "infrastructure"), (math.inf, "no_touchdown")):
            _, obs = self.fly(seed=5207, path=lambda since: min(0.75, 2 * since), blind_s=(start, math.inf))
            self.assertEqual((obs["stop"], obs["airborne_s"]), ("complete", None))
            self.assertEqual(sweep.classify(obs, suite()[0], baseline=True)[0], expected)

    def test_an_armed_guided_heartbeat_on_the_ground_earns_no_lua_credit(self):
        """B5, round 2, through the real loop: GUIDED appears only after the touchdown, while still armed."""
        cond, obs = self.fly(seed=5207, ground_mode=sweep_flight.GUIDED)
        self.assertEqual(obs["stop"], "complete", obs["stop_detail"])
        self.assertIn(sweep_flight.GUIDED, [mode for _, mode in obs["modes"]])
        self.assertIsNone(obs["takeover"])


class FakeFlight:
    """A synthetic flight: it records two synthetic packets and returns a made-up observation."""
    result = None
    telemetry_ready = True

    def __init__(self, mav, evidence, cond, suite, *, alive):
        self.evidence, self.alive, self.sim_t = evidence, alive, 0.0

    empty = staticmethod(sweep_flight.Flight.empty)

    def run(self):
        self.alive()
        self.evidence.record(wire(0, struct.pack("<IBBBBB", 3, 2, 3, 129, 4, 3)))
        self.evidence.record(wire(33, struct.pack("<IiiiihhhH", 1000, 0, 0, 0, 0, 0, 0, 0, 0)))
        if isinstance(self.result, Exception):
            raise self.result
        return copy.deepcopy(self.result)  # the run changes its observation: every run gets its own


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


class FakeReservation:
    """Stands in for lab.endpoint.Reservation. The real one is tested in tests/test_endpoint.py."""

    def __init__(self, port=None, log=None):
        self.log = [] if log is None else log
        self.log.append(("reserved", port))

    def child_env(self):
        return {"SITL_ENDPOINT_RESERVED": "1"}

    def release(self):
        self.log.append(("released", None))


class RunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.out = self.tmp / "sweep"
        self.started, self.stopped, self.connected = [], [], []
        self.exit_code = 130  # the supervisor's status after the SIGINT that ends a normal run
        FakeFlight.result = observation()
        FakeFlight.telemetry_ready = True
        self.addCleanup(setattr, FakeFlight, "telemetry_ready", True)
        self.vehicle_log = None  # made-up MODE and PARM records that the fake SITL leaves as its log

    def runner(self, process=None, mav=FakeMav):
        def start(run_path, suite_data, scripts, log, port, env):
            self.assertTrue((run_path / "conditions.parm").is_file(), "the parameter file exists before the start")
            self.assertEqual(env, {"SITL_ENDPOINT_RESERVED": "1"}, "the launcher learns that its caller holds the port")
            self.started.append((run_path, scripts, port))
            if self.vehicle_log is not None:
                write_log(run_path, **self.vehicle_log)
            return process or FakeProcess()

        def stop(started_process):
            self.stopped.append(started_process)
            return self.exit_code

        def connect(port):
            self.connected.append(port)
            return mav()

        def run(*args, **kwargs):
            options = {"git": GIT, "container": CONTAINER, "reservation": FakeReservation(), **kwargs}
            return sweep.run_one(*args, version="synthetic-not-SITL", start=start, stop=stop, connect=connect,
                                 flight_class=FakeFlight, **options)
        return run

    def run_one(self, seed=5207, process=None, **options):
        data, identity = suite_and_id()
        return self.runner(process)(data, identity, seed, self.out, **options)

    def only_record(self, folder, summary):
        """The saved record of a sweep that flew one run, seed 5200 of the baseline."""
        self.assertEqual(len(summary["runs"]), 1)
        run_id = summary["runs"][0]["run_id"]
        self.assertRegex(run_id, r"\Adev-sweep-v1-baseline-s5200-a[0-9a-f]{8}\Z")
        return json.loads((folder / run_id / "sweep-run.json").read_text())

    def scripts(self, text="-- synthetic test file\n"):
        source = self.tmp / "my-scripts"
        source.mkdir(exist_ok=True)
        (source / "mine.lua").write_text(text)
        self.snapshots = getattr(self, "snapshots", 0) + 1
        return source, sweep.stage_lua(source, self.tmp / f"snapshot-{self.snapshots}")

    def test_a_run_writes_schema_1_files_and_the_sweep_record(self):
        record = self.run_one()
        path = self.out / "dev-sweep-v1-baseline-s5207"
        self.assertEqual(sorted(p.name for p in path.iterdir()),
                         ["aux.tlog", "conditions.parm", "flight.tlog", "manifest.json", "result.json", "sitl.log",
                          "sweep-run.json"])
        self.assertEqual(json.loads((path / "sweep-run.json").read_text()), record)
        self.assertEqual((record["format"], record["format_version"]), ("pll-sweep-run", 3))
        self.assertEqual(record["vehicle_log"], {"file": None, "sha256": None, "bytes": None, "skipped_bytes": None,
                                                 "modes": None, "error": "no vehicle log in sitl/logs"})
        self.assertEqual(record["suite"], {"name": "dev-sweep", "version": 1, "sha256": V1_FILE_SHA256,
                                           "plan_sha256": V1_PLAN_SHA256, "registered": True})
        self.assertEqual(record["controller"], {"kind": "baseline", "label": sweep.BASELINE_LABEL, "scripts_supplied": None})
        self.assertIn("Not the owner's controller", record["controller"]["label"])
        self.assertEqual(record["outcome"]["class"], "landed_on_pad")
        self.assertEqual(record["outcome"]["observed"]["touchdown"], "on_pad")
        self.assertEqual(record["fault_exposure"]["assigned"], "none")
        self.assertEqual(record["conditions"], sweep.conditions(suite()[0], 5207))
        self.assertEqual((record["port_busy"], record["cleanup_error"], record["teardown"]), (False, None, {"supervisor_exit": 130}))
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
        record = self.run_one(container=None)
        manifest = json.loads((self.out / "dev-sweep-v1-baseline-s5207" / "manifest.json").read_text())
        self.assertEqual((manifest["versions"]["container"], manifest["host"]), (None, "equipment-check"))
        self.assertEqual(record["evidence"], "equipment-check")
        self.assertIn("not verified", self.run_one(seed=5206)["evidence"])  # S10: a named image is only a claim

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

    def test_no_socket_opens_without_the_port_reservation(self):
        """B1: the lock comes before any bind. A run without a held reservation makes nothing."""
        with self.assertRaisesRegex(ValueError, "port reservation"):
            self.run_one(reservation=None)
        self.assertEqual((self.connected, self.started), ([], []))
        self.assertFalse(self.out.exists())

    def test_the_sweep_reserves_the_port_before_the_folder_and_any_socket(self):
        """B1: order is reservation, folder and plan, then the first receiver. The reservation spans every seed."""
        data, identity = suite_and_id()
        log = []
        out = self.tmp / "ordered"
        run = self.runner()

        def reserve(port):
            self.assertFalse(out.exists(), "nothing exists before the reservation")
            self.assertEqual(self.connected, [])
            return FakeReservation(port, log)

        def observed_run(*args, **kwargs):
            self.assertEqual(log, [("reserved", 14720)], "held, not released, while the runs fly")
            return run(*args, **kwargs)
        summary, status = sweep.sweep(data, identity, data["seeds"][:3], out, max_minutes=110, port=14720,
                                      say=lambda text: None, run=observed_run, reserve=reserve)
        self.assertEqual((status, len(summary["runs"])), (0, 3))
        self.assertEqual(log, [("reserved", 14720), ("released", None)], "one reservation for the whole batch")
        self.assertEqual(self.connected, [14720] * 3)

    def test_a_taken_port_starts_nothing(self):
        """B1: a second entrant loses the reservation: no folder, no socket, no SITL."""
        data, identity = suite_and_id()

        def reserve(port):
            raise RunFailure("connection_failed", "UDP port 14720 is reserved by another sweep or test")
        with self.assertRaises(RunFailure):
            sweep.sweep(data, identity, data["seeds"][:3], self.tmp / "loser", max_minutes=110, port=14720,
                        run=lambda *a, **k: self.fail("no run may start"), reserve=reserve)
        self.assertFalse((self.tmp / "loser").exists())

    def test_two_sweeps_on_two_ports_never_share_a_sitl_instance(self):
        """B2, round 2, with the real reservation: every sweep starts SITL instance 0, so a second sweep on
        another MAVLink port would share RC input (UDP 5501). It stops before its folder and any start."""
        from lab import endpoint
        data, identity = suite_and_id()
        clean = {k: v for k, v in os.environ.items() if k not in ("SITL_LOCK_FILE", "SITL_ENDPOINT_LOCK_FILE")}
        with mock.patch.dict(os.environ, dict(clean, XDG_RUNTIME_DIR=str(self.tmp / "runtime")), clear=True):
            with endpoint.Reservation(14741):  # the first sweep, on another port; no socket is opened here
                with self.assertRaisesRegex(RunFailure, "SITL instance 0 already runs"):
                    sweep.sweep(data, identity, data["seeds"][:2], self.tmp / "second", max_minutes=110, port=14742,
                                say=lambda text: None, run=lambda *a, **k: self.fail("no run may start"))
            self.assertFalse((self.tmp / "second").exists())
            fake_run = self.runner()  # the fake start checks the fake reservation's environment
            summary, status = sweep.sweep(
                data, identity, data["seeds"][:2], self.tmp / "second", max_minutes=110, port=14742,
                say=lambda text: None, run=lambda *a, **k: fake_run(*a, **dict(k, reservation=FakeReservation())))
        self.assertEqual((status, len(summary["runs"])), (0, 2), "after the first sweep ended, the second one runs")

    def test_a_simulator_that_outlived_its_sweep_keeps_the_instance(self):
        """B2, round 3, with the real reservation: the first sweep ended after a teardown that it could not
        confirm, and released its locks. Its simulator is still alive and holds the "live" lock of the
        instance, as every launcher does. A second sweep on another port stops before its folder."""
        from lab import endpoint
        data, identity = suite_and_id()
        clean = {k: v for k, v in os.environ.items() if k not in ("SITL_LOCK_FILE", "SITL_ENDPOINT_LOCK_FILE")}
        with mock.patch.dict(os.environ, dict(clean, XDG_RUNTIME_DIR=str(self.tmp / "runtime")), clear=True):
            endpoint.Reservation(14741).release()  # the first sweep has gone: port and instance locks are free
            live = endpoint.instance_live_lock_path(0)
            leftover = subprocess.Popen(["sh", "-c", 'exec 8>>"$0"; flock -n 8 || exit 1; echo held; exec sleep 30',
                                         str(live)], stdout=subprocess.PIPE, text=True)  # stands in for its arducopter
            self.addCleanup(leftover.wait)
            self.addCleanup(leftover.terminate)
            self.assertEqual(leftover.stdout.readline().strip(), "held")
            with self.assertRaisesRegex(RunFailure, "still alive on this network"):
                sweep.sweep(data, identity, data["seeds"][:2], self.tmp / "second", max_minutes=110, port=14742,
                            say=lambda text: None, run=lambda *a, **k: self.fail("no run may start"))
            self.assertFalse((self.tmp / "second").exists())
            leftover.terminate()
            leftover.wait()
            fake_run = self.runner()
            summary, status = sweep.sweep(
                data, identity, data["seeds"][:2], self.tmp / "second", max_minutes=110, port=14742,
                say=lambda text: None, run=lambda *a, **k: fake_run(*a, **dict(k, reservation=FakeReservation())))
        self.assertEqual((status, len(summary["runs"])), (0, 2), "the instance is free once that process is gone")

    def test_the_record_keeps_a_late_fault_request_out_of_the_injected_runs(self):
        """B3, round 2: the record of a run whose fault requests came after the touchdown says so, and the
        measured in-flight time of a real injection is its own field."""
        def action(phase, sent, confirmed):
            return {"t_sim_s": sent, "param": "SIM_GPS1_ENABLE", "value": 0.0 if phase == "on" else 1.0, "phase": phase,
                    "confirmed": True, "confirmed_t_sim_s": confirmed}
        FakeFlight.result = observation(fault_actions=[action("on", 83.0, 83.0), action("off", 85.2, 85.3)])
        record = self.run_one(seed=5200)  # touchdown at 80.0, disarm at 83.0
        self.assertEqual(states(record["fault_exposure"]),
                         {"assigned": "gps_loss", "injected": "after_flight", "cleared": "confirmed", "complete": False})
        self.assertEqual(record["fault_exposure"]["duration"]["status"], "unknown")
        self.assertNotIn("fault_in_flight_s", record, "format 3 has no duration outside fault_exposure.duration")

    def test_the_record_measures_a_fault_only_from_the_vehicle_log(self):
        """B3 through the record: seed 5201 has a GPS loss. Its assigned duration comes from the suite."""
        def action(phase, sent, confirmed):
            return {"t_sim_s": sent, "param": "SIM_GPS1_ENABLE", "value": 0.0 if phase == "on" else 1.0, "phase": phase,
                    "confirmed": confirmed is not None, "confirmed_t_sim_s": confirmed}
        fault = sweep.conditions(suite()[0], 5201)["fault"]
        self.assertEqual(fault["kind"], "gps_loss")
        assigned, off = fault["duration_s"], 62.0 + fault["duration_s"]
        self.assertLess(off, 79.0, "the made-up flight lands at 80.0 s, after the switch-off")
        FakeFlight.result = observation(fault_actions=[action("on", 62.0, 62.1), action("off", off, off + 0.05)])
        replies_only = self.run_one(seed=5201)["fault_exposure"]  # both replies came, and the fake SITL left no log
        self.assertEqual((replies_only["injected"], replies_only["cleared"], replies_only["evidence"],
                          replies_only["complete"]), ("confirmed", "confirmed", "replies", False))
        self.assertEqual((replies_only["duration"]["status"], replies_only["duration"]["seconds"]), ("bound", None))
        # Replies prove only: between zero and the time from the switch-on request (62.0 s) to the touchdown (80.0 s).
        self.assertEqual((replies_only["duration"]["basis"], replies_only["duration"]["at_least_s"]), ("telemetry", 0.0))
        self.assertAlmostEqual(replies_only["duration"]["at_most_s"], 18.0, places=5)
        self.vehicle_log = {"params": [(24.5, "SIM_GPS1_ENABLE", 1.0), (62.02, "SIM_GPS1_ENABLE", 0.0),
                                       (off + 0.02, "SIM_GPS1_ENABLE", 1.0)]}
        self.out = self.tmp / "logged"
        record = self.run_one(seed=5201)
        exposure = record["fault_exposure"]
        self.assertEqual((exposure["evidence"], exposure["duration"]["status"], exposure["complete"]),
                         ("vehicle_log", "measured", True))
        self.assertAlmostEqual(exposure["duration"]["seconds"], assigned, places=5)
        self.assertAlmostEqual(exposure["on_s"], 62.02)
        self.assertEqual(exposure["duration"]["assigned_s"], assigned)
        self.assertEqual((record["vehicle_log"]["file"], record["vehicle_log"]["error"]), ("sitl/logs/00000001.BIN", None))
        self.assertEqual(len(record["vehicle_log"]["sha256"]), 64)
        # The switch-off is missing from the log and its reply is lost: a bound, never a measured value.
        self.vehicle_log = {"params": [(62.02, "SIM_GPS1_ENABLE", 0.0)]}
        FakeFlight.result = observation(fault_actions=[action("on", 62.0, 62.1), action("off", off, None)])
        self.out = self.tmp / "lost"
        duration = self.run_one(seed=5201)["fault_exposure"]["duration"]
        self.assertEqual((duration["status"], duration["seconds"]), ("bound", None))
        self.assertAlmostEqual(duration["at_least_s"], assigned - 0.02, places=5)
        self.assertAlmostEqual(duration["at_most_s"], 17.98, places=5)  # to the touchdown at 80.0 s

    def test_a_busy_port_stops_the_run_and_the_whole_batch(self):
        """B1: traffic on the port ends the batch. Later seeds do not probe the port again."""
        data, identity = suite_and_id()

        class Busy(FakeMav):
            def recv_match(self, blocking=False):
                return object()
        run = self.runner(mav=Busy)
        lines = []
        summary, status = sweep.sweep(data, identity, data["seeds"][:4], self.tmp / "busy", max_minutes=110, port=14720,
                                      say=lines.append, run=run, reserve=FakeReservation)
        self.assertEqual(status, 1)
        self.assertEqual(self.connected, [14720], "one probe, not one for each seed")
        self.assertEqual(self.started, [], "SITL must not start")
        self.assertEqual(summary["counts"]["infrastructure"], 1)
        self.assertEqual(summary["not_run_seeds"], data["seeds"][1:4])
        self.assertIn("in use", summary["stopped_early"])
        record = self.only_record(self.tmp / "busy", summary)
        self.assertTrue(record["port_busy"])
        self.assertIn("another SITL already sends", record["outcome"]["detail"])

    def test_an_unconfirmed_cleanup_stops_the_sweep(self):
        """B7: the supervisor returns 5 after a completed observation. No other simulator may start."""
        data, identity = suite_and_id()
        self.exit_code = 5
        summary, status = sweep.sweep(data, identity, data["seeds"][:3], self.tmp / "cleanup", max_minutes=110,
                                      say=lambda text: None, run=self.runner(), reserve=FakeReservation)
        self.assertEqual((status, len(self.started)), (1, 1))
        self.assertEqual(summary["not_run_seeds"], data["seeds"][1:3])
        self.assertEqual(summary["stopped_early"], "SITL cleanup could not be confirmed")
        record = self.only_record(self.tmp / "cleanup", summary)
        self.assertIn("exit status 5", record["cleanup_error"])
        self.assertEqual(record["teardown"], {"supervisor_exit": 5})
        self.assertEqual(record["outcome"]["class"], "infrastructure", "a landing with a doubtful teardown is not a result")
        self.assertFalse(record["schema1_success"])

    def test_a_killed_supervisor_is_an_unconfirmed_cleanup_and_stops_the_sweep(self):
        """A supervisor that a signal killed (a negative exit status) could not stop its simulator. The landing
        that the run observed before is no result, and no other simulator may start."""
        data, identity = suite_and_id()
        for code in (-9, -15):
            self.exit_code = code
            self.started.clear()
            out = self.tmp / f"killed{code}"
            summary, status = sweep.sweep(data, identity, data["seeds"][:3], out, max_minutes=110,
                                          say=lambda text: None, run=self.runner(), reserve=FakeReservation)
            self.assertEqual((status, len(self.started)), (1, 1), code)
            self.assertEqual(summary["not_run_seeds"], data["seeds"][1:3])
            self.assertEqual(summary["stopped_early"], "SITL cleanup could not be confirmed")
            self.assertEqual((summary["counts"]["landed_on_pad"], summary["counts"]["infrastructure"]), (0, 1))
            record = self.only_record(out, summary)
            self.assertIn(f"exit status {code}", record["cleanup_error"])
            self.assertIn("leftover arducopter", record["cleanup_error"])
            self.assertEqual((record["outcome"]["class"], record["schema1_success"]), ("infrastructure", False))
            self.assertEqual(record["teardown"], {"supervisor_exit": code})

    def test_a_supervisor_that_is_killed_during_the_run_is_an_unconfirmed_cleanup(self):
        """The flight already stopped with an error, and the leftover simulator still has to stop the batch."""
        for seed, code in ((5207, -9), (5206, -15)):
            self.exit_code = code
            record = self.run_one(seed=seed, process=FakeProcess(code=code))
            self.assertEqual(record["outcome"]["class"], "infrastructure")
            self.assertIn(f"exit status {code}", record["cleanup_error"] or "")

    def test_two_sweeps_of_one_suite_never_share_a_run_id(self):
        """Each sweep makes one attempt token. The plan holds it, and every run ID of the sweep ends with it."""
        data, identity = suite_and_id()
        found = []
        for name in ("first", "second"):
            out = self.tmp / name
            summary, status = sweep.sweep(data, identity, data["seeds"][:2], out, max_minutes=110,
                                          say=lambda text: None, run=self.runner(), reserve=FakeReservation)
            self.assertEqual(status, 0)
            attempt = json.loads((out / "sweep-plan.json").read_text())["attempt"]
            self.assertRegex(attempt, r"\A[0-9a-f]{8}\Z")
            ids = [run["run_id"] for run in summary["runs"]]
            self.assertEqual(ids, [f"dev-sweep-v1-baseline-s{seed}-a{attempt}" for seed in (5200, 5201)])
            for run_id in ids:  # the folder, the record and the schema-1 files name the same run
                for file in ("sweep-run.json", "manifest.json", "result.json"):
                    self.assertEqual(json.loads((out / run_id / file).read_text())["run_id"], run_id)
            found += ids
        self.assertEqual(len(set(found)), 4, found)

    def test_the_summary_holds_the_digest_of_every_record_file(self):
        data, identity = suite_and_id()
        out = self.tmp / "digests"
        summary, _ = sweep.sweep(data, identity, data["seeds"][:3], out, max_minutes=110, say=lambda text: None,
                                 run=self.runner(), reserve=FakeReservation)
        self.assertIs(json.loads((out / "sweep-plan.json").read_text())["record_digests"], True)
        self.assertEqual(len(summary["runs"]), 3)
        for run in summary["runs"]:
            data_on_disk = (out / run["run_id"] / "sweep-run.json").read_bytes()
            self.assertEqual(run["record_sha256"], hashlib.sha256(data_on_disk).hexdigest())

    def test_power_loss_seen_at_teardown_stops_the_sweep(self):
        """B7: exit status 4 (AC lost) or 3 (power refused) at teardown is an infrastructure cause."""
        data, identity = suite_and_id()
        for code, name in ((4, "ac_lost"), (3, "ac_unavailable")):
            self.exit_code = code
            self.started.clear()
            summary, status = sweep.sweep(data, identity, data["seeds"][:3], self.tmp / f"power-{code}", max_minutes=110,
                                          say=lambda text: None, run=self.runner(), reserve=FakeReservation)
            self.assertEqual((status, len(self.started)), (1, 1))
            self.assertEqual(summary["counts"]["infrastructure"], 1)
            self.assertEqual(summary["stopped_early"], "wall power was refused or lost")
            record = self.only_record(self.tmp / f"power-{code}", summary)
            self.assertIn(name, record["outcome"]["detail"])
            self.assertIsNone(record["cleanup_error"])

    def test_missing_startup_telemetry_is_an_infrastructure_failure(self):
        """S6: a position message alone does not end the start limit."""
        data, identity = suite_and_id()
        data = copy.deepcopy(data)
        data["limits"]["start_wall_s"] = 0.001
        FakeFlight.telemetry_ready = False
        real_run = FakeFlight.run

        def slow(flight):
            flight.sim_t = 12.0  # a GLOBAL_POSITION_INT arrived, truth did not
            time.sleep(0.01)
            return real_run(flight)
        with mock.patch.object(FakeFlight, "run", slow):
            record = self.runner()(data, identity, 5207, self.out)
        self.assertEqual(record["outcome"]["class"], "infrastructure")
        self.assertIn("required telemetry", record["outcome"]["detail"])

    def test_loaded_scripts_without_a_takeover_are_a_baseline_run(self):
        """B5: an inert or broken script flies the AUTO mission. That is never a Lua controller result."""
        source, snapshot = self.scripts()
        FakeFlight.result = observation(events=[event("lua_error", "Lua: /scripts/mine.lua:1: syntax error", t=3.0,
                                                      phase="before_arming")])
        record = self.run_one(scripts=snapshot, port=14720)
        self.assertEqual(record["run_id"], "dev-sweep-v1-scripts-s5207")
        self.assertEqual(record["arm"], "scripts")
        controller = record["controller"]
        self.assertEqual(controller["kind"], "baseline")
        self.assertIn("not a controller result", controller["label"])
        takeover = controller["takeover"]
        self.assertEqual((takeover["observed"], takeover["t_sim_s"], takeover["rule"], takeover["evidence"]),
                         (False, None, sweep_flight.TAKEOVER_RULE, None))
        self.assertIn("no script took control", takeover["detail"])
        self.assertEqual(controller["lua_errors"], ["Lua: /scripts/mine.lua:1: syntax error"])
        self.assertEqual([f["name"] for f in controller["scripts_supplied"]], ["mine.lua"])
        self.assertEqual(record["boot_params"]["SCR_USER1"], 20)
        self.assertEqual(self.started[-1][1:], (snapshot, 14720))
        # Without a takeover the baseline rules apply: leaving AUTO is a failsafe.
        FakeFlight.result = observation(modes=[[None, 0], [20.0, 3], [70.0, 9]])
        self.assertEqual(self.run_one(seed=5206, scripts=snapshot)["outcome"]["class"], "failsafe")

    def test_guided_with_supplied_scripts_is_not_a_lua_run_without_requester_evidence(self):
        """B5, round 3: GUIDED while armed and airborne plus any supplied script gave `controller.kind`
        "lua". Nothing showed who asked for GUIDED. Now such a run is "unattributed": when the vehicle
        left no log, and when its log names a ground station as the requester."""
        _, snapshot = self.scripts()
        FakeFlight.result = observation(takeover={"t_sim_s": 61.0, "mode": 4}, modes=[[None, 0], [20.0, 3], [61.0, 4]])
        for name, log in (("no-log", None),
                          ("gcs", {"modes": [(24.5, AUTO, GCS_COMMAND), (60.9, GUIDED, GCS_COMMAND)]})):
            self.vehicle_log, self.out = log, self.tmp / name
            record = self.run_one(scripts=snapshot)
            controller = record["controller"]
            self.assertEqual(controller["kind"], "unattributed", name)
            self.assertNotIn("Lua controller", controller["label"])
            self.assertIn("Not a controller result", controller["label"])
            self.assertEqual((controller["takeover"]["observed"], controller["takeover"]["evidence"],
                              controller["takeover"]["guided_seen_s"]), (False, None, 61.0))
            self.assertEqual(record["outcome"]["class"], "landed_on_pad")
        self.assertIn("reason GCS_COMMAND", controller["takeover"]["detail"])
        data, identity = suite_and_id()
        summary, _ = sweep.sweep(data, identity, data["seeds"][:2], self.tmp / "counted", max_minutes=110, lua=self.tmp / "my-scripts",
                                 say=lambda text: None, run=self.runner(), reserve=FakeReservation)
        self.assertEqual((summary["runs_with_lua_takeover"], summary["runs_unattributed"]), (0, 2))
        self.assertEqual([run["controller"] for run in summary["runs"]], ["unattributed", "unattributed"])
        self.assertIn("took control in 0 of 2 runs; 2 are unattributed", summary["label"])

    def test_a_scripting_mode_request_in_the_vehicle_log_makes_it_a_lua_controller_run(self):
        """B5: the label follows the vehicle's own record of who requested the mode, not the --lua option
        and not the mode alone."""
        _, snapshot = self.scripts()
        FakeFlight.result = observation(takeover={"t_sim_s": 61.0, "mode": 4}, modes=[[None, 0], [20.0, 3], [61.0, 4]])
        self.vehicle_log = {"modes": [(24.5, AUTO, GCS_COMMAND), (60.9, GUIDED, SCRIPTING), (75.0, LAND, SCRIPTING)]}
        record = self.run_one(scripts=snapshot)
        self.assertEqual(record["controller"]["kind"], "lua")
        self.assertIn("took control", record["controller"]["label"])
        takeover = record["controller"]["takeover"]
        self.assertEqual((takeover["observed"], takeover["t_sim_s"]), (True, 60.9))
        self.assertEqual((takeover["evidence"]["reason"], takeover["evidence"]["reason_name"], takeover["evidence"]["mode"]),
                         (32, "SCRIPTING", GUIDED))
        self.assertEqual(record["vehicle_log"]["modes"], [[24.5, AUTO, GCS_COMMAND], [60.9, GUIDED, SCRIPTING],
                                                          [75.0, LAND, SCRIPTING]])
        self.assertEqual(record["outcome"]["class"], "landed_on_pad", "a mode change by the controller is no failsafe")
        # The same log without supplied scripts can never be a Lua run.
        self.assertEqual(self.run_one(seed=5206)["controller"]["kind"], "baseline")
        # A failsafe LAND in a run with scripts: the autopilot changed the mode. Baseline rules, class failsafe.
        self.vehicle_log = {"modes": [(24.5, AUTO, GCS_COMMAND), (70.0, LAND, EKF_FAILSAFE)]}
        FakeFlight.result = observation(modes=[[None, 0], [20.0, 3], [70.0, 9]])
        record = self.run_one(seed=5205, scripts=snapshot)
        self.assertEqual((record["controller"]["kind"], record["outcome"]["class"]), ("baseline", "failsafe"))

    def test_scripts_are_staged_once_and_the_copies_are_what_flies(self):
        """B5: one snapshot for the sweep, hashed after the copy, read-only, with no link to the originals."""
        source, snapshot = self.scripts("-- version one\n")
        staged = Path(snapshot["path"])
        self.assertFalse(staged.is_symlink())
        self.assertFalse((staged / "mine.lua").is_symlink())
        self.assertEqual(snapshot["files"], sweep.hash_tree(staged))
        self.assertEqual((staged / "mine.lua").stat().st_mode & 0o222, 0, "the copy is read-only")
        (source / "mine.lua").write_text("-- version two, edited while the sweep runs\n")
        (source / "later.lua").write_text("-- added later\n")
        self.assertEqual((staged / "mine.lua").read_text(), "-- version one\n")
        self.assertEqual(snapshot["files"], sweep.hash_tree(staged), "edits to the originals do not reach the sweep")
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaises(ValueError):  # no script: refuse, never fall back to the baseline silently
                sweep.stage_lua(empty, self.tmp / "none")
        # A snapshot that changes during a run stops the sweep: the label would no longer be true.
        (staged / "mine.lua").chmod(0o644)
        (staged / "mine.lua").write_text("-- changed during the run\n")
        record = self.run_one(scripts=snapshot)
        self.assertIn("staged Lua scripts changed", record["cleanup_error"])
        self.assertEqual(record["outcome"]["class"], "infrastructure")

    def test_the_sweep_stages_scripts_and_writes_the_plan_before_the_first_flight(self):
        """B4 and B5: sweep-plan.json names the selected seeds and the excluded seeds of the registered suite."""
        data, identity = suite_and_id()
        source, _ = self.scripts()
        out = self.tmp / "planned"
        run = self.runner()

        def checked(suite_data, suite_id_, seed, folder, **kwargs):
            plan = json.loads((out / "sweep-plan.json").read_text())  # on disk before any flight
            self.assertEqual(plan["selection"]["seeds"], [5200, 5201])
            self.assertEqual(kwargs["scripts"]["path"], str(out / "lua-snapshot"))
            return run(suite_data, suite_id_, seed, folder, **kwargs)
        summary, status = sweep.sweep(data, identity, data["seeds"][:2], out, max_minutes=110, lua=source,
                                      say=lambda text: None, run=checked, reserve=FakeReservation, how="--limit 2")
        plan = json.loads((out / "sweep-plan.json").read_text())
        self.assertEqual(plan["format"], "pll-sweep-plan")
        self.assertEqual(plan["suite"], identity)
        self.assertEqual(plan["selection"]["kind"], "subset")
        self.assertEqual(plan["selection"]["how"], "--limit 2")
        self.assertEqual(plan["selection"]["excluded_seeds"], data["seeds"][2:], "the 98 seeds left out are on record")
        self.assertEqual(plan["arm"], "scripts")
        self.assertEqual(plan["scripts_supplied"], sweep.hash_tree(out / "lua-snapshot"))
        self.assertEqual(summary["suite"]["seeds_in_suite"], 100)
        self.assertEqual(summary["suite"]["seeds_planned"], 2)
        self.assertEqual(summary["selection"], {"kind": "subset", "how": "--limit 2", "excluded_seeds": 98})
        self.assertEqual((summary["arm"], summary["runs_with_lua_takeover"]), ("scripts", 0))
        self.assertIn("took control in 0 of 2 runs", summary["label"])
        full, _ = sweep.sweep(data, identity, data["seeds"], self.tmp / "full-plan", max_minutes=0, say=lambda text: None,
                              run=run, reserve=FakeReservation)
        self.assertEqual(json.loads((self.tmp / "full-plan" / "sweep-plan.json").read_text())["selection"]["kind"], "full")
        self.assertEqual(len(full["not_run_seeds"]), 100)

    def test_a_setup_failure_still_leaves_the_summary(self):
        """S9: a missing binary at the third seed. The first two results and the missing seeds stay on record."""
        data, identity = suite_and_id()
        run, calls = self.runner(), []

        def failing(suite_data, suite_id_, seed, folder, **kwargs):
            calls.append(seed)
            if len(calls) == 3:
                raise FileNotFoundError("build/sitl/bin/arducopter")
            return run(suite_data, suite_id_, seed, folder, **kwargs)
        lines = []
        summary, status = sweep.sweep(data, identity, data["seeds"][:5], self.tmp / "setup", max_minutes=110,
                                      say=lines.append, run=failing, reserve=FakeReservation)
        self.assertEqual((status, len(summary["runs"])), (1, 2))
        self.assertEqual(summary["not_run_seeds"], data["seeds"][2:5])
        self.assertIn("FileNotFoundError", summary["stopped_early"])
        self.assertEqual(json.loads((self.tmp / "setup" / "sweep-summary.json").read_text()), summary)

    def test_the_sweep_counts_every_seed_and_keeps_its_time_budget(self):
        data, identity = suite_and_id()
        run = self.runner()
        ticks = iter(range(0, 100000, 100))  # each clock reading is 100 s later
        lines = []
        summary, status = sweep.sweep(data, identity, data["seeds"][:5], self.tmp / "budget", max_minutes=12,
                                      say=lines.append, run=run, clock=lambda: next(ticks), reserve=FakeReservation)
        self.assertEqual(status, 1)
        self.assertEqual(len(summary["runs"]) + len(summary["not_run_seeds"]), 5)
        self.assertTrue(summary["not_run_seeds"])
        self.assertIn("budget", summary["stopped_early"])
        self.assertEqual(summary["arm"], "baseline")
        self.assertEqual(json.loads((self.tmp / "budget" / "sweep-summary.json").read_text()), summary)
        summary, status = sweep.sweep(data, identity, data["seeds"][:3], self.tmp / "full", max_minutes=110,
                                      say=lines.append, run=run, reserve=FakeReservation)
        self.assertEqual((status, summary["counts"]["landed_on_pad"], summary["on_pad_rate"]), (0, 3, 1.0))
        self.assertIsNone(summary["stopped_early"])
        with self.assertRaises(FileExistsError):  # an earlier sweep folder is never reused
            sweep.sweep(data, identity, data["seeds"][:1], self.tmp / "full", max_minutes=110, run=run,
                        reserve=FakeReservation)

    def test_the_command_refuses_unknown_seeds_and_empty_lua_folders(self):
        # Every case here stops in the argument check. None of them may reach a port, a folder or a SITL start:
        # the empty folder is a temporary one, never lua/landing (the owner can have a script there).
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        for arguments in (["--seed", "1"], ["--limit", "0"], ["--lua", empty.name], ["--port", "80"],
                          ["--max-minutes", "nan"], ["--max-minutes", "inf"], ["--max-minutes", "0"]):
            done = subprocess.run([sys.executable, "-m", "lab.sweep", *arguments, "--out", str(self.out / "never")],
                                  cwd=ROOT, capture_output=True, text=True,
                                  env=dict(os.environ, SITL_SRC_DIR=empty.name,  # no SITL build to start
                                           XDG_RUNTIME_DIR=empty.name))
            self.assertEqual(done.returncode, 2, arguments)
            self.assertFalse((self.out / "never").exists())
            self.assertNotIn("Traceback", done.stderr)
        done = subprocess.run([sys.executable, "-m", "lab.sweep", "--limit", "1", "--out", empty.name], cwd=ROOT,
                              capture_output=True, text=True, env=dict(os.environ, SITL_SRC_DIR=empty.name,
                                                                       XDG_RUNTIME_DIR=empty.name))
        self.assertEqual(done.returncode, 2)
        self.assertIn("never writes into an earlier one", done.stderr)
        self.assertEqual(os.listdir(empty.name), [], "no lock file: the argument check comes before the reservation")


class SourceTests(unittest.TestCase):
    def test_the_sweep_code_starts_sitl_only_through_the_supervisor(self):
        text = (ROOT / "lab" / "sweep.py").read_text()
        self.assertIn('"-m", "lab.supervise", "--", str(REPO / "scripts" / "sitl-up")', text)
        self.assertNotIn("arducopter\"]", text)
        self.assertNotIn("pkill", text + (ROOT / "lab" / "sweep_flight.py").read_text())
        self.assertNotIn("killall", text)

    def test_the_sweep_opens_its_receiver_only_through_the_exclusive_helper(self):
        """B1: no reusable `udpin` socket in the sweep code."""
        for name in ("sweep.py", "sweep_flight.py"):
            text = (ROOT / "lab" / name).read_text()
            self.assertNotIn("udpin", text, name)
            self.assertNotIn("open_link", text, name)
            self.assertNotIn("mavlink_connection", text, name)
        self.assertIn("open_exclusive", (ROOT / "lab" / "sweep_flight.py").read_text())

    def test_the_flight_code_sends_no_position_or_velocity_setpoints(self):
        """The platform flies ArduPilot's own mission. Setpoint control is the owner's work."""
        text = (ROOT / "lab" / "sweep_flight.py").read_text().lower()
        for name in ("set_position_target", "set_attitude_target", "landing_target", "rc_channels_override"):
            self.assertNotIn(name, text)
        self.assertTrue(math.isclose(sweep_flight.M_PER_DEG, 111319.49))

    def test_the_flight_code_never_requests_guided(self):
        """B5: the takeover evidence is sound only while the driver itself never selects GUIDED."""
        text = (ROOT / "lab" / "sweep_flight.py").read_text()
        self.assertEqual(text.count("self.command(CMD_SET_MODE"), 1)
        self.assertIn("self.command(CMD_SET_MODE, 1, AUTO)", text)


if __name__ == "__main__":
    unittest.main()
