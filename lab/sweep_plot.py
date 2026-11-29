"""Plot a sweep with one command: python3 -m lab.sweep_plot <sweep folder>

It reads every <run>/sweep-run.json in the folder, checks the set against the sweep's own plan and
summary (a missing, duplicate, extra or mixed record stops it), and writes in <sweep folder>/plots/:
  touchdown-dispersion.png/.svg  touchdown points around the pad, with CEP circles
  failure-taxonomy.png/.svg      run counts for each outcome class, split by fault
  summary.md, runs.csv           the same numbers as a table (every run is listed)
A fault counts as injected only when the record proves it (format 2). A run counts for the Lua
controller only when its record shows that a script took control.
See docs/sweep.md for the definitions. The statistics need no extra package; the two
pictures need matplotlib (it is in requirements-m1.lock).
"""
import argparse
import csv
import json
import math
import sys
from pathlib import Path

from .sweep import (CLASSES, FAULT_KINDS, PLAN_FORMAT, REGISTRY, RUN_FORMAT, SUMMARY_FORMAT, refuse_protected,
                    wilson)

# Colour follows the injected fault, in this fixed order (validated for colour-vision deficiency;
# the marker shape repeats the same information).
FAULT_STYLE = {"none": ("#257de0", "o", "no fault"), "stale_altitude": ("#f47230", "s", "stale altitude"),
               "gps_glitch": ("#00b894", "^", "GPS glitch"), "gps_loss": ("#f2a600", "D", "GPS loss"),
               "unconfirmed": ("#8a8a8a", "X", "assigned, not confirmed injected")}
FAULT_COLUMNS = FAULT_KINDS + ("unconfirmed",)
INK, INK2, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"
OUTPUTS = ("summary.md", "runs.csv", "touchdown-dispersion.png", "touchdown-dispersion.svg",
           "failure-taxonomy.png", "failure-taxonomy.svg")
CLASS_LABEL = {"landed_on_pad": "landed on pad", "landed_off_pad": "landed off pad", "failsafe": "failsafe",
               "abort": "abort", "crash": "crash", "timeout": "timeout", "not_armed": "not armed",
               "no_touchdown": "no touchdown seen", "infrastructure": "infrastructure"}


def _dest(out, name):
    """The path of one output file. An existing output folder can hold a link under that name: refuse
    the file when it resolves into the owner's folder, before it is created or opened."""
    path = Path(out) / name
    refuse_protected(path, "the output file")
    return path


def _same(records, what, key):
    """Raise ValueError unless every record gives the same value for `key`. Return that value."""
    values = {}
    for record in records:
        values.setdefault(json.dumps(key(record), sort_keys=True), record["run_id"])
    if len(values) != 1:
        raise ValueError(f"mixed records: {what} differs between runs "
                         f"(for example {' and '.join(list(values.values())[:2])}). Plot one sweep at a time")
    return key(records[0])


def _read(path, fmt):
    if not path.is_file():
        return None
    data = json.loads(path.read_text())
    if data.get("format") != fmt:
        raise ValueError(f"{path}: not a {fmt} file")
    return data


def _registered_seed_count(suite):
    """How many seeds the registered suite with this name, version and file hash has, or None."""
    for entry in json.loads(REGISTRY.read_text())["suites"]:
        if (entry["suite"], entry["version"], entry["file_sha256"]) == (suite["name"], suite["version"], suite["sha256"]):
            return entry["seeds"]
    return None


