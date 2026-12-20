"""Run dashboard signal ablations for the collected and matched cohorts."""

import argparse
import csv
from pathlib import Path
from statistics import mean

from api.server import ACTIVITY_FIELDS, DEFAULT_WEIGHTS, bus_factor, weighted_entries
from evaluation.bus_factor.identity_rescore import (
    FROZEN, LEDGER, OUTPUT as RESCORE_OUTPUT, read_json, verified_reference,
)
from evaluation.bus_factor.reference import coverage, git, reconstruct, write_csv
from evaluation.signal_abalation.signal import (
    BENCHMARK, DASHBOARD_OUTPUT, ROOT, SIGNALS, read, replay_dashboard, sha, summarize_dashboard,
)


COLLECTED_COHORT = ROOT / "dataset/evaluation_cohorts/cohort_30.json"


def freeze_repository(project):
    name = project["name"]
    repository = project["github_repository"]
    snapshot = project["selected_commit"]
    cutoff = project["cutoff"]
    raw_path = ROOT / "dataset/output" / f"{name}.json"
    side_path = ROOT / "dataset/enrichment" / f"{name}.json"
    raw, side = read(raw_path), read(side_path)
    raw_hash = sha(raw_path)
    coverage(raw, side, raw_hash)
    if raw["metadata"]["repository"].casefold() != repository.casefold():
        raise ValueError(f"Repository identity differs for {name}")
    if raw["metadata"]["snapshot_sha"] != snapshot:
        raise ValueError(f"Collected snapshot differs for {name}")
    if raw["metadata"]["cutoff"] != cutoff:
        raise ValueError(f"Collected cutoff differs for {name}")

    checkout = ROOT / "dataset/cohort_checkouts" / name
    reachable = set(git(checkout, "rev-list", snapshot).decode().splitlines())
    counts = reconstruct(raw, side, snapshot, reachable, cutoff).counts()
    return {
        "repository": repository, "snapshot": snapshot, "cutoff": cutoff, "counts": counts,
        "raw_sha256": raw_hash, "enrichment_sha256": sha(side_path),
    }


def ablate_repository(record):
    repository, snapshot, cutoff = (record[key] for key in ("repository", "snapshot", "cutoff"))
    counts = record["counts"]
    full = bus_factor(weighted_entries(counts, DEFAULT_WEIGHTS), .5)
    full_actors = {entry["actor_id"] for entry in full["developers"]}

    rows = []
    for weight, signal in SIGNALS.items():
        ablated = bus_factor(weighted_entries(counts, {**DEFAULT_WEIGHTS, weight: 0.0}), .5)
        ablated_actors = {entry["actor_id"] for entry in ablated["developers"]}
        union = full_actors | ablated_actors
        rows.append({
            "repository": repository,
            "snapshot": snapshot,
            "cutoff": cutoff,
            "signal_removed": signal,
            "activity_events": sum(entry[ACTIVITY_FIELDS[weight]] for entry in counts),
            "full_count": full["bus_factor"],
            "ablated_count": ablated["bus_factor"],
            "count_change": ablated["bus_factor"] - full["bus_factor"],
            "actor_set_changed": full_actors != ablated_actors,
            "actor_jaccard": len(full_actors & ablated_actors) / len(union) if union else 1.,
            "full_actor_ids": sorted(full_actors),
            "ablated_actor_ids": sorted(ablated_actors),
        })
    return rows


def summarize_collected(rows):
    summary = []
    for signal in SIGNALS.values():
        group = [row for row in rows if row["signal_removed"] == signal]
        summary.append({
            "signal_removed": signal,
            "repository_count": len(group),
            "repositories_with_activity": sum(row["activity_events"] > 0 for row in group),
            "activity_events": sum(row["activity_events"] for row in group),
            "actor_sets_changed": sum(row["actor_set_changed"] for row in group),
            "counts_changed": sum(row["count_change"] != 0 for row in group),
            "counts_increased": sum(row["count_change"] > 0 for row in group),
            "counts_decreased": sum(row["count_change"] < 0 for row in group),
            "mean_count_change": mean(row["count_change"] for row in group),
            "mean_actor_jaccard": mean(row["actor_jaccard"] for row in group),
        })
    return summary


