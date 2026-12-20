"""Collect a new cohort and run the live RepoAtlas evaluations."""

import argparse
import math
from pathlib import Path
from shutil import copyfile

from dotenv import load_dotenv

from evaluation.reference_sources import ROOT, digest, read, save


def collect_projects(options, output):
    from repo_selection import collection, selection

    screening = output / "screening"
    candidates = list(options.repo)
    if options.candidates:
        candidates.extend(
            line.split("#", 1)[0].strip() for line in options.candidates.read_text().splitlines()
            if line.split("#", 1)[0].strip()
        )
    names = sorted({selection.repository_name(name) for name in candidates}, key=str.casefold)
    if not names:
        raise ValueError("No candidate repositories were supplied.")
    project_types = output / "project_types.json"
    save(project_types, {name: "software" for name in names})
    arguments = ["--cutoff", options.cutoff, "--output", str(screening), "--transport", "graphql",
                 "--project-types", str(project_types)]
    for repository in names:
        arguments.extend(["--repo", repository])
    if selection.main(arguments):
        raise ValueError("Repository screening failed. See the screening report before retrying.")
    selected = screening / "selection.json"
    records = [record for record in read(selected)["repositories"] if record["selected"]]
    if not records:
        raise ValueError("Screening selected no eligible repositories.")

    projects = []
    for record in sorted(records, key=lambda row: row["repository"].casefold()):
        repository = record["repository"]
        namespace = digest([str(output), repository, record["cutoff_at"]])[:12]
        name = f"fresh-{namespace}-{repository.replace('/', '-')}"
        result = collection.collect(record, selected, output, dataset=name)
        projects.append({
            "name": result["dataset"],
            "github_repository": repository,
            "selected_commit": record["snapshot_sha"],
            "cutoff": record["cutoff_at"],
        })
    return projects


def run_signals(projects, output):
    from evaluation.common import bindings
    from evaluation.signal_abalation import dashboard_cohorts, signal

    counts = [dashboard_cohorts.freeze_repository(project) for project in projects]
    dashboard_cohorts.score_collected(counts, output / "dashboard")
    file_level = output / "coverage"
    evidence_dir = file_level / "evidence"
    records = []
    with bindings((signal, {"OUTPUT": file_level, "ANCHOR": file_level})):
        for project in projects:
            name = project["name"]
            run = {"label": "catalog_cutoff", "snapshot": project["selected_commit"],
                   "cutoff": project["cutoff"], "class": "collected_pinned"}
            spec = {
                "name": name, "repository": project["github_repository"], "cohort": "fresh",
                "raw_path": str(ROOT / "dataset/output" / f"{name}.json"),
                "side_path": str(ROOT / "dataset/enrichment" / f"{name}.json"),
                "checkout": str(ROOT / "dataset/cohort_checkouts" / name),
                "runs": [run],
            }
            recovery = signal.recover_one(spec, network=True)
            signal.recover_closures_one(spec)
            signal.recover_proposals_one(spec)
            raw, side, rich, sources = signal.raw_inputs(spec)
            evidence = signal.build_case(spec, run, raw, side, rich, recovery,
                                         sources, signal.load_history(spec))
            signal.save(evidence_dir / name / "catalog_cutoff.json", evidence)
            result = signal.evaluated(evidence)
            signal.save(file_level / "comparisons" / name / "catalog_cutoff.json", result)
            records.append(result)
    exports = signal.exports(records, evidence_dir=evidence_dir)
    signal.write_tables(file_level, signal.summaries(records), exports, prediction_cohort="fresh")


def judge_transfer(projects, output, rpm):
    from evaluation.knowledge_transfer import transfer_judge
    from evaluation.knowledge_transfer.transfer_readiness import aggregate, evaluate

    judgments = output / "judgments"
    for project in projects:
        name = project["name"]
        capture = output / "captures" / f"{name}.json"
        if capture.is_file():
            snapshot = read(capture)["provenance"]["snapshot"]
            if snapshot != project["selected_commit"]:
                raise ValueError(f"Transfer capture differs from the selected snapshot for {name}")
        else:
            transfer_judge.write(capture, transfer_judge.capture(name))
        evaluate(capture, judgments / name, rpm)
    save(output / "summary.json", aggregate(judgments))


def run(options):
    import run_pipeline

    output = options.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    projects = collect_projects(options, output)
    catalog = output / "cohort.json"
    if catalog.is_file() and read(catalog)["projects"] != projects:
        raise ValueError(f"The cohort changed. Choose a new --output directory ({output}).")
    save(catalog, {"projects": projects})

    status = run_pipeline.main(["--dataset", str(catalog), "--provider", "genai", "--skip-enrichment"])
    if status:
        return status
    bus_factor = output / "bus_factor"
    bus_factor.mkdir(exist_ok=True)
    for project in projects:
        comparison = ROOT / "dataset/comparisons" / project["name"] / (project["selected_commit"] + ".json")
        if read(comparison)["truck_factor"].get("status") != "completed":
            raise ValueError(f"Truck-Factor did not complete for {project['github_repository']}. See {comparison}.")
        copyfile(comparison, bus_factor / f"{project['name']}.json")

    run_signals(projects, output / "signal_ablation")
    judge_transfer(projects, output / "transfer_readiness", options.judge_rpm)
    print(f"Fresh evaluation results written to {output}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", action="append", default=[], help="GitHub owner/name candidate; repeat for more")
    parser.add_argument("--candidates", type=Path, help="Text file with one candidate per line")
    parser.add_argument("--cutoff", required=True, help="Common timezone-aware ISO cutoff for repository selection")
    parser.add_argument("--output", type=Path, default=ROOT / "results/fresh_evaluation")
    parser.add_argument("--judge-rpm", type=float, default=12)
    args = parser.parse_args(argv)
    if not args.repo and args.candidates is None:
        parser.error("Provide --repo or --candidates.")
    if not math.isfinite(args.judge_rpm) or args.judge_rpm <= 0:
        parser.error("--judge-rpm must be finite and positive.")
    load_dotenv(ROOT / ".env")
    try:
        return run(args)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