def load_sweep(folder, allow_partial=False):
    """Return (records, context) for a sweep folder, or raise ValueError when the set cannot be trusted.

    The records must be one sweep: one record format, one suite (name, version, file hash), one pad,
    one controller arm with the same script hashes, unique run IDs and seeds. They are compared with
    the sweep's plan (sweep-plan.json) and summary (sweep-summary.json): every run that the sweep
    reported must have its record, and no record may be outside the plan. The outcome counts are
    counted again from the records, and a summary that disagrees with them (in a count, or in the
    seed, run ID and class of one run) is refused. Format 2 records must have the arm, script
    hashes and plan digest of the plan. Seeds that the sweep
    itself listed as not run make the output PARTIAL, and the output says so. A folder whose sweep
    died before its summary is refused unless `allow_partial` is set.
    """
    folder = Path(folder)
    records = []
    for path in sorted(folder.glob("*/sweep-run.json")):
        record = json.loads(path.read_text())
        if record.get("format") != RUN_FORMAT or record.get("format_version") not in (1, 2):
            raise ValueError(f"{path}: not a {RUN_FORMAT} version 1 or 2 record")
        if record["outcome"]["class"] not in CLASSES or record["conditions"]["fault"]["kind"] not in FAULT_KINDS:
            raise ValueError(f"{path}: unknown outcome class or fault kind")
        if record["run_id"] != path.parent.name:
            raise ValueError(f"{path}: the record names run {record['run_id']!r}, not its folder (a copied record?)")
        records.append(record)
    if not records:
        raise ValueError(f"no */sweep-run.json in {folder}")
    seeds = [r["seed"] for r in records]
    doubles = sorted({seed for seed in seeds if seeds.count(seed) > 1})
    if doubles:
        raise ValueError(f"duplicate records for seeds {doubles}: one sweep flies each seed once")
    version = _same(records, "the record format version", lambda r: r["format_version"])
    suite = _same(records, "the suite (name, version, file hash)",
                  lambda r: {key: r["suite"][key] for key in ("name", "version", "sha256")})
    _same(records, "the pad", lambda r: r["pad"])
    _same(records, "the synthetic-fixture marker", lambda r: bool(r.get("synthetic")))
    _same(records, "the supplied Lua scripts",
          lambda r: r["controller"].get("files" if version == 1 else "scripts_supplied"))
    if version == 1:
        _same(records, "the controller", lambda r: r["controller"]["kind"])

    plan = _read(folder / "sweep-plan.json", PLAN_FORMAT)
    summary = _read(folder / "sweep-summary.json", SUMMARY_FORMAT)
    if plan is None and summary is None:
        raise ValueError(f"{folder} has no sweep-plan.json and no sweep-summary.json: nothing says which runs "
                         "the sweep planned, so a missing run cannot be seen")
    for name, source in (("sweep-plan.json", plan), ("sweep-summary.json", summary)):
        if source is not None and {key: source["suite"][key] for key in ("name", "version", "sha256")} != suite:
            raise ValueError(f"mixed records: {name} is for another suite than the run records")
    not_run = list(summary["not_run_seeds"]) if summary else []
    if plan is not None:
        planned = list(plan["selection"]["seeds"])
    else:
        planned = [run["seed"] for run in summary["runs"]] + not_run
    if summary is not None:
        missing = sorted(run["run_id"] for run in summary["runs"] if run["seed"] not in seeds)
        if missing:
            raise ValueError(f"missing records: the sweep reported {len(summary['runs'])} runs, but these have no "
                             f"sweep-run.json: {missing}")
    extra = sorted(set(seeds) - set(planned))
    if extra:
        raise ValueError(f"records for seeds outside the plan of this sweep: {extra}")
    unexplained = [seed for seed in planned if seed not in seeds and seed not in not_run]
    if unexplained and not (summary is None and allow_partial):
        raise ValueError(f"missing records: planned seeds {unexplained} have no record and the sweep did not list "
                         "them as not run" + ("" if summary else ". The sweep has no summary (it did not finish); "
                                              "use --partial to plot what exists, labelled as partial"))
    if summary is not None:
        _reconcile(records, summary, not_run)
    if plan is not None and version == 2:
        _match_plan(records, plan)
    in_suite = plan["suite"].get("seeds_in_suite") if plan else None
    registered = _registered_seed_count(suite)
    context = {"planned": len(planned), "missing": len(planned) - len(records),
               "seeds_in_suite": in_suite or registered,
               "suite_registered": registered is not None,
               "evidence": _evidence(folder, records)}
    return records, context


