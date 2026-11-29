"""Tests for the sweep plotter (lab/sweep_plot.py).

All data here is SYNTHETIC FIXTURE DATA made by synthetic_record(). It is marked "synthetic": true,
and the plotter then prints that on every output. No number here is a flight result.
"""
import csv
import importlib.util
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from lab import sweep_plot
from lab.sweep import CLASSES, FAULT_KINDS

ROOT = Path(__file__).resolve().parents[1]
HAS_MATPLOTLIB = importlib.util.find_spec("matplotlib") is not None


def synthetic_record(index, east, north, cls="landed_on_pad", fault="none"):
    """One made-up sweep-run record. `east` is None for a run without a touchdown."""
    touchdown = None if east is None else {
        "t_sim_s": 80.0, "east_err_m": east, "north_err_m": north, "radial_err_m": round(math.hypot(east, north), 3),
        "speed_mps": 0.5}
    return {"format": "pll-sweep-run", "format_version": 1, "synthetic": True,
            "run_id": f"SYNTHETIC-{index:03d}", "seed": index,
            "suite": {"name": "synthetic-fixture", "version": 0, "sha256": "0" * 64},
            "controller": {"kind": "baseline", "label": "synthetic fixture"},
            "conditions": {"wind": {"speed_mps": 1.0, "direction_deg": 90.0, "turbulence_mps": 0.1},
                           "fault": {"kind": fault}},
            "pad": {"north_m": 20, "east_m": 10, "radius_m": 0.25},
            "outcome": {"class": cls, "detail": "synthetic"}, "touchdown": touchdown}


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
    for record in records:
        path = Path(folder) / record["run_id"]
        path.mkdir(parents=True)
        (path / "sweep-run.json").write_text(json.dumps(record))
    return records


class StatisticsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "sweep"
        self.records = synthetic_sweep(self.folder)

    def test_percentile_is_linear_between_sorted_values(self):
        self.assertEqual(sweep_plot.percentile([3, 1, 2], 50), 2)
        self.assertAlmostEqual(sweep_plot.percentile([1, 2, 3, 4], 50), 2.5)
        self.assertAlmostEqual(sweep_plot.percentile([0, 10], 95), 9.5)
        self.assertEqual(sweep_plot.percentile([7], 95), 7)
        self.assertIsNone(sweep_plot.percentile([], 50))

    def test_cep_counts_and_rates(self):
        stats = sweep_plot.statistics(sweep_plot.load_runs(self.folder))
        self.assertEqual((stats["runs"], stats["flown"], stats["touchdowns"]), (10, 10, 9))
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
        path = self.folder / "SYNTHETIC-010"
        path.mkdir()
        (path / "sweep-run.json").write_text(json.dumps(synthetic_record(10, None, None, "infrastructure")))
        stats = sweep_plot.statistics(sweep_plot.load_runs(self.folder))
        self.assertEqual((stats["runs"], stats["flown"]), (11, 10))
        self.assertAlmostEqual(stats["on_pad_rate"], 0.5)

    def test_tables_list_every_run_and_say_that_the_data_is_synthetic(self):
        out = self.folder / "plots"
        out.mkdir()
        records = sweep_plot.load_runs(self.folder)
        sweep_plot.write_tables(records, sweep_plot.statistics(records), out)
        summary = (out / "summary.md").read_text()
        self.assertIn("SYNTHETIC FIXTURE DATA", summary)
        self.assertIn("| CEP50 (m) | 0.250 |", summary)
        self.assertIn("| crash | 1 |", summary)
        self.assertIn("not the owner's controller", summary)
        with (out / "runs.csv").open() as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([row["run_id"] for row in rows], [r["run_id"] for r in self.records])
        self.assertEqual(rows[-1]["radial_err_m"], "")  # the timeout run has no touchdown
        self.assertEqual({row["class"] for row in rows} - set(CLASSES), set())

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
        self.assertIn("SYNTHETIC FIXTURE DATA", (out / "failure-taxonomy.svg").read_text())

    @unittest.skipUnless(HAS_MATPLOTLIB, "the pictures need matplotlib")
    def test_a_sweep_without_any_touchdown_still_plots(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "SYNTHETIC-000"
            path.mkdir()
            (path / "sweep-run.json").write_text(json.dumps(synthetic_record(0, None, None, "not_armed")))
            self.assertEqual(sweep_plot.main([tmp]), 0)
            self.assertIn("| CEP50 (m) | n/a |", (Path(tmp) / "plots" / "summary.md").read_text())


if __name__ == "__main__":
    unittest.main()
