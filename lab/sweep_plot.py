"""Plot a sweep with one command: python3 -m lab.sweep_plot <sweep folder>

It reads every <run>/sweep-run.json in the folder and writes, in <sweep folder>/plots/:
  touchdown-dispersion.png/.svg  touchdown points around the pad, with CEP circles
  failure-taxonomy.png/.svg      run counts for each outcome class, split by injected fault
  summary.md, runs.csv           the same numbers as a table (every run is listed)
See docs/sweep.md for the definitions. The statistics need no extra package; the two
pictures need matplotlib (it is in requirements-m1.lock).
"""
import argparse
import csv
import json
import math
import sys
from pathlib import Path

from .sweep import CLASSES, FAULT_KINDS, RUN_FORMAT, wilson

# Colour follows the injected fault, in this fixed order (validated for colour-vision deficiency;
# the marker shape repeats the same information).
FAULT_STYLE = {"none": ("#257de0", "o", "no fault"), "stale_altitude": ("#f47230", "s", "stale altitude"),
               "gps_glitch": ("#00b894", "^", "GPS glitch"), "gps_loss": ("#f2a600", "D", "GPS loss")}
INK, INK2, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"
CLASS_LABEL = {"landed_on_pad": "landed on pad", "landed_off_pad": "landed off pad", "failsafe": "failsafe",
               "abort": "abort", "crash": "crash", "timeout": "timeout", "not_armed": "not armed",
               "no_touchdown": "no touchdown seen", "infrastructure": "infrastructure"}


def load_runs(folder):
    """Return the sweep-run records of a sweep folder, sorted by run_id."""
    records = []
    for path in sorted(Path(folder).glob("*/sweep-run.json")):
        record = json.loads(path.read_text())
        if record.get("format") != RUN_FORMAT or record.get("format_version") != 1:
            raise ValueError(f"{path}: not a {RUN_FORMAT} version 1 record")
        if record["outcome"]["class"] not in CLASSES or record["conditions"]["fault"]["kind"] not in FAULT_KINDS:
            raise ValueError(f"{path}: unknown outcome class or fault kind")
        records.append(record)
    if not records:
        raise ValueError(f"no */sweep-run.json in {folder}")
    return records


def percentile(values, q):
    """Percentile with linear interpolation between the sorted values (q from 0 to 100)."""
    ordered = sorted(values)
    if not ordered:
        return None
    position = (len(ordered) - 1) * q / 100.0
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def statistics(records):
    """Numbers for the table and the plots. CEP50 and CEP95 are the radii, centred on the pad
    centre, that hold 50 % and 95 % of the observed touchdowns (plain percentiles, no model)."""
    points = [(r["touchdown"]["east_err_m"], r["touchdown"]["north_err_m"], r) for r in records if r["touchdown"]]
    radial = [math.hypot(e, n) for e, n, _ in points]
    counts = {cls: {kind: 0 for kind in FAULT_KINDS} for cls in CLASSES}
    for r in records:
        counts[r["outcome"]["class"]][r["conditions"]["fault"]["kind"]] += 1
    totals = {cls: sum(by_fault.values()) for cls, by_fault in counts.items()}
    flown = len(records) - totals["infrastructure"]
    interval = wilson(totals["landed_on_pad"], flown)
    return {"runs": len(records), "flown": flown, "touchdowns": len(points), "points": points,
            "counts": counts, "totals": totals,
            "on_pad_rate": None if not flown else totals["landed_on_pad"] / flown,
            "on_pad_wilson95": interval,
            "cep50_m": percentile(radial, 50), "cep95_m": percentile(radial, 95),
            "max_radial_m": max(radial) if radial else None,
            "mean_east_m": sum(e for e, _, _ in points) / len(points) if points else None,
            "mean_north_m": sum(n for _, n, _ in points) / len(points) if points else None,
            "pad_radius_m": records[0]["pad"]["radius_m"],
            "controller": records[0]["controller"]["kind"],
            "suite": f"{records[0]['suite']['name']} v{records[0]['suite']['version']}",
            "synthetic": any(r.get("synthetic") for r in records)}


def headline(stats):
    who = ("Baseline: ArduPilot AUTO LAND (not the owner's controller)" if stats["controller"] == "baseline"
           else "Lua controller (loaded with --lua)")
    mark = "SYNTHETIC FIXTURE DATA, not a flight result. " if stats["synthetic"] else ""
    return f"{mark}{who}", f"suite {stats['suite']}, {stats['runs']} runs"