def _reconcile(records, summary, not_run):
    """Raise ValueError unless the records are exactly the runs that the summary reports, with the same
    outcomes. The outcome counts are counted again from the records: the summary is never trusted.

    A seed is either a reported run or a seed that the sweep listed as not run, never both. Each
    reported run must agree with its record in seed, run ID and outcome class together (and in
    controller and fault where the summary has them). A record that was replaced under the same
    seed and run ID changes the counts, and the counts then disagree with the summary.
    """
    reported = {run["seed"]: run for run in summary["runs"]}
    if len(reported) != len(summary["runs"]):
        raise ValueError("the summary reports a seed more than once")
    both = sorted((set(reported) | {r["seed"] for r in records}) & set(not_run))
    if both:
        raise ValueError(f"seeds {both} are listed as not run, but they have a record or a reported run")
    unreported = sorted(r["run_id"] for r in records if r["seed"] not in reported)
    if unreported:
        raise ValueError(f"records that the summary of the sweep does not report: {unreported}")
    for record in records:
        run = reported[record["seed"]]
        have = {"run_id": record["run_id"], "class": record["outcome"]["class"],
                "controller": record["controller"]["kind"], "fault": record["conditions"]["fault"]["kind"],
                "fault_injected": (record.get("fault_exposure") or {}).get("injected")}
        differ = sorted(key for key in ("run_id", "class") if run[key] != have[key]) \
            + sorted(key for key in ("controller", "fault", "fault_injected") if key in run and run[key] != have[key])
        if differ:
            raise ValueError(f"the summary and the record of seed {record['seed']} disagree in {differ}: the summary "
                             f"says {[run[key] for key in differ]}, the record says {[have[key] for key in differ]}")
    counts = {cls: sum(1 for r in records if r["outcome"]["class"] == cls) for cls in CLASSES}
    told = {cls: summary["counts"].get(cls, 0) for cls in CLASSES}
    if told != counts or set(summary["counts"]) - set(CLASSES):
        raise ValueError("the outcome counts of the summary disagree with the run records: the summary says "
                         f"{ {k: v for k, v in summary['counts'].items() if v} }, the records give "
                         f"{ {k: v for k, v in counts.items() if v} }")


def _match_plan(records, plan):
    """Raise ValueError unless every format 2 record has the arm, the script hashes and the plan digest
    that the plan of the sweep wrote before the first flight."""
    for record in records:
        have = {"arm": record["arm"], "scripts_supplied": record["controller"]["scripts_supplied"],
                "plan_sha256": record["suite"].get("plan_sha256")}
        want = {"arm": plan["arm"], "scripts_supplied": plan["scripts_supplied"],
                "plan_sha256": plan["suite"].get("plan_sha256")}
        differ = sorted(key for key in want if want[key] != have[key])
        if differ:
            raise ValueError(f"record {record['run_id']} does not belong to the plan of this sweep: "
                             f"{differ} differ from sweep-plan.json")


def _evidence(folder, records):
    """The evidence designation of the runs: from the record (format 2) or the schema-1 manifest."""
    found = set()
    for record in records:
        if record.get("synthetic"):
            found.add("synthetic fixture")
        elif "evidence" in record:
            found.add(record["evidence"])
        else:
            manifest = folder / record["run_id"] / "manifest.json"
            found.add(json.loads(manifest.read_text())["host"] if manifest.is_file() else "unknown (no manifest)")
    return "; ".join(sorted(found))


def load_runs(folder, allow_partial=False):
    """The checked sweep-run records of a sweep folder, sorted by run_id (see load_sweep)."""
    return load_sweep(folder, allow_partial)[0]


def fault_shown(record):
    """The fault column of one run. Format 2: the assigned fault only when the record proves that it
    was switched on; otherwise "unconfirmed". Format 1 has no such proof: the assigned fault."""
    kind = record["conditions"]["fault"]["kind"]
    if record["format_version"] == 1 or kind == "none":
        return kind
    return kind if record["fault_exposure"]["injected"] == "confirmed" else "unconfirmed"


