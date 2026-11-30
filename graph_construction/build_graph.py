from config import AUTHOR_DIR,COMPONENTS_DIR,DATASET_DIR, OUTPUT_DIR
from utils import connect_to_db
from data_preprocessing.reviews import require_review_coverage
import json
import os
import re


# python -m graph_construction.build_graph

def valid_developer_email(value):
    """Normalize an email with a local part and a dotted domain; reject malformed values."""
    if not isinstance(value, str):
        return None
    email = value.strip().lower()
    if len(email) > 254 or not re.fullmatch(
        r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", email
    ):
        return None
    local = email.split('@', 1)[0]
    if len(local) > 64 or local.startswith('.') or local.endswith('.') or '..' in local:
        return None
    return email


def create_developer(driver,authors:dict,min_contributions:int = 10):
    """Use GitHub ID when available, otherwise a valid normalized email as identity."""
    email = valid_developer_email(authors.get("email"))
    if email is None:
        return []
    github_id = authors.get("github_id")
    identity = "id: $id" if github_id is not None else "email: $email"
    query = "MERGE (d:Developer {" + identity + "})\n" + """
    SET d.name = $name,
        d.email = $email,
        d.total_commits = $total_commits,
        d.total_prs_opened = $total_prs_opened,
        d.total_pr_comments = $total_pr_comments,
        d.files_touched = $files_touched,
        d.total_issue_comments = $total_issue_comments
    RETURN d
    """

    if (authors["total_commits"] + authors["total_prs_opened"]+authors["total_pr_comments"]) < min_contributions:
        print(f"{authors["name"]} does not have enough contribution, skipping")

    records, summary, keys = driver.execute_query(
        query,
        name=authors["name"],
        id=github_id,
        email=email,
        total_commits=authors["total_commits"],
        total_prs_opened=authors["total_prs_opened"],
        total_pr_comments=authors["total_pr_comments"],
        files_touched=authors["files_touched"],
        total_issue_comments=authors["total_issue_comments"]
    )

    return records


def create_component(driver,component:dict):
    query = """
    MERGE (c:Component {
        name: $name,
        total_files: $total_files
    })
    RETURN c
    """
    records, summary, keys = driver.execute_query(
        query,
        name=component["label"],
        total_files= len(component["nested"])
    )
    return records

def create_pr(driver,pr:dict):
    """Store creator and assignees as GitHub IDs, not nested user maps."""
    query = """
    MERGE (pr:PR {id: $id})
    SET pr.title = $title,
        pr.body = $body,
        pr.created_at = $created_at,
        pr.created_by = $created_by,
        pr.labels = $labels,
        pr.n_comments = $n_comments,
        pr.assignees = $assignees,
        pr.changed_files = $changed_files,
        pr.n_commits = $n_commits,
        pr.additions = $additions,
        pr.deletions = $deletions
    RETURN pr
    """
    records, summary, keys = driver.execute_query(
        query,
        id=pr["id"],
        title=pr["title"],
        body=pr["body"],
        created_at=pr["created_at"],
        created_by=(pr.get("created_by") or {}).get("id"),
        labels=pr["labels"],
        n_comments=len(pr["comments"]),
        assignees=[user["id"] for user in pr.get("assignees") or [] if user.get("id") is not None],
        changed_files=pr["changed_files"],
        n_commits=len(pr["commits"]),
        additions=pr["additions"],
        deletions=pr["deletions"]
    )
    return records


def create_issue(driver,issue:dict):
    query = """
    MERGE (issue:Issue {id: $id})
    SET issue.title = $title,
        issue.body = $body,
        issue.created_at = $created_at,
        issue.labels = $labels,
        issue.n_comments = $n_comments,
        issue.assignees = $assignees
    RETURN issue
    """
    records, summary, keys = driver.execute_query(
        query,
        id=issue["id"],
        title=issue["title"],
        body=issue["body"],
        created_at=issue["created_at"],
        labels=issue["labels"],
        n_comments=len(issue["comments"]),
        assignees=[user["id"] for user in issue.get("assignees") or [] if user.get("id") is not None]

    )
    return records

def create_file(driver,file):
    query = """
    MERGE (file:File {id: $id})
    SET file.name = $name,
        file.n_contributors = $n_contributors,
        file.n_commits = $n_commits
    RETURN file
    """
    records, summary, keys = driver.execute_query(
        query,
        id=file["id"],
        name=file["name"],
        n_contributors=file["n_contributors"],
        n_commits=file["n_commits"]
    )
    return records


