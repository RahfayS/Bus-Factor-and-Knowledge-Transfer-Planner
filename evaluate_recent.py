"""Evaluate commit-only vs multi-signal knowledge on recent GitHub data.

Run after collect_recent.py, from the project's top folder:

    python evaluate_recent.py
    python evaluate_recent.py --split-months 6

The idea: use the first part of the window (training period, default 12
months) to decide who knows each file, then check those picks against what
really happened afterwards (test period, default the last 6 months). No old
paper is needed for the answer key.

Answer keys ("ground truth") for each file changed in the test period:
    future_authors    people who committed to the file afterwards
    future_reviewers  people who reviewed or merged PRs touching it afterwards
                      (not counting the PR's own author)
    future_either     either of the two above
    codeowners        owners named in the repo's CODEOWNERS file (only repos
                      with per-folder owners; team handles and the catch-all
                      "*" rule are ignored)

Methods compared:
    Baseline (DOA)    Avelino et al.'s commit-only degree of authorship
    Commits only      our scoring rule, commits as the only signal
    Multi-signal      our scoring rule with all signals

Outputs, in results_recent/:
    summary.csv       accuracy of each method on each answer key
    ablation.csv      what changes when one signal is removed
    truck_factor.csv  truck factor and key people per repo and method
    details.json      everything above in one file

Uses only the Python standard library.
"""

import argparse
import csv
import fnmatch
import json
import math
import random
import re
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

# Weight of one event of each signal in the multi-signal score. These are
# assumptions; --equal-weights reruns everything with every weight set to 1.
WEIGHTS = {
    "commits": 1.0,          # a commit that changed the file
    "prs_opened": 1.0,       # authored a PR that changed the file
    "reviews": 1.0,          # submitted a review on a PR that changed the file
    "merges": 1.0,           # merged a PR that changed the file
    "review_comments": 0.5,  # inline review comment on the file itself
    "pr_comments": 0.5,      # conversation comment on a PR that changed the file
    "issue_comments": 0.25,  # comment on an issue that such a PR closed
}
# The weights RepoAtlas uses in the final report (Table: Developer Activity
# Signals and Assigned Weights). Merges stand in for "PR closures"; RepoAtlas
# has no inline-review-comment signal, so it is switched off (weight 0).
REPOATLAS_WEIGHTS = {
    "commits": 5.0, "prs_opened": 4.0, "merges": 4.0, "reviews": 3.0,
    "pr_comments": 2.0, "issue_comments": 1.0, "review_comments": 0.0,
}
SIGNAL_NAMES = {
    "commits": "Commits", "prs_opened": "PRs opened", "reviews": "Reviews",
    "merges": "Merges", "review_comments": "Inline review comments",
    "pr_comments": "PR comments", "issue_comments": "Linked issue comments",
}

# Avelino et al. degree-of-authorship constants and thresholds.
DOA_BASE, DOA_FA, DOA_DL, DOA_AC = 3.293, 1.098, 0.164, 0.321
RELATIVE_THRESHOLD = 0.75   # a knower scores at least 75% of the file's top
COVERAGE_LIMIT = 0.5        # truck factor: stop when >50% of files orphaned
BOOTSTRAP_ROUNDS = 1000
NOREPLY = re.compile(r"^(?:\d+\+)?([^@]+)@users\.noreply\.github\.com$")


# ---------------------------------------------------------------------------
# Step 1: turn the collected JSON into dated events
# ---------------------------------------------------------------------------