def percentile(values, q):
    """Percentile with linear interpolation between the sorted values (q from 0 to 100)."""
    ordered = sorted(values)
    if not ordered:
        return None
    position = (len(ordered) - 1) * q / 100.0
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def statistics(records, context=None):
    """Numbers for the table and the plots. CEP50 and CEP95 are the estimated 50th and 95th percentile
    of the radial touchdown error around the pad centre (linear interpolation, no model). They use the
    unrounded touchdown coordinates of the records."""
    context = context or {"planned": len(records), "missing": 0, "seeds_in_suite": None, "suite_registered": False,
                          "evidence": "unknown"}
    points = [(r["touchdown"]["east_err_m"], r["touchdown"]["north_err_m"], r) for r in records if r["touchdown"]]
    radial = [math.hypot(e, n) for e, n, _ in points]
    counts = {cls: {kind: 0 for kind in FAULT_COLUMNS} for cls in CLASSES}
    for r in records:
        counts[r["outcome"]["class"]][fault_shown(r)] += 1
    totals = {cls: sum(by_fault.values()) for cls, by_fault in counts.items()}
    flown = len(records) - totals["infrastructure"]
    interval = wilson(totals["landed_on_pad"], flown)
    version = records[0]["format_version"]
    exposure = {kind: {"assigned": 0, "confirmed": 0, "complete": 0} for kind in FAULT_KINDS if kind != "none"}
    for r in records:
        kind = r["conditions"]["fault"]["kind"]
        if kind != "none":
            exposure[kind]["assigned"] += 1
            if version == 2:
                exposure[kind]["confirmed"] += r["fault_exposure"]["injected"] == "confirmed"
                exposure[kind]["complete"] += bool(r["fault_exposure"]["complete"])
    supplied = records[0]["controller"].get("files" if version == 1 else "scripts_supplied")
    return {"runs": len(records), "flown": flown, "touchdowns": len(points), "points": points,
            "counts": counts, "totals": totals,
            "on_pad_rate": None if not flown else totals["landed_on_pad"] / flown,
            "on_pad_wilson95": interval,
            "cep50_m": percentile(radial, 50), "cep95_m": percentile(radial, 95),
            "max_radial_m": max(radial) if radial else None,
            "mean_east_m": sum(e for e, _, _ in points) / len(points) if points else None,
            "mean_north_m": sum(n for _, n, _ in points) / len(points) if points else None,
            "pad_radius_m": records[0]["pad"]["radius_m"],
            "format_version": version, "scripts_supplied": bool(supplied),
            # Only format 2 records can show a takeover. A format 1 "lua" record says only that scripts were loaded.
            "takeovers": sum(1 for r in records if version == 2 and r["controller"]["kind"] == "lua"),
            "exposure": exposure,
            "fault_basis": "fault confirmed injected" if version == 2 else "assigned fault (format 1: not confirmed)",
            "suite": f"{records[0]['suite']['name']} v{records[0]['suite']['version']}",
            "suite_sha256": records[0]["suite"]["sha256"],
            "planned": context["planned"], "missing": context["missing"],
            "seeds_in_suite": context["seeds_in_suite"], "suite_registered": context["suite_registered"],
            "evidence": context["evidence"],
            "synthetic": any(r.get("synthetic") for r in records)}


def controller_label(stats):
    """Who flew. "Lua controller" needs takeover evidence in every run; scripts alone are not a controller."""
    if not stats["scripts_supplied"]:
        return "Baseline: ArduPilot AUTO LAND (not the owner's controller)"
    if stats["takeovers"] == 0:
        return ("Baseline: ArduPilot AUTO mission with Lua scripts supplied; no script took control "
                "(not a controller result)")
    if stats["takeovers"] == stats["runs"]:
        return "Lua controller (a supplied script took control in every run)"
    return (f"MIXED: a Lua script took control in {stats['takeovers']} of {stats['runs']} runs; "
            "the other runs flew the ArduPilot baseline")


def headline(stats):
    mark = "SYNTHETIC FIXTURE DATA, not a flight result. " if stats["synthetic"] else ""
    sub = f"suite {stats['suite']}, {stats['runs']} runs"
    if stats["missing"]:
        sub = f"PARTIAL: {stats['runs']} of {stats['planned']} planned runs have a record. " + sub
    if stats["seeds_in_suite"] and stats["planned"] < stats["seeds_in_suite"]:
        sub += f" (development subset: {stats['planned']} of the {stats['seeds_in_suite']} seeds of the suite)"
    if not stats["suite_registered"] and not stats["synthetic"]:
        sub += " (suite not registered)"
    return f"{mark}{controller_label(stats)}", sub


def csv_controller(record):
    controller = record["controller"]
    if record["format_version"] == 1:
        return "baseline" if controller["kind"] == "baseline" else "lua_scripts_supplied_no_takeover_evidence"
    if controller["kind"] == "lua":
        return "lua_took_control"
    return "baseline_lua_scripts_supplied" if controller["scripts_supplied"] else "baseline"


def fmt(value, digits=3):
    return "n/a" if value is None else f"{value:.{digits}f}"


