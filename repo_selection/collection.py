"""Collect the frozen selection cohort into Repo Atlas's native export schema.

Git supplies complete file changes; GraphQL supplies PR commit membership and
dated closure/link evidence. Submitted reviews and PR discussion reuse the
validated selection evidence. No repository code is executed.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from data_preprocessing.enrich_prs import (
    ACTOR as EVENT_ACTOR, SUBJECT, CLOSER, attach_references, reconstruct_pr,
)
from data_preprocessing.reviews import normalize_reviews, require_review_coverage
from repo_selection.github import ACTOR, COMMENT, PAGE, GraphQLGitHub
from repo_selection.selection import timestamp, write_json

ROOT = Path(__file__).resolve().parents[1]
TYPES = "CLOSED_EVENT, REOPENED_EVENT, CROSS_REFERENCED_EVENT, CONNECTED_EVENT, DISCONNECTED_EVENT"
TIMELINE = """__typename
 ... on ClosedEvent { id createdAt ACTOR closer { CLOSER } }
 ... on ReopenedEvent { id createdAt ACTOR }
 ... on CrossReferencedEvent { id createdAt referencedAt source { SUBJECT } target { SUBJECT } }
 ... on ConnectedEvent { id createdAt source { SUBJECT } subject { SUBJECT } }
 ... on DisconnectedEvent { id createdAt source { SUBJECT } subject { SUBJECT } }