def create_has(driver,repo,component):
    """Link an existing component to its existing member files."""
    query = """
    MATCH (component:Component {name: $component_name, total_files: $total_files})
    UNWIND $file_ids AS file_id
    MATCH (file:File {id: file_id})
    MERGE (component)-[relationship:HAS]->(file)
    RETURN relationship
    """
    records, summary, keys = driver.execute_query(
        query,
        component_name=component["label"],
        total_files=len(component["nested"]),
        file_ids=sorted({f"{repo}:{item['name']}" for item in component["nested"]})
    )
    return records


def create_opens(driver,pr):
    """Link a PR's creator to its existing Developer node by GitHub ID."""
    # The export calls this field "id"; author records call it "github_id".
    github_id = (pr.get("created_by") or {}).get("id")
    if github_id is None:
        return []
    query = """
    MATCH (developer:Developer {id: $github_id})
    MATCH (pr:PR {id: $pr_id})
    MERGE (developer)-[relationship:OPENS]->(pr)
    RETURN relationship
    """
    records, summary, keys = driver.execute_query(
        query,
        github_id=github_id,
        pr_id=pr["id"]
    )
    return records


def create_comments(driver,pr):
    """Store one Developer-to-PR edge with all of that author's comment bodies.

    Match existing nodes by GitHub ID. Preserve export order and repeated bodies
    from separate comments; a missing body is represented by an empty string.
    Replace the list on import so reruns do not append duplicate comments.
    """
    comments_by_author = {}
    for comment in pr.get("comments") or []:
        github_id = (comment.get("author") or {}).get("id")
        if github_id is not None:
            comments_by_author.setdefault(github_id, []).append(comment.get("body") or "")
    if not comments_by_author:
        return []
    query = """
    MATCH (pr:PR {id: $pr_id})
    UNWIND $authors AS author
    MATCH (developer:Developer {id: author.github_id})
    MERGE (developer)-[relationship:COMMENTS]->(pr)
    SET relationship.comments = author.comments,
        relationship.n_comments = size(author.comments)
    RETURN relationship
    """
    records, summary, keys = driver.execute_query(
        query,
        pr_id=pr["id"],
        authors=[{"github_id": github_id, "comments": comments}
                 for github_id, comments in comments_by_author.items()]
    )
    return records


def create_issue_comments(driver,issue):
    """Store one ISSUE_COMMENT edge per developer–issue pair, replacing on reruns.

    Preserve export order and repeated bodies from separate comments. Missing
    bodies become empty strings; authors without GitHub IDs are skipped.
    """
    comments_by_author = {}
    for comment in issue.get("comments") or []:
        github_id = (comment.get("author") or {}).get("id")
        if github_id is not None:
            comments_by_author.setdefault(github_id, []).append(comment.get("body") or "")
    if not comments_by_author:
        return []
    query = """
    MATCH (issue:Issue {id: $issue_id})
    UNWIND $authors AS author
    MATCH (developer:Developer {id: author.github_id})
    MERGE (developer)-[relationship:ISSUE_COMMENT]->(issue)
    SET relationship.comments = author.comments,
        relationship.n_comments = size(author.comments)
    RETURN relationship
    """
    records, summary, keys = driver.execute_query(
        query,
        issue_id=issue["id"],
        authors=[{"github_id": github_id, "comments": comments}
                 for github_id, comments in comments_by_author.items()]
    )
    return records


def create_closed(driver,pr):
    """Link an enriched PR's closure actor to existing nodes by GitHub ID."""
    actor = pr.get("closed_by") or {}
    github_id = actor.get("id")
    if github_id is None:
        return []
    query = """
    MATCH (developer:Developer {id: $github_id})
    MATCH (pr:PR {id: $pr_id})
    MERGE (developer)-[relationship:CLOSED]->(pr)
    SET relationship.closed_at = $closed_at,
        relationship.state = $state,
        relationship.username = $username
    RETURN relationship
    """
    records, summary, keys = driver.execute_query(
        query,
        github_id=github_id,
        pr_id=pr["id"],
        closed_at=pr.get("closed_at"),
        state=pr["state"],
        username=actor.get("username")
    )
    return records


