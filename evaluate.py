"""Evaluate the multi-signal bus factor against a commit-only baseline.

Place this file in the project's `evaluation/` folder and run it from the
project root, for example:

    python evaluation/evaluate.py --repo pallets-flask

Inputs (paths can be changed with command-line options):
    dataset/output/<repo>.json            commits, PRs, issues export
    dataset/truck_factors.json            published truck factors (ground truth)
    dataset/historical_structures/...     optional file list at the cutoff date

Outputs (written to results/):
    tf_comparison.csv   Experiment 1: published vs baseline vs ours
    ablation.csv        Experiment 2: effect of removing each signal
    <repo>_details.json full per-repo numbers, for checking or charts

Uses only the Python standard library, so no installs are needed.
"""

import argparse
import csv
import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

# Weights for the multi-signal knowledge score (our method). Change these to
# test other weightings; they are a starting assumption, not learned values.
WEIGHTS = {"commits": 1.0, "prs_opened": 1.0, "pr_comments": 0.5}

# Ablation runs: each name maps to the signals that stay switched on.
ABLATIONS = {
    "All signals": ["commits", "prs_opened", "pr_comments"],
    "Without PRs opened": ["commits", "pr_comments"],
    "Without PR comments": ["commits", "prs_opened"],
    "Commits only": ["commits"],
}

# Avelino et al. degree-of-authorship constants and thresholds.
DOA_BASE, DOA_FA, DOA_DL, DOA_AC = 3.293, 1.098, 0.164, 0.321
DOA_MIN_ABSOLUTE = 3.293     # an author's DOA must reach at least this
RELATIVE_THRESHOLD = 0.75    # and be at least 75% of the file's top score
COVERAGE_LIMIT = 0.5         # stop when more than 50% of files are orphaned

# Same cutoff dates extract_repos.py uses for the published values.
CUTOFFS = {True: "2017-01-22T23:59:59+00:00", False: "2015-08-25T23:59:59+00:00"}

# Field names tried, in order, because export formats vary.
DATE_KEYS = ("date", "committed_date", "commit_date", "author_date",
             "authored_date", "timestamp", "created_at")
TF_KEYS = ("truck_factor", "truckFactor", "tf", "TF")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def normalize_email(value):
    """Trim and lowercase an email, the same way developers.py does."""
    return (value or "").strip().lower()


def parse_date(record):
    """Return the first parseable date in a record as a UTC datetime, or None."""
    for key in DATE_KEYS:
        value = record.get(key)
        if not value:
            continue
        try:
            if isinstance(value, (int, float)):
                return datetime.fromtimestamp(value, tz=timezone.utc)
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except (ValueError, OSError, OverflowError):
            continue
    return None


def before_cutoff(record, cutoff):
    """Keep a record if it has no date or is on/before the cutoff."""
    if cutoff is None:
        return True
    date = parse_date(record)
    return date is None or date <= cutoff