def fmt(value, digits=3):
    return "n/a" if value is None else f"{value:.{digits}f}"


def write_tables(records, stats, out):
    title, sub = headline(stats)
    lines = [f"# Sweep summary", "", f"{title}. {sub[0].upper() + sub[1:]}.", ""]
    if stats["synthetic"]:
        lines += ["**These numbers come from synthetic fixture data. They say nothing about a flight.**", ""]
    interval = stats["on_pad_wilson95"]
    lines += ["| Measure | Value |", "|---|---|",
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
              "| Class | Runs | " + " | ".join(FAULT_STYLE[k][2] for k in FAULT_KINDS) + " |",
              "|---|---|" + "---|" * len(FAULT_KINDS)]
    for cls in CLASSES:
        lines.append(f"| {CLASS_LABEL[cls]} | {stats['totals'][cls]} | "
                     + " | ".join(str(stats["counts"][cls][k]) for k in FAULT_KINDS) + " |")
    lines += ["", "The columns after \"Runs\" split each class by the fault that the sweep injected.",
              "Every run is in `runs.csv`. Definitions: `docs/sweep.md`.", ""]
    (out / "summary.md").write_text("\n".join(lines))
    with (out / "runs.csv").open("w", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["run_id", "seed", "class", "fault", "wind_speed_mps", "wind_direction_deg",
                         "wind_turbulence_mps", "east_err_m", "north_err_m", "radial_err_m",
                         "touchdown_speed_mps", "detail"])
        for r in records:
            t, wind = r["touchdown"] or {}, r["conditions"]["wind"]
            writer.writerow([r["run_id"], r["seed"], r["outcome"]["class"], r["conditions"]["fault"]["kind"],
                             wind["speed_mps"], wind["direction_deg"], wind["turbulence_mps"],
                             t.get("east_err_m", ""), t.get("north_err_m", ""), t.get("radial_err_m", ""),
                             t.get("speed_mps", ""), r["outcome"]["detail"]])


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
    for kind in FAULT_KINDS:
        colour, marker, label = FAULT_STYLE[kind]
        chosen = [(e, n) for e, n, r in stats["points"] if r["conditions"]["fault"]["kind"] == kind]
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
        legend_ax.legend(title="injected fault", loc="upper center", bbox_to_anchor=anchor, ncol=4, frameon=False,
                         fontsize=8.5, title_fontsize=8.5, labelcolor=INK2, handletextpad=0.3, columnspacing=1.4)
    else:
        wide.text(0, reach * 0.5, "no touchdown in this sweep", ha="center", color=INK2, fontsize=10)
    _titles(fig, stats, f"Touchdown dispersion: true touchdown point of {stats['touchdowns']} of {stats['runs']} runs")
    for suffix in ("png", "svg"):
        fig.savefig(out / f"touchdown-dispersion.{suffix}", facecolor="white")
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
    for kind in FAULT_KINDS:
        colour, _, label = FAULT_STYLE[kind]
        widths = [stats["counts"][c][kind] for c in classes]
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
    ax.legend(title="injected fault", loc="upper center", bbox_to_anchor=(0.4, -0.5 / (0.42 * len(classes))),
              ncol=4, frameon=False, fontsize=8.5, title_fontsize=8.5, labelcolor=INK2, columnspacing=1.4)
    fig.text(0.02, 1 - 0.12 / fig.get_figheight(), f"Outcome of each run, by class ({stats['runs']} runs)",
             fontsize=13, fontweight="bold", color=INK, va="top")
    title, sub = headline(stats)
    fig.text(0.02, 1 - 0.42 / fig.get_figheight(), f"{title}. {sub}.", fontsize=9,
             color="#b3261e" if stats["synthetic"] else INK2, va="top")
    for suffix in ("png", "svg"):
        fig.savefig(out / f"failure-taxonomy.{suffix}", facecolor="white")
    plt.close(fig)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", help="the sweep folder (it holds one folder for each run)")
    parser.add_argument("--out", help="output folder (default: <sweep folder>/plots)")
    args = parser.parse_args(argv)
    try:
        records = load_runs(args.folder)
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(2, f"sweep_plot: {exc}\n")
    out = Path(args.out) if args.out else Path(args.folder) / "plots"
    out.mkdir(parents=True, exist_ok=True)
    stats = statistics(records)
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