def write_tables(records, stats, out):
    title, sub = headline(stats)
    lines = [f"# Sweep summary", "", f"{title}. {sub[0].upper() + sub[1:]}.", ""]
    if stats["synthetic"]:
        lines += ["**These numbers come from synthetic fixture data. They say nothing about a flight.**", ""]
    interval = stats["on_pad_wilson95"]
    lines += [f"Evidence: {stats['evidence']}. Fault columns: {stats['fault_basis']}.", "",
              "| Measure | Value |", "|---|---|",
              f"| Runs planned by the sweep | {stats['planned']} |",
              f"| Runs in the folder | {stats['runs']} |",
              f"| Runs flown (infrastructure failures left out) | {stats['flown']} |",
              f"| Runs with a touchdown | {stats['touchdowns']} |",
              f"| Landed on the pad (within {stats['pad_radius_m']} m) | {stats['totals']['landed_on_pad']} |",
              f"| On-pad rate of the flown runs | {fmt(stats['on_pad_rate'])} |",
              "| 95 % Wilson interval of that rate | "
              + ("n/a" if interval is None else f"{interval[0]:.3f} to {interval[1]:.3f}") + " |",
              f"| CEP50 (m) | {fmt(stats['cep50_m'])} |", f"| CEP95 (m) | {fmt(stats['cep95_m'])} |",
              f"| Largest touchdown error (m) | {fmt(stats['max_radial_m'])} |",
              f"| Mean touchdown point, east / north of the pad centre (m) | {fmt(stats['mean_east_m'])} / {fmt(stats['mean_north_m'])} |",
              "", "## Outcome classes", "",
              "| Class | Runs | " + " | ".join(FAULT_STYLE[k][2] for k in FAULT_COLUMNS) + " |",
              "|---|---|" + "---|" * len(FAULT_COLUMNS)]
    for cls in CLASSES:
        lines.append(f"| {CLASS_LABEL[cls]} | {stats['totals'][cls]} | "
                     + " | ".join(str(stats["counts"][cls][k]) for k in FAULT_COLUMNS) + " |")
    if stats["format_version"] == 2:
        lines += ["", "A run is in a fault column only when its record proves that the fault was switched on: every "
                  "switch-on request got its own reply. Other runs with an assigned fault are in the last column.",
                  "", "## Fault exposure", "",
                  "| Fault | Runs assigned | Confirmed injected | Whole duration confirmed (on and off) |", "|---|---|---|---|"]
        for kind, row in stats["exposure"].items():
            lines.append(f"| {FAULT_STYLE[kind][2]} | {row['assigned']} | {row['confirmed']} | {row['complete']} |")
        lines += ["", "Compare faults only over runs with a confirmed injection. A run whose whole duration is not "
                  "confirmed met a shorter fault, for example because it landed first."]
    else:
        lines += ["", "These are format 1 records. The columns show the fault that each seed assigned. Format 1 cannot "
                  "prove that each switch-on request got its own reply, so the columns do not claim an injection."]
    lines += ["", "Every run is in `runs.csv`. Definitions: `docs/sweep.md`.", ""]
    _dest(out, "summary.md").write_text("\n".join(lines))
    with _dest(out, "runs.csv").open("w", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["run_id", "seed", "class", "fault_assigned", "fault_injected", "fault_whole_duration",
                         "wind_speed_mps", "wind_direction_deg",
                         "wind_turbulence_mps", "east_err_m", "north_err_m", "radial_err_m",
                         "touchdown_speed_mps", "detail", "controller", "suite", "suite_sha256", "evidence",
                         "synthetic"])
        for r in records:
            t, wind = r["touchdown"] or {}, r["conditions"]["wind"]
            exposure = r.get("fault_exposure") or {"injected": "not_recorded_format_1", "complete": "not_recorded_format_1"}
            writer.writerow([r["run_id"], r["seed"], r["outcome"]["class"], r["conditions"]["fault"]["kind"],
                             exposure["injected"], exposure["complete"],
                             wind["speed_mps"], wind["direction_deg"], wind["turbulence_mps"],
                             t.get("east_err_m", ""), t.get("north_err_m", ""), t.get("radial_err_m", ""),
                             t.get("speed_mps", ""), r["outcome"]["detail"], csv_controller(r), stats["suite"],
                             stats["suite_sha256"], stats["evidence"], "yes" if r.get("synthetic") else "no"])


def _style(ax):
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(AXIS)
    ax.tick_params(colors=INK2, labelsize=9, length=0)
    ax.set_axisbelow(True)


def _titles(fig, stats, what):
    title, sub = headline(stats)
    fig.text(0.02, 0.965, what, fontsize=13, fontweight="bold", color=INK, va="top")
    fig.text(0.02, 0.915, f"{title}. {sub}.", fontsize=9, color="#b3261e" if stats["synthetic"] else INK2, va="top")