def render_collected(summary, path):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import MaxNLocator

    fig, ax = plt.subplots(figsize=(11, 4.8))
    fig.subplots_adjust(left=.245, right=.92, top=.69, bottom=.18)
    ink, muted = "#162538", "#475569"
    cohort_size = summary[0]["repository_count"]
    fig.text(.06, .92, "Dashboard ablation on the collected cohort",
             size=20, weight="bold", color=ink)
    fig.text(.06, .84, f"{cohort_size} repositories · Each row removes one signal from the baseline",
             size=11, color=muted)
    signals = [row["signal_removed"] for row in summary]
    positions = range(len(signals))
    for field, offset, color, label in (
        ("actor_sets_changed", -.18, "#00786d", "Developer set changed"),
        ("counts_changed", .18, "#566c86", "Bus-factor count changed"),
    ):
        values = [int(row[field]) for row in summary]
        bars = ax.barh([y + offset for y in positions], values, height=.29,
                       color=color, label=label, zorder=3)
        ax.bar_label(bars, padding=5, color=ink, fontsize=10)
    ax.set(yticks=list(positions), yticklabels=signals, xlabel="Repositories with a change")
    ax.invert_yaxis()
    ax.get_yticklabels()[signals.index("Submitted reviews")].set_fontweight("bold")
    ax.xaxis.set_major_locator(MaxNLocator(integer=True, nbins=8))
    ax.tick_params(axis="both", length=0, pad=7, labelcolor=muted)
    ax.xaxis.label.set_color(muted)
    ax.grid(axis="x", color="#e2e8f0")
    ax.set_axisbelow(True)
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.07), ncol=2, frameon=False, borderaxespad=0)
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=200, facecolor="white")
    plt.close(fig)


def replay_collected(cohort, output):
    if len(cohort) != 30 or len({row["repository"].casefold() for row in cohort}) != 30:
        raise ValueError("Expected 30 distinct collected repositories")
    return score_collected(cohort, output)


def score_collected(cohort, output):
    rows = [
        row
        for record in sorted(cohort, key=lambda record: record["repository"].casefold())
        for row in ablate_repository(record)
    ]
    summary = summarize_collected(rows)
    write_csv(output / "dashboard_summary.csv", summary, summary[0])
    write_csv(output / "dashboard_per_repository.csv", rows, rows[0])
    return summary


def replay_matched(cohort_path, comparisons, benchmark, output, *, reachability=None):
    with cohort_path.open(newline="") as file:
        cohort = list(csv.DictReader(file))
    snapshots = {row["repository"]: row["snapshot"] for row in cohort}
    if not snapshots or len(snapshots) != len(cohort):
        raise ValueError("Expected a nonempty cohort with one snapshot per repository")

    ledger = read_json(LEDGER)["repositories"]
    references, expected = {}, {}
    for path in comparisons.glob("*/month_midpoint.json"):
        record = read_json(path)
        repository = record["repository"]
        if repository not in snapshots:
            continue
        if record["run"]["snapshot"] != snapshots[repository]:
            raise ValueError(f"RQ1 comparison snapshot differs for {repository}")
        name = path.parent.name
        references[name] = verified_reference(record, ledger.get(name, {}))
        expected[name] = record
    if {record["repository"] for record in expected.values()} != set(snapshots):
        raise ValueError("Could not locate every RQ1 comparison")

    def check_snapshot(record, _counts):
        original = expected[record["name"]]
        if any(record[key] != original[key] for key in ("run", "reference", "numeric_label")):
            raise ValueError(f"RQ1 and dashboard inputs differ for {record['name']}")

    rows = replay_dashboard(benchmark, reachability=reachability, check_snapshot=check_snapshot,
                            midpoint_references=references)
    if len(rows) != len(cohort) * len(SIGNALS):
        raise ValueError("Missing a repository or signal in the dashboard replay")
    for row in rows:
        row["repository"] = expected[row["repository"]]["repository"]
    summary = summarize_dashboard(rows)
    if any(row["developer_n"] != len(cohort) or row["numeric_n"] != len(cohort) for row in summary):
        unresolved = sorted({row["repository"] for row in rows if row["full_f1"] is None or row["ablated_f1"] is None})
        raise ValueError(f"Developer identities still unresolved for {unresolved}")

    write_csv(output / "dashboard_per_repository.csv", rows, rows[0])
    write_csv(output / "dashboard_summary.csv", summary, summary[0])
    return summary