def create_references(driver,pr):
    """Link an enriched PR to existing issues by their exported/global IDs."""
    issue_ids = sorted({issue["id"] for issue in pr.get("referenced_issues") or []
                        if issue.get("id") is not None})
    if not issue_ids:
        return []
    query = """
    MATCH (pr:PR {id: $pr_id})
    UNWIND $issue_ids AS issue_id
    MATCH (issue:Issue {id: issue_id})
    MERGE (pr)-[relationship:REFERENCES]->(issue)
    RETURN relationship
    """
    records, summary, keys = driver.execute_query(
        query,
        pr_id=pr["id"],
        issue_ids=issue_ids
    )
    return records


def create_reviews(driver, pr, repo):
    """Keep one edge per submission and retain reviewers without commit history."""
    reviews = pr.get("reviews") or []
    driver.execute_query("""
        MATCH (:Developer)-[r:REVIEW]->(:PR {id: $pr_id})
        WHERE NOT r.review_id IN $review_ids
        DELETE r
    """, pr_id=pr["id"], review_ids=[review["review_id"] for review in reviews])
    if not reviews:
        return []
    records, _, _ = driver.execute_query("""
        MATCH (pr:PR {id: $pr_id})
        UNWIND $reviews AS review
        MERGE (developer:Developer {id: review.user.id})
        SET developer.username = coalesce(review.user.username, developer.username)
        MERGE (developer)-[relationship:REVIEW {review_id: review.review_id}]->(pr)
        SET relationship.state = review.state,
            relationship.body = review.body,
            relationship.submitted_at = review.submitted_at,
            relationship.commit_id = review.commit_id,
            relationship.author_association = review.author_association,
            relationship.html_url = review.html_url,
            relationship.repository = $repo
        RETURN relationship
    """, pr_id=pr["id"], reviews=reviews, repo=repo)
    return records


def rxjava_path_key(path):
    """Map historical RxJava main-source layouts to a common package path.

    This is a layout compatibility rule, not proof of Git rename ancestry.
    Preserve subpackages and filenames; never match test files or by basename.
    """
    if not isinstance(path, str):
        return None
    marker = "src/main/java/"
    if path.startswith(marker):
        package_path = path[len(marker):]
    elif f"/{marker}" in path:
        package_path = path.split(f"/{marker}", 1)[1]
    else:
        return None
    for package in ("io/reactivex/", "org/rx/reactive/", "rx/"):
        if package_path.startswith(package):
            return package_path[len(package):]
    return None


def build_file_path_aliases(paths):
    """Index only unambiguous RxJava layout aliases for snapshot file paths."""
    candidates = {}
    for path in paths:
        key = rxjava_path_key(path)
        if key is not None:
            candidates.setdefault(key, set()).add(path)
    return {key: next(iter(matches)) for key, matches in candidates.items() if len(matches) == 1}


def resolve_file_path(path,paths,aliases):
    """Prefer exact paths, then a unique historical RxJava layout alias."""
    if path in paths:
        return path
    return aliases.get(rxjava_path_key(path))


def gather_pr_component_changes(pr,components,authors):
    """Aggregate PR commits by cluster file path and resolve author IDs.

    A commit touching multiple files in one component counts once there. A commit
    touching multiple components counts once in each. Unknown author GitHub IDs
    are omitted from contributors without dropping their commits from the count.
    Historical RxJava package/module layouts may match via unambiguous aliases.
    """
    all_paths = {item["name"] for component in components for item in component["nested"]}
    aliases = build_file_path_aliases(all_paths)
    ids_by_email = {}

    # Gather all emails for every github author
    for author in authors:
        email = (author.get("email") or "").strip().lower()
        github_id = author.get("github_id")
        if email and github_id is not None:
            ids_by_email.setdefault(email, set()).add(github_id)

    changes = []
    for component in components:
        paths = {item["name"] for item in component["nested"]}
        commit_hashes = set()
        contributors = set()
        for commit in pr.get("commits") or []:
            commit_hash = commit.get("commit_hash")
            if not commit_hash or not any(
                resolve_file_path(change.get("file"),all_paths,aliases) in paths
                for change in commit.get("changes") or []
            ):
                continue
            commit_hashes.add(commit_hash)
            email = (commit.get("author_email") or "").strip().lower()
            github_ids = ids_by_email.get(email, set())
            if len(github_ids) == 1:
                contributors.update(github_ids)
        if commit_hashes:
            changes.append({
                "component_name": component["label"],
                "total_files": len(component["nested"]),
                "n_commits": len(commit_hashes),
                "contributors": sorted(contributors)
            })
    return changes


