"""Tests for the sweep plotter (lab/sweep_plot.py).

All data here is SYNTHETIC FIXTURE DATA made by synthetic_record(). It is marked "synthetic": true,
and the plotter then prints that on every output. No number here is a flight result.
"""
import csv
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

from lab import sweep, sweep_plot
from lab.sweep import CLASSES, FAULT_KINDS

ROOT = Path(__file__).resolve().parents[1]
HAS_MATPLOTLIB = importlib.util.find_spec("matplotlib") is not None
SUITE = {"name": "synthetic-fixture", "version": 0, "sha256": "0" * 64}
SCRIPTS = [{"name": "synthetic.lua", "sha256": "1" * 64}]


def synthetic_record(index, east, north, cls="landed_on_pad", fault="none", injected="confirmed", scripts=None,
                     took=False):
    """One made-up format 2 sweep-run record. `east` is None for a run without a touchdown."""
    touchdown = None if east is None else {
        "t_sim_s": 80.0, "east_err_m": east, "north_err_m": north, "radial_err_m": math.hypot(east, north),
        "speed_mps": 0.5}
    exposure = ({"assigned": "none", "injected": "none", "cleared": "none", "complete": True} if fault == "none" else
                {"assigned": fault, "injected": injected, "cleared": injected, "complete": injected == "confirmed"})
    return {"format": "pll-sweep-run", "format_version": 2, "synthetic": True,
            "run_id": f"SYNTHETIC-{index:03d}", "seed": index, "suite": dict(SUITE),
            "arm": "scripts" if scripts else "baseline",
            "controller": {"kind": "lua" if took else "baseline", "label": "synthetic fixture", "scripts_supplied": scripts},
            "evidence": "synthetic fixture",
            "conditions": {"wind": {"speed_mps": 1.0, "direction_deg": 90.0, "turbulence_mps": 0.1},
                           "fault": {"kind": fault}},
            "pad": {"north_m": 20, "east_m": 10, "radius_m": 0.25},
            "outcome": {"class": cls, "detail": "synthetic"}, "fault_exposure": exposure, "touchdown": touchdown}


def write_sweep(folder, records, not_run=(), plan=True, summary=True):
    """Write made-up records with the plan and the summary that a sweep leaves."""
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
             "runs": [{"run_id": r["run_id"], "seed": r["seed"], "class": r["outcome"]["class"]} for r in records]}))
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

    def tables(self, folder):
        out = Path(folder) / "plots"
        out.mkdir(exist_ok=True)
        records, context = sweep_plot.load_sweep(folder)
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
        records[3]["fault_exposure"].update(cleared="not_sent", complete=False)  # it landed during the fault
        folder = self.tmp / "exposure"
        write_sweep(folder, records)
        stats = self.stats(folder)
        self.assertEqual(stats["counts"]["landed_on_pad"], {"none": 1, "stale_altitude": 0, "gps_glitch": 0, "gps_loss": 1,
                                                            "unconfirmed": 2})
        self.assertEqual(stats["counts"]["failsafe"]["gps_loss"], 1)
        self.assertEqual(stats["exposure"]["gps_loss"], {"assigned": 4, "confirmed": 2, "complete": 1})
        self.assertEqual(stats["fault_basis"], "fault confirmed injected")
        self.assertEqual([sweep_plot.fault_shown(r) for r in records], ["gps_loss", "unconfirmed", "unconfirmed", "gps_loss", "none"])
        summary, rows = self.tables(folder)
        self.assertIn("| GPS loss | 4 | 2 | 1 |", summary)
        self.assertIn("assigned, not confirmed injected", summary)
        self.assertEqual([row["fault_injected"] for row in rows], ["confirmed", "unconfirmed", "not_sent", "confirmed", "none"])
        self.assertEqual([row["fault_whole_duration"] for row in rows], ["True", "False", "False", "False", "True"])

    # --- B5: scripts alone are not a controller ----------------------------------------------------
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
        self.assertIn("Lua controller (a supplied script took control in every run)", sweep_plot.headline(flown)[0])
        self.assertEqual({row["controller"] for row in self.tables(folder)[1]}, {"lua_took_control"})
        some, _ = sweep_of("some", [True, False, True])
        self.assertIn("MIXED: a Lua script took control in 2 of 3 runs", sweep_plot.headline(some)[0])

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
    def test_a_sweep_without_any_touchdown_still_plots(self):
        folder = self.tmp / "none"
        write_sweep(folder, [synthetic_record(0, None, None, "not_armed")])
        self.assertEqual(sweep_plot.main([str(folder)]), 0)
        self.assertIn("| CEP50 (m) | n/a |", (folder / "plots" / "summary.md").read_text())


if __name__ == "__main__":
    unittest.main()