def read_json(path):
    """Read a UTF-8 JSON file."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Step 1: turn the export into per-developer, per-file activity
# ---------------------------------------------------------------------------

def collect_activity(data, cutoff, allowed_files=None):
    """Build activity tables from the repository export.

    Returns a dict with:
        commits[file][dev]      number of commits by dev that changed file
        prs_opened[file][dev]   PRs opened by dev whose commits changed file
        pr_comments[file][dev]  comments by dev on PRs that changed file
        first_author[file]      developer of the earliest commit to file
        notes                   counts of skipped records, for the report
    A developer is identified by normalized commit email, as in developers.py.
    """
    commits = defaultdict(lambda: defaultdict(int))
    prs_opened = defaultdict(lambda: defaultdict(int))
    pr_comments = defaultdict(lambda: defaultdict(int))
    first_seen = {}      # file -> (sort key, dev) of the earliest commit
    notes = defaultdict(int)

    # Gather repository commits plus commits inside PRs, de-duplicated by hash.
    all_commits = list(data.get("commits") or [])
    for pr in data.get("prs") or []:
        all_commits.extend(pr.get("commits") or [])
    seen = set()
    for order, commit in enumerate(all_commits):
        commit_hash = commit.get("commit_hash")
        if commit_hash in seen:
            continue
        if commit_hash:
            seen.add(commit_hash)
        if not before_cutoff(commit, cutoff):
            notes["commits_after_cutoff"] += 1
            continue
        dev = normalize_email(commit.get("author_email"))
        if not dev:
            notes["commits_without_email"] += 1
            continue
        date = parse_date(commit)
        if date is None:
            notes["commits_without_date"] += 1
        # Without dates, fall back to the order in the export.
        sort_key = (date.timestamp() if date else math.inf, order)
        for change in commit.get("changes") or []:
            path = change.get("file")
            if not path or (allowed_files is not None and path not in allowed_files):
                continue
            commits[path][dev] += 1
            if path not in first_seen or sort_key < first_seen[path][0]:
                first_seen[path] = (sort_key, dev)

    # Map GitHub profiles to commit emails so PR activity can be attributed.
    known_devs = {dev for counts in commits.values() for dev in counts}
    id_to_dev = {}
    for commit in all_commits:
        email = normalize_email(commit.get("author_email"))
        github_id = commit.get("author_id") or commit.get("github_id")
        if email and github_id is not None:
            id_to_dev.setdefault(github_id, email)

    def resolve(profile):
        """Return the developer email for a GitHub profile, or None."""
        profile = profile or {}
        email = normalize_email(profile.get("email"))
        if email in known_devs:
            return email
        return id_to_dev.get(profile.get("id"))

    # Attribute PRs and PR comments to the files the PR changed.
    for pr in data.get("prs") or []:
        if not before_cutoff(pr, cutoff):
            notes["prs_after_cutoff"] += 1
            continue
        files = {change.get("file")
                 for commit in pr.get("commits") or []
                 for change in commit.get("changes") or []
                 if change.get("file")}
        if allowed_files is not None:
            files &= allowed_files
        opener = resolve(pr.get("created_by"))
        if opener is None:
            notes["prs_unattributed"] += 1
        else:
            for path in files:
                prs_opened[path][opener] += 1
        for comment in pr.get("comments") or []:
            if not before_cutoff(comment, cutoff):
                continue
            author = resolve(comment.get("author"))
            if author is None:
                notes["pr_comments_unattributed"] += 1
                continue
            for path in files:
                pr_comments[path][author] += 1

    return {
        "commits": commits,
        "prs_opened": prs_opened,
        "pr_comments": pr_comments,
        "first_author": {path: dev for path, (_, dev) in first_seen.items()},
        "notes": dict(notes),
    }


# ---------------------------------------------------------------------------
# Step 2: decide who knows each file
# ---------------------------------------------------------------------------

def baseline_knowers(activity):
    """Commit-only knowers per file, using Avelino's degree of authorship."""
    knowers = {}
    for path, counts in activity["commits"].items():
        total = sum(counts.values())
        creator = activity["first_author"].get(path)
        doa = {}
        for dev, own in counts.items():
            fa = 1 if dev == creator else 0
            dl = own - fa                 # later commits by this developer
            ac = total - own              # commits by everyone else
            doa[dev] = DOA_BASE + DOA_FA * fa + DOA_DL * dl - DOA_AC * math.log(1 + ac)
        top = max(doa.values())
        knowers[path] = {dev for dev, value in doa.items()
                         if value >= DOA_MIN_ABSOLUTE
                         and value >= RELATIVE_THRESHOLD * top}
    return knowers


def scores(activity, signals):
    """Weighted knowledge score per file and developer for chosen signals."""
    totals = defaultdict(lambda: defaultdict(float))
    for signal in signals:
        for path, counts in activity[signal].items():
            for dev, count in counts.items():
                totals[path][dev] += WEIGHTS[signal] * count
    return totals


def multi_signal_knowers(activity, signals, files):
    """Knowers per file: developers within 75% of the file's top score."""
    totals = scores(activity, signals)
    knowers = {}
    for path in files:
        counts = totals.get(path, {})
        top = max(counts.values(), default=0)
        knowers[path] = ({dev for dev, value in counts.items()
                          if value >= RELATIVE_THRESHOLD * top} if top > 0 else set())
    return knowers


def top_knower(activity, signals, path):
    """The single highest-scoring developer for a file (ties by name)."""
    counts = scores(activity, signals).get(path, {})
    if not counts:
        return None
    return min(counts, key=lambda dev: (-counts[dev], dev))


# ---------------------------------------------------------------------------
# Step 3: greedy truck factor and folder risk
# ---------------------------------------------------------------------------

def truck_factor(knowers):
    """Remove top developers until more than 50% of files have no knower.

    Returns (truck factor, list of removed developers in order).
    """
    files = list(knowers)
    if not files:
        return 0, []
    remaining = {path: set(devs) for path, devs in knowers.items()}
    removed = []
    while True:
        orphaned = sum(1 for devs in remaining.values() if not devs)
        if orphaned / len(files) > COVERAGE_LIMIT:
            return len(removed), removed
        load = defaultdict(int)
        for devs in remaining.values():
            for dev in devs:
                load[dev] += 1
        if not load:
            return len(removed), removed
        # Most files first; ties broken by name so runs are repeatable.
        dev = min(load, key=lambda d: (-load[d], d))
        removed.append(dev)
        for devs in remaining.values():
            devs.discard(dev)


def folder_risk(knowers):
    """Folder -> True if one or zero developers know any file in it."""
    by_folder = defaultdict(set)
    for path, devs in knowers.items():
        folder = path.rsplit("/", 1)[0] if "/" in path else "."
        by_folder[folder] |= devs
    return {folder: len(devs) <= 1 for folder, devs in by_folder.items()}


# ---------------------------------------------------------------------------
# Step 4: run the experiments for one repository
# ---------------------------------------------------------------------------

