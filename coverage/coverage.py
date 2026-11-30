import json
import math
from pathlib import Path

from config import DATASET_DIR, OUTPUT_DIR, ROOT
from data_preprocessing.developers import gather_authors, normalize_email
from data_preprocessing.reviews import require_review_coverage
from utils import connect_to_db

# python -m coverage.coverage

def _github_usernames(repo: str) -> dict:
    """Resolve GitHub IDs using profile observations in the repository export."""
    with (Path(OUTPUT_DIR) / f"{repo}.json").open(encoding="utf-8") as source:
        data = json.load(source)
    usernames = {}
    for item in [*(data.get("prs") or []), *(data.get("issues") or [])]:
        profiles = [item.get("created_by") or {}]
        profiles.extend(comment.get("author") or {}
                        for comment in item.get("comments") or [])
        profiles.extend(item.get("assignees") or [])
        for profile in profiles:
            if profile.get("id") is not None and profile.get("username"):
                usernames[profile["id"]] = profile["username"]
    return usernames


def component_bus_factor(repo: str, component: str,p: float = 0.5) -> tuple[int, list[str]]:
    """
    Return the fewest top contributors whose cumulative contribution exceeds p.

    Scores are the original normalized fractions from weighted_degree; removals
    are simulated without changing the graph or renormalizing scores. p must be
    in [0, 1). Ties use GitHub ID order. Components without positive scores return
    (0, []). Save the result to results/<repo>/component/<component>.json
    and print the same JSON to the terminal. Contributor identifiers use each
    developer's name, falling back to email and then GitHub username.
    """
    if not math.isfinite(p) or not 0 <= p < 1:
        raise ValueError("p must be a finite contribution fraction in [0, 1)")
    for name, value in (("repo", repo), ("component", component)):
        if not value or value in {".", ".."} or any(c in value for c in "/\\"):
            raise ValueError(f"{name} must be a name, not a path")

    driver = connect_to_db()
    try:
        metadata, _, _ = driver.execute_query("""
            MATCH (c:Component {name: $component})
            WHERE EXISTS { MATCH (c)-[:HAS]->(f:File) WHERE f.id STARTS WITH $repo_prefix }
            RETURN $repo IN coalesce(c.review_repositories, []) AS collected,
                   $repo IN coalesce(c.review_scored_repositories, []) AS scored
        """, component=component, repo=repo, repo_prefix=f"{repo}:")
        if not metadata or any(not row["collected"] or not row["scored"] for row in metadata):
            raise ValueError("Review-aware component scores unavailable; re-enrich, rebuild the graph, and recompute centrality.")
        records, _, _ = driver.execute_query("""
            MATCH (d:Developer)-[r:CONTRIBUTES_TO]->(c:Component {name: $component})
            WHERE EXISTS {
                MATCH (c)-[:HAS]->(f:File)
                WHERE f.id STARTS WITH $repo_prefix
            }
            RETURN d.id AS github_id, d.username AS username,
                   d.name AS name, d.email AS email,
                   r.normalized_score AS contribution
            ORDER BY contribution DESC, github_id ASC, email ASC
        """, component=component, repo_prefix=f"{repo}:")
    finally:
        driver.close()

    selected = []
    scores = []
    for record in records:
        score = record["contribution"]
        if score is None or score == 0:
            continue
        if not math.isfinite(score) or not 0 < score <= 1:
            raise ValueError("Contribution scores must be finite fractions in [0, 1]")
        selected.append(record)
        scores.append(score)
        if math.fsum(scores) > p:
            break

    if selected and math.fsum(scores) <= p:
        raise ValueError("Available contribution scores do not exceed p; recompute centrality")

    usernames_by_id = (
        _github_usernames(repo)
        if any(not (record["name"] or record["email"] or record["username"])
               for record in selected) else {}
    )
    contributors = []
    developers = []
    for record in selected:
        username = record["username"] or usernames_by_id.get(record["github_id"])
        identifier = record["name"] or record["email"] or username
        if not identifier:
            raise ValueError(f"No name, email, or GitHub username found for developer {record['github_id']}")
        contributors.append(identifier)
        developers.append({
            "github_id": record["github_id"],
            "username": username,
            "name": record["name"],
            "email": record["email"],
            "contribution": record["contribution"],
        })

    result = {
        "repo": repo,
        "component": component,
        "p": p,
        "bus_factor": len(contributors),
        "truck_factor_contributors": contributors,
        "developers": developers,
        "contribution_loss": math.fsum(scores),
        "reviews_collected": True,
    }
    destination = Path(ROOT) / "results" / repo / "component" / f"{component}.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    result_json = json.dumps(result, indent=2, ensure_ascii=False)
    destination.write_text(result_json + "\n", encoding="utf-8")
    print(result_json)
    return len(contributors), contributors


