"""Run and report the 12-repository knowledge-transfer evaluation."""
from __future__ import annotations

import argparse
from collections import defaultdict
from pathlib import Path
from shutil import copyfile
from statistics import mean
from tempfile import TemporaryDirectory
import time

from evaluation.common import compare_exports
from evaluation.knowledge_transfer import transfer_judge as judge
from evaluation.reference_sources import ROOT

MODEL = "gemini-3.1-flash-lite"
SETTINGS = dict(k=1, threshold=.1, seed=42, similarity_weight=1, coverage_weight=1)
READINESS_VARIANTS = {"readiness": [0, 0, 1]}

LABELS = {
    "readiness": "Recipient readiness",
    "most_active": "Most-active baseline",
    "contribution": "Largest contribution gain",
    "coverage": "Largest relative coverage growth",
    "combined": "Semantic similarity + coverage growth",
    "random": "Seeded random",
}


def evaluate(source, study, rpm):
    data = judge.read(source)
    settings = {**SETTINGS, "readiness_variants": READINESS_VARIANTS}
    if not (study / "manifest.json").exists():
        judge.prepare(data, study, **settings, use_rating_sentinel=True)
    protocol = judge.read(study / "protocol.json")
    if protocol["settings"] != settings or protocol["source_hash"] != judge.digest(data):
        raise ValueError(f"Study settings or capture changed: {study}")
    print(f"Scoring {study.name}", flush=True)
    previous_pending = None
    retries = 0
    while True:
        try:
            judge.run(study, MODEL, rpm)
            break
        except Exception as error:
            pending = tuple(judge.report(study)["pending_cases"])
            retries = retries + 1 if pending == previous_pending else 1
            previous_pending = pending
            if retries == 3:
                raise
            print(f"{study.name}: {type(error).__name__}; retrying at {pending[:1]}", flush=True)
            time.sleep(5)
    print(f"{study.name}: {len(judge.report(study)['pending_cases'])} pending", flush=True)


def aggregate(directory):
    grouped = defaultdict(list)
    repositories = {}
    for path in sorted(directory.glob("*/summary.json")):
        summary = judge.read(path)
        repo = path.parent.name
        empty = not summary["models"] and not summary["per_case"] and summary["no_eligible_candidates"]
        if ((summary["models"] != [MODEL] and not empty)
                or summary["pending_cases"]):
            raise ValueError(f"Incomplete or incompatible study: {path}")
        repositories[repo] = {
            "empty_components": len(summary["no_eligible_candidates"]),
            "methods": summary["methods"],
        }
        for row in summary["per_case"]:
            grouped[row["method"]].append(row)
    if not repositories:
        raise ValueError(f"No completed repositories in {directory}")
    metrics = {}
    for method, rows in sorted(grouped.items()):
        scores = [row["mean_suitability"] for row in rows if row["mean_suitability"] is not None]
        metrics[method] = {
            "components": len(rows),
            "suitable": sum(int(row["suitable_fraction_all"]) for row in rows),
            "mean_suitability": mean(scores) if scores else None,
            "abstentions": sum(row["abstentions"] for row in rows),
        }
    return {"repositories": repositories, "methods": metrics}


def prepare_replay(saved, study):
    copyfile(saved / "cohort.json", study / "cohort.json")
    for source in sorted((saved / "judgments").iterdir()):
        destination = study / "judgments" / source.name
        protocol = judge.read(source / "protocol.json")
        settings = protocol["settings"]
        if settings != {**SETTINGS, "readiness_variants": READINESS_VARIANTS}:
            raise ValueError(f"Historical transfer rule differs for {source.name}")
        judge.prepare(judge.read(source / "capture.json"), destination,
                      targets=protocol["targets"],
                      use_rating_sentinel=protocol.get("use_rating_sentinel", False),
                      **settings)
        manifest = judge.read(source / "manifest.json")
        if judge.read(destination / "manifest.json") != manifest:
            raise ValueError(f"Regenerated transfer packets differ for {source.name}")
        for case in manifest["cases"]:
            judgment = source / case / "judgment.json"
            if judgment.is_file():
                copyfile(judgment, destination / case / judgment.name)