def create_modifies(driver,pr,components,authors):
    """Create or update PR-to-component MODIFIES relationships."""
    changes = gather_pr_component_changes(pr,components,authors)
    if not changes:
        return []
    query = """
    MATCH (pr:PR {id: $pr_id})
    UNWIND $changes AS change
    MATCH (component:Component {name: change.component_name, total_files: change.total_files})
    MERGE (pr)-[relationship:MODIFIES]->(component)
    SET relationship.n_commits = change.n_commits,
        relationship.contributors = change.contributors
    RETURN relationship
    """
    records, summary, keys = driver.execute_query(
        query,
        pr_id=pr["id"],
        changes=changes
    )
    return records


def gather_files(repo,repo_data,structure):
    """Count unique commits and author emails for historical snapshot paths only.

    Authors without an email do not contribute to n_contributors, but their
    commits still count. Paths in the historical structure start with zero counts
    even when they have no recorded history. Match exact paths first, then use
    the same unambiguous historical layout aliases as COMMIT relationships.
    """
    files = {
        name: {"contributors": set(), "commits": set()}
        for paths in structure.values() for name in paths
    }
    aliases = build_file_path_aliases(files)
    commits = list(repo_data.get("commits") or [])
    for pr in repo_data.get("prs") or []:
        commits.extend(pr.get("commits") or [])
    seen_commits = set()
    for commit in commits:
        commit_hash = commit.get("commit_hash")
        if not commit_hash or commit_hash in seen_commits:
            continue
        seen_commits.add(commit_hash)
        email = (commit.get("author_email") or "").strip().lower()
        for change in commit.get("changes") or []:
            name = resolve_file_path(change.get("file"),files,aliases)
            if name not in files:
                continue
            stats = files[name]
            stats["commits"].add(commit_hash)
            if email:
                stats["contributors"].add(email)
    return [
        {"id": f"{repo}:{name}", "name": name,
         "n_contributors": len(stats["contributors"]), "n_commits": len(stats["commits"])}
        for name, stats in sorted(files.items())
    ]


def gather_developer_file_commits(repo,repo_data,structure,authors):
    """Aggregate commits by GitHub ID, falling back to a valid author email."""
    paths = {name for files in structure.values() for name in files}
    aliases = build_file_path_aliases(paths)
    ids_by_email = {}
    for author in authors:
        email = valid_developer_email(author.get("email"))
        github_id = author.get("github_id")
        if email:
            ids_by_email.setdefault(email, set()).add(github_id)

    commits = list(repo_data.get("commits") or [])
    for pr in repo_data.get("prs") or []:
        commits.extend(pr.get("commits") or [])
    seen_commits = set()
    groups = {}
    for commit in commits:
        commit_hash = commit.get("commit_hash")
        if not commit_hash or commit_hash in seen_commits:
            continue
        seen_commits.add(commit_hash)
        email = valid_developer_email(commit.get("author_email"))
        github_ids = ids_by_email.get(email, set())
        if len(github_ids) != 1:
            continue
        github_id = next(iter(github_ids))
        identity = ("github", str(github_id)) if github_id is not None else ("email", email)
        seen_files = set()
        for change in commit.get("changes") or []:
            name = resolve_file_path(change.get("file"),paths,aliases)
            if name not in paths or name in seen_files:
                continue
            seen_files.add(name)
            stats = groups.setdefault((identity, name), {
                "github_id": github_id, "email": email if github_id is None else None,
                "file_id": f"{repo}:{name}",
                "n_commits": 0, "additions": 0, "deletions": 0, "subjects": []})
            stats["n_commits"] += 1
            stats["additions"] += change.get("addition_count") or 0
            stats["deletions"] += change.get("deletion_count") or 0
            stats["subjects"].append(commit.get("subject") or "")

    return [
        {"github_id": stats["github_id"], "email": stats["email"], "file_id": stats["file_id"],
         "n_commits": stats["n_commits"],
         "average_addition": stats["additions"] / stats["n_commits"],
         "average_deletion": stats["deletions"] / stats["n_commits"],
         "subjects": stats["subjects"]}
        for _, stats in sorted(groups.items())
    ]