def project_contribution_scores(repo: str) -> list[dict]:
    """Return descending project scores from exports, counting each activity once.

    Requires repository output and closure enrichment. All project participants
    are included, including contributors without commits or component matches.
    Known GitHub IDs combine multiple author emails; unresolved emails stay
    separate. Commit counts include repository history and PR commits.
    """
    if not repo or repo in {".", ".."} or any(c in repo for c in "/\\"):
        raise ValueError("repo must be a name, not a path")
    with (Path(OUTPUT_DIR) / f"{repo}.json").open(encoding="utf-8") as source:
        data = json.load(source)
    with (Path(DATASET_DIR) / "enrichment" / f"{repo}.json").open(encoding="utf-8") as source:
        enrichment = json.load(source)
    require_review_coverage(enrichment)

    authors, _ = gather_authors(data)
    ids_by_email = {author["email"]: author["github_id"] for author in authors}
    developers = {}
    fields = ("n_commits", "n_prs_open", "n_prs_close", "n_comments", "n_issue_comments", "n_reviews")

    def developer(profile):
        profile = profile or {}
        email = normalize_email(profile.get("email"))
        github_id = profile.get("id")
        if github_id is None:
            github_id = ids_by_email.get(email)
        if github_id is None and not email:
            raise ValueError("Activity author has neither a GitHub ID nor an email")
        key = ("github", github_id) if github_id is not None else ("email", email)
        entry = developers.setdefault(key, {
            "github_id": github_id, "username": None, "name": None,
            "email": None, "emails": [], **dict.fromkeys(fields, 0),
        })
        for field in ("username", "name"):
            if profile.get(field):
                entry[field] = profile[field]
        if email and email not in entry["emails"]:
            entry["emails"].append(email)
            entry["emails"].sort()
            entry["email"] = entry["emails"][0]
        return entry

    # Register profiles first so commit-only records can inherit names/logins.
    for item in [*(data.get("prs") or []), *(data.get("issues") or [])]:
        profiles = [item.get("created_by") or {}, *(item.get("assignees") or [])]
        profiles.extend(comment.get("author") or {} for comment in item.get("comments") or [])
        for profile in profiles:
            if profile.get("id") is not None or normalize_email(profile.get("email")):
                developer(profile)

    seen_commits = set()
    commits = list(data.get("commits") or [])
    for pr in data.get("prs") or []:
        commits.extend(pr.get("commits") or [])
    for commit in commits:
        commit_hash = commit.get("commit_hash")
        if not commit_hash:
            raise ValueError("Cannot deduplicate a commit without commit_hash")
        if commit_hash in seen_commits:
            continue
        seen_commits.add(commit_hash)
        developer({"email": commit.get("author_email"),
                   "name": commit.get("author_name")})["n_commits"] += 1

    pr_ids = set()
    for collection, comment_field in (("prs", "n_comments"), ("issues", "n_issue_comments")):
        seen_items, seen_comments = set(), set()
        for item in data.get(collection) or []:
            item_id = item.get("id")
            if item_id is None:
                raise ValueError(f"Cannot deduplicate {collection} without an ID")
            if item_id not in seen_items:
                seen_items.add(item_id)
                if collection == "prs":
                    pr_ids.add(item_id)
                    developer(item.get("created_by"))["n_prs_open"] += 1
            for index, comment in enumerate(item.get("comments") or []):
                # Older exports may lack comment IDs; preserve separate entries
                # while deduplicating repeated copies of the same parent record.
                key = ("id", comment["id"]) if comment.get("id") is not None else ("position", item_id, index)
                if key not in seen_comments:
                    seen_comments.add(key)
                    developer(comment.get("author"))[comment_field] += 1

    seen_closures = set()
    for pr in enrichment.get("prs") or []:
        pr_id = pr.get("id")
        if pr_id in pr_ids and pr_id not in seen_closures and pr.get("closed_by"):
            seen_closures.add(pr_id)
            developer(pr["closed_by"])["n_prs_close"] += 1

    seen_reviews = set()
    for pr in enrichment.get("prs") or []:
        if pr["id"] not in pr_ids:
            continue
        for review in pr["reviews"]:
            if review["review_id"] not in seen_reviews:
                seen_reviews.add(review["review_id"])
                developer(review["user"])["n_reviews"] += 1

    entries = []
    for entry in developers.values():
        entry["weighted_score"] = (5 * entry["n_commits"] + 4 * entry["n_prs_open"]
                                   + 4 * entry["n_prs_close"] + 2 * entry["n_comments"]
                                   + entry["n_issue_comments"] + 3 * entry["n_reviews"])
        if entry["weighted_score"] > 0:
            entries.append(entry)
    total = sum(entry["weighted_score"] for entry in entries)
    for entry in entries:
        entry["contribution"] = entry["weighted_score"] / total
    return sorted(entries, key=lambda entry: (
        -entry["weighted_score"], entry["github_id"] is None,
        entry["github_id"] if entry["github_id"] is not None else 0, entry["email"] or "",
    ))


def project_bus_factor(repo: str, p: float = 0.5) -> tuple[int, list[str]]:
    """Print and save project scores and greedy bus factor to results/<repo>/project.json."""
    if not math.isfinite(p) or not 0 <= p < 1:
        raise ValueError("p must be a finite contribution fraction in [0, 1)")
    entries = project_contribution_scores(repo)
    selected = []
    for entry in entries:
        selected.append(entry)
        if math.fsum(item["contribution"] for item in selected) > p:
            break
    contributors = [entry["name"] or entry["email"] or entry["username"]
                    or str(entry["github_id"]) for entry in selected]
    result = {
        "repo": repo, "p": p, "bus_factor": len(selected),
        "truck_factor_contributors": contributors, "developers": selected,
        "contribution_loss": math.fsum(entry["contribution"] for entry in selected),
        "weights": {"commits": 5, "prs_open": 4, "prs_close": 4,
                    "comments": 2, "issue_comments": 1, "reviews": 3},
        "reviews_collected": True,
        "project_contribution_scores": entries,
    }
    destination = Path(ROOT) / "results" / repo / "project.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    result_json = json.dumps(result, indent=2, ensure_ascii=False)
    destination.write_text(result_json + "\n", encoding="utf-8")
    print(result_json)
    return len(selected), contributors


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Calculate project or component bus factor")
    parser.add_argument("repo", help="Repository dataset name")
    parser.add_argument("--component", help="Component name; omit for project-wide scores")
    parser.add_argument("--p", type=float, default=0.5, help="Contribution loss fraction (default: 0.5)")
    args = parser.parse_args()
    if args.component:
        component_bus_factor(args.repo, args.component, args.p)
    else:
        project_bus_factor(args.repo, args.p)