def report(study, output):
    cohort = judge.read(study / "cohort.json")
    directories = study / "judgments"
    wanted = {row["name"]: row for row in cohort}
    if len(wanted) != 12:
        raise ValueError("Expected the frozen 12-repository cohort")
    processed = {path.parent.name for path in directories.glob("*/manifest.json")}
    if processed != set(wanted):
        raise ValueError(f"Expected all 12 repositories. Missing: {sorted(set(wanted) - processed)}")
    no_candidate, total_cases = 0, 0
    for name, row in wanted.items():
        current = directories / name
        manifest = judge.checked_study(current)
        capture = judge.read(current / "capture.json")
        if capture["provenance"]["snapshot"] != row["snapshot"]:
            raise ValueError(f"Snapshot differs for {name}")
        verified = judge.report(current)
        if verified["pending_cases"] or verified["skipped_methods"]:
            raise ValueError(f"Pending judgments or skipped strategies for {name}")
        if verified["models"] not in ([], [MODEL]):
            raise ValueError(f"Unexpected judge model for {name}")
        total_cases += len(manifest["cases"])
        no_candidate += len(verified["no_eligible_candidates"])
    summary = aggregate(directories)
    methods = summary["methods"]
    scored = total_cases - no_candidate
    if not scored or set(methods) != set(LABELS) or any(value["components"] != scored for value in methods.values()):
        raise ValueError("The strategies do not share an identical scored cohort")
    overlap = [row["repository"] for row in cohort if row["used_in_original_tuning"]]
    eligibility_note = ("One component had no eligible recipient." if no_candidate == 1
                        else f"{no_candidate} components had no eligible recipient.")
    lines = [
        r"\begin{table*}[t]",
        r"\centering",
        r"\small",
        rf"\caption{{Knowledge-transfer recommendation strategies on the reconstructed historical cohort. "
        rf"We processed {len(cohort)} repositories and scored {scored} components. "
        rf"{eligibility_note} A suitable first recommendation "
        r"scored at least 4 out of 5. Abstentions are included in the suitability-rate denominator.}",
        r"\label{tab:historical-knowledge-transfer}",
        r"\begin{tabular}{lrrrr}",
        r"\hline",
        r"Strategy & Suitable first picks & Suitability rate & Mean score (out of 5) & Abstentions \\",
        r"\hline",
    ]
    best = max(row["suitable"] for row in methods.values())
    for key, label in LABELS.items():
        data = methods[key]
        suitable = data["suitable"]
        rate = fr"{100 * suitable / scored:.1f}\%"
        count = f"{suitable}/{scored}"
        score = f"{data['mean_suitability']:.2f}" if data["mean_suitability"] is not None else "--"
        if suitable == best:
            count, rate = fr"\textbf{{{count}}}", fr"\textbf{{{rate}}}"
        lines.append(f"{label} & {count} & {rate} & {score} & {data['abstentions']}" + r" \\")
    lines.extend([r"\hline", r"\end{tabular}", r"\end{table*}"])
    output.mkdir(parents=True, exist_ok=True)
    path = output / "recommendation_strategies.tex"
    path.write_text("\n".join(lines) + "\n")
    judge.write(output / "verified_summary.json", {**summary, "cohort_repositories": len(cohort),
                "total_components": total_cases, "scored_components": scored,
                "no_eligible_components": no_candidate, "original_tuning_overlap": overlap})
    return scored


def replay(saved, output):
    """Rebuild and verify the published transfer results from archived judgments."""
    if output.exists():
        raise ValueError(f"Replay output already exists. Choose another --output directory ({output})")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent, prefix=".transfer-replay-") as directory:
        work = Path(directory)
        study, destination = work / "study", work / "results"
        study.mkdir()
        prepare_replay(saved, study)
        scored = report(study, destination)
        for summary in sorted((study / "judgments").glob("*/summary.json")):
            generated = summary.parent
            compare_exports(saved / "judgments" / generated.name, generated, ("summary.json", "per_case.csv"))
            result = destination / "judgments" / generated.name
            result.mkdir(parents=True)
            for name in ("summary.json", "per_case.csv"):
                copyfile(generated / name, result / name)
        compare_exports(saved, destination, ("verified_summary.json", "recommendation_strategies.tex"))
        for name in ("cohort.json", "method.md", "final-suitability-492.png"):
            copyfile(saved / name, destination / name)
        destination.rename(output)
    return scored


def main(argv=None):
    from evaluation.replay_bundle import BUNDLE_SHA256, fetch

    parser = argparse.ArgumentParser(description="Reproduce the published 12-repository transfer scores offline.")
    parser.add_argument("--archive", default=str(ROOT / "results/evaluation-inputs.zip"),
                        help="Path or HTTPS URL of the frozen evaluation ZIP")
    parser.add_argument("--inputs", type=Path, default=ROOT / "results/evaluation_inputs")
    parser.add_argument("--output", type=Path, default=ROOT / "results/reproduced_transfer_readiness")
    parser.add_argument("--root", type=Path, help="Report an already prepared local judgment directory")
    args = parser.parse_args(argv)
    if args.root is not None:
        print(f"Verified {report(args.root, args.root)} scored components")
        return
    try:
        fetch(args.archive, args.inputs, BUNDLE_SHA256)
        scored = replay(args.inputs / "transfer_readiness", args.output)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")
    print(f"Verified {scored} scored components. Results written to {args.output}")


if __name__ == "__main__":
    main()