def create_commit(driver,repo,repo_data,structure,authors):
    """Create one COMMIT relationship per existing developer and file pair."""
    contributions = gather_developer_file_commits(repo,repo_data,structure,authors)
    if not contributions:
        return []
    query = """
    UNWIND $contributions AS contribution
    MATCH (developer:Developer)
    WHERE (contribution.github_id IS NOT NULL AND developer.id = contribution.github_id)
       OR (contribution.github_id IS NULL AND developer.email = contribution.email)
    MATCH (file:File {id: contribution.file_id})
    MERGE (developer)-[relationship:COMMIT]->(file)
    SET relationship.n_commits = contribution.n_commits,
        relationship.average_addition = contribution.average_addition,
        relationship.average_deletion = contribution.average_deletion,
        relationship.subjects = contribution.subjects
    RETURN relationship
    """
    records, summary, keys = driver.execute_query(query, contributions=contributions)
    return records


def build_knowledge_graph(repo:str,min_contributions:int=10):

    # load the authors from the repo
    authors_path = os.path.join(AUTHOR_DIR,f"{repo}_authors.json")
    with open(authors_path,"r",encoding="utf=8") as f:
        authors = json.load(f)

    # load components identified by SemArc
    metadata_path = os.path.join(DATASET_DIR,"historical_structures","metadata",f"{repo}.json")
    with open(metadata_path,"r",encoding="utf-8") as f:
        selected_commit = json.load(f)["selected_commit"]
    components_path = os.path.join(COMPONENTS_DIR,repo,selected_commit,"cluster_result.json")
    with open(components_path,"r",encoding="utf-8") as f:
        components = json.load(f)
        
    repo_data_path = os.path.join(OUTPUT_DIR,f"{repo}.json")
    with open(repo_data_path,"r",encoding="utf-8") as f:
        repo_data = json.load(f)

    enrichment_path = os.path.join(DATASET_DIR,"enrichment",f"{repo}.json")
    with open(enrichment_path,"r",encoding="utf-8") as f:
        enrichment = json.load(f)
    require_review_coverage(enrichment)

    structure_path = os.path.join(DATASET_DIR,"historical_structures","structures",f"{repo}.json")
    with open(structure_path,"r",encoding="utf-8") as f:
        structure = json.load(f)

    # Access PR data
    prs = repo_data.get("prs")
    issues = repo_data.get("issues")

    driver = connect_to_db()
    try:
        # --- Create Nodes ---
        # Create authors nodes
        for author in authors:
            create_developer(driver,author,min_contributions=10)

        # Create Component Nodes
        for component in components["structure"]:
            create_component(driver,component)
            # Do not advertise a partially rebuilt graph as review-aware.
            driver.execute_query("""
                MATCH (c:Component {name: $name, total_files: $total_files})
                SET c.reviews_collected = false, c.reviews_scored = false,
                    c.review_repositories = [r IN coalesce(c.review_repositories, []) WHERE r <> $repo],
                    c.review_scored_repositories = [r IN coalesce(c.review_scored_repositories, []) WHERE r <> $repo]
            """, name=component["label"], total_files=len(component["nested"]), repo=repo)

        for file in gather_files(repo,repo_data,structure):
            create_file(driver,file)

        # Create PRs
        for pr in prs:
            create_pr(driver,pr)

        for issue in issues:
            create_issue(driver,issue)

        # Resolve review-only developers before matching other activity relationships.
        # Remove reviews omitted by a refreshed source or an earlier cutoff.
        driver.execute_query("""
            MATCH (:Developer)-[r:REVIEW]->(:PR)
            WHERE r.repository = $repo AND NOT r.review_id IN $review_ids
            DELETE r
        """, repo=repo, review_ids=[review["review_id"]
                                  for pr in enrichment["prs"] for review in pr["reviews"]])
        for pr in enrichment.get("prs") or []:
            create_reviews(driver, pr, repo)

        # --- Create Edges ---
        create_commit(driver,repo,repo_data,structure,authors)

        for component in components["structure"]:
            create_has(driver,repo,component)
    
        for pr in prs:
            create_opens(driver,pr)
            create_comments(driver,pr)
            create_modifies(driver,pr,components["structure"],authors)

        for issue in issues or []:
            create_issue_comments(driver,issue)

        for pr in enrichment.get("prs") or []:
            create_references(driver,pr)
            create_closed(driver,pr)

        for component in components["structure"]:
            driver.execute_query("""
                MATCH (c:Component {name: $name, total_files: $total_files})
                SET c.reviews_collected = true,
                    c.review_repositories = coalesce(c.review_repositories, []) + $repo
            """, name=component["label"], total_files=len(component["nested"]), repo=repo)

    finally:
        driver.close()

if __name__ == "__main__":
    build_knowledge_graph("ReactiveX-RxJava")
