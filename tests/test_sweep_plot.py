"""Tests for the sweep plotter (lab/sweep_plot.py).

All data here is SYNTHETIC FIXTURE DATA made by synthetic_record(). It is marked "synthetic": true,
and the plotter then prints that on every output. No number here is a flight result.
"""
import csv
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))  # tests import their support modules by name
from lab import sweep, sweep_plot
from lab.sweep import CLASSES, FAULT_KINDS
from dataflash_support import AUTO, GCS_COMMAND, GUIDED, LAND, SCRIPTING, write_log

ROOT = Path(__file__).resolve().parents[1]
HAS_MATPLOTLIB = importlib.util.find_spec("matplotlib") is not None
SUITE = {"name": "synthetic-fixture", "version": 0, "sha256": "0" * 64, "plan_sha256": "4" * 64}
SCRIPTS = [{"name": "synthetic.lua", "sha256": "1" * 64}]
TIMELINE = {"armed_s": 40.0, "airborne_s": 44.0, "descent_s": 60.0, "touchdown_s": 80.0, "disarmed_s": 83.0,
            "end_s": 84.0}


def synthetic_record(index, east, north, cls="landed_on_pad", fault="none", injected="confirmed", scripts=None,
                     took=False, version=3):
    """One made-up sweep-run record (format 3, or the format 2 shape). `east` is None for a run without a
    touchdown. `took` is False, True (a Lua run) or "unattributed"."""
    touchdown = None if east is None else {
        "t_sim_s": 80.0, "east_err_m": east, "north_err_m": north, "radial_err_m": math.hypot(east, north),
        "speed_mps": 0.5}
    exposure = ({"assigned": "none", "injected": "none", "cleared": "none", "complete": True} if fault == "none" else
                {"assigned": fault, "injected": injected, "cleared": injected, "complete": injected == "confirmed"})
    if version == 3:
        measured = fault != "none" and injected == "confirmed"
        exposure.update(evidence="none" if fault == "none" else "vehicle_log", on_s=60.0 if measured else None,
                        off_s=62.0 if measured else None, duration={
            "status": "none" if fault == "none" else "measured" if measured else "unknown",
            "basis": "vehicle_log" if measured else None,
            "seconds": 2.0 if measured else None, "at_least_s": None, "at_most_s": None,
            "assigned_s": None if fault == "none" else 2.0})
    kind = took if isinstance(took, str) else "lua" if took else "baseline"
    record = {"format": "pll-sweep-run", "format_version": version, "synthetic": True,
              "run_id": f"SYNTHETIC-{index:03d}", "seed": index, "suite": dict(SUITE),
              "arm": "scripts" if scripts else "baseline",
              "controller": {"kind": kind, "label": "synthetic fixture", "scripts_supplied": scripts},
              "evidence": "synthetic fixture",
              "conditions": {"wind": {"speed_mps": 1.0, "direction_deg": 90.0, "turbulence_mps": 0.1},
                             "fault": {"kind": fault}},
              "pad": {"north_m": 20, "east_m": 10, "radius_m": 0.25},
              "outcome": {"class": cls, "detail": "synthetic"}, "fault_exposure": exposure, "touchdown": touchdown}
    if version == 3:
        # What a format 3 record holds beside its labels: the timeline, the identity of the vehicle log and
        # its MODE records, and for a Lua run the takeover evidence. The plotter checks a label against them.
        modes = [[24.5, AUTO, GCS_COMMAND]] + ([[61.0, GUIDED, SCRIPTING]] if kind == "lua" else [])
        record.update(timeline_sim_s=dict(TIMELINE),
                      vehicle_log={"file": "sitl/logs/00000001.BIN", "sha256": "5" * 64, "modes": modes, "error": None})
        if kind == "lua":
            record["controller"]["takeover"] = {
                "observed": True, "t_sim_s": 61.0, "guided_seen_s": 61.2, "detail": "synthetic fixture",
                "evidence": {"source": "vehicle log, MODE record", "reason": SCRIPTING, "reason_name": "SCRIPTING",
                             "mode": GUIDED, "t_log_s": 61.0, "records": 1}}
    return record


def format_2_record(index, scripts=None, guided_s=None, fault="none", actions=(), **fields):
    """A made-up record as the earlier sweep code (format 2) wrote it: GUIDED seen in flight made it a
    "lua" record, and two replies made the fault duration "complete"."""
    record = synthetic_record(index, 0.1, 0.0, fault=fault, scripts=scripts, took=guided_s is not None, version=2, **fields)
    record.update(timeline_sim_s=dict(TIMELINE), fault_actions=list(actions))
    if fault != "none":
        record["conditions"]["fault"]["duration_s"] = 3.0
    if scripts:
        record["controller"]["takeover"] = {"observed": guided_s is not None, "t_sim_s": guided_s, "rule": "GUIDED"}
    return record


def write_sweep(folder, records, not_run=(), plan=True, summary=True, digests=False):
    """Write made-up records with the plan and the summary that a sweep leaves. `digests` adds what newer
    sweeps write: the SHA-256 of each record file in the summary, and the promise of it in the plan."""
    folder = Path(folder)
    for record in records:
        path = folder / record["run_id"]
        path.mkdir(parents=True)
        (path / "sweep-run.json").write_text(json.dumps(record))
    seeds = [r["seed"] for r in records] + list(not_run)
    if plan:
        (folder / "sweep-plan.json").write_text(json.dumps(
            {"format": "pll-sweep-plan", "format_version": 1, "synthetic": True, "suite": dict(SUITE, seeds_in_suite=len(seeds)),
             "arm": records[0].get("arm", "baseline"), "scripts_supplied": records[0]["controller"].get("scripts_supplied"),
             "selection": {"kind": "full", "how": "synthetic", "seeds": seeds, "excluded_seeds": []}}))
    if summary:
        (folder / "sweep-summary.json").write_text(json.dumps(
            {"format": "pll-sweep-summary", "format_version": 2, "synthetic": True, "suite": dict(SUITE),
             "not_run_seeds": list(not_run),
             "counts": {cls: sum(1 for r in records if r["outcome"]["class"] == cls) for cls in CLASSES},
             "runs": [{"run_id": r["run_id"], "seed": r["seed"], "class": r["outcome"]["class"],
                       "radial_err_m": (r["touchdown"] or {}).get("radial_err_m")} for r in records]}))
    if digests:
        for name in ("sweep-plan.json", "sweep-summary.json"):
            data = json.loads((folder / name).read_text())
            if name == "sweep-plan.json":
                data["record_digests"] = True
            for run in data.get("runs", ()):
                file = folder / run["run_id"] / "sweep-run.json"
                run["record_sha256"] = hashlib.sha256(file.read_bytes()).hexdigest()
            (folder / name).write_text(json.dumps(data))
    return records


def synthetic_sweep(folder):
    """Ten made-up runs: 5 on the pad, 3 off the pad, 1 crash, 1 timeout without a touchdown."""
    radii = [0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.40, 1.00, 2.00]
    records = []
    for index, radius in enumerate(radii):
        cls = "crash" if radius == 2.00 else "landed_on_pad" if radius <= 0.25 else "landed_off_pad"
        angle = math.radians(40 * index)
        records.append(synthetic_record(index, round(radius * math.cos(angle), 4), round(radius * math.sin(angle), 4),
                                        cls, FAULT_KINDS[index % 4]))
    records.append(synthetic_record(9, None, None, "timeout", "gps_loss"))
    return write_sweep(folder, records)


class StatisticsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.folder = self.tmp / "sweep"
        self.records = synthetic_sweep(self.folder)

    def stats(self, folder=None, **options):
        return sweep_plot.statistics(*sweep_plot.load_sweep(folder or self.folder, **options))

    def tables(self, folder, **options):
        out = Path(folder) / "plots"
        out.mkdir(exist_ok=True)
        records, context = sweep_plot.load_sweep(folder, **options)
        sweep_plot.write_tables(records, sweep_plot.statistics(records, context), out)
        with (out / "runs.csv").open() as stream:
            return (out / "summary.md").read_text(), list(csv.DictReader(stream))

    def test_percentile_is_linear_between_sorted_values(self):
        self.assertEqual(sweep_plot.percentile([3, 1, 2], 50), 2)
        self.assertAlmostEqual(sweep_plot.percentile([1, 2, 3, 4], 50), 2.5)
        self.assertAlmostEqual(sweep_plot.percentile([0, 10], 95), 9.5)
        self.assertEqual(sweep_plot.percentile([7], 95), 7)
        self.assertIsNone(sweep_plot.percentile([], 50))

    def test_cep_counts_and_rates(self):
        stats = self.stats()
        self.assertEqual((stats["runs"], stats["flown"], stats["touchdowns"]), (10, 10, 9))
        self.assertEqual((stats["planned"], stats["missing"]), (10, 0))
        self.assertAlmostEqual(stats["cep50_m"], 0.25, places=3)   # the middle of nine radii
        self.assertAlmostEqual(stats["cep95_m"], 1.6, places=3)    # between 1.0 and 2.0
        self.assertAlmostEqual(stats["max_radial_m"], 2.0, places=3)
        self.assertEqual(stats["totals"]["landed_on_pad"], 5)
        self.assertEqual(stats["totals"]["landed_off_pad"], 3)
        self.assertEqual((stats["totals"]["crash"], stats["totals"]["timeout"]), (1, 1))
        self.assertEqual(sum(stats["totals"].values()), 10)
        self.assertEqual(stats["counts"]["timeout"]["gps_loss"], 1)
        self.assertAlmostEqual(stats["on_pad_rate"], 0.5)
        low, high = stats["on_pad_wilson95"]
        self.assertTrue(0.2 < low < 0.5 < high < 0.8)
        self.assertTrue(stats["synthetic"])

    def test_a_record_that_would_corrupt_the_statistics_is_refused(self):
        """One NaN in a sorted list moves the percentiles without any error, so the plotter must not accept it."""
        path = self.folder / self.records[3]["run_id"] / "sweep-run.json"
        cases = [("east_err_m", bad) for bad in (math.nan, math.inf, None, "0.1", 10 ** 400)]
        cases += [(key, bad) for key in ("t_sim_s", "speed_mps", "estimate_radial_err_m") for bad in (math.nan, 10 ** 400)]
        for key, bad in cases + [("t_sim_s", "missing"), ("speed_mps", -0.5)]:
            record = json.loads(json.dumps(self.records[3]))
            record["touchdown"][key] = bad
            if bad == "missing":
                del record["touchdown"][key]
            path.write_text(json.dumps(record))
            with self.assertRaisesRegex(ValueError, "not a finite number|speed .* is negative", msg=f"{key} {str(bad)[:9]}"):
                self.stats()
        path.write_text("[]")  # valid JSON of another shape
        with self.assertRaisesRegex(ValueError, "not a pll-sweep-run"):
            self.stats()

    def test_an_unknown_touchdown_speed_is_read_but_never_as_a_landing(self):
        """The sweep writes a null speed when the simulator truth had no usable one (class infrastructure, or crash
        by another contact). One such run must not stop the plot of the whole sweep."""
        for cls in ("infrastructure", "crash", "landed_on_pad", "timeout"):
            record = synthetic_record(0, 0.0, 0.1, cls=cls)
            record["touchdown"]["speed_mps"] = None
            folder = self.tmp / f"null-speed-{cls}"
            write_sweep(folder, [record, synthetic_record(1, 0.0, 0.1)])
            if cls in ("infrastructure", "crash"):
                _, rows = self.tables(folder)
                self.assertEqual([row["touchdown_speed_mps"] for row in rows if row["class"] == cls], [""])
            else:
                with self.assertRaisesRegex(ValueError, "not a finite number"):
                    self.stats(folder)

    def test_a_landing_needs_a_touchdown(self):
        """An on-pad count without a touchdown point would raise the rate and leave the CEP unchanged."""
        for index, cls in ((2, "landed_on_pad"), (5, "landed_off_pad")):
            self.assertEqual(self.records[index]["outcome"]["class"], cls)
            for number, touchdown in enumerate(({}, None)):
                records = json.loads(json.dumps(self.records))
                records[index]["touchdown"] = touchdown
                folder = self.tmp / f"{cls}-{number}"
                write_sweep(folder, records)  # the summary agrees with the record
                with self.assertRaisesRegex(ValueError, "no touchdown|not a finite number", msg=f"{cls} {touchdown}"):
                    self.stats(folder)
        records = json.loads(json.dumps(self.records))
        records[2]["outcome"]["class"] = "no_touchdown"
        write_sweep(self.tmp / "contradiction", records)
        with self.assertRaisesRegex(ValueError, "the class is no_touchdown, but the record has a touchdown"):
            self.stats(self.tmp / "contradiction")

    def test_a_moved_touchdown_never_changes_the_cep_beside_an_unchanged_class(self):
        """0.15 m becomes 1.5 m: the on-pad count stays the same, so only the geometry can show it."""
        def moved(name, north, radial, summary):
            records = json.loads(json.dumps(self.records))
            records[2]["touchdown"].update(east_err_m=0.0, north_err_m=north, radial_err_m=radial)
            folder = self.tmp / name
            write_sweep(folder, records)
            if not summary:  # the summary of the real sweep
                (folder / "sweep-summary.json").write_bytes((self.folder / "sweep-summary.json").read_bytes())
            return folder
        for folder, why in ((moved("stale-radial", 1.5, 0.15, True), "is not the distance of the touchdown coordinates"),
                            (moved("wrong-side", 1.5, 1.5, True), "has the class landed_on_pad, but its touchdown is 1.5 m"),
                            (moved("same-side", 0.24, 0.24, False), "seed 2 disagree in \\['radial_err_m'\\]")):
            with self.assertRaisesRegex(ValueError, why):
                self.stats(folder)
        # Without its radial errors the summary could not show that. No format of the summary leaves them out.
        for index in (2, 8):  # a landing, and a crash that also counts in the CEP
            bare = self.copy_of_the_sweep(f"bare-{index}")
            self.edit(bare, "sweep-summary.json", lambda summary: summary["runs"][index].pop("radial_err_m"))
            with self.assertRaisesRegex(ValueError, f"no radial touchdown error \\(radial_err_m\\) for seed {index}"):
                self.stats(bare)
        # Exactly on the pad radius is on the pad, as in the classifier.
        self.assertEqual(self.stats(moved("edge", 0.25, 0.25, True))["totals"]["landed_on_pad"], 5)

    def test_format_1_touchdowns_are_rounded_to_a_millimetre(self):
        """The first sweeps rounded each coordinate and the radial error on its own. They stay readable."""
        record = synthetic_record(0, 0.123, 0.045, version=2)
        record["touchdown"]["radial_err_m"] = 0.131
        with self.assertRaisesRegex(ValueError, "not the distance"):
            sweep_plot._check_touchdown("format 2", record)
        sweep_plot._check_touchdown("format 1", dict(record, format_version=1))

    def test_infrastructure_failures_are_listed_but_not_in_the_rate(self):
        folder = self.tmp / "infra"
        write_sweep(folder, self.records + [synthetic_record(10, None, None, "infrastructure")])
        stats = self.stats(folder)
        self.assertEqual((stats["runs"], stats["flown"]), (11, 10))
        self.assertAlmostEqual(stats["on_pad_rate"], 0.5)

    def test_tables_list_every_run_and_say_that_the_data_is_synthetic(self):
        summary, rows = self.tables(self.folder)
        self.assertIn("SYNTHETIC FIXTURE DATA", summary)
        self.assertIn("| CEP50 (m) | 0.250 |", summary)
        self.assertIn("| crash | 1 |", summary)
        self.assertIn("not the owner's controller", summary)
        self.assertEqual([row["run_id"] for row in rows], [r["run_id"] for r in self.records])
        self.assertEqual(rows[-1]["radial_err_m"], "")  # the timeout run has no touchdown
        self.assertEqual({row["class"] for row in rows} - set(CLASSES), set())

    def test_the_csv_carries_its_own_provenance(self):
        """S7: a row that leaves this folder still says what it is."""
        summary, rows = self.tables(self.folder)
        for row in rows:
            self.assertEqual((row["synthetic"], row["evidence"], row["controller"]), ("yes", "synthetic fixture", "baseline"))
            self.assertEqual((row["suite"], row["suite_sha256"]), ("synthetic-fixture v0", "0" * 64))
        self.assertEqual((rows[1]["fault_assigned"], rows[1]["fault_injected"]), ("stale_altitude", "confirmed"))
        self.assertIn("Evidence: synthetic fixture.", summary)

    # --- B6: the set of records must be one whole sweep -------------------------------------------
    def refused(self, folder, text, **options):
        with self.assertRaisesRegex(ValueError, text):
            sweep_plot.load_sweep(folder, **options)
        done = subprocess.run([sys.executable, "-m", "lab.sweep_plot", str(folder)], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertFalse((Path(folder) / "plots").exists(), "a refused folder gets no output")

    def test_a_missing_failed_run_is_refused(self):
        """B6: deleting the crash would raise the on-pad rate from 5 of 10 to 5 of 9."""
        shutil.rmtree(self.folder / "SYNTHETIC-008")
        self.refused(self.folder, "missing records.*SYNTHETIC-008")
        # The same with only a plan (the sweep died before its summary): also refused.
        (self.folder / "sweep-summary.json").unlink()
        self.refused(self.folder, "missing records: planned seeds \\[8\\]")

    def test_null_summary_run_is_refused(self):
        path = self.folder / "sweep-summary.json"
        data = json.loads(path.read_text())
        data["runs"] = [None]
        path.write_text(json.dumps(data))
        self.refused(self.folder, "runs must be a list of objects")

    def test_only_integer_seeds_can_match_the_plan(self):
        # JSON false and 0.0 both compare equal to seed 0 in Python.
        for name, keys, value in (("SYNTHETIC-000/sweep-run.json", ("seed",), False),
                                  ("sweep-plan.json", ("selection", "seeds", 0), 0.0),
                                  ("sweep-summary.json", ("runs", 0, "seed"), False)):
            with self.subTest(name=name):
                path = self.folder / name
                original = path.read_text()
                data = target = json.loads(original)
                for key in keys[:-1]:
                    target = target[key]
                target[keys[-1]] = value
                path.write_text(json.dumps(data))
                try:
                    self.refused(self.folder, "invalid seed")
                finally:
                    path.write_text(original)

        folder = self.tmp / "partial"
        write_sweep(folder, self.records[1:], not_run=[0])
        path = folder / "sweep-summary.json"
        data = json.loads(path.read_text())
        data["not_run_seeds"] = [False]
        path.write_text(json.dumps(data))
        self.refused(folder, "invalid seed", allow_partial=True)

    def test_a_duplicate_seed_is_refused(self):
        again = dict(self.records[0], run_id="SYNTHETIC-000-again")
        (self.folder / again["run_id"]).mkdir()
        (self.folder / again["run_id"] / "sweep-run.json").write_text(json.dumps(again))
        self.refused(self.folder, "duplicate records for seeds \\[0\\]")

    def test_a_copied_record_is_refused(self):
        (self.folder / "copy-of-000").mkdir()
        shutil.copy(self.folder / "SYNTHETIC-000" / "sweep-run.json", self.folder / "copy-of-000")
        self.refused(self.folder, "not its folder")

    def test_mixed_suites_scoring_scripts_and_formats_are_refused(self):
        """B6: one headline never counts two suites, two pad sizes, two script sets or two record formats."""
        def changed(index, **fields):
            record = json.loads(json.dumps(self.records[index]))
            for key, value in fields.items():
                record[key] = value
            return record
        cases = {"the suite": changed(3, suite=dict(SUITE, sha256="f" * 64)),
                 "the suite ": changed(3, suite=dict(SUITE, version=1)),
                 "the pad": changed(3, pad={"north_m": 20, "east_m": 10, "radius_m": 0.5}),
                 "the supplied Lua scripts": changed(3, controller={"kind": "baseline", "label": "x", "scripts_supplied": SCRIPTS}),
                 "the record format version": changed(3, format_version=1, controller={"kind": "baseline", "label": "x"}),
                 "the synthetic-fixture marker": changed(3, synthetic=False)}
        for what, record in cases.items():
            folder = self.tmp / f"mixed-{len(what)}-{record['suite']['version']}"
            write_sweep(folder, self.records[:3] + [record] + self.records[4:])
            self.refused(folder, "mixed records: " + what.strip())

    def test_a_record_of_another_attempt_is_refused(self):
        """Two sweeps of one suite fly the same seeds under the same plan digest. Only the attempt token in the run
        ID tells their records apart, and a summary that was changed with the record agrees with it."""
        for name, token, arm in (("own", "aaaaaaaa", "baseline"), ("other", "bbbbbbbb", "baseline"),
                                 ("no-token", None, "baseline"), ("other-arm", "aaaaaaaa", "scripts")):
            for summary in (True, False):
                record = synthetic_record(7, 0.0, 0.1)
                record["run_id"] = sweep.run_name({"suite": SUITE["name"], "version": SUITE["version"]}, arm, 7, token)
                folder = self.tmp / f"attempt-{name}-{summary}"
                write_sweep(folder, [record], summary=summary, digests=summary)
                self.assertEqual(self.stats(folder, allow_partial=not summary)["runs"], 1)  # a plan without a token
                self.edit(folder, "sweep-plan.json", lambda plan: plan.update(attempt="aaaaaaaa"))
                if name == "own":
                    self.assertEqual(self.stats(folder, allow_partial=not summary)["runs"], 1)
                else:
                    self.refused(folder, "does not belong to this sweep", allow_partial=not summary)
        for bad in (None, "", "aaaaaaa", "aaaaaaaaa", "AAAAAAAA", "aaaaaaag", "aaaaaaaa\n", 12345678):
            self.edit(folder, "sweep-plan.json", lambda plan: plan.update(attempt=bad))
            with self.assertRaisesRegex(ValueError, "not 8 hexadecimal characters", msg=repr(bad)):
                self.stats(folder, allow_partial=True)

    def test_records_must_match_the_plan_of_their_sweep(self):
        extra = self.tmp / "extra"
        write_sweep(extra, self.records)
        stray = synthetic_record(77, 0.1, 0.1)
        (extra / stray["run_id"]).mkdir()
        (extra / stray["run_id"] / "sweep-run.json").write_text(json.dumps(stray))
        self.refused(extra, "outside the plan of this sweep: \\[77\\]")
        other = self.tmp / "other-plan"
        write_sweep(other, self.records)
        plan = json.loads((other / "sweep-plan.json").read_text())
        plan["suite"]["sha256"] = "e" * 64
        (other / "sweep-plan.json").write_text(json.dumps(plan))
        self.refused(other, "sweep-plan.json is for another suite")
        bare = self.tmp / "bare"
        write_sweep(bare, self.records, plan=False, summary=False)
        self.refused(bare, "no sweep-plan.json and no sweep-summary.json")

    def edit(self, folder, name, change):
        """Change one JSON file of a made-up sweep in place."""
        path = Path(folder) / name
        data = json.loads(path.read_text())
        change(data)
        path.write_text(json.dumps(data))

    def copy_of_the_sweep(self, name):
        return write_sweep(self.tmp / name, self.records) and self.tmp / name

    def test_a_replaced_record_never_passes_beside_an_unchanged_summary(self):
        """B6, round 2: the same seed and the same run ID with another outcome. The plotter counts the
        outcomes again from the records and refuses a summary that says something else."""
        self.assertEqual(self.stats()["totals"]["landed_on_pad"], 5)  # the untouched sweep is accepted
        replaced = self.copy_of_the_sweep("replaced")
        self.assertEqual(self.records[5]["outcome"]["class"], "landed_off_pad")
        self.edit(replaced, "SYNTHETIC-005/sweep-run.json",
                  lambda record: record["outcome"].update({"class": "landed_on_pad"}))
        self.refused(replaced, "the summary and the record of seed 5 disagree in \\['class'\\]")
        # The summary row was changed too, but the counts were not: the records give other counts.
        self.edit(replaced, "sweep-summary.json", lambda summary: summary["runs"][5].update({"class": "landed_on_pad"}))
        self.refused(replaced, "outcome counts of the summary disagree with the run records")
        # Only the counts of the summary were changed.
        counts = self.copy_of_the_sweep("counts")
        self.edit(counts, "sweep-summary.json", lambda summary: summary["counts"].update(landed_on_pad=6, landed_off_pad=2))
        self.refused(counts, "outcome counts of the summary disagree with the run records")
        # The summary reports another run under the same seed.
        other_id = self.copy_of_the_sweep("other-id")
        self.edit(other_id, "sweep-summary.json", lambda summary: summary["runs"][0].update(run_id="SYNTHETIC-000-rerun"))
        self.refused(other_id, "the summary and the record of seed 0 disagree in \\['run_id'\\]")

    def test_a_touchdown_that_moved_at_the_same_radius_is_refused_by_its_digest(self):
        """(0.10, 0) becomes (0, 0.10): the radial error, the class and the counts stay the same, but the point
        in the dispersion plot moves."""
        records = [synthetic_record(i, 0.10, 0.0) for i in range(3)]

        def move(folder):
            self.edit(folder, "SYNTHETIC-001/sweep-run.json",
                      lambda record: record["touchdown"].update(east_err_m=0.0, north_err_m=0.10))
            return folder
        new = self.tmp / "new"
        write_sweep(new, records, digests=True)
        self.assertEqual(self.stats(new)["runs"], 3)
        self.refused(move(new), "the record of seed 1 .* changed after the sweep")
        # A sweep from before the digests stays readable. Its summary cannot show such a move (docs/sweep.md).
        old = self.tmp / "before-digests"
        write_sweep(old, records)
        self.assertEqual(self.stats(old)["runs"], 3)
        self.assertEqual(self.stats(move(old))["points"][1][:2], (0.0, 0.10))

    def test_any_changed_byte_of_a_record_is_refused_by_its_digest(self):
        folder = self.tmp / "bytes"
        write_sweep(folder, self.records, digests=True)
        path = folder / "SYNTHETIC-004" / "sweep-run.json"
        path.write_bytes(path.read_bytes() + b"\n")  # the same JSON value
        self.refused(folder, "the record of seed 4 .* changed after the sweep")

    def test_missing_record_digests_are_refused(self):
        """A summary with digests for some runs only, and a summary without the digests that the plan promises."""
        for promised in (True, False):
            folder = self.tmp / f"some-{promised}"
            write_sweep(folder, self.records, digests=True)
            self.edit(folder, "sweep-plan.json", lambda plan: plan.update(record_digests=promised))
            self.assertEqual(self.stats(folder)["runs"], 10)
            self.edit(folder, "sweep-summary.json", lambda summary: summary["runs"][6].pop("record_sha256"))
            self.refused(folder, "no record digest \\(record_sha256\\) for \\['SYNTHETIC-006'\\]")
        none = self.tmp / "none"
        write_sweep(none, self.records, digests=True)
        self.edit(none, "sweep-summary.json", lambda summary: [run.pop("record_sha256") for run in summary["runs"]])
        self.refused(none, "the plan of this sweep says that every run has one")

    def test_a_record_for_a_seed_that_was_not_run_is_refused(self):
        """B6, round 2: a seed is a reported run or a seed that was not run, never both."""
        folder = self.tmp / "not-run"
        write_sweep(folder, self.records[:9], not_run=[9])
        self.assertEqual(self.stats(folder)["missing"], 1)
        (folder / "SYNTHETIC-009").mkdir()
        (folder / "SYNTHETIC-009" / "sweep-run.json").write_text(json.dumps(self.records[9]))
        self.refused(folder, "seeds \\[9\\] are listed as not run")
        both = self.copy_of_the_sweep("both")
        self.edit(both, "sweep-summary.json", lambda summary: summary.update(not_run_seeds=[9]))
        self.refused(both, "seeds \\[9\\] are listed as not run")

    def test_records_must_have_the_arm_and_the_script_hashes_of_the_plan(self):
        """B6, round 2: the plan was written before the first flight. A record of another arm, of other
        script bytes or of another seed-to-condition mapping is not a record of this sweep."""
        arm = self.copy_of_the_sweep("arm")
        self.edit(arm, "sweep-plan.json", lambda plan: plan.update(arm="scripts", scripts_supplied=SCRIPTS))
        self.refused(arm, "does not belong to the plan of this sweep: \\['arm', 'scripts_supplied'\\]")
        hashes = self.tmp / "hashes"
        write_sweep(hashes, [synthetic_record(i, 0.1, 0.0, scripts=SCRIPTS) for i in range(3)])
        sweep_plot.load_sweep(hashes)
        self.edit(hashes, "sweep-plan.json",
                  lambda plan: plan.update(scripts_supplied=[{"name": "synthetic.lua", "sha256": "2" * 64}]))
        self.refused(hashes, "does not belong to the plan of this sweep: \\['scripts_supplied'\\]")
        digest = self.copy_of_the_sweep("digest")
        self.edit(digest, "sweep-plan.json", lambda plan: plan["suite"].update(plan_sha256="3" * 64))
        self.refused(digest, "does not belong to the plan of this sweep: \\['plan_sha256'\\]")

    def test_not_run_seeds_must_be_planned_seeds_once(self):
        """B6, round 3: a one-seed plan plotted as complete with `not_run_seeds` [99, 99]. The not-run list
        gets the same checks as the records: every seed is in the plan, and none is there twice."""
        def one_seed(name, not_run, version):
            folder = self.tmp / f"{name}-{version}"
            write_sweep(folder, [synthetic_record(0, 0.1, 0.0, version=version)])
            self.edit(folder, "sweep-summary.json", lambda summary: summary.update(not_run_seeds=not_run))
            return folder
        for version in (2, 3):
            self.assertEqual(self.stats(one_seed("fine", [], version))["planned"], 1)
            self.refused(one_seed("twice", [99, 99], version), "seeds \\[99\\] are listed as not run more than once")
            self.refused(one_seed("unplanned", [99], version),
                         "seeds \\[99\\] are listed as not run, but the plan of this sweep never held")
        # A planned seed that is listed twice is refused too, and so is a plan that repeats a seed.
        twice = self.tmp / "planned-twice"
        write_sweep(twice, self.records[:3], not_run=[7])
        self.assertEqual(self.stats(twice)["missing"], 1)
        self.edit(twice, "sweep-summary.json", lambda summary: summary.update(not_run_seeds=[7, 7]))
        self.refused(twice, "seeds \\[7\\] are listed as not run more than once")
        plan = self.copy_of_the_sweep("plan-twice")
        self.edit(plan, "sweep-plan.json", lambda p: p["selection"]["seeds"].append(3))
        self.refused(plan, "seeds \\[3\\] are planned or listed more than once")

    def test_format_2_and_3_records_need_the_plan_and_its_digest(self):
        """B6, round 3: two folders passed. One had a summary and no plan. In the other the plan digest was
        absent from the plan and from every record, and two absent digests compared as equal."""
        for version in (2, 3):
            records = [synthetic_record(i, 0.1, 0.0, version=version) for i in range(3)]
            whole = self.tmp / f"whole-{version}"
            write_sweep(whole, records)
            self.assertEqual(self.stats(whole)["runs"], 3)
            no_plan = self.tmp / f"no-plan-{version}"
            write_sweep(no_plan, records, plan=False)
            self.refused(no_plan, f"format {version} records but no sweep-plan.json")
            no_digest = self.tmp / f"no-digest-{version}"
            bare = json.loads(json.dumps(records))
            for record in bare:
                del record["suite"]["plan_sha256"]
            write_sweep(no_digest, bare)
            self.edit(no_digest, "sweep-plan.json", lambda plan: plan["suite"].pop("plan_sha256"))
            self.refused(no_digest, "sweep-plan.json has no plan digest")
            records_only = self.tmp / f"records-only-{version}"
            write_sweep(records_only, bare)
            self.edit(records_only, "sweep-plan.json", lambda plan: plan["suite"].update(plan_sha256="4" * 64))
            self.refused(records_only, "record SYNTHETIC-000 has no plan digest")
            empty = self.tmp / f"empty-digest-{version}"
            blank = json.loads(json.dumps(records))
            for record in blank:
                record["suite"]["plan_sha256"] = None
            write_sweep(empty, blank)
            self.edit(empty, "sweep-plan.json", lambda plan: plan["suite"].update(plan_sha256=None))
            self.refused(empty, "sweep-plan.json has no plan digest")

    def test_a_partial_dataset_is_labelled(self):
        """B6: seeds that the sweep itself listed as not run are shown as missing, never hidden."""
        folder = self.tmp / "partial"
        write_sweep(folder, self.records, not_run=[10, 11])
        stats = self.stats(folder)
        self.assertEqual((stats["runs"], stats["planned"], stats["missing"]), (10, 12, 2))
        summary, _ = self.tables(folder)
        self.assertIn("PARTIAL: 10 of 12 planned runs have a record", summary)
        self.assertIn("| Runs planned by the sweep | 12 |", summary)
        # A sweep that died before its summary: refused by default, labelled with --partial.
        dead = self.tmp / "dead"
        write_sweep(dead, self.records[:4], plan=False, summary=False)
        (dead / "sweep-plan.json").write_text((self.folder / "sweep-plan.json").read_text())
        with self.assertRaisesRegex(ValueError, "use --partial"):
            sweep_plot.load_sweep(dead)
        stats = self.stats(dead, allow_partial=True)
        self.assertEqual((stats["runs"], stats["planned"], stats["missing"]), (4, 10, 6))
        self.assertIn("PARTIAL: 4 of 10", sweep_plot.headline(stats)[1])
        self.assertNotIn("PARTIAL", sweep_plot.headline(self.stats())[1])

    def test_a_sweep_without_a_summary_is_unfinished_also_with_every_record(self):
        """The sweep died after its last run and before its summary. Nothing is missing in the folder, so only
        the absent summary shows it."""
        self.assertEqual({row["sweep_complete"] for row in self.tables(self.folder)[1]}, {"yes"})
        dead = self.tmp / "no-summary"
        write_sweep(dead, self.records, summary=False)
        self.refused(dead, "no sweep-summary.json: the sweep did not finish.*use --partial")
        stats = self.stats(dead, allow_partial=True)
        self.assertEqual((stats["runs"], stats["planned"], stats["missing"], stats["incomplete"]), (10, 10, 0, True))
        title, sub = sweep_plot.headline(stats)  # both pictures print these two
        self.assertIn("UNFINISHED SWEEP", title)
        self.assertIn("PARTIAL: 10 of 10 planned runs have a record", sub)
        summary, rows = self.tables(dead, allow_partial=True)
        self.assertIn("UNFINISHED SWEEP", summary)
        self.assertIn("PARTIAL: 10 of 10", summary)
        self.assertEqual({row["sweep_complete"] for row in rows}, {"no"})
        self.assertEqual(list(rows[0])[-1], "sweep_complete")
        # Seeds that a finished sweep listed as not run: partial, not unfinished.
        short = self.tmp / "not-run-rows"
        write_sweep(short, self.records, not_run=[10])
        self.assertNotIn("UNFINISHED", sweep_plot.headline(self.stats(short))[0])
        self.assertEqual({row["sweep_complete"] for row in self.tables(short)[1]}, {"no"})
        # A context without the flag (an older caller) is a finished sweep.
        records, context = sweep_plot.load_sweep(self.folder)
        del context["incomplete"]
        self.assertFalse(sweep_plot.statistics(records, context)["incomplete"])

    def test_a_development_subset_is_labelled(self):
        """B4: five seeds of a 100-seed suite never read as the suite result."""
        folder = self.tmp / "subset"
        write_sweep(folder, self.records)
        plan = json.loads((folder / "sweep-plan.json").read_text())
        plan["suite"]["seeds_in_suite"] = 100
        (folder / "sweep-plan.json").write_text(json.dumps(plan))
        self.assertIn("development subset: 10 of the 100 seeds", sweep_plot.headline(self.stats(folder))[1])

    # --- B3: only a confirmed injection is reported as a fault -------------------------------------
    def test_only_a_confirmed_injection_counts_as_a_fault(self):
        records = [synthetic_record(0, 0.1, 0.0, fault="gps_loss"),
                   synthetic_record(1, 0.1, 0.0, fault="gps_loss", injected="unconfirmed"),  # the reply never came
                   synthetic_record(2, 0.1, 0.0, fault="gps_loss", injected="not_sent"),     # it disarmed first
                   synthetic_record(3, 9.0, 0.0, "failsafe", fault="gps_loss"),
                   synthetic_record(4, 0.1, 0.0)]
        records[3]["fault_exposure"].update(cleared="not_sent", complete=False, on_s=78.6, off_s=None)  # it landed during the fault
        records[3]["fault_exposure"]["duration"].update(status="until_flight_end", seconds=1.4)
        folder = self.tmp / "exposure"
        write_sweep(folder, records)
        stats = self.stats(folder)
        self.assertEqual(stats["counts"]["landed_on_pad"], {"none": 1, "stale_altitude": 0, "gps_glitch": 0, "gps_loss": 1,
                                                            "unconfirmed": 2})
        self.assertEqual(stats["counts"]["failsafe"]["gps_loss"], 1)
        self.assertEqual(stats["exposure"]["gps_loss"], {"assigned": 4, "confirmed": 2, "measured": 1, "until_flight_end": 1,
                                                         "bound": 0, "complete": 1})
        self.assertEqual(stats["fault_basis"], "fault confirmed injected")
        self.assertEqual([sweep_plot.fault_shown(r) for r in sweep_plot.load_runs(folder)],
                         ["gps_loss", "unconfirmed", "unconfirmed", "gps_loss", "none"])
        summary, rows = self.tables(folder)
        self.assertIn("| GPS loss | 4 | 2 | 1 | 1 | 0 | 1 |", summary)
        self.assertIn("assigned, not confirmed injected", summary)
        self.assertNotIn("Whole duration confirmed", summary)
        self.assertEqual([row["fault_injected"] for row in rows], ["confirmed", "unconfirmed", "not_sent", "confirmed", "none"])
        self.assertEqual([row["fault_whole_duration"] for row in rows], ["True", "False", "False", "False", "True"])
        self.assertEqual([row["fault_duration_status"] for row in rows],
                         ["measured", "unknown", "unknown", "until_flight_end", "none"])
        self.assertEqual([row["fault_duration_s"] for row in rows], ["2.0", "", "", "1.4", ""])

    def test_a_format_2_fault_duration_is_never_called_whole_from_replies(self):
        """B3, round 3: a format 2 record says `complete` when both replies came, also when they came late.
        The plotter no longer repeats that. It reads the vehicle log of the run; without one the duration
        is a bound. The review's case: a 3 s fault, switch-on sent at 60.0 s and confirmed at 62.9 s,
        switch-off sent at 63.0 s and confirmed at 63.1 s."""
        def action(phase, sent, confirmed):
            return {"t_sim_s": sent, "param": "SIM_GPS1_ENABLE", "value": 0.0 if phase == "on" else 1.0, "phase": phase,
                    "confirmed": confirmed is not None, "confirmed_t_sim_s": confirmed}
        late = [action("on", 60.0, 62.9), action("off", 63.0, 63.1)]
        lost = [action("on", 60.0, 62.9), action("off", 63.0, None)]  # the switch-off reply never came
        records = [format_2_record(0, fault="gps_loss", actions=late), format_2_record(1, fault="gps_loss", actions=late),
                   format_2_record(2, fault="gps_loss", actions=late), format_2_record(3, fault="gps_loss", actions=lost)]
        self.assertTrue(all(r["fault_exposure"]["complete"] for r in records[:3]), "what the earlier code recorded")
        records[3]["fault_exposure"].update(cleared="unconfirmed", complete=False)
        folder = self.tmp / "delayed"
        write_sweep(folder, records)
        write_log(folder / "SYNTHETIC-001", params=[(62.85, "SIM_GPS1_ENABLE", 0.0), (63.05, "SIM_GPS1_ENABLE", 1.0)])
        write_log(folder / "SYNTHETIC-002", params=[(60.02, "SIM_GPS1_ENABLE", 0.0), (63.04, "SIM_GPS1_ENABLE", 1.0)])
        write_log(folder / "SYNTHETIC-003", params=[(62.85, "SIM_GPS1_ENABLE", 0.0)])
        stats = self.stats(folder)
        self.assertEqual(stats["exposure"]["gps_loss"], {"assigned": 4, "confirmed": 4, "measured": 2, "until_flight_end": 0,
                                                         "bound": 2, "complete": 1})
        summary, rows = self.tables(folder)
        self.assertNotIn("Whole duration confirmed", summary)
        self.assertIn("| GPS loss | 4 | 4 | 2 | 0 | 2 | 1 |", summary)
        self.assertEqual([row["fault_whole_duration"] for row in rows], ["False", "False", "True", "False"])
        self.assertEqual([row["fault_duration_status"] for row in rows], ["bound", "measured", "measured", "bound"])
        self.assertEqual([row["fault_evidence"] for row in rows], ["replies", "vehicle_log", "vehicle_log", "replies"])
        self.assertEqual(rows[0]["fault_duration_s"], "", "replies never give a measured duration")
        self.assertAlmostEqual(float(rows[0]["fault_duration_at_least_s"]), 0.0)   # replies prove no more than this
        self.assertAlmostEqual(float(rows[0]["fault_duration_at_most_s"]), 20.0)   # request at 60.0 s, touchdown at 80.0 s
        self.assertAlmostEqual(float(rows[1]["fault_duration_s"]), 0.2)   # the log: the fault lasted 0.2 s of 3 s
        self.assertAlmostEqual(float(rows[2]["fault_duration_s"]), 3.02)
        self.assertEqual(rows[3]["fault_duration_s"], "", "a missing switch-off is never a measured duration")
        self.assertAlmostEqual(float(rows[3]["fault_duration_at_least_s"]), 0.15)
        self.assertAlmostEqual(float(rows[3]["fault_duration_at_most_s"]), 17.15)  # to the touchdown at 80.0 s
        self.assertEqual(rows[3]["fault_duration_assigned_s"], "3.0")

    def test_without_the_vehicle_log_no_fault_is_measured_or_whole(self):
        """B3, round 1 review: with the vehicle log withheld, 44 of the 67 saved faults were still shown as
        measured and whole, because a request and its reply can carry one and the same time. Without the
        log every confirmed fault is a bound, also one that was still on at the touchdown."""
        def action(phase, at):
            return {"t_sim_s": at, "param": "SIM_GPS1_ENABLE", "value": 0.0 if phase == "on" else 1.0, "phase": phase,
                    "confirmed": True, "confirmed_t_sim_s": at}
        same_time = [action("on", 60.0), action("off", 63.0)]   # each reply has the time of its request
        landed = [action("on", 78.0)]                           # still on at the touchdown at 80.0 s
        records = [format_2_record(0, fault="gps_loss", actions=same_time), format_2_record(1, fault="gps_loss", actions=landed),
                   format_2_record(2, fault="gps_loss", actions=same_time)]
        folder = self.tmp / "withheld"
        write_sweep(folder, records)
        write_log(folder / "SYNTHETIC-002", params=[(60.01, "SIM_GPS1_ENABLE", 0.0), (63.02, "SIM_GPS1_ENABLE", 1.0)])
        stats = self.stats(folder)
        self.assertEqual(stats["exposure"]["gps_loss"], {"assigned": 3, "confirmed": 3, "measured": 1, "until_flight_end": 0,
                                                         "bound": 2, "complete": 1})
        summary, rows = self.tables(folder)
        self.assertIn("| GPS loss | 3 | 3 | 1 | 0 | 2 | 1 |", summary)
        self.assertIn("never a measured or whole duration", summary)
        self.assertEqual([row["fault_duration_status"] for row in rows], ["bound", "bound", "measured"])
        self.assertEqual([row["fault_whole_duration"] for row in rows], ["False", "False", "True"])
        self.assertEqual([row["fault_duration_s"] for row in rows[:2]], ["", ""])
        self.assertEqual([row["fault_evidence"] for row in rows], ["replies", "replies", "vehicle_log"])

    def test_a_format_3_duration_claim_needs_the_vehicle_log_in_the_record(self):
        """B3: a format 3 record that claims a measured, whole duration from replies, or without naming its
        vehicle log, is not repeated. The plotter shows the bound that its request times prove."""
        def action(phase, at):
            return {"t_sim_s": at, "param": "SIM_GPS1_ENABLE", "value": 0.0 if phase == "on" else 1.0, "phase": phase,
                    "confirmed": True, "confirmed_t_sim_s": at}
        records = [synthetic_record(index, 0.1, 0.0, fault="gps_loss") for index in range(3)]
        for record in records:
            record["conditions"]["fault"]["duration_s"] = 3.0
            record["fault_actions"] = [action("on", 60.0), action("off", 63.0)]
            record["fault_exposure"].update(on_s=60.0, off_s=63.0)
            record["fault_exposure"]["duration"].update(seconds=3.0, assigned_s=3.0)
        # What the earlier code wrote for a run whose log could not be read: measured and whole, from replies.
        records[0]["fault_exposure"].update(evidence="replies")
        del records[0]["fault_exposure"]["duration"]["basis"]
        records[1]["vehicle_log"].update(file=None, sha256=None, modes=None, error="no vehicle log in sitl/logs")
        folder = self.tmp / "claims"
        write_sweep(folder, records)
        stats = self.stats(folder)
        self.assertEqual(stats["exposure"]["gps_loss"], {"assigned": 3, "confirmed": 3, "measured": 1, "until_flight_end": 0,
                                                         "bound": 2, "complete": 1})
        self.assertEqual(stats["duration_refused"], ["SYNTHETIC-000", "SYNTHETIC-001"])
        summary, rows = self.tables(folder)
        self.assertIn("**The fault duration of 2 records was refused.**", summary)
        self.assertEqual([row["fault_duration_status"] for row in rows], ["bound", "bound", "measured"])
        self.assertEqual([row["fault_whole_duration"] for row in rows], ["False", "False", "True"])

    def test_a_format_3_duration_comes_from_the_vehicle_log_of_the_run_when_it_is_there(self):
        """B3, round 2 review: the earlier scorer wrote 20 s to the end of the flight for a fault that the
        log shows on for 1 s (an unrequested clearing). The plotter repeated the 20 s although the log named
        by the record lay beside it. With that log in the run folder, the log decides."""
        on = {"t_sim_s": 59.98, "param": "SIM_GPS1_ENABLE", "value": 0.0, "phase": "on", "confirmed": True,
              "confirmed_t_sim_s": 60.0}
        records = [synthetic_record(index, 0.1, 0.0, fault="gps_loss") for index in range(3)]
        folder = self.tmp / "contradicted"
        params = [(5.0, "SIM_GPS1_ENABLE", 1.0), (60.0, "SIM_GPS1_ENABLE", 0.0), (61.0, "SIM_GPS1_ENABLE", 1.0)]
        digest = hashlib.sha256(write_log(self.tmp / "one-log", params=params).read_bytes()).hexdigest()
        for record in records:
            record["conditions"]["fault"]["duration_s"] = 1.0
            record["fault_actions"] = [on]
            record["vehicle_log"]["sha256"] = digest
        # What the earlier code saved: the switch-on in the log, no requested switch-off, so "to the touchdown".
        for record in records[:2]:
            record["fault_exposure"].update(evidence="vehicle_log", on_s=60.0, off_s=None, complete=False, cleared="not_sent")
            record["fault_exposure"]["duration"] = {"status": "until_flight_end", "seconds": 20.0, "at_least_s": None,
                                                    "at_most_s": None, "assigned_s": 1.0}
        records[1]["vehicle_log"]["sha256"] = "5" * 64   # this record names another log than the one in its folder
        # What the current code saves for this log.
        records[2]["fault_exposure"].update(on_s=60.0, off_s=61.0, complete=True, cleared="not_sent")
        records[2]["fault_exposure"]["duration"].update(seconds=1.0, assigned_s=1.0)
        write_sweep(folder, records)
        for record in records:
            write_log(folder / record["run_id"], params=params)   # the same bytes in every run folder
        summary, rows = self.tables(folder)
        self.assertEqual([row["fault_duration_s"] for row in rows], ["1.0", "", "1.0"])
        self.assertEqual([row["fault_duration_status"] for row in rows], ["measured", "bound", "measured"])
        self.assertEqual([row["fault_whole_duration"] for row in rows], ["True", "False", "True"])
        stats = self.stats(folder)
        self.assertEqual(stats["duration_replaced"], ["SYNTHETIC-000"])
        self.assertEqual(stats["duration_refused"], [])
        self.assertEqual(stats["log_mismatch"], [["SYNTHETIC-001", "5" * 64, digest]])
        self.assertIn("**The fault duration of 1 records was replaced.**", summary)
        self.assertIn("| GPS loss | 3 | 3 | 2 | 0 | 1 | 2 |", summary)

    # --- round 3 review -----------------------------------------------------------------------------
    GPS_ON = {"t_sim_s": 59.98, "param": "SIM_GPS1_ENABLE", "value": 0.0, "phase": "on", "confirmed": True,
              "confirmed_t_sim_s": 60.0}
    CLEARED_AFTER_1_S = [(5.0, "SIM_GPS1_ENABLE", 1.0), (60.0, "SIM_GPS1_ENABLE", 0.0), (61.0, "SIM_GPS1_ENABLE", 1.0)]

    def gps_loss_records(self, count, saved, **fields):
        """Format 3 records with a GPS loss assigned for 1 s. `saved` is "measured" (1 s, from 60 s to 61 s,
        whole) or "to_end" (what the earlier scorer saved: 20 s to the touchdown)."""
        records = [synthetic_record(index, 0.1, 0.0, fault="gps_loss", **fields) for index in range(count)]
        for record in records:
            record["conditions"]["fault"]["duration_s"] = 1.0
            record["fault_actions"] = [dict(self.GPS_ON)]
            if saved == "measured":
                record["fault_exposure"].update(on_s=60.0, off_s=61.0, complete=True, cleared="not_sent")
                record["fault_exposure"]["duration"].update(seconds=1.0, assigned_s=1.0)
            else:
                record["fault_exposure"].update(on_s=60.0, off_s=None, complete=False, cleared="not_sent")
                record["fault_exposure"]["duration"] = {"status": "until_flight_end", "basis": "vehicle_log", "seconds": 20.0,
                                                        "at_least_s": None, "at_most_s": None, "assigned_s": 1.0}
        return records

    def digest_of(self, name, params):
        return hashlib.sha256(write_log(self.tmp / name, params=params).read_bytes()).hexdigest()

    def test_a_takeoff_only_timeline_with_a_matching_fault_log_is_plotted_as_an_open_window(self):
        """Round 3 review, item 1: a timeline with only the takeoff, an assigned fault, saved actions and the
        log that the record names stopped the whole plot with KeyError 'touchdown_s'. Such a run is plotted:
        unattributed, and its logged fault time is a bound, because nothing places it in the flight."""
        records = self.gps_loss_records(2, "measured", scripts=SCRIPTS, took=True)
        digest = self.digest_of("open-log", self.CLEARED_AFTER_1_S)
        for record in records:
            record["vehicle_log"]["sha256"] = digest
        records[1]["timeline_sim_s"] = {"airborne_s": 44.0}
        folder = self.tmp / "open-window"
        write_sweep(folder, records)
        for record in records:
            write_log(folder / record["run_id"], params=self.CLEARED_AFTER_1_S)
        summary, rows = self.tables(folder)   # 33bfe5db: KeyError 'touchdown_s'
        self.assertEqual([row["controller"] for row in rows],
                         ["lua_took_control", "unattributed_mode_change_requester_not_shown"])
        self.assertEqual([row["fault_duration_status"] for row in rows], ["measured", "bound"])
        self.assertEqual([row["fault_duration_s"] for row in rows], ["1.0", ""])
        self.assertEqual((rows[1]["fault_duration_at_least_s"], rows[1]["fault_duration_at_most_s"]), ("0.0", "1.0"))
        self.assertEqual([row["fault_whole_duration"] for row in rows], ["True", "False"])
        stats = self.stats(folder)
        self.assertEqual((stats["takeovers"], stats["unattributed"]), (1, 1))
        self.assertEqual(stats["duration_replaced"], ["SYNTHETIC-001"])
        self.assertIn("| GPS loss | 2 | 2 | 1 | 0 | 1 | 1 |", summary)
        # The command line writes the tables too (it exited 2 before any table).
        out = self.tmp / "open-window-out"
        done = subprocess.run([sys.executable, "-m", "lab.sweep_plot", str(folder), "--out", str(out)],
                              cwd=ROOT, capture_output=True, text=True)
        if HAS_MATPLOTLIB:
            self.assertEqual(done.returncode, 0, done.stderr)
        else:   # without matplotlib the tables are written and the command says the pictures are missing
            self.assertEqual(done.returncode, 1, done.stderr)
            self.assertIn("wrote the tables, but not the pictures", done.stderr)
        self.assertTrue((out / "runs.csv").is_file())

    def test_a_format_3_record_without_its_actions_gets_the_duration_of_its_matching_log(self):
        """Round 3 review, item 2: a record without `fault_actions` kept its saved 20 s although the log that
        it names lay beside it and shows the fault cleared after 1 s. The log alone is scored then. A log
        that does not show the switch-on proves nothing: the saved claim becomes unknown."""
        records = self.gps_loss_records(3, "to_end")
        logs = [self.CLEARED_AFTER_1_S,                                              # on at 60 s, cleared at 61 s
                [(5.0, "SIM_GPS1_ENABLE", 1.0), (60.0, "SIM_GPS1_ENABLE", 0.0)],     # on at 60 s, no end in the log
                [(5.0, "SIM_GPS1_ENABLE", 1.0)]]                                     # the log never shows it on
        for index, (record, params) in enumerate(zip(records, logs)):
            del record["fault_actions"]
            record["vehicle_log"]["sha256"] = self.digest_of(f"no-actions-log-{index}", params)
        folder = self.tmp / "no-actions"
        write_sweep(folder, records)
        for record, params in zip(records, logs):
            write_log(folder / record["run_id"], params=params)
        summary, rows = self.tables(folder)
        self.assertEqual([row["fault_duration_status"] for row in rows], ["measured", "bound", "unknown"])
        self.assertEqual([row["fault_duration_s"] for row in rows], ["1.0", "", ""])    # 33bfe5db: 20.0 three times
        self.assertEqual((rows[1]["fault_duration_at_least_s"], rows[1]["fault_duration_at_most_s"]), ("0.0", "20.0"))
        self.assertEqual([row["fault_whole_duration"] for row in rows], ["True", "False", "False"])
        stats = self.stats(folder)
        self.assertEqual(stats["duration_replaced"], ["SYNTHETIC-000", "SYNTHETIC-001"])
        self.assertEqual(stats["duration_refused"], ["SYNTHETIC-002"])
        self.assertNotIn("20.0", [row["fault_duration_s"] for row in rows])

    # --- round 4 review: the log alone, without the action list ---------------------------------------
    def log_alone_sweep(self, name, records, logs):
        """Write format 3 records without their action lists, each beside the log that it names."""
        for index, (record, params) in enumerate(zip(records, logs)):
            record.pop("fault_actions", None)
            record["vehicle_log"]["sha256"] = self.digest_of(f"{name}-log-{index}", params)
        folder = self.tmp / name
        write_sweep(folder, records)
        for record, params in zip(records, logs):
            write_log(folder / record["run_id"], params=params)
        return folder

    def test_the_log_alone_measures_no_fault_that_was_not_on_in_the_flight(self):
        """Round 4 review, wrong time: without the action list, a GPS loss that was switched on at 10 s and
        cleared at 11 s got 1 s measured and whole, although the vehicle armed at 40 s and took off at 44 s.
        The fault must be switched on inside the flight window. A fault that ended before the takeoff is
        unknown, and one that was switched on before the takeoff and ended in the flight is a bound."""
        logs = [[(5.0, "SIM_GPS1_ENABLE", 1.0), (10.0, "SIM_GPS1_ENABLE", 0.0), (11.0, "SIM_GPS1_ENABLE", 1.0)],
                [(5.0, "SIM_GPS1_ENABLE", 1.0), (43.5, "SIM_GPS1_ENABLE", 0.0), (44.5, "SIM_GPS1_ENABLE", 1.0)],
                self.CLEARED_AFTER_1_S]                                           # on at 60 s, in the flight
        folder = self.log_alone_sweep("wrong-time", self.gps_loss_records(3, "to_end"), logs)
        summary, rows = self.tables(folder)
        # 9a46c34c: measured, 1.0 and True for all three records
        self.assertEqual([row["fault_duration_status"] for row in rows], ["unknown", "bound", "measured"])
        self.assertEqual([row["fault_duration_s"] for row in rows], ["", "", "1.0"])
        self.assertEqual([row["fault_whole_duration"] for row in rows], ["False", "False", "True"])
        self.assertEqual((rows[1]["fault_duration_at_least_s"], rows[1]["fault_duration_at_most_s"]), ("0.0", "0.5"))
        self.assertEqual([row["fault_injected"] for row in rows], ["unconfirmed", "confirmed", "confirmed"])
        stats = self.stats(folder)
        self.assertEqual(stats["duration_refused"], ["SYNTHETIC-000"])
        self.assertEqual([run_id for run_id, _ in stats["log_alone"]], ["SYNTHETIC-000", "SYNTHETIC-001"])
        self.assertIn("- Vehicle log alone in SYNTHETIC-000: the assigned fault was on from 10.000 s to 11.000 s in the "
                      "vehicle log, before the takeoff at 44.000 s, and not in the flight.", summary)
        self.assertIn("- Vehicle log alone in SYNTHETIC-001: the assigned fault was switched on at 43.500 s in the "
                      "vehicle log, before the takeoff at 44.000 s.", summary)
        self.assertIn("| GPS loss | 3 | 2 | 1 | 0 | 1 | 1 |", summary)

    def test_the_log_alone_measures_only_the_assigned_fault_values(self):
        """Round 4 review, wrong fault: without the action list, a 10 m GPS glitch assigned at 45 degrees got
        1 s measured and whole from logged X and Y values of -0.01, both opposite in sign to the assignment.
        The log must show the assigned switch-on values. Another value in the flight is a bound at most, and
        the longitude part cannot be checked without the latitude of the log (SIM_OPOS_LAT)."""
        records = [synthetic_record(index, 0.1, 0.0, fault="gps_glitch") for index in range(4)]
        for record in records:
            record["conditions"]["fault"].update(offset_m=10.0, bearing_deg=45.0, duration_s=1.0)
            record["fault_exposure"].update(on_s=60.0, off_s=61.0, complete=True, cleared="not_sent")
            record["fault_exposure"]["duration"].update(seconds=1.0, assigned_s=1.0)
        latitude = -35.363262
        north, east = sweep_plot.sweep_flight.fault_actions(records[0]["conditions"]["fault"], latitude)[0]
        self.assertTrue(north[1] > 0 and east[1] > 0)   # 45 degrees: north and east, both positive

        def glitch(x, y, start=(5.0, "SIM_OPOS_LAT", latitude)):
            return [start, (5.0, "SIM_GPS1_GLTCH_X", 0.0), (5.0, "SIM_GPS1_GLTCH_Y", 0.0),
                    (60.0, "SIM_GPS1_GLTCH_X", x), (60.0, "SIM_GPS1_GLTCH_Y", y),
                    (61.0, "SIM_GPS1_GLTCH_X", 0.0), (61.0, "SIM_GPS1_GLTCH_Y", 0.0)]
        logs = [glitch(-0.01, -0.01),                                  # the review's case: the wrong direction
                glitch(north[1], -east[1]),                            # one part with the wrong sign
                glitch(north[1], east[1]),                             # the assigned glitch
                glitch(north[1], east[1], start=(5.0, "SIM_WIND_SPD", 1.0))]   # no latitude in the log
        folder = self.log_alone_sweep("wrong-fault", records, logs)
        summary, rows = self.tables(folder)
        # 9a46c34c: measured, 1.0 and True for all four records
        self.assertEqual([row["fault_duration_status"] for row in rows], ["bound", "bound", "measured", "bound"])
        self.assertEqual([row["fault_duration_s"] for row in rows], ["", "", "1.0", ""])
        self.assertEqual([row["fault_whole_duration"] for row in rows], ["False", "False", "True", "False"])
        self.assertEqual([(row["fault_duration_at_least_s"], row["fault_duration_at_most_s"]) for row in rows],
                         [("0.0", "1.0"), ("0.0", "1.0"), ("", ""), ("0.0", "1.0")])
        self.assertEqual([row["fault_injected"] for row in rows], ["unconfirmed", "unconfirmed", "confirmed", "unconfirmed"])
        stats = self.stats(folder)
        self.assertEqual([run_id for run_id, _ in stats["log_alone"]], ["SYNTHETIC-000", "SYNTHETIC-001", "SYNTHETIC-003"])
        self.assertIn("- Vehicle log alone in SYNTHETIC-000: the vehicle log never shows SIM_GPS1_GLTCH_X at its assigned "
                      "switch-on value 6.35205e-05 (it shows -0.01); a parameter of the fault had another value than "
                      "its switch-off value during the flight.", summary)
        self.assertIn("- Vehicle log alone in SYNTHETIC-001: the vehicle log never shows SIM_GPS1_GLTCH_Y at its assigned "
                      "switch-on value", summary)
        self.assertIn("- Vehicle log alone in SYNTHETIC-003: the vehicle log holds no SIM_OPOS_LAT, so the assigned value "
                      "of SIM_GPS1_GLTCH_Y cannot be checked;", summary)
        self.assertIn("| GPS glitch | 4 | 1 | 1 | 0 | 3 | 1 |", summary)

    def test_a_saved_measured_claim_needs_its_two_log_times_when_the_log_is_absent(self):
        """Round 3 review, item 3: with no log in the run folder, a record that says "measured" with `on_s`
        and `off_s` null was shown as measured and whole. A saved measured claim needs both times, in order,
        with a difference that is the saved seconds. Otherwise: a bound from the request times, or unknown."""
        records = self.gps_loss_records(4, "measured")
        records[0]["fault_exposure"].update(on_s=None, off_s=None)      # no times at all, and requests to bound it
        records[1]["fault_exposure"].update(on_s=None, off_s=None)      # no times at all, and no action list
        del records[1]["fault_actions"]
        records[2]["fault_exposure"].update(on_s=60.0, off_s=65.0)      # times that are not the saved 1 s
        folder = self.tmp / "null-times"                                # records[3] is sound; no log in any run folder
        write_sweep(folder, records)
        summary, rows = self.tables(folder)
        self.assertEqual([row["fault_duration_status"] for row in rows], ["bound", "unknown", "bound", "measured"])
        self.assertEqual([row["fault_duration_s"] for row in rows], ["", "", "", "1.0"])   # 33bfe5db: 1.0 four times
        self.assertEqual([row["fault_whole_duration"] for row in rows], ["False", "False", "False", "True"])
        stats = self.stats(folder)
        self.assertEqual(stats["duration_refused"], ["SYNTHETIC-000", "SYNTHETIC-001", "SYNTHETIC-002"])
        self.assertEqual(stats["exposure"]["gps_loss"]["measured"], 1)
        self.assertIn("**The fault duration of 3 records was refused.**", summary)

    def test_a_log_with_another_hash_than_the_record_names_downgrades_the_claim_and_is_named_in_the_summary(self):
        """Round 3 review, item 4: the plotter saw that the log in the run folder has another SHA-256 than the
        record names and still showed the saved duration, with no word about it."""
        records = self.gps_loss_records(3, "measured")
        del records[1]["fault_actions"]
        found = self.digest_of("other-log", self.CLEARED_AFTER_1_S)
        records[2]["vehicle_log"]["sha256"] = found                   # this record names the log in its folder
        folder = self.tmp / "other-hash"
        write_sweep(folder, records)
        for record in records:
            write_log(folder / record["run_id"], params=self.CLEARED_AFTER_1_S)
        summary, rows = self.tables(folder)
        self.assertEqual([row["fault_duration_status"] for row in rows], ["bound", "unknown", "measured"])
        self.assertEqual([row["fault_duration_s"] for row in rows], ["", "", "1.0"])       # 33bfe5db: 1.0 three times
        self.assertEqual([row["fault_whole_duration"] for row in rows], ["False", "False", "True"])
        stats = self.stats(folder)
        self.assertEqual(stats["log_mismatch"], [["SYNTHETIC-000", "5" * 64, found], ["SYNTHETIC-001", "5" * 64, found]])
        self.assertEqual((stats["duration_refused"], stats["duration_replaced"]), ([], []))
        self.assertIn("**The vehicle log of 2 records is not the log that the record names.**", summary)
        self.assertIn(f"- SHA-256 mismatch in SYNTHETIC-000: the record names `{'5' * 64}`, the log in the run folder has "
                      f"`{found}`.", summary)
        self.assertIn("- SHA-256 mismatch in SYNTHETIC-001:", summary)
        self.assertNotIn("SHA-256 mismatch in SYNTHETIC-002", summary)
        # No mismatch, no line: the first fixture sweep has no log at all.
        self.assertNotIn("SHA-256 mismatch", self.tables(self.folder)[0])

    def test_aborts_that_also_logged_a_failsafe_are_counted_in_the_summary(self):
        """Round 1 review: abort ranks before failsafe, so the failsafe row can read 0 while abort runs
        hold a failsafe message. The summary says how many do."""
        records = [synthetic_record(index, 0.1, 0.0, cls="abort") for index in range(4)] + [synthetic_record(4, 0.1, 0.0)]
        seen = ["EKF variance", "EKF Failsafe: changed to LAND Mode", "Radio Failsafe", None]
        for record, text in zip(records, seen):
            record["outcome"]["observed"] = {"crash_text": None, "abort": "PLL-ABORT: synthetic", "failsafe": text,
                                             "disarmed": True, "touchdown": "on_pad"}
        folder = self.tmp / "overlap"
        write_sweep(folder, records)
        stats = self.stats(folder)
        self.assertEqual(stats["totals"]["failsafe"], 0)
        summary = self.tables(folder)[0]
        self.assertIn("2 of 4 aborts also logged an EKF failsafe message; 1 of 4 aborts also logged another failsafe message.",
                      summary)
        self.assertEqual(stats["abort_overlap"], {"aborts": 4, "ekf_failsafe": 2, "other_failsafe": 1})
        self.assertIn("the failsafe row does not count these runs", summary)
        # No overlap, no sentence: the first fixture sweep has no abort.
        self.assertNotIn("also logged", self.tables(self.folder)[0])

    # --- B5: scripts alone are not a controller ----------------------------------------------------
    def test_a_format_3_lua_label_without_its_evidence_is_refused(self):
        """B5, round 1 review: a format 3 record with `controller.kind` "lua" was shown as a Lua run also
        when it held no takeover evidence and no vehicle log, and the title then spoke of MODE evidence.
        The plotter checks the label against the evidence inside the record."""
        records = [synthetic_record(index, 0.1, 0.0, scripts=SCRIPTS, took=True) for index in range(5)]
        del records[1]["controller"]["takeover"]                      # no takeover evidence
        del records[1]["vehicle_log"]                                 # and no vehicle log
        records[2]["vehicle_log"].update(sha256=None, modes=None)     # the log could not be read
        records[3]["vehicle_log"]["modes"] = [[24.5, AUTO, GCS_COMMAND], [81.0, GUIDED, SCRIPTING]]  # after the touchdown
        records[4]["timeline_sim_s"].update(disarmed_s=50.0)          # the request at 61.0 s came after a disarm
        folder = self.tmp / "claimed"
        write_sweep(folder, records)
        stats = self.stats(folder)
        self.assertEqual((stats["takeovers"], stats["unattributed"]), (1, 4))
        self.assertEqual(stats["lua_refused"], ["SYNTHETIC-001", "SYNTHETIC-002", "SYNTHETIC-003", "SYNTHETIC-004"])
        title = sweep_plot.headline(stats)[0]
        self.assertNotIn("in every run", title)
        self.assertIn("MIXED: a Lua script took control in 1 of 5 runs", title)
        summary, rows = self.tables(folder)
        self.assertIn("**The Lua label of 4 records was refused.**", summary)
        self.assertEqual([row["controller"] for row in rows],
                         ["lua_took_control"] + ["unattributed_mode_change_requester_not_shown"] * 4)
        self.assertIn("no takeover evidence", rows[1]["controller_evidence"])
        self.assertIn("names no vehicle log", rows[2]["controller_evidence"])
        self.assertIn("before the touchdown and the disarm", rows[3]["controller_evidence"])
        self.assertIn("before the touchdown and the disarm", rows[4]["controller_evidence"])

    def test_a_format_3_lua_label_needs_a_flight_window_with_an_end_after_its_start(self):
        """B5, round 2 review: the plotter kept the Lua label of a record with the takeoff and the disarm at
        one time (61.5 s, request at 61.0 s), and of a record whose timeline held only the takeoff."""
        records = [synthetic_record(index, 0.1, 0.0, scripts=SCRIPTS, took=True) for index in range(3)]
        records[1]["timeline_sim_s"].update(airborne_s=61.5, disarmed_s=61.5)
        records[2]["timeline_sim_s"] = {"airborne_s": 44.0}
        folder = self.tmp / "windows"
        write_sweep(folder, records)
        stats = self.stats(folder)
        self.assertEqual((stats["takeovers"], stats["unattributed"]), (1, 2))
        self.assertEqual(stats["lua_refused"], ["SYNTHETIC-001", "SYNTHETIC-002"])
        self.assertNotIn("in every run", sweep_plot.headline(stats)[0])
        rows = self.tables(folder)[1]
        self.assertEqual([row["controller"] for row in rows],
                         ["lua_took_control"] + ["unattributed_mode_change_requester_not_shown"] * 2)

    def test_loaded_scripts_without_a_takeover_are_not_called_a_lua_controller(self):
        def sweep_of(name, took):
            folder = self.tmp / name
            write_sweep(folder, [synthetic_record(i, 0.1, 0.0, scripts=SCRIPTS, took=t) for i, t in enumerate(took)])
            return self.stats(folder), folder
        inert, folder = sweep_of("inert", [False, False, False])
        title = sweep_plot.headline(inert)[0]
        self.assertIn("Baseline: ArduPilot AUTO mission with Lua scripts supplied", title)
        self.assertIn("not a controller result", title)
        self.assertNotIn("Lua controller", title)
        summary, rows = self.tables(folder)
        self.assertNotIn("Lua controller", summary)
        self.assertEqual({row["controller"] for row in rows}, {"baseline_lua_scripts_supplied"})
        flown, folder = sweep_of("flown", [True, True, True])
        self.assertIn("Lua controller (a supplied script took control in every run: MODE reason SCRIPTING in the vehicle log)",
                      sweep_plot.headline(flown)[0])
        self.assertEqual({row["controller"] for row in self.tables(folder)[1]}, {"lua_took_control"})
        some, _ = sweep_of("some", [True, False, True])
        self.assertIn("MIXED: a Lua script took control in 2 of 3 runs", sweep_plot.headline(some)[0])
        mixed, folder = sweep_of("unattributed", [True, "unattributed", False])
        self.assertIn("1 of 3 runs (MODE reason SCRIPTING in the vehicle log); 1 unattributed", sweep_plot.headline(mixed)[0])
        self.assertIn("1 flew the ArduPilot baseline", sweep_plot.headline(mixed)[0])
        self.assertEqual([row["controller"] for row in self.tables(folder)[1]],
                         ["lua_took_control", "unattributed_mode_change_requester_not_shown", "baseline_lua_scripts_supplied"])
        nobody, _ = sweep_of("nobody", ["unattributed", "unattributed"])
        self.assertNotIn("Lua controller", sweep_plot.headline(nobody)[0])
        self.assertIn("MIXED: a Lua script took control in 0 of 2 runs", sweep_plot.headline(nobody)[0])

    def test_format_2_lua_credit_needs_the_vehicle_log_to_name_a_script(self):
        """B5, round 3: a format 2 record is "lua" when GUIDED was seen in flight with scripts supplied.
        That does not show who asked for GUIDED. The plotter reads the vehicle log of each run (read-only)
        and gives Lua credit only for a MODE record with reason SCRIPTING. The rest is unattributed."""
        start = [(24.5, AUTO, GCS_COMMAND)]
        records = [format_2_record(0, SCRIPTS, guided_s=61.0),   # the log names the script
                   format_2_record(1, SCRIPTS, guided_s=61.0),   # the log names a ground station
                   format_2_record(2, SCRIPTS, guided_s=61.0),   # no log
                   format_2_record(3, SCRIPTS),                  # the inert script: nothing changed the mode
                   format_2_record(4, SCRIPTS, cls="timeout")]
        records[4]["touchdown"] = None  # the same, and it never came down
        folder = self.tmp / "who"
        write_sweep(folder, records)
        self.assertEqual([r["controller"]["kind"] for r in records], ["lua", "lua", "lua", "baseline", "baseline"])
        write_log(folder / "SYNTHETIC-000", modes=start + [(60.9, GUIDED, SCRIPTING), (75.0, LAND, SCRIPTING)])
        write_log(folder / "SYNTHETIC-001", modes=start + [(60.9, GUIDED, GCS_COMMAND)])
        write_log(folder / "SYNTHETIC-003", modes=start)
        before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
        stats = self.stats(folder)
        self.assertEqual(stats["takeovers"], 1, "only the run whose log names the script")
        self.assertEqual(stats["unattributed"], 2)
        self.assertEqual({name: row["runs"] for name, row in stats["attribution"].items()},
                         {"lua": 1, "unattributed": 2, "baseline": 2, "unknown": 0})
        self.assertEqual(stats["attribution"]["lua"]["classes"]["landed_on_pad"], 1)
        title = sweep_plot.headline(stats)[0]
        self.assertIn("MIXED: a Lua script took control in 1 of 5 runs", title)
        self.assertIn("2 unattributed", title)
        summary, rows = self.tables(folder)
        self.assertEqual([row["controller"] for row in rows],
                         ["lua_took_control", "unattributed_mode_change_requester_not_shown",
                          "unattributed_mode_change_requester_not_shown", "baseline_lua_scripts_supplied",
                          "baseline_lua_scripts_supplied"])
        self.assertIn("vehicle log read at plot time (format 2 record): a script requested mode 4", rows[0]["controller_evidence"])
        self.assertIn("reason GCS_COMMAND", rows[1]["controller_evidence"])
        self.assertIn("No vehicle log could be read", rows[2]["controller_evidence"])
        self.assertIn("## Controller attribution", summary)
        self.assertIn("| Lua controller (a script requested the mode: vehicle log) | 1 | 1 | 0 | 0 | 1 | 0.100 | 0.100 |", summary)
        self.assertIn("| unattributed (mode changed, requester not shown) | 2 | 2 | 0 | 0 | 2 |", summary)
        self.assertIn("| baseline (no script took control) | 2 | 1 | 0 | 1 | 1 |", summary)
        after = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file() and "plots" not in path.parts}
        self.assertEqual(after, before, "the plotter changes nothing in the run folders")

    def test_a_format_2_class_that_the_new_rule_contradicts_is_flagged(self):
        """A format 2 run that never showed GUIDED was classed under the baseline rule: leaving AUTO is a
        failsafe. When the vehicle log shows that a script requested that mode, the table says so."""
        record = format_2_record(0, SCRIPTS, cls="failsafe")
        folder = self.tmp / "stale"
        write_sweep(folder, [record])
        write_log(folder / "SYNTHETIC-000", modes=[(24.5, AUTO, GCS_COMMAND), (70.0, LAND, SCRIPTING)])
        stats = self.stats(folder)
        self.assertEqual((stats["takeovers"], stats["stale_classes"]), (1, ["SYNTHETIC-000"]))
        self.assertIn("Check these 1 runs by hand", self.tables(folder)[0])

    def test_format_1_records_still_plot_and_claim_nothing_new(self):
        """The saved sweeps are format 1: assigned faults, and "lua" meant only that scripts were loaded."""
        def old(index, kind, fault="none"):
            record = synthetic_record(index, 0.1 * (index + 1), 0.0, fault=fault)
            record.update(format_version=1, controller={"kind": kind, "label": "x"})
            if kind == "lua":
                record["controller"] = {"kind": "lua", "files": SCRIPTS}
            for key in ("arm", "evidence", "fault_exposure"):
                del record[key]
            return record
        folder = self.tmp / "old"
        write_sweep(folder, [old(0, "baseline", "gps_loss"), old(1, "baseline")], plan=False)
        stats = self.stats(folder)
        self.assertEqual(stats["counts"]["landed_on_pad"]["gps_loss"], 1)
        self.assertIn("format 1", stats["fault_basis"])
        self.assertAlmostEqual(stats["cep50_m"], 0.15)
        summary, rows = self.tables(folder)
        self.assertIn("do not claim an injection", summary)
        self.assertEqual(rows[0]["fault_injected"], "not_recorded_format_1")
        loaded = self.tmp / "old-lua"
        write_sweep(loaded, [old(0, "lua"), old(1, "lua")], plan=False)
        title = sweep_plot.headline(self.stats(loaded))[0]
        self.assertNotIn("Lua controller", title)
        self.assertIn("not a controller result", title)
        # B5, round 3: format 1 holds no takeover evidence, so the title cannot say that no script took control.
        self.assertIn("takeover unknown", title)
        self.assertNotIn("no script took control", title)
        summary, rows = self.tables(loaded)
        self.assertIn("| unknown (format 1: no takeover evidence) | 2 |", summary)
        self.assertEqual({row["controller"] for row in rows}, {"lua_scripts_supplied_no_takeover_evidence"})

    def test_the_output_never_goes_into_the_owners_folder(self):
        """S5, with a temporary stand-in for lua/landing."""
        owner = self.tmp / "owner"
        owner.mkdir()
        with mock.patch.object(sweep, "PROTECTED", [owner]):
            with self.assertRaises(SystemExit) as stop, mock.patch.object(sys, "stderr"):
                sweep_plot.main([str(self.folder), "--out", str(owner / "plots")])
        self.assertEqual(stop.exception.code, 2)
        self.assertEqual(list(owner.iterdir()), [])

    def test_no_single_output_file_resolves_into_the_owners_folder(self):
        """S5, round 2: the output folder exists and is fine, but one file name in it is a link into the
        owner's folder (a temporary stand-in). Nothing is written, also not the files before it."""
        owner = self.tmp / "owner"
        owner.mkdir()
        out = self.folder / "plots"
        out.mkdir()
        with mock.patch.object(sweep, "PROTECTED", [owner]):
            for name in ("summary.md", "runs.csv", "failure-taxonomy.svg"):
                (out / name).symlink_to(owner / name)
                with self.assertRaises(SystemExit) as stop, mock.patch.object(sys, "stderr"):
                    sweep_plot.main([str(self.folder)])
                self.assertEqual(stop.exception.code, 2, name)
                self.assertEqual([p.name for p in out.iterdir()], [name], "no other output was written first")
                (out / name).unlink()
            # The library entry checks each file as well.
            (out / "runs.csv").symlink_to(owner / "runs.csv")
            records, context = sweep_plot.load_sweep(self.folder)
            with self.assertRaisesRegex(ValueError, "the owner's"):
                sweep_plot.write_tables(records, sweep_plot.statistics(records, context), out)
        self.assertEqual(list(owner.iterdir()), [], "nothing was created in the owner's folder")

    def test_bad_folders_are_refused(self):
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaises(ValueError):
                sweep_plot.load_runs(empty)
        (self.folder / "SYNTHETIC-000" / "sweep-run.json").write_text(json.dumps({"format": "other"}))
        with self.assertRaises(ValueError):
            sweep_plot.load_runs(self.folder)

    @unittest.skipUnless(HAS_MATPLOTLIB, "the pictures need matplotlib")
    def test_one_command_writes_pictures_and_tables(self):
        done = subprocess.run([sys.executable, "-m", "lab.sweep_plot", str(self.folder)], cwd=ROOT,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        out = self.folder / "plots"
        for name in ("touchdown-dispersion.png", "touchdown-dispersion.svg", "failure-taxonomy.png",
                     "failure-taxonomy.svg", "summary.md", "runs.csv"):
            self.assertGreater((out / name).stat().st_size, 200, name)
        self.assertEqual((out / "touchdown-dispersion.png").read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        svg = (out / "touchdown-dispersion.svg").read_text()
        self.assertIn("SYNTHETIC FIXTURE DATA", svg)
        self.assertIn("CEP50 0.25 m", svg)
        self.assertIn("CEP95 1.60 m", svg)
        self.assertIn("fault confirmed injected", svg)
        self.assertIn("SYNTHETIC FIXTURE DATA", (out / "failure-taxonomy.svg").read_text())

    @unittest.skipUnless(HAS_MATPLOTLIB, "the pictures need matplotlib")
    def test_the_pictures_of_an_unfinished_sweep_say_so(self):
        (self.folder / "sweep-summary.json").unlink()
        self.assertEqual(sweep_plot.main([str(self.folder), "--partial"]), 0)
        for name in ("touchdown-dispersion.svg", "failure-taxonomy.svg"):
            svg = (self.folder / "plots" / name).read_text()
            self.assertIn("UNFINISHED SWEEP", svg, name)
            self.assertIn("PARTIAL: 10 of 10", svg, name)

    @unittest.skipUnless(HAS_MATPLOTLIB, "the pictures need matplotlib")
    def test_a_sweep_without_any_touchdown_still_plots(self):
        folder = self.tmp / "none"
        write_sweep(folder, [synthetic_record(0, None, None, "not_armed")])
        self.assertEqual(sweep_plot.main([str(folder)]), 0)
        self.assertIn("| CEP50 (m) | n/a |", (folder / "plots" / "summary.md").read_text())


if __name__ == "__main__":
    unittest.main()