def published_tf(project):
    """Find the published truck factor in a truck_factors.json project row."""
    for key in TF_KEYS:
        if key in project:
            return project[key]
    return None


def evaluate_repo(repo, args):
    """Run Experiments 1 and 2 on one repository and return its results."""
    data = read_json(args.export_dir / f"{repo}.json")

    # Look up the published truck factor and cutoff date for this repo.
    project, cutoff = {}, None
    if args.truck_factors.is_file():
        rows = read_json(args.truck_factors).get("projects", [])
        project = next((row for row in rows if row.get("name") == repo), {})
        if project and not args.no_cutoff:
            cutoff = datetime.fromisoformat(
                CUTOFFS[bool(project.get("extension_target"))])

    # Limit to files that existed at the cutoff, when that list is available.
    allowed = None
    structure = args.structures / f"{repo}.json"
    if structure.is_file() and not args.no_cutoff:
        allowed = {path for paths in read_json(structure).values() for path in paths}

    activity = collect_activity(data, cutoff, allowed)
    files = sorted(activity["commits"])

    # Experiment 1: published vs baseline vs ours.
    base_tf, base_removed = truck_factor(baseline_knowers(activity))
    full_knowers = multi_signal_knowers(activity, ABLATIONS["All signals"], files)
    ours_tf, ours_removed = truck_factor(full_knowers)
    published = published_tf(project)

    # Experiment 2: remove one signal at a time and compare with all signals.
    full_risk = folder_risk(full_knowers)
    full_top = {path: top_knower(activity, ABLATIONS["All signals"], path) for path in files}
    ablation = []
    for name, signals in ABLATIONS.items():
        knowers = multi_signal_knowers(activity, signals, files)
        tf, _ = truck_factor(knowers)
        risk = folder_risk(knowers)
        changed = sum(top_knower(activity, signals, path) != full_top[path] for path in files)
        ablation.append({
            "repo": repo,
            "configuration": name,
            "tf": tf,
            "tf_change": tf - ours_tf,
            "files_new_top_knower_pct": round(100 * changed / len(files), 1) if files else 0,
            "folders_flipped": sum(risk[f] != full_risk.get(f) for f in risk),
        })

    return {
        "repo": repo,
        "cutoff": cutoff.isoformat() if cutoff else None,
        "files": len(files),
        "developers": len({d for c in activity["commits"].values() for d in c}),
        "published_tf": published,
        "baseline_tf": base_tf,
        "ours_tf": ours_tf,
        "baseline_error": abs(base_tf - published) if published is not None else None,
        "ours_error": abs(ours_tf - published) if published is not None else None,
        "baseline_removed": base_removed,
        "ours_removed": ours_removed,
        "at_risk_folders": sorted(f for f, risky in full_risk.items() if risky),
        "ablation": ablation,
        "notes": activity["notes"],
    }


def write_csv(path, rows, fields):
    """Write a list of dicts to CSV with the given column order."""
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", action="append", required=True,
                        help="Repository name; repeat for several, e.g. --repo pallets-flask")
    parser.add_argument("--export-dir", type=Path, default=Path("dataset/output"))
    parser.add_argument("--truck-factors", type=Path, default=Path("dataset/truck_factors.json"))
    parser.add_argument("--structures", type=Path,
                        default=Path("dataset/historical_structures/structures"))
    parser.add_argument("--output", type=Path, default=Path("results"))
    parser.add_argument("--no-cutoff", action="store_true",
                        help="Use all activity instead of stopping at the published date")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)

    results = []
    for repo in args.repo:
        try:
            result = evaluate_repo(repo, args)
        except (OSError, ValueError, KeyError) as error:
            print(f"{repo}: FAILED ({error})")
            continue
        results.append(result)
        (args.output / f"{repo}_details.json").write_text(
            json.dumps(result, indent=2) + "\n", encoding="utf-8")
        print(f"\n{repo}: {result['files']} files, {result['developers']} developers, "
              f"cutoff {result['cutoff'] or 'none'}")
        print(f"  Published TF {result['published_tf']}, baseline {result['baseline_tf']}, "
              f"ours {result['ours_tf']}")
        for row in result["ablation"]:
            print(f"  {row['configuration']:<22} TF {row['tf']:<3} change {row['tf_change']:+} "
                  f"new top knower {row['files_new_top_knower_pct']}% "
                  f"folders flipped {row['folders_flipped']}")
        if result["notes"]:
            print("  Skipped: " + ", ".join(f"{k}={v}" for k, v in result["notes"].items()))

    if not results:
        return 1
    write_csv(args.output / "tf_comparison.csv", results,
              ["repo", "published_tf", "baseline_tf", "ours_tf",
               "baseline_error", "ours_error", "files", "developers"])
    write_csv(args.output / "ablation.csv", [row for r in results for row in r["ablation"]],
              ["repo", "configuration", "tf", "tf_change",
               "files_new_top_knower_pct", "folders_flipped"])
    print(f"\nSaved results to {args.output}/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