""".replace("ACTOR", EVENT_ACTOR).replace("CLOSER", CLOSER).replace("SUBJECT", SUBJECT)
PR_TIMELINE = TIMELINE + " ... on MergedEvent { id createdAt " + EVENT_ACTOR + " }"
COMMIT = """commit { oid tree { oid } message authoredDate committedDate
 author { name email date user { databaseId login } }
 committer { name email date } }"""
ASSIGNEE = "__typename databaseId login"
HEADER = "ATLAS_COMMIT_V1"
FORMAT = "%x00" + HEADER + "%x00%H%x00%T%x00%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%s%x00%b%x00"


def git(checkout, *args):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, env=env, timeout=1800)
    if result.returncode:
        raise RuntimeError(f"git {args[0]} failed (exit {result.returncode}); public clone/fetch may need retrying")
    return result.stdout


def parse_git_log(raw):
    """Parse NUL-separated metadata and numstat paths, including binary files."""
    parts = raw.decode("utf-8", errors="replace").split("\0")
    commits, current, index = {}, None, 0
    while index < len(parts):
        token = parts[index].lstrip("\n")
        index += 1
        if not token:
            continue
        if token == HEADER:
            values = parts[index:index + 10]
            if len(values) != 10 or not re.fullmatch(r"[0-9a-f]{40}", values[0]):
                raise ValueError("Malformed Git commit metadata")
            index += 10
            current = dict(zip(("commit_hash", "tree_hash", "author_name", "author_email", "author_date",
                                "committer_name", "committer_email", "committer_date", "subject", "body"), values))
            current["changes"] = []
            commits[current["commit_hash"]] = current
        else:
            fields = token.split("\t", 2)
            if current is None or len(fields) != 3 or not fields[2]:
                raise ValueError("Malformed Git numstat output")
            additions, deletions, path = fields
            current["changes"].append({"file": path, "addition_count": int(additions) if additions != "-" else 0,
                                       "deletion_count": int(deletions) if deletions != "-" else 0})
    return commits


class CohortAPI(GraphQLGitHub):
    def __init__(self, cache, screening_cache):
        super().__init__(cache)
        self.screening_cache = screening_cache

    def get(self, path, **params):
        from urllib.parse import urlencode
        url = "https://api.github.com" + path + ("?" + urlencode(params) if params else "")
        key = hashlib.sha256(url.encode()).hexdigest() + ".json"
        previous = self.screening_cache / key
        if previous.exists() and not (self.cache / key).exists():
            write_json(self.cache / key, json.loads(previous.read_text()))
        return super().get(path, **params)

    def connection(self, repository, kind, number, name, fields, initial, arguments=""):
        nodes, page, seen = list(initial["nodes"]), initial["pageInfo"], set()
        expected = initial.get("totalCount")
        while page["hasNextPage"]:
            cursor = page["endCursor"]
            if not cursor or cursor in seen:
                raise ValueError(f"Pagination did not advance for {kind} #{number} {name}")
            seen.add(cursor)
            query = '''query($owner:String!,$repo:String!,$number:Int!,$after:String) {
              repository(owner:$owner,name:$repo) { item:KIND(number:$number) {
                CONNECTION(first:100,after:$after ARGUMENTS) { nodes { FIELDS } PAGE }
              } }
            }'''.replace("KIND", kind).replace("CONNECTION", name).replace("ARGUMENTS", arguments).replace("FIELDS", fields).replace("PAGE", PAGE)
            owner, repo = repository.split("/")
            result = self.graphql(query, {"owner": owner, "repo": repo, "number": number, "after": cursor})
            batch = result["repository"]["item"][name]
            nodes.extend(batch["nodes"])
            page = batch["pageInfo"]
        if any(node is None for node in nodes) or (expected is not None and len(nodes) != expected):
            raise ValueError(f"Incomplete {kind} #{number} {name} collection")
        return nodes

    def items(self, repository, kind):
        is_pr = kind == "pullRequest"
        collection = "pullRequests" if is_pr else "issues"
        types = TYPES + (", MERGED_EVENT" if is_pr else "")
        timeline = PR_TIMELINE if is_pr else TIMELINE
        extra = ("commits(first:100) { totalCount nodes { " + COMMIT + " } " + PAGE + " }"
                 if is_pr else "comments(first:100) { totalCount nodes { " + COMMENT + " } " + PAGE + " }")
        query = '''query($owner:String!,$repo:String!,$after:String) {
          repository(owner:$owner,name:$repo) { COLLECTION(first:50,after:$after,orderBy:{field:CREATED_AT,direction:ASC}) {
            totalCount PAGE nodes { databaseId number createdAt title body author { ACTOR }
              labels(first:100) { totalCount nodes { name } PAGE }
              assignees(first:100) { totalCount nodes { ASSIGNEE } PAGE }
              EXTRA
              timelineItems(first:100,itemTypes:[TYPES]) { nodes { TIMELINE } PAGE }
            }
          } }
        }'''.replace("COLLECTION", collection).replace("ACTOR", ACTOR).replace("ASSIGNEE", ASSIGNEE).replace("EXTRA", extra).replace("TYPES", types).replace("TIMELINE", timeline).replace("PAGE", PAGE)
        owner, repo = repository.split("/")
        cursor, seen, total, batch_size = None, set(), 0, 50
        while True:
            try:
                batch_query = query.replace("first:50,after:$after", f"first:{batch_size},after:$after")
                result = self.graphql(batch_query, {"owner": owner, "repo": repo, "after": cursor})
            except ValueError as error:
                if "Resource limits for this query exceeded" not in str(error) or batch_size == 1:
                    raise
                batch_size = max(1, batch_size // 5)
                print(f"[{repository}] Reducing {collection} batch to {batch_size}; retaining full pagination", flush=True)
                continue
            batch = result["repository"][collection]
            for item in batch["nodes"]:
                total += 1
                yield item
            page = batch["pageInfo"]
            if not page["hasNextPage"]:
                if total != batch["totalCount"]:
                    raise ValueError(f"Repository {collection} count changed during pagination; retry with a fresh cache")
                return
            cursor = page["endCursor"]
            if not cursor or cursor in seen:
                raise ValueError("Repository pagination did not advance")
            seen.add(cursor)


def recover_pr_commits(api, repository, number, initial, checkout):
    """Recover capped PR listings with a count-checked Git range and full REST history."""
    metadata = api.get(f"/repos/{repository}/pulls/{number}")
    expected = initial.get("totalCount")
    if expected is None or metadata.get("commits") != expected:
        raise ValueError(f"PR #{number} commit count changed during recovery")
    base, head = metadata["base"]["sha"], metadata["head"]["sha"]
    if not all(re.fullmatch(r"[a-f0-9]{40}", oid) for oid in (base, head)):
        raise ValueError("Invalid PR base/head SHA")
    for label, oid in (("base", base), ("head", head)):
        try:
            git(checkout, "cat-file", "-e", oid + "^{commit}")
        except RuntimeError:
            git(checkout, "fetch", "--quiet", "origin", f"{oid}:refs/atlas/pr-{number}-{label}")
    ordered = git(checkout, "rev-list", "--reverse", "--topo-order", head, "--not", base).decode().splitlines()
    wanted = set(ordered)
    observed = {node["commit"]["oid"] for node in initial["nodes"]}
    if len(ordered) != len(wanted) or len(wanted) != expected or not observed <= wanted:
        raise ValueError(f"PR #{number} Git range does not match the observed API count/membership")
    recovered = {}
    # The PR-specific REST endpoint has the same 250-commit ceiling. The normal
    # repository commit-history endpoint paginates the complete observed head.
    for item in api.pages(f"/repos/{repository}/commits", sha=head):
        oid = item["sha"]
        if oid not in wanted:
            continue
        if oid in recovered:
            raise ValueError(f"Duplicate recovered commit in PR #{number}")
        data, actor = item["commit"], item.get("author")
        author = data.get("author") or {}
        recovered[oid] = {"commit": {"oid": oid, "tree": {"oid": data["tree"]["sha"]},
            "message": data["message"], "authoredDate": author.get("date"),
            "committedDate": data["committer"]["date"], "committer": data["committer"],
            "author": {**author, "user": {"databaseId": actor.get("id"), "login": actor.get("login"),
                        "__typename": actor.get("type")} if actor else None}}}
        if set(recovered) == wanted:
            break
    if set(recovered) != wanted:
        raise ValueError(f"PR #{number} complete head history could not be recovered")
    provenance = {"pr": number, "method": "Verified Git head-minus-base range plus paginated REST head history",
                  "base_sha": base, "head_sha": head, "commits": len(wanted),
                  "commit_set_sha256": hashlib.sha256("\n".join(sorted(wanted)).encode()).hexdigest()}
    print(f"[{repository}] Recovered all {len(wanted)} commits for capped PR #{number}", flush=True)
    return [recovered[oid] for oid in ordered], provenance


def collect(record, selection, output, *, dataset=None):
    repository, snapshot = record["repository"], record["snapshot_sha"]
    cutoff = timestamp(record["cutoff_at"])
    fresh = dataset is not None
    dataset = dataset or "eval-20261201-" + repository.replace("/", "-")
    destination = ROOT / "dataset/output" / f"{dataset}.json"
    sidecar = ROOT / "dataset/enrichment" / f"{dataset}.json"
    if destination.exists() and sidecar.exists():
        existing = json.loads(sidecar.read_text())
        if (existing.get("status") == "complete" and existing.get("cutoff") == cutoff.isoformat()
                and existing.get("snapshot_sha") == snapshot
                and existing.get("source_sha256") == hashlib.sha256(destination.read_bytes()).hexdigest()):
            require_review_coverage(existing)
            return {"repository": repository, "dataset": dataset, "status": "complete", "reused": True,
                    "snapshot": snapshot, "export": str(destination), "enrichment": str(sidecar)}
    cache_key = hashlib.sha256(cutoff.isoformat().encode()).hexdigest()[:16]
    collection_cache = output / "collection_cache" if fresh else ROOT / "dataset/cohort_cache"
    api = CohortAPI(collection_cache / cache_key, selection.parent / "cache" / cache_key)
    base = "/repos/" + repository
    checkout = ROOT / "dataset/cohort_checkouts" / dataset
    checkout.parent.mkdir(parents=True, exist_ok=True)
    print(f"[{repository}] Cloning full Git history", flush=True)
    if not (checkout / ".git").is_dir():
        if checkout.exists():
            raise ValueError(f"Incomplete checkout exists at {checkout}; inspect it before retrying")
        result = subprocess.run(["git", "clone", "--quiet", "--no-checkout", "--", f"https://github.com/{repository}.git", str(checkout)],
                                capture_output=True, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"), timeout=1800)
        if result.returncode:
            raise RuntimeError("Full public Git clone failed")
    if git(checkout, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("Evaluation requires complete Git history")
    if git(checkout, "rev-parse", f"{snapshot}^{{commit}}").decode().strip() != snapshot:
        raise ValueError("Snapshot is unavailable in the clone")
    history_ids = git(checkout, "rev-list", snapshot).decode().splitlines()
    if len(history_ids) != record["commit_count"]:
        raise ValueError("Git history count differs from the frozen selection record")
    raw_history = list(api.pages(base + "/commits", sha=snapshot))
    if {c["sha"] for c in raw_history} != set(history_ids):
        raise ValueError("API history and full Git history do not match")
    tree = api.get(base + f"/git/trees/{snapshot}", recursive="1")
    if tree.get("truncated"):
        raise ValueError("Truncated source tree")
    structure = {}
    for entry in tree["tree"]:
        if entry.get("type") == "blob" and entry.get("mode") in {"100644", "100755"}:
            structure.setdefault(str(Path(entry["path"]).parent), []).append(entry["path"])
    evidence = json.loads(Path(record["evidence_path"]).read_text())
    if evidence["snapshot_sha"] != snapshot or timestamp(evidence["cutoff_at"]) != cutoff:
        raise ValueError("Selection evidence does not match the frozen snapshot")
    prior_prs = {pr["number"]: pr for pr in evidence["prs"]}
    profiles = {}
    commit_accounts = {}

    def profile(actor, observed=None):
        actor = actor or {}
        identifier = actor.get("databaseId", actor.get("id"))
        if identifier is None:
            return None
        result = profiles.setdefault(identifier, {"id": identifier, "username": actor.get("login") or actor.get("username"),
                                                 "name": None, "email": None, "type": actor.get("__typename", actor.get("type"))})
        if observed:
            result["name"] = result["name"] or observed.get("name")
            result["email"] = result["email"] or observed.get("email")
        return result

    for item in raw_history:
        actor = profile(item.get("author"), item["commit"].get("author"))
        if actor:
            commit_accounts[item["sha"]] = actor["id"]
    prs, issues, enriched, issue_timelines, wanted = [], [], {}, [], set(history_ids)
    commit_recoveries = []
    for kind in ("pullRequest", "issue"):
        for index, item in enumerate(api.items(repository, kind), 1):
            if timestamp(item["createdAt"]) > cutoff:
                continue
            number, item_id = item["number"], item["databaseId"]
            print(f"[{repository}] Collecting {kind} #{number} ({index})", flush=True)
            labels = api.connection(repository, kind, number, "labels", "name", item["labels"])
            assignees = api.connection(repository, kind, number, "assignees", ASSIGNEE, item["assignees"])
            types = TYPES + (", MERGED_EVENT" if kind == "pullRequest" else "")
            timeline = api.connection(repository, kind, number, "timelineItems",
                                      PR_TIMELINE if kind == "pullRequest" else TIMELINE,
                                      item["timelineItems"], ",itemTypes:[" + types + "]")
            target = {"id": item_id, "number": number, "title": item["title"], "body": item["body"],
                      "created_at": item["createdAt"], "created_by": profile(item["author"]),
                      "labels": [label["name"] for label in labels],
                      "assignees": [p for actor in assignees if (p := profile(actor))]}
            identity = {"databaseId": item_id, "number": number, "createdAt": item["createdAt"],
                        "github_issue_id": None, "repository": {"nameWithOwner": repository}}
            if kind == "pullRequest":
                previous = prior_prs.get(number)
                if previous is None or previous["id"] != item_id:
                    raise ValueError(f"PR #{number} cannot be matched to complete selection evidence")
                try:
                    commits = api.connection(repository, kind, number, "commits", COMMIT, item["commits"])
                except ValueError as error:
                    if str(error) != f"Incomplete pullRequest #{number} commits collection":
                        raise
                    commits, provenance = recover_pr_commits(api, repository, number, item["commits"], checkout)
                    commit_recoveries.append(provenance)
                ids = []
                for node in commits:
                    commit = node["commit"]
                    if timestamp(commit["committedDate"]) > cutoff:
                        continue
                    oid = commit["oid"]
                    if not re.fullmatch(r"[a-f0-9]{40}", oid):
                        raise ValueError("Invalid PR commit SHA")
                    ids.append(oid)
                    wanted.add(oid)
                    actor = profile((commit.get("author") or {}).get("user"), commit.get("author"))
                    if actor:
                        commit_accounts[oid] = actor["id"]
                target["_commit_ids"] = list(dict.fromkeys(ids))
                comments = previous["comments"]
                enriched[item_id] = reconstruct_pr(target, identity, timeline, cutoff)
                enriched[item_id]["reviews"] = normalize_reviews(previous["reviews"], cutoff)
                prs.append(target)
            else:
                comments = api.connection(repository, kind, number, "comments", COMMENT, item["comments"])
                issue_timelines.append((identity, timeline))
                issues.append(target)
            target["comments"] = [{"id": c.get("databaseId", c.get("id")),
                                   "author": profile(c.get("author", c.get("user"))),
                                   "created_at": c.get("createdAt", c.get("created_at")), "body": c.get("body") or ""}
                                  for c in comments if timestamp(c.get("createdAt", c.get("created_at"))) <= cutoff]
    if {p["number"] for p in prs} != set(prior_prs):
        raise ValueError("Collected PR population differs from the frozen selection evidence")
    attach_references(enriched, issue_timelines, cutoff)
    print(f"[{repository}] Fetching PR Git objects and extracting file changes", flush=True)
    git(checkout, "fetch", "--quiet", "origin", "+refs/pull/*/head:refs/remotes/pull/*")
    all_commits = parse_git_log(git(checkout, "log", "--all", "--numstat", "-z", "--no-renames", "--diff-merges=first-parent", "--format=" + FORMAT))
    missing = sorted(wanted - all_commits.keys())
    if missing:
        git(checkout, "fetch", "--quiet", "origin", *(f"{oid}:refs/atlas/{oid}" for oid in missing))
        all_commits = parse_git_log(git(checkout, "log", "--all", "--numstat", "-z", "--no-renames", "--diff-merges=first-parent", "--format=" + FORMAT))
    if wanted - all_commits.keys():
        raise ValueError("Some pre-cutoff PR commits could not be recovered completely")
    for oid in wanted:
        if timestamp(all_commits[oid]["committer_date"]) > cutoff:
            raise ValueError("Post-cutoff commit escaped filtering")
        all_commits[oid]["author_github_id"] = commit_accounts.get(oid)
    for pr in prs:
        pr["commits"] = [all_commits[oid] for oid in pr.pop("_commit_ids")]
        changes = [change for commit in pr["commits"] for change in commit["changes"]]
        pr.update(changed_files=len({change["file"] for change in changes}),
                  additions=sum(change["addition_count"] for change in changes), deletions=sum(change["deletion_count"] for change in changes))
    notes = ["Only surviving PR commit lists and timeline events are available; force-pushed historical PR versions cannot be reconstructed completely.",
             "Bodies, labels, assignees and account metadata are observed values; dated activity is filtered at the fixed cutoff.",
             "Bots are retained for both methods' default scoring; human-only counts were used for repository eligibility.",
             "Unidentifiable PR creators/comment authors receive no attributed activity credit; their records remain in the export.",
             "Git file changes use first-parent merge diffs and no rename detection; source and baseline file scopes/identity policies can differ."]
    if commit_recoveries:
        notes.append("PR API commit listings with incomplete pagination were recovered using count-checked Git base/head ranges and complete paginated REST commit history; recovery provenance is included.")
    raw = {"metadata": {"schema_version": 1, "repository": repository, "snapshot_sha": snapshot,
                        "cutoff": cutoff.isoformat(), "status": "complete", "coverage_notes": notes,
                        "pr_commit_recoveries": commit_recoveries,
                        "unattributed": {
                            "pr_creators": sum(pr["created_by"] is None for pr in prs),
                            "pr_comments": sum(c["author"] is None for pr in prs for c in pr["comments"]),
                            "issue_comments": sum(c["author"] is None for issue in issues for c in issue["comments"]),
                            "commits_without_id_or_email": sum(not all_commits[oid].get("author_email") and oid not in commit_accounts for oid in wanted)}},
           "commits": [all_commits[oid] for oid in history_ids], "prs": prs, "issues": issues}
    write_json(destination, raw)
    meta = {"dataset_name": dataset, "github_repository": repository, "github_url": f"https://github.com/{repository}.git",
            "selected_commit": snapshot, "cutoff": cutoff.isoformat(), "cutoff_is_approximate": False,
            "reference_branch": record["reference_branch"], "selection_report": str(selection), "evaluation_cohort": not fresh}
    write_json(ROOT / "dataset/historical_structures/metadata" / f"{dataset}.json", meta)
    write_json(ROOT / "dataset/historical_structures/structures" / f"{dataset}.json", structure)
    result = {"schema_version": 3, "status": "complete", "reviews_collected": True, "dataset_name": dataset,
              "github_repository": repository, "snapshot_sha": snapshot, "cutoff": cutoff.isoformat(),
              "source_sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
              "eligible_prs": len(prs), "eligible_issues": len(issues), "enriched_at": datetime.now(timezone.utc).isoformat(),
              "coverage": {"notes": notes, "general_references": "Outgoing PR mentions in exported issue timelines",
                           "identity": "Native GraphQL PR/issue database IDs; underlying PR issue IDs are not needed for this export"},
              "prs": sorted(enriched.values(), key=lambda item: item["number"])}
    require_review_coverage(result)
    write_json(sidecar, result)
    return {"repository": repository, "dataset": dataset, "status": "complete", "snapshot": snapshot,
            "commits": len(history_ids), "unique_pr_and_history_commits": len(wanted), "prs": len(prs), "issues": len(issues),
            "reviews": sum(len(pr["reviews"]) for pr in result["prs"]), "export": str(destination), "enrichment": str(sidecar)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--selection", type=Path, default=ROOT / "results/repo_selection/2026-12-01/screening/selection.json")
    parser.add_argument("--output", type=Path, default=ROOT / "results/evaluation/cohort_2026-12-01")
    parser.add_argument("--repo", action="append", help="Restrict to selected owner/name values")
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args(argv)
    if not 1 <= args.workers <= 4:
        parser.error("--workers must be between 1 and 4")
    os.chdir(ROOT)
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    selection = json.loads(args.selection.read_text())
    records = [r for r in selection["repositories"] if r["selected"]]
    if args.repo:
        if set(args.repo) - {r["repository"] for r in records}:
            parser.error("--repo must name a member of the frozen selected cohort")
        records = [r for r in records if r["repository"] in args.repo]
    records.sort(key=lambda r: (r["source_file_count"], r["repository"]))
    args.output.mkdir(parents=True, exist_ok=True)
    report = {"status": "running", "selection": str(args.selection), "repositories": []}
    projects = [{"name": "eval-20261201-" + r["repository"].replace("/", "-"),
                 "github_repository": r["repository"], "cutoff": r["cutoff_at"], "selected_commit": r["snapshot_sha"],
                 "summary_workers": 4, "summary_requests_per_minute": 30}
                for r in records]
    write_json(ROOT / "dataset/selected_cohort_2026-12-01.json", {"projects": projects})
    write_json(args.output / "collection.json", report)
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        jobs = {pool.submit(collect, r, args.selection, args.output): r for r in records}
        for job in as_completed(jobs):
            record = jobs[job]
            try:
                result = job.result()
            except Exception as exc:
                message = str(exc)
                for key in ("GITHUB_TOKEN", "GH_TOKEN"):
                    if secret := os.getenv(key):
                        message = message.replace(secret, "[redacted]")
                result = {"repository": record["repository"], "status": "failed", "error": message[:1500]}
                print(f"[{record['repository']}] FAILED: {message[:1500]}", flush=True)
            report["repositories"].append(result)
            write_json(args.output / "collection.json", report)
    failed = any(r["status"] != "complete" for r in report["repositories"])
    report["status"] = "completed_with_errors" if failed else "complete"
    write_json(args.output / "collection.json", report)
    projects = [{"name": "eval-20261201-" + r["repository"].replace("/", "-"),
                 "github_repository": r["repository"], "cutoff": r["cutoff_at"], "selected_commit": r["snapshot_sha"],
                 "summary_workers": 4, "summary_requests_per_minute": 30}
                for r in records]
    write_json(ROOT / "dataset/selected_cohort_2026-12-01.json", {"projects": projects})
    return int(failed)