def render_matched(summary, path):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import MaxNLocator

    cohort = summary[0]
    panels = [
        ("Developer-set macro F1", "f1", f"All-signal F1 {cohort['full_macro_f1']:.3f}"),
        ("Bus-factor count error", "count_mae", f"All-signal MAE {cohort['full_count_mae']:.3f}"),
    ]
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.8), sharey=True)
    fig.subplots_adjust(left=.24, right=.95, top=.72, bottom=.17, wspace=.55)
    ink, muted = "#162538", "#475569"
    fig.text(.06, .94, "Dashboard ablation by activity signal", size=20, weight="bold", color=ink)
    fig.text(.06, .86, f"{cohort['developer_n']} repositories at the reconstructed month midpoint",
             size=11, color=muted)
    for ax, (title, metric, baseline) in zip(axes, panels, strict=True):
        ax.text(0, 1.10, title, transform=ax.transAxes, size=13, weight="bold", color=ink)
        ax.text(0, 1.035, baseline, transform=ax.transAxes, size=10, color=muted)
        ax.axvline(0, color="#64748b", linewidth=1)
        for index, row in enumerate(summary):
            value = row[f"{metric}_contribution"]
            low, high = row[f"{metric}_bootstrap_95ci"]
            color = "#00786d" if value > 0 else "#a14129" if value < 0 else "#526472"
            ax.hlines(index, low, high, color=color, linewidth=2)
            ax.vlines([low, high], index - .09, index + .09, color=color, linewidth=1.4)
            ax.scatter(value, index, color=color, s=40, zorder=3)
            ax.text(1.015, index, f"{value:+.3f}" if value else "0.000",
                    transform=ax.get_yaxis_transform(), va="center", size=9, color=color)
        ax.grid(axis="x", color="#e2e8f0")
        ax.set_axisbelow(True)
        ax.xaxis.set_major_locator(MaxNLocator(6))
        ax.set_ylim(len(summary) - .5, -.5)
        ax.tick_params(axis="both", length=0, pad=7, labelcolor=muted)
        for spine in ax.spines.values():
            spine.set_visible(False)
    axes[0].set_yticks(range(len(summary)), [row["signal"] for row in summary])
    fig.text(.24, .07, "Positive values favor keeping the signal. Bars show paired 95% bootstrap intervals.",
             size=9, color=muted)
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=200, facecolor="white")
    plt.close(fig)

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    cohorts = parser.add_subparsers(dest="study", required=True)
    dashboard = DASHBOARD_OUTPUT / "dashboard"
    collected = cohorts.add_parser("collected", help="Run on the pinned 30-repository cohort.")
    collected.add_argument("--output", type=Path, default=dashboard / "collected_cohort")
    collected.add_argument("--figure", type=Path)
    matched = cohorts.add_parser("matched", help="Run on the midpoint identity rescore cohort.")
    matched.add_argument("--cohort", type=Path, default=RESCORE_OUTPUT / "per_repository.csv")
    matched.add_argument("--output", type=Path, default=dashboard / "matched_cohort")
    matched.add_argument("--figure", type=Path)
    args = parser.parse_args(argv)

    if args.study == "collected":
        cohort = [freeze_repository(project) for project in read(COLLECTED_COHORT)["projects"]]
        summary, render = replay_collected(cohort, args.output), render_collected
        repository_count = summary[0]["repository_count"]
    else:
        summary, render = replay_matched(args.cohort, FROZEN, BENCHMARK, args.output), render_matched
        repository_count = summary[0]["developer_n"]
    if args.figure is not None:
        render(summary, args.figure)
    print(f"Replayed {len(summary)} dashboard ablations on {repository_count} {args.study} snapshots")


if __name__ == "__main__":
    main()