def parse_date(value):
    """ISO date string -> aware datetime (None stays None)."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def commit_identity(commit):
    """Best identity for a commit author: login, noreply login, or email."""
    if commit.get("login"):
        return commit["login"].lower()
    match = NOREPLY.match(commit.get("email") or "")
    if match:
        return match.group(1).lower()
    return commit.get("email") or None


def build_events(data):
    """Return a list of (person, date, signal, files) events."""
    events = []
    for commit in data["commits"]:
        person = commit_identity(commit)
        if person:
            events.append((person, parse_date(commit["date"]), "commits",
                           tuple(commit["files"])))
    for pr in data["prs"]:
        files = tuple(pr["files"])
        if not files:
            continue
        if pr.get("author"):
            events.append((pr["author"], parse_date(pr["created_at"]), "prs_opened", files))
        if pr.get("merged_by") and pr.get("merged_at"):
            events.append((pr["merged_by"], parse_date(pr["merged_at"]), "merges", files))
        for review in pr["reviews"]:
            if review["login"] == pr.get("author") or not review.get("date"):
                continue  # replies by the author to their own PR are not reviews
            events.append((review["login"], parse_date(review["date"]), "reviews", files))
            for path in review["comment_paths"]:
                events.append((review["login"], parse_date(review["date"]),
                               "review_comments", (path,)))
        for comment in pr["comments"]:
            events.append((comment["login"], parse_date(comment["date"]),
                           "pr_comments", files))
        for comment in pr["issue_comments"]:
            events.append((comment["login"], parse_date(comment["date"]),
                           "issue_comments", files))
    return [e for e in events if e[0] and e[1]]


def score_table(events, signals, weights):
    """file -> person -> weighted score, using only the chosen signals."""
    table = defaultdict(lambda: defaultdict(float))
    for person, _, signal, files in events:
        if signal in signals:
            for path in files:
                table[path][person] += weights[signal]
    return table


# ---------------------------------------------------------------------------
# Step 2: who knows each file (per method)
# ---------------------------------------------------------------------------

def rank(scores):
    """People sorted by score, highest first; ties broken by name."""
    return sorted(scores, key=lambda person: (-scores[person], person))


def relative_knowers(scores):
    """Everyone within 75% of the top score (empty if nobody scores)."""
    top = max(scores.values(), default=0)
    return {p for p, s in scores.items() if top > 0 and s >= RELATIVE_THRESHOLD * top}


def doa_knowers(train_events, creators):
    """Baseline: Avelino's degree of authorship from commits only.

    Returns file -> (set of authors, ordered list of people by DOA).
    """
    counts = defaultdict(lambda: defaultdict(int))
    for person, _, signal, files in train_events:
        if signal == "commits":
            for path in files:
                counts[path][person] += 1
    result = {}
    for path, per_person in counts.items():
        creator = creators.get(path)
        total = sum(per_person.values())
        doa = {}
        for person, own in per_person.items():
            fa = 1 if person == creator else 0
            doa[person] = (DOA_BASE + DOA_FA * fa + DOA_DL * own
                           - DOA_AC * math.log(1 + total - own))
        top = max(doa.values())
        authors = {p for p, v in doa.items()
                   if v >= DOA_BASE and v >= RELATIVE_THRESHOLD * top}
        result[path] = (authors, rank(doa))
    return result


def signal_knowers(train_events, signals, weights):
    """Our rule: weighted score, knowers within 75% of the top."""
    table = score_table(train_events, signals, weights)
    return {path: (relative_knowers(scores), rank(scores))
            for path, scores in table.items()}


# ---------------------------------------------------------------------------
# Step 3: answer keys
# ---------------------------------------------------------------------------

def future_truth(test_events, data, split):
    """Future authors and future reviewers/mergers for each file."""
    authors, reviewers = defaultdict(set), defaultdict(set)
    for person, _, signal, files in test_events:
        if signal == "commits":
            for path in files:
                authors[path].add(person)
    for pr in data["prs"]:
        for review in pr["reviews"]:
            date = parse_date(review.get("date"))
            if date and date >= split and review["login"] != pr.get("author"):
                for path in pr["files"]:
                    reviewers[path].add(review["login"])
        merged = parse_date(pr.get("merged_at"))
        if merged and merged >= split and pr.get("merged_by") \
                and pr["merged_by"] != pr.get("author"):
            for path in pr["files"]:
                reviewers[path].add(pr["merged_by"])
    either = defaultdict(set)
    for table in (authors, reviewers):
        for path, people in table.items():
            either[path] |= people
    return {"future_authors": dict(authors), "future_reviewers": dict(reviewers),
            "future_either": dict(either)}


def parse_codeowners(text):
    """Return (pattern, [individual logins]) rules; teams and '*' dropped."""
    rules = []
    for line in (text or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        pattern, *owners = line.split()
        people = [o[1:].lower() for o in owners
                  if o.startswith("@") and "/" not in o]  # drop @org/team
        rules.append((pattern, people))
    return rules


def codeowners_match(pattern, path):
    """Simplified CODEOWNERS (gitignore-style) path matching."""
    anchored = pattern.startswith("/") or "/" in pattern.rstrip("/")
    core = pattern.strip("/")
    if not core:
        return False
    if anchored:
        return (fnmatch.fnmatch(path, core) or path.startswith(core + "/")
                or fnmatch.fnmatch(path, core + "/*"))
    parts = path.split("/")
    return any(fnmatch.fnmatch(part, core) for part in parts)


def codeowners_truth(text, files):
    """file -> owners, using the last matching rule (as GitHub does)."""
    rules = parse_codeowners(text)
    truth = {}
    for path in files:
        owners = None
        for pattern, people in rules:
            if pattern == "*":
                continue  # a catch-all owner says nothing about expertise
            if codeowners_match(pattern, path):
                owners = people
        if owners:
            truth[path] = set(owners)
    return truth


# ---------------------------------------------------------------------------
# Step 4: scoring a method against an answer key
# ---------------------------------------------------------------------------

def per_file_scores(prediction, truth, files):
    """For each file: (top-1 hit, precision, recall, F1, has prediction)."""
    rows = []
    for path in files:
        actual = truth[path]
        knowers, ranking = prediction.get(path, (set(), []))
        if not ranking:
            rows.append((0, 0.0, 0.0, 0.0, 0))
            continue
        hits = len(knowers & actual)
        precision = hits / len(knowers) if knowers else 0.0
        recall = hits / len(actual)
        f1 = 2 * precision * recall / (precision + recall) if hits else 0.0
        rows.append((int(ranking[0] in actual), precision, recall, f1, 1))
    return rows


def summarize(rows):
    """Average per-file scores into one row of metrics (as percentages)."""
    n = len(rows)
    if not n:
        return {"files": 0}
    mean = lambda i: round(100 * sum(r[i] for r in rows) / n, 1)
    return {"files": n, "top1_hit_pct": mean(0), "precision_pct": mean(1),
            "recall_pct": mean(2), "f1_pct": mean(3), "coverage_pct": mean(4)}


def bootstrap_diff(rows_a, rows_b, index, seed=0):
    """95% interval for mean(a) - mean(b) over files (paired resampling)."""
    n = len(rows_a)
    if not n:
        return None
    rng = random.Random(seed)
    diffs = []
    for _ in range(BOOTSTRAP_ROUNDS):
        picks = [rng.randrange(n) for _ in range(n)]
        diffs.append(sum(rows_a[i][index] - rows_b[i][index] for i in picks) / n)
    diffs.sort()
    low = diffs[int(0.025 * BOOTSTRAP_ROUNDS)]
    high = diffs[int(0.975 * BOOTSTRAP_ROUNDS) - 1]
    return [round(100 * low, 1), round(100 * high, 1)]


# ---------------------------------------------------------------------------
# Step 5: truck factor (descriptive)
# ---------------------------------------------------------------------------

def truck_factor(prediction, files):
    """Greedy removal until more than half the files have no knower.

    `files` fixes the set of files every method is judged on, so methods
    that cover more files are not given a larger truck factor for that alone.
    """
    remaining = {path: set(prediction.get(path, (set(), []))[0]) for path in files}
    removed = []
    while remaining:
        orphaned = sum(1 for k in remaining.values() if not k)
        if orphaned / len(remaining) > COVERAGE_LIMIT:
            break
        load = defaultdict(int)
        for knowers in remaining.values():
            for person in knowers:
                load[person] += 1
        if not load:
            break
        person = min(load, key=lambda p: (-load[p], p))
        removed.append(person)
        for knowers in remaining.values():
            knowers.discard(person)
    return len(removed), removed


# ---------------------------------------------------------------------------
# Running everything for one repository
# ---------------------------------------------------------------------------

def evaluate(path, args, weights):
    """All experiments for one collected repository file."""
    data = json.loads(path.read_text(encoding="utf-8"))
    repo = data["repository"]
    until = parse_date(data["until"])
    split = until - timedelta(days=round(args.split_months * 30.44))
    # Old PRs can show up in the data because GitHub counts any later change
    # (a label, a lock) as an update. Only events inside the window count.
    since = parse_date(data["since"])
    events = [e for e in build_events(data) if since <= e[1] <= until]
    train = [e for e in events if e[1] < split]
    test = [e for e in events if e[1] >= split]

    # The file creator's identity, matched to logins where possible.
    creators = {}
    for file_path, info in data["file_creators"].items():
        creators[file_path] = info.get("login") or commit_identity(info)

    # Signals with weight 0 are switched off entirely (not part of the method).
    all_signals = [signal for signal in WEIGHTS if weights.get(signal, 0) > 0]
    methods = {
        "Baseline (DOA)": doa_knowers(train, creators),
        "Commits only": signal_knowers(train, ["commits"], weights),
        "Multi-signal": signal_knowers(train, all_signals, weights),
    }
    truths = future_truth(test, data, split)
    if data.get("codeowners"):
        known = {p for e in train for p in e[3]}
        owners = codeowners_truth(data["codeowners"], known)
        if len(owners) >= 20:  # only a real per-folder CODEOWNERS file counts
            truths["codeowners"] = owners

    # Files to score: touched in training (any signal) and with an answer.
    trained_files = {p for e in train for p in e[3]}
    summary, ablation, per_rows = [], [], {}
    for truth_name, truth in truths.items():
        files = sorted(f for f in truth if f in trained_files and truth[f])
        for method, prediction in methods.items():
            rows = per_file_scores(prediction, truth, files)
            per_rows[(truth_name, method)] = rows
            summary.append({"repo": repo, "answer_key": truth_name,
                            "method": method, **summarize(rows)})
        # Same comparison restricted to files the baseline can judge, so the
        # multi-signal method is not credited for coverage alone.
        shared = [f for f in files if f in methods["Baseline (DOA)"]]
        shared_rows = {}
        for method, prediction in methods.items():
            shared_rows[method] = per_file_scores(prediction, truth, shared)
            summary.append({"repo": repo, "answer_key": f"{truth_name} (shared files)",
                            "method": method, **summarize(shared_rows[method])})
        summary.append({
            "repo": repo, "answer_key": f"{truth_name} (shared files)",
            "method": "Multi-signal minus Baseline (DOA): 95% CI",
            "top1_hit_pct": bootstrap_diff(shared_rows["Multi-signal"],
                                           shared_rows["Baseline (DOA)"], 0),
            "f1_pct": bootstrap_diff(shared_rows["Multi-signal"],
                                     shared_rows["Baseline (DOA)"], 3),
        })
        full = per_rows[(truth_name, "Multi-signal")]
        for other in ("Baseline (DOA)", "Commits only"):
            summary.append({
                "repo": repo, "answer_key": truth_name,
                "method": f"Multi-signal minus {other}: 95% CI",
                "top1_hit_pct": bootstrap_diff(full, per_rows[(truth_name, other)], 0),
                "f1_pct": bootstrap_diff(full, per_rows[(truth_name, other)], 3),
            })
        # Ablation: drop one signal at a time from the multi-signal method.
        full_metrics = summarize(full)
        for signal in all_signals:
            kept = [s for s in all_signals if s != signal]
            rows = per_file_scores(signal_knowers(train, kept, weights), truth, files)
            metrics = summarize(rows)
            ablation.append({
                "repo": repo, "answer_key": truth_name,
                "removed_signal": SIGNAL_NAMES[signal],
                "train_events": sum(1 for e in train if e[2] == signal),
                "top1_hit_pct": metrics.get("top1_hit_pct"),
                "top1_change": round(metrics.get("top1_hit_pct", 0)
                                     - full_metrics.get("top1_hit_pct", 0), 1),
                "top1_change_95ci": bootstrap_diff(rows, full, 0),
                "f1_pct": metrics.get("f1_pct"),
                "f1_change": round(metrics.get("f1_pct", 0)
                                   - full_metrics.get("f1_pct", 0), 1),
                "f1_change_95ci": bootstrap_diff(rows, full, 3),
            })

    # Truck factor over the same files for every method: files with commits
    # in the training period (the files the commit-only baseline can judge).
    truck, tf_files = [], sorted(methods["Baseline (DOA)"])
    for method, prediction in methods.items():
        size, people = truck_factor(prediction, tf_files)
        active_later = {e[0] for e in test}
        truck.append({"repo": repo, "method": method, "truck_factor": size,
                      "key_people": people,
                      "key_people_active_in_test": sum(p in active_later for p in people)})

    counts = defaultdict(int)
    for e in events:
        counts[e[2]] += 1
    info = {"repo": repo, "since": data["since"], "split": split.isoformat(),
            "until": data["until"], "train_events": len(train),
            "test_events": len(test), "events_by_signal": dict(counts),
            "people": len({e[0] for e in events})}
    return info, summary, ablation, truck


def write_csv(path, rows):
    """Write dict rows to CSV, columns in first-seen order."""
    fields = []
    for row in rows:
        fields += [k for k in row if k not in fields]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: json.dumps(v) if isinstance(v, (list, dict)) else v
                             for k, v in row.items()})


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", type=Path, default=Path("dataset/recent"))
    parser.add_argument("--output", type=Path, default=Path("results_recent"))
    parser.add_argument("--split-months", type=float, default=6,
                        help="Length of the test period at the end (default 6)")
    parser.add_argument("--repoatlas-weights", action="store_true",
                        help="Use the RepoAtlas weights from the report: commits 5, "
                             "PR openings 4, PR closures/merges 4, reviews 3, "
                             "PR comments 2, issue comments 1 (no inline comments)")
    parser.add_argument("--equal-weights", action="store_true",
                        help="Give every signal weight 1 (robustness check)")
    args = parser.parse_args()
    if args.repoatlas_weights:
        weights = dict(REPOATLAS_WEIGHTS)
    elif args.equal_weights:
        weights = {k: 1.0 for k in WEIGHTS}
    else:
        weights = dict(WEIGHTS)

    files = sorted(p for p in args.input.glob("*.json")
                   if not p.name.endswith(".partial.json"))
    if not files:
        parser.error(f"No collected repositories in {args.input}; run collect_recent.py first")
    args.output.mkdir(parents=True, exist_ok=True)

    infos, summary, ablation, truck = [], [], [], []
    for path in files:
        info, s, a, t = evaluate(path, args, weights)
        infos.append(info), summary.extend(s), ablation.extend(a), truck.extend(t)
        print(f"\n== {info['repo']}  ({info['people']} people, "
              f"{info['train_events']} training events, {info['test_events']} test events)")
        for row in s:
            if "files" in row:
                print(f"  {row['answer_key']:<30} {row['method']:<15} files {row['files']:<4} "
                      f"top-1 {row.get('top1_hit_pct')}%  F1 {row.get('f1_pct')}%  "
                      f"coverage {row.get('coverage_pct')}%")
        for row in t:
            print(f"  truck factor {row['method']:<15} {row['truck_factor']}  "
                  f"{', '.join(row['key_people'])}")

    write_csv(args.output / "summary.csv", summary)
    write_csv(args.output / "ablation.csv", ablation)
    write_csv(args.output / "truck_factor.csv", truck)
    (args.output / "details.json").write_text(json.dumps(
        {"weights": weights, "repositories": infos, "summary": summary,
         "ablation": ablation, "truck_factor": truck}, indent=1, default=str))
    print(f"\nSaved results to {args.output}/")


if __name__ == "__main__":
    main()
