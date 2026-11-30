"""Collect current public GitHub activity in the existing graph export schema.
Responses are checkpointed; incomplete exports are never presented as complete.
"""
from api.github import ROOT, atomic_json, github_get
from data_preprocessing.reviews import normalize_reviews


def pages(path, cache, **params):
    page = 1
    while True:
        items = github_get(path, {**params, "per_page": 100, "page": page}, cache)
        if not isinstance(items, list):
            raise ValueError("GitHub returned an unexpected paginated response.")
        yield from items
        if len(items) < 100:
            break
        page += 1


def pull_commit_list(base, number, pr, cache):
    if pr.get("commits", 0) <= 250:
        result = list(pages(base + f"/pulls/{number}/commits", cache))
    else:
        # The PR endpoint caps at 250; compare pinned base/head SHAs with pagination.
        result, page = [], 1
        path = base + f"/compare/{pr['base']['sha']}...{pr['head']['sha']}"
        while True:
            response = github_get(path, {"per_page":100, "page":page}, cache)
            batch = response.get("commits", [])
            result.extend(batch)
            if len(batch) < 100:
                break
            page += 1
    if len(result) != pr.get("commits", len(result)) or len({c["sha"] for c in result}) != len(result):
        raise ValueError(f"Cannot collect the complete commit set for PR #{number}. Import stopped to avoid incomplete analysis. Retry with a fresh snapshot or prepare the activity export locally.")
    return result


def collect_repository(inspection, progress):
    full_name, dataset, sha = inspection["full_name"], inspection["dataset"], inspection["snapshot"]
    base = f"/repos/{full_name}"
    cache = ROOT / "dataset" / "github_imports" / dataset / sha
    profiles, commits = {}, {}

    def profile(user, observed=None):
        if not user or user.get("id") is None:
            return None
        item = profiles.setdefault(user["id"], {"id": user["id"], "username": user.get("login"), "name": None, "email": None})
        if observed:
            item["name"] = item["name"] or observed.get("name")
            item["email"] = item["email"] or observed.get("email")
        return item

    def commit(commit_sha):
        if commit_sha in commits:
            return commits[commit_sha]
        raw = github_get(base + "/commits/" + commit_sha, {"per_page": 100, "page": 1}, cache)
        files = list(raw.get("files", []))
        page = 2
        while len(raw.get("files", [])) == 100:
            if len(files) >= 3000:
                raise ValueError("A commit reaches GitHub's file-detail limit. Import stopped to avoid incomplete contribution counts.")
            raw_page = github_get(base + "/commits/" + commit_sha, {"per_page": 100, "page": page}, cache)
            files.extend(raw_page.get("files", []))
            if len(raw_page.get("files", [])) < 100:
                break
            page += 1
        info = raw["commit"]
        profile(raw.get("author"), info.get("author"))
        author, committer = info.get("author") or {}, info.get("committer") or {}
        message = info.get("message") or ""
        result = {"commit_hash": commit_sha, "tree_hash": info["tree"]["sha"],
                  "author_name": author.get("name"), "author_email": author.get("email"), "author_date": author.get("date"),
                  "committer_name": committer.get("name"), "committer_email": committer.get("email"), "committer_date": committer.get("date"),
                  "subject": message.split("\n", 1)[0], "body": message.partition("\n")[2],
                  "changes": [{"file": f["filename"], "addition_count": f.get("additions", 0), "deletion_count": f.get("deletions", 0)} for f in files]}
        commits[commit_sha] = result
        return result

    history = []
    for index, item in enumerate(pages(base + "/commits", cache, sha=sha), 1):
        progress(f"Collecting commit {index} and its file changes")
        history.append(commit(item["sha"]))
    issues, prs, enriched, references = [], [], {}, {}
    for index, item in enumerate(pages(base + "/issues", cache, state="all", sort="created", direction="asc"), 1):
        # Avoid mixing newly created items into the selected collection cutoff.
        from datetime import datetime
        if datetime.fromisoformat(item["created_at"].replace("Z", "+00:00")) > datetime.fromisoformat(inspection["_metadata"]["cutoff"]):
            continue
        number = item["number"]
        progress(f"Collecting discussion {index} (#{number})")
        comments = [{"id": c["id"], "author": profile(c.get("user")), "created_at": c["created_at"], "body": c.get("body") or ""}
                    for c in pages(base + f"/issues/{number}/comments", cache)]
        record = {"id": item["id"], "number": number, "title": item["title"], "body": item.get("body") or "",
                  "created_at": item["created_at"], "created_by": profile(item.get("user")), "comments": comments,
                  "labels": [label["name"] for label in item.get("labels", [])], "assignees": [profile(user) for user in item.get("assignees", [])]}
        if "pull_request" in item:
            pr = github_get(base + f"/pulls/{number}", cache=cache)
            pr_commits = pull_commit_list(base, number, pr, cache)
            record.update(id=pr["id"], changed_files=pr.get("changed_files", 0), additions=pr.get("additions", 0), deletions=pr.get("deletions", 0), commits=[commit(c["sha"]) for c in pr_commits])
            prs.append(record)
            closed = github_get(base + f"/issues/{number}", cache=cache) if pr.get("closed_at") and not pr.get("merged") else {}
            closer = pr.get("merged_by") if pr.get("merged") else closed.get("closed_by")
            enriched[number] = {"id": pr["id"], "number": number, "github_pr_id": pr["id"], "github_issue_id": item["id"],
                                "state": "MERGED" if pr.get("merged") else pr["state"].upper(), "closed_at": pr.get("closed_at"),
                                "closed_by": profile(closer), "referenced_issues": [],
                                "reviews": normalize_reviews(list(pages(base + f"/pulls/{number}/reviews", cache)),
                                                             inspection["_metadata"]["cutoff"])}
        else:
            issues.append(record)
            # The target issue's timeline identifies the originating PR.
            for event in pages(base + f"/issues/{number}/timeline", cache):
                source = (event.get("source") or {}).get("issue") or {}
                source_repo = (source.get("repository") or {}).get("full_name")
                if event.get("event") == "cross-referenced" and "pull_request" in source and source_repo and source_repo.lower() == full_name.lower():
                    references.setdefault(source["number"], {})[item["id"]] = {"id": item["id"], "number": number, "repository": full_name, "linked_at_cutoff": None}
    for number, entry in enriched.items():
        entry["referenced_issues"] = list(references.get(number, {}).values())
    # Activity profiles point at shared mappings so later commit observations enrich
    # earlier discussion profiles without guessing IDs from display names.
    output = {"commits": history, "prs": prs, "issues": issues}
    atomic_json(ROOT / "dataset" / "output" / f"{dataset}.json", output)
    atomic_json(ROOT / "dataset" / "enrichment" / f"{dataset}.json", {
        "metadata": {"schema_version": 3, "reviews_collected": True,
                     "cutoff": inspection["_metadata"]["cutoff"], "github_repository": full_name,
                     "mode": "current-collection", "coverage_notes": ["Discussion and closure state is observed during collection, not reconstructed historically.", "References include surviving PR cross-reference timeline events to exported issues; not a complete audit of every reference type.", "Reviews include submitted reviews at or before cutoff. Review state and body are observed values; later dismissals and edits are not reconstructed."]},
        "prs": list(enriched.values())})
