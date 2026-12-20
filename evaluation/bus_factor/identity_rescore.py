"""Score developer identities and bus-factor counts on the same verified midpoint cohort."""

import argparse
import csv
import json
from copy import deepcopy
from pathlib import Path
from statistics import mean

from evaluation.bus_factor.reference import selection_metrics


METHODS = ("knowledge", "truck_factor")
ROOT = Path(__file__).resolve().parents[2]
FROZEN = ROOT / "results/evaluation/knowledge_coverage/comparisons"
OUTPUT = FROZEN.parent / "identity_rescore"
LEDGER = Path(__file__).with_name("identity_rescore_evidence.json")


def read_json(path):
    return json.loads(path.read_text())


def verified_reference(record, evidence):
    reference = deepcopy(record["reference"])
    expected_reason = evidence.get("expected_reference_reason")
    if "reference_people" in evidence:
        if reference.get("reason") != expected_reason:
            raise ValueError(f"{record['repository']}: frozen reference reason changed")
        people = evidence["reference_people"]
        ids = [person["person_id"] for person in people]
        if not ids or len(ids) != len(set(ids)):
            raise ValueError(f"{record['repository']}: invalid reference set")
        reference.update(eligible=True, reason=None, people=people, actor_to_person={})

    alias_map = reference.setdefault("actor_to_person", {})
    for proof in evidence.get("aliases", []):
        for actor in proof["actors"]:
            if reference["eligible"] and actor in alias_map and alias_map[actor] != proof["person_id"]:
                raise ValueError(f"{record['repository']}: conflicting alias {actor}")
            alias_map[actor] = proof["person_id"]
    return reference


def score(record, evidence):
    reference = verified_reference(record, evidence)
    selections = deepcopy(record["selections"])
    for method, resolutions in evidence.get("native_members", {}).items():
        selection = selections[method]
        unresolved = selection["unresolved_units"]
        for resolution in resolutions:
            matches = [unit for unit in unresolved if unit["name"] == resolution["name"]]
            if len(matches) != 1:
                raise ValueError(f"{record['repository']}: native member changed")
            unresolved.remove(matches[0])
            selection["units"].append({"actor_ids": [resolution["person_id"]]})

    return {
        method: selection_metrics(selections[method], reference, record["numeric_label"])
        for method in METHODS
    }


def replay(comparisons, output):
    ledger = read_json(LEDGER)["repositories"]
    rows = []
    for path in sorted(comparisons.glob("*/month_midpoint.json")):
        r = read_json(path)
        old = r["metrics"]
        evidence = ledger.get(path.parent.name, {})
        if evidence.get("strength") == "corroborated_handle":
            continue
        if not all(old[m]["numeric_eligible"] for m in METHODS):
            continue
        new = score(r, evidence)
        if not all(new[m]["developer_eligible"] for m in METHODS):
            continue
        original_eligible = all(old[m]["developer_eligible"] for m in METHODS)
        row = {
            "repository": r["repository"],
            "snapshot": r["run"]["snapshot"],
            "reference_bus_factor": r["numeric_label"],
            "evidence_strength": evidence.get("strength", "frozen"),
        }
        for method in METHODS:
            if new[method]["native_bus_factor"] != old[method]["native_bus_factor"]:
                raise ValueError(f"{r['repository']}: frozen count changed")
            for metric in ("f1", "precision", "recall", "exact_set"):
                if original_eligible and new[method][metric] != old[method][metric]:
                    raise ValueError(f"{r['repository']}: original {method} {metric} drifted")
                row[f"{method}_{metric}"] = new[method][metric]
            row[f"{method}_bus_factor"] = new[method]["native_bus_factor"]
            row[f"{method}_count_absolute_error"] = new[method]["numeric_absolute_error"]
        rows.append(row)

    if not rows:
        raise ValueError(f"No verified paired comparisons found in {comparisons}")
    rows.sort(key=lambda row: row["repository"].casefold())
    summary = {
        "repository_count": len(rows),
        "repositories": [row["repository"] for row in rows],
        "methods": {
            method: {
                "macro_f1": mean(row[f"{method}_f1"] for row in rows),
                "macro_precision": mean(row[f"{method}_precision"] for row in rows),
                "macro_recall": mean(row[f"{method}_recall"] for row in rows),
                "exact_developer_sets": sum(row[f"{method}_exact_set"] for row in rows),
                "exact_counts": sum(row[f"{method}_count_absolute_error"] == 0 for row in rows),
                "count_mae": mean(row[f"{method}_count_absolute_error"] for row in rows),
            }
            for method in METHODS
        },
    }
    output.mkdir(parents=True, exist_ok=True)
    with (output / "per_repository.csv").open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--output", type=Path, default=OUTPUT)
    print(json.dumps(replay(FROZEN, args.parse_args().output), indent=2))


if __name__ == "__main__":
    main()
