"""Export historical GitHub repository structures as folder-to-files JSON.

Requires Git on PATH, no third-party Python packages. Repositories are cloned
only into a temporary directory and deleted even when an error occurs.
"""

import argparse
import json
import os
import subprocess
import tempfile

REPO_OVERRIDES = {
    "sandstorm-io-capnproto": "sandstorm-io/capnproto",
    "junit-team-junit4": "junit-team/junit4",
    "ruby-grape-grape": "ruby-grape/grape",
    "nicolasgramlich-AndEngine": "nicolasgramlich/AndEngine",
    "androidannotations-androidannotations": "androidannotations/androidannotations",
    "SFTtech-openage": "SFTtech/openage",
    "Respect-Validation": "Respect/Validation",
    "ReactiveX-RxJava": "ReactiveX/RxJava",
    "Leaflet-Leaflet": "Leaflet/Leaflet",
}


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def extract_repo(output_dir, project):
    """Save {directory: [immediate file paths]} as JSON; discard clone."""
    name = project["name"]
    github_repo = REPO_OVERRIDES.get(name, name.replace("-", "/", 1))
    url = f"https://github.com/{github_repo}.git"
    cutoff = (
        "2017-01-22T23:59:59+00:00"
        if project["extension_target"]
        else "2015-08-25T23:59:59+00:00"
    )

    structures_dir = os.path.join(output_dir, "structures")
    metadata_dir = os.path.join(output_dir, "metadata")
    os.makedirs(structures_dir, exist_ok=True)
    os.makedirs(metadata_dir, exist_ok=True)

    # Git clones and all repository contents stay inside this temporary folder.
    with tempfile.TemporaryDirectory(prefix="snet_repo_") as tmp:
        repo_dir = os.path.join(tmp, "repo")
        subprocess.run(
            ["git", "clone", "--no-checkout", url, repo_dir], check=True
        )
        branch = git("-C", repo_dir, "symbolic-ref", "refs/remotes/origin/HEAD")
        commit = git(
            "-C", repo_dir, "rev-list", "-1", "--first-parent",
            f"--before={cutoff}", branch,
        )
        if not commit:
            raise RuntimeError(f"No commit before {cutoff}: {name}")

        # Use NUL separators so unusual filenames (e.g. embedded newlines)
        # do not get split into multiple paths.
        raw_paths = subprocess.check_output([
            "git", "-C", repo_dir, "ls-tree", "-r", "--name-only", "-z", commit
        ])
        files = [
            value.decode("utf-8", errors="replace")
            for value in raw_paths.split(b"\0") if value
        ]
        commit_date = git("-C", repo_dir, "show", "-s", "--format=%cI", commit)

        # Group each tracked file under its immediate parent directory.
        # No directories are represented as children; no file is duplicated.
        folders = {}
        for file_path in files:
            folder = os.path.dirname(file_path).replace(os.sep, "/") or "."
            folders.setdefault(folder, []).append(file_path)

        # File lists and folder keys are deterministic for reproducibility.
        folders = {
            folder: sorted(paths)
            for folder, paths in sorted(folders.items())
        }

        structure_path = os.path.join(structures_dir, f"{name}.json")
        with open(structure_path, "w", encoding="utf-8") as f:
            json.dump(folders, f, indent=2, ensure_ascii=False)

        metadata = {
            "dataset_name": name,
            "github_repository": github_repo,
            "github_url": url,
            "cutoff": cutoff,
            "cutoff_is_approximate": True,
            "selected_commit": commit,
            "commit_date": commit_date,
            "reference_branch": branch,
            "file_count": len(files),
            "directory_count": len(folders),
            "structure_file": structure_path,
        }
        with open(
            os.path.join(metadata_dir, f"{name}.json"), "w", encoding="utf-8"
        ) as f:
            json.dump(metadata, f, indent=2, ensure_ascii=False)

    print(
        f"{name}: saved {len(files)} files in {len(folders)} folders "
        "as JSON; temporary clone removed"
    )
    return metadata


def main():
    parser = argparse.ArgumentParser(
        description="Save historical GitHub file paths grouped by directory as JSON"
    )
    parser.add_argument("--dataset", default="dataset/truck_factors.json")
    parser.add_argument("--output", default="dataset/historical_structures")
    parser.add_argument("--repo", help="Optional exact dataset project name")
    args = parser.parse_args()

    with open(args.dataset, "r", encoding="utf-8") as f:
        projects = json.load(f)["projects"]
    if args.repo:
        projects = [p for p in projects if p["name"] == args.repo]
        if not projects:
            parser.error("No matching repository in dataset")

    for project in projects:
        try:
            extract_repo(args.output, project)
        except Exception as exc:
            print(f"FAILED {project['name']}: {exc}")


if __name__ == "__main__":
    main()