def _draw_dispersion(ax, stats, reach, title):
    """Draw the pad, the CEP circles and the touchdown points on one axes, out to `reach` metres."""
    from matplotlib.patches import Circle

    _style(ax)
    ax.grid(color=GRID, linewidth=0.8)
    pad = stats["pad_radius_m"]
    ax.add_patch(Circle((0, 0), pad, facecolor="#f3f3f3", edgecolor=AXIS, linewidth=1.2, zorder=1))
    if pad > reach * 0.12:  # label the pad only where the circle is large enough to read
        ax.annotate(f"pad, {pad:g} m", (0, -pad), xytext=(0, -6), textcoords="offset points",
                    ha="center", va="top", fontsize=8, color=INK2)
    ax.plot([0], [0], marker="+", color=INK2, markersize=9, zorder=2)
    for key, style, angle in (("cep50_m", (0, (4, 3)), 45), ("cep95_m", (0, (1, 2)), 135)):
        radius = stats[key]
        if radius and reach * 0.12 < radius < reach * 1.4:
            ax.add_patch(Circle((0, 0), radius, fill=False, edgecolor=INK, linewidth=1.3, linestyle=style, zorder=3))
            x, y = radius * math.cos(math.radians(angle)), radius * math.sin(math.radians(angle))
            if abs(x) < reach and abs(y) < reach:
                ax.annotate(f"{key[:5].upper()} {radius:.2f} m", (x, y), xytext=(4 if x > 0 else -4, 4),
                            textcoords="offset points", ha="left" if x > 0 else "right", fontsize=8.5, color=INK,
                            bbox=dict(facecolor="white", edgecolor="none", pad=1.0, alpha=0.85), zorder=6)
    for kind in FAULT_COLUMNS:
        colour, marker, label = FAULT_STYLE[kind]
        chosen = [(e, n) for e, n, r in stats["points"] if fault_shown(r) == kind]
        if chosen:
            ax.scatter([e for e, _ in chosen], [n for _, n in chosen], s=46, marker=marker, color=colour,
                       edgecolors="white", linewidths=1.0, label=f"{label} ({len(chosen)})", zorder=5,
                       clip_on=True)
    ax.set_xlim(-reach, reach)
    ax.set_ylim(-reach, reach)
    ax.set_aspect("equal")
    ax.set_xlabel("east of the pad centre (m)", color=INK2, fontsize=9)
    ax.set_title(title, fontsize=9.5, color=INK, loc="left", pad=8)


