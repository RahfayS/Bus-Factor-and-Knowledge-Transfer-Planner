import argparse
from collections import defaultdict
import json
from pathlib import Path
import re


DATASET_DIR = Path(__file__).resolve().parents[1] / "dataset"


def normalize_email(value):
    return (value or "").strip().lower()


def gather_authors(data):
    """Return (email-sorted author records, counts of unattributed activity).

    Only commit authors with nonempty emails become records. GitHub activity
    counts refer to the exported comments arrays, not review bodies. If an
    account maps to multiple emails, activity without an exact email match is
    left unattributed rather than counted multiple times.
    """
    authors = {}
    files = defaultdict(set)
    seen_commits = set()
    missing = {"commits_without_email": 0, "prs_opened": 0,
               "pr_comments": 0, "issue_comments": 0}
    commits = list(data.get("commits") or [])
    for pr in data.get("prs") or []:
        commits.extend(pr.get("commits") or [])
    for commit in commits:
        commit_hash = commit.get("commit_hash")
        if commit_hash and commit_hash in seen_commits:
            continue
        if commit_hash:
            seen_commits.add(commit_hash)
        email = normalize_email(commit.get("author_email"))
        if not email:
            missing["commits_without_email"] += 1
            continue
        author = authors.setdefault(email, {
            "name": commit.get("author_name"), "email": email,
            "github_id": None, "files_touched": [], "total_commits": 0,
            "total_prs_opened": 0, "total_pr_comments": 0,
            "total_issue_comments": 0,
        })
        author["total_commits"] += 1
        files[email].update(change["file"] for change in commit.get("changes") or []
                            if change.get("file"))

    # Collect all profile observations before counting, so a later observation
    # with an email can resolve an earlier comment with a private email.
    profiles = []
    for item in [*(data.get("prs") or []), *(data.get("issues") or [])]:
        profiles.append(item.get("created_by") or {})
        profiles.extend(comment.get("author") or {}
                        for comment in item.get("comments") or [])
    ids_by_email = defaultdict(set)
    ids_by_username = defaultdict(set)
    for profile in profiles:
        github_id = profile.get("id")
        if github_id is None:
            continue
        if email := normalize_email(profile.get("email")):
            ids_by_email[email].add(github_id)
        if username := profile.get("username"):
            ids_by_username[username.lower()].add(github_id)

    emails_by_id = defaultdict(set)
    for email, author in authors.items():
        candidates = set(ids_by_email[email])
        noreply = re.fullmatch(r"(?:(\d+)\+)?([^@]+)@users\.noreply\.github\.com", email)
        if noreply:
            if noreply[1]:
                candidates.add(int(noreply[1]))
            else:
                candidates.update(ids_by_username[noreply[2]])
        if len(candidates) == 1:
            github_id = next(iter(candidates))
            author["github_id"] = github_id
            emails_by_id[github_id].add(email)
        author["files_touched"] = sorted(files[email])

    def resolve(profile):
        profile = profile or {}
        email = normalize_email(profile.get("email"))
        if email in authors:
            return authors[email]
        candidates = emails_by_id.get(profile.get("id"), set())
        if len(candidates) == 1:
            return authors[next(iter(candidates))]
        return None

    def count(profile, field, unmatched_field):
        author = resolve(profile)
        if author is None:
            missing[unmatched_field] += 1
        else:
            author[field] += 1

    for pr in data.get("prs") or []:
        count(pr.get("created_by"), "total_prs_opened", "prs_opened")
        for comment in pr.get("comments") or []:
            count(comment.get("author"), "total_pr_comments", "pr_comments")
    for issue in data.get("issues") or []:
        for comment in issue.get("comments") or []:
            count(comment.get("author"), "total_issue_comments", "issue_comments")

    return [authors[email] for email in sorted(authors)], missing


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", help="Dataset repository name, e.g. pallets-flask")
    parser.add_argument("--dataset", type=Path, default=DATASET_DIR / "output",
                        help="Directory containing repository JSON exports")
    parser.add_argument("--output", type=Path, default=DATASET_DIR / "authors",
                        help="Directory for author JSON files")
    args = parser.parse_args()
    if args.repository in {".", ".."} or any(c in args.repository for c in "/\\"):
        parser.error("repository must be a dataset name, not a path")
    source = args.dataset / f"{args.repository}.json"
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        parser.error(f"Could not read {source}: {exc}")
    authors, unmatched = gather_authors(data)
    args.output.mkdir(parents=True, exist_ok=True)
    destination = args.output / f"{args.repository}_authors.json"
    destination.write_text(json.dumps(authors, indent=2, ensure_ascii=False) + "\n",
                           encoding="utf-8")
    print(f"Saved {len(authors)} authors to {destination}")
    print("Unattributed records: " + ", ".join(f"{key}={value}"
                                               for key, value in unmatched.items()))


if __name__ == "__main__":
    main()