def plot_dispersion(stats, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    pad = stats["pad_radius_m"]
    reach = max([pad * 1.6] + [v * 1.15 for v in (stats["max_radial_m"], stats["cep95_m"]) if v])
    near = pad * 2.4
    inside = sum(1 for e, n, _ in stats["points"] if abs(e) <= near and abs(n) <= near)
    two = reach > near * 1.5  # far touchdowns hide the pad: add a second panel near the pad
    if two:
        fig, (wide, close) = plt.subplots(1, 2, figsize=(12.4, 7.2), dpi=160)
        fig.subplots_adjust(left=0.07, right=0.98, bottom=0.16, top=0.80, wspace=0.16)
        _draw_dispersion(wide, stats, reach, f"All {stats['touchdowns']} touchdowns")
        _draw_dispersion(close, stats, near, f"Near the pad: {inside} of {stats['touchdowns']} touchdowns "
                                             f"({stats['touchdowns'] - inside} are outside this panel)")
        wide.set_ylabel("north of the pad centre (m)", color=INK2, fontsize=9)
        legend_ax, anchor = wide, (1.08, -0.11)
    else:
        fig, wide = plt.subplots(figsize=(7.2, 7.6), dpi=160)
        fig.subplots_adjust(left=0.11, right=0.97, bottom=0.14, top=0.83)
        _draw_dispersion(wide, stats, reach, f"All {stats['touchdowns']} touchdowns")
        wide.set_ylabel("north of the pad centre (m)", color=INK2, fontsize=9)
        legend_ax, anchor = wide, (0.5, -0.09)
    if stats["points"]:
        legend_ax.legend(title=stats["fault_basis"], loc="upper center", bbox_to_anchor=anchor, ncol=4, frameon=False,
                         fontsize=8.5, title_fontsize=8.5, labelcolor=INK2, handletextpad=0.3, columnspacing=1.4)
    else:
        wide.text(0, reach * 0.5, "no touchdown in this sweep", ha="center", color=INK2, fontsize=10)
    _titles(fig, stats, f"Touchdown dispersion: true touchdown point of {stats['touchdowns']} of {stats['runs']} runs")
    for suffix in ("png", "svg"):
        fig.savefig(_dest(out, f"touchdown-dispersion.{suffix}"), facecolor="white")
    plt.close(fig)


def plot_taxonomy(stats, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    classes = [c for c in CLASSES if stats["totals"][c] or c in ("landed_on_pad", "landed_off_pad", "crash", "timeout")]
    fig, ax = plt.subplots(figsize=(7.2, 1.7 + 0.42 * len(classes)), dpi=160)
    top = 1 - 0.75 / fig.get_figheight()
    fig.subplots_adjust(left=0.24, right=0.94, bottom=0.62 / fig.get_figheight() + 0.12, top=top)
    _style(ax)
    ax.spines["bottom"].set_visible(False)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    rows = range(len(classes))
    left = [0] * len(classes)
    for kind in FAULT_COLUMNS:
        colour, _, label = FAULT_STYLE[kind]
        widths = [stats["counts"][c][kind] for c in classes]
        if kind == "unconfirmed" and not any(widths):
            continue
        ax.barh(rows, widths, left=left, height=0.56, color=colour, edgecolor="white", linewidth=1.5, label=label)
        left = [a + b for a, b in zip(left, widths)]
    for row, total in zip(rows, left):
        ax.text(total + max(left + [1]) * 0.015, row, str(total), va="center", fontsize=9, color=INK)
    ax.set_yticks(list(rows))
    ax.set_yticklabels([CLASS_LABEL[c] for c in classes], color=INK, fontsize=9.5)
    ax.invert_yaxis()
    ax.set_xlim(0, max(left + [1]) * 1.1)
    ax.xaxis.get_major_locator().set_params(integer=True)
    ax.set_xlabel("runs", color=INK2, fontsize=9)
    ax.legend(title=stats["fault_basis"], loc="upper center", bbox_to_anchor=(0.4, -0.5 / (0.42 * len(classes))),
              ncol=4, frameon=False, fontsize=8.5, title_fontsize=8.5, labelcolor=INK2, columnspacing=1.4)
    fig.text(0.02, 1 - 0.12 / fig.get_figheight(), f"Outcome of each run, by class ({stats['runs']} runs)",
             fontsize=13, fontweight="bold", color=INK, va="top")
    title, sub = headline(stats)
    fig.text(0.02, 1 - 0.42 / fig.get_figheight(), f"{title}. {sub}.", fontsize=9,
             color="#b3261e" if stats["synthetic"] else INK2, va="top")
    for suffix in ("png", "svg"):
        fig.savefig(_dest(out, f"failure-taxonomy.{suffix}"), facecolor="white")
    plt.close(fig)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", help="the sweep folder (it holds one folder for each run)")
    parser.add_argument("--out", help="output folder (default: <sweep folder>/plots)")
    parser.add_argument("--partial", action="store_true",
                        help="plot a sweep that did not finish (it has no summary). Every output says PARTIAL")
    args = parser.parse_args(argv)
    out = Path(args.out) if args.out else Path(args.folder) / "plots"
    try:
        refuse_protected(out, "the output folder")
        for name in OUTPUTS:  # every file, before the first one is written
            _dest(out, name)
        records, context = load_sweep(args.folder, allow_partial=args.partial)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"sweep_plot: {exc}\n")
    out.mkdir(parents=True, exist_ok=True)
    stats = statistics(records, context)
    write_tables(records, stats, out)
    try:
        plot_dispersion(stats, out)
        plot_taxonomy(stats, out)
    except ImportError as exc:
        print(f"sweep_plot: wrote the tables, but not the pictures: {exc}. Install matplotlib.", file=sys.stderr)
        return 1
    print(f"sweep_plot: {stats['runs']} runs, {stats['touchdowns']} touchdowns, CEP50 {fmt(stats['cep50_m'])} m, "
          f"CEP95 {fmt(stats['cep95_m'])} m")
    print(f"sweep_plot: wrote {out}/touchdown-dispersion.png, failure-taxonomy.png (and .svg), summary.md, runs.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
