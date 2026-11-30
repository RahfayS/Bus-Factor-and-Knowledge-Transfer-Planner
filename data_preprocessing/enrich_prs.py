"""Collect dated GitHub GraphQL PR enrichment without changing source exports."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from data_preprocessing.extract_repos import REPO_OVERRIDES
from data_preprocessing.reviews import normalize_reviews

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = 3
ACTOR = """actor { __typename login ... on User { databaseId }
    ... on Bot { databaseId } }"""
SUBJECT = """__typename ... on Issue {
    databaseId number createdAt repository { nameWithOwner }
} ... on PullRequest {
    databaseId number createdAt repository { nameWithOwner }
}"""
CLOSER = """__typename ... on PullRequest {
    databaseId number createdAt repository { nameWithOwner }
}"""


def timeline_query(kind):
    """Use event history rather than mutable present-day PR/link state."""
    if kind not in ("pullRequest", "issue"):
        raise ValueError("Unsupported timeline kind")
    merge = f"... on MergedEvent {{ id createdAt {ACTOR} }}" if kind == "pullRequest" else ""
    types = "CLOSED_EVENT, REOPENED_EVENT, CROSS_REFERENCED_EVENT, CONNECTED_EVENT, DISCONNECTED_EVENT"
    if kind == "pullRequest":
        types += ", MERGED_EVENT"
    return """
    query($owner: String!, $repo: String!, $number: Int!, $after: String) {
      repository(owner: $owner, name: $repo) {
        item: KIND(number: $number) {
          databaseId number createdAt repository { nameWithOwner }
          timelineItems(first: 100, after: $after, itemTypes: [TYPES]) {
            pageInfo { hasNextPage endCursor }
            nodes {
              __typename
              ... on ClosedEvent {
                id createdAt ACTOR closer { CLOSER }
              }
              ... on ReopenedEvent { id createdAt ACTOR }
              @MERGE@
              ... on CrossReferencedEvent {
                id createdAt referencedAt source { SUBJECT } target { SUBJECT }
              }
              ... on ConnectedEvent { id createdAt source { SUBJECT } subject { SUBJECT } }
              ... on DisconnectedEvent { id createdAt source { SUBJECT } subject { SUBJECT } }
            }
          }
        }
      }
    }
    """.replace("KIND", kind).replace("TYPES", types).replace("@MERGE@", merge).replace(
        "ACTOR", ACTOR).replace("SUBJECT", SUBJECT).replace("CLOSER", CLOSER)


def timestamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError(f"Timestamp must include a timezone: {value}")
    return result


def cutoff_for(project):
    flag = project["extension_target"]
    if type(flag) is not bool:
        raise ValueError("extension_target must be a JSON boolean")
    return "2017-01-22T23:59:59+00:00" if flag else "2015-08-25T23:59:59+00:00"


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class GraphQLClient:
    def __init__(self, token):
        self.token = token

    def query(self, query, variables):
        request = Request("https://api.github.com/graphql", method="POST",
                          data=json.dumps({"query": query, "variables": variables}).encode(),
                          headers={"Authorization": f"Bearer {self.token}",
                                   "Content-Type": "application/json", "User-Agent": "cois3060-enrichment"})
        return self._request(request, graphql=True)

    def issue_identity(self, repository, number):
        """REST exposes the issue ID underlying a PR; GraphQL exposes its PR ID."""
        request = Request(f"https://api.github.com/repos/{quote(repository, safe='/')}/issues/{number}",
                          headers={"Authorization": f"Bearer {self.token}",
                                   "Accept": "application/vnd.github+json",
                                   "User-Agent": "cois3060-enrichment"})
        return self._request(request, graphql=False)

    def review_page(self, repository, number, page):
        request = Request(
            f"https://api.github.com/repos/{quote(repository, safe='/')}/pulls/{number}/reviews?per_page=100&page={page}",
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "cois3060-enrichment"})
        return self._request(request, graphql=False)

    def _request(self, request, graphql):
        for attempt in range(6):
            try:
                with urlopen(request, timeout=60) as response:
                    result = json.load(response)
                if not graphql:
                    return result
                errors = result.get("errors") or []
                if errors:
                    if any(e.get("type") == "RATE_LIMITED" for e in errors) and attempt < 5:
                        print("GitHub rate limit reached; retrying in 60 seconds", flush=True)
                        time.sleep(60)
                        continue
                    raise RuntimeError("GraphQL: " + "; ".join(e["message"] for e in errors))
                if not result.get("data"):
                    raise RuntimeError("GitHub returned no GraphQL data")
                return result["data"]
            except HTTPError as exc:
                retryable = exc.code == 429 or exc.code >= 500 or (
                    exc.code == 403 and (exc.headers.get("Retry-After") or
                                        exc.headers.get("X-RateLimit-Remaining") == "0"))
                if not retryable or attempt == 5:
                    raise RuntimeError(f"GitHub HTTP {exc.code}; check token access and API limits") from None
            except (URLError, TimeoutError):
                if attempt == 5:
                    raise RuntimeError("GitHub network request failed after six attempts") from None
            time.sleep(min(60, 2 ** (attempt + 1)))
        raise RuntimeError("GitHub request retries exhausted")


def validate_identity(repository, kind, record, item):
    valid_ids = {item["databaseId"]}
    if kind == "pullRequest":
        valid_ids.add(item["github_issue_id"])
    if record["id"] is None or record["id"] not in valid_ids or item["number"] != record["number"]:
        raise ValueError(
            f"GitHub ID mismatch for {repository} {kind} #{record['number']}: "
            f"exported id={record['id']}, API id={item['databaseId']}, "
            f"issue id={item.get('github_issue_id', item['databaseId'])}, API number={item['number']}"
        )


def fetch_timeline(client, repository, kind, record, cache_dir, cutoff):
    """Checkpoint pages and verify exported IDs against the PR/issue identity pair."""
    path = cache_dir / f"{kind}-{record['id']}.json"
    cache = json.loads(path.read_text()) if path.exists() else {
        "complete": False, "after": None, "events": [], "item": None}
    if cache["complete"]:
        validate_identity(repository, kind, record, cache["item"])
        return cache["item"], cache["events"]
    owner, repo = repository.split("/")
    while True:
        data = client.query(timeline_query(kind), {
            "owner": owner, "repo": repo, "number": record["number"], "after": cache["after"]})
        item = (data.get("repository") or {}).get("item")
        if not item:
            raise ValueError(f"{repository} {kind} #{record['number']} is unavailable")
        if kind == "pullRequest":
            if cache["item"]:
                item["github_issue_id"] = cache["item"]["github_issue_id"]
                if item["databaseId"] != cache["item"]["databaseId"]:
                    raise ValueError(f"GitHub PR identity changed while paging #{record['number']}")
            else:
                issue = client.issue_identity(repository, record["number"])
                if issue["number"] != record["number"] or not issue.get("pull_request"):
                    raise ValueError(f"Issue identity does not correspond to PR #{record['number']}")
                item["github_issue_id"] = issue["id"]
        validate_identity(repository, kind, record, item)
        if timestamp(item["createdAt"]) > cutoff:
            raise ValueError(f"API creation time is after cutoff for {kind} #{record['number']}")
        page = item["timelineItems"]
        info = page["pageInfo"]
        if info["hasNextPage"] and (not info["endCursor"] or info["endCursor"] == cache["after"]):
            raise ValueError("GitHub pagination did not advance")
        cache["item"] = {key: value for key, value in item.items() if key != "timelineItems"}
        cache["events"].extend(historical_events([event for event in page["nodes"] if event], cutoff))
        cache["after"] = info["endCursor"]
        cache["complete"] = not info["hasNextPage"]
        cache["fetched_at"] = datetime.now(timezone.utc).isoformat()
        atomic_json(path, cache)
        if cache["complete"]:
            return cache["item"], cache["events"]


def fetch_reviews(client, repository, record, cache_dir, cutoff):
    """Checkpoint each REST page; incomplete review collections never reach sidecars."""
    path = cache_dir / f"reviews-{record['id']}.json"
    cache = json.loads(path.read_text()) if path.exists() else {
        "complete": False, "next_page": 1, "reviews": []}
    while not cache["complete"]:
        reviews = client.review_page(repository, record["number"], cache["next_page"])
        if not isinstance(reviews, list):
            raise ValueError("GitHub returned an unexpected reviews response")
        cache["reviews"] = normalize_reviews(cache["reviews"] + reviews, cutoff)
        cache["next_page"] += 1
        cache["complete"] = len(reviews) < 100
        cache["fetched_at"] = datetime.now(timezone.utc).isoformat()
        atomic_json(path, cache)
    return normalize_reviews(cache["reviews"], cutoff)


def historical_events(events, cutoff):
    """Require both event creation and reference occurrence to be within cutoff."""
    unique = {}
    for event in events:
        if timestamp(event["createdAt"]) <= cutoff and (
            not event.get("referencedAt") or timestamp(event["referencedAt"]) <= cutoff
        ):
            unique[event["id"]] = event
    # A merge wins over a simultaneous close event.
    return sorted(unique.values(), key=lambda e: (
        timestamp(e["createdAt"]), e["__typename"] == "MergedEvent"))


def actor_profile(actor):
    if not actor:
        return None
    return {"id": actor.get("databaseId"), "username": actor["login"], "type": actor["__typename"]}


def reconstruct_pr(record, item, events, cutoff):
    if timestamp(item["createdAt"]) > cutoff:
        raise ValueError(f"API creation time is after cutoff for PR #{record['number']}")
    history = historical_events(events, cutoff)
    result = {"id": record["id"], "number": record["number"],
              "github_pr_id": item["databaseId"], "github_issue_id": item["github_issue_id"],
              "state": "OPEN",
              "closed_at": None, "closed_by": None, "merged": False,
              "merged_at": None, "merged_by": None,
              "referenced_issues": [], "timeline_events": history}
    for event in history:
        kind = event["__typename"]
        if kind == "ClosedEvent" and not result["merged"]:
            result.update(state="CLOSED", closed_at=event["createdAt"],
                          closed_by=actor_profile(event.get("actor")))
        elif kind == "ReopenedEvent" and not result["merged"]:
            result.update(state="OPEN", closed_at=None, closed_by=None)
        elif kind == "MergedEvent":
            actor = actor_profile(event.get("actor"))
            result.update(state="MERGED", merged=True, merged_at=event["createdAt"],
                          merged_by=actor, closed_at=event["createdAt"], closed_by=actor)
    return result


def attach_references(prs, issue_timelines, cutoff):
    """Join outgoing PR references by global ID, never by a bare issue number."""
    references = {pr_id: {} for pr_id in prs}
    exported_ids = {pr["github_pr_id"]: pr_id for pr_id, pr in prs.items()}
    if len(exported_ids) != len(prs):
        raise ValueError("Multiple exported records map to the same GitHub PR ID")

    def add(pr, issue, event, reference_type):
        if not pr or not issue or pr.get("__typename") != "PullRequest" or issue.get("__typename") != "Issue":
            return
        pr_id = exported_ids.get(pr["databaseId"])
        if pr_id not in prs or timestamp(issue["createdAt"]) > cutoff:
            return
        link = references[pr_id].setdefault(issue["databaseId"], {
            "id": issue["databaseId"], "number": issue["number"],
            "repository": issue["repository"]["nameWithOwner"],
            "linked_at_cutoff": None, "evidence": {}})
        link["evidence"][event["id"]] = {"event_id": event["id"],
            "type": reference_type, "created_at": event["createdAt"]}

    histories = [(None, pr["timeline_events"]) for pr in prs.values()]
    histories.extend((item, historical_events(events, cutoff)) for item, events in issue_timelines)
    for item, events in histories:
        for event in events:
            kind = event["__typename"]
            if kind == "CrossReferencedEvent":
                add(event.get("source"), event.get("target"), event, "mention")
            elif kind in ("ConnectedEvent", "DisconnectedEvent"):
                source, subject = event.get("source"), event.get("subject")
                for pr, issue in ((source, subject), (subject, source)):
                    add(pr, issue, event, "connected" if kind == "ConnectedEvent" else "disconnected")
            elif kind == "ClosedEvent" and item:
                add(event.get("closer"), {**item, "__typename": "Issue"}, event, "closed_issue")
    for pr_id, links in references.items():
        for link in links.values():
            link["evidence"] = sorted(link["evidence"].values(), key=lambda e: (timestamp(e["created_at"]), e["event_id"]))
            connections = [e for e in link["evidence"] if e["type"] in ("connected", "disconnected")]
            if connections:
                link["linked_at_cutoff"] = connections[-1]["type"] == "connected"
        prs[pr_id]["referenced_issues"] = sorted(links.values(), key=lambda link: link["id"])


def prepare(project, input_dir, github_repo=None):
    name = project["name"]
    if Path(name).name != name or name in (".", ".."):
        raise ValueError("Invalid dataset repository name")
    source = input_dir / f"{name}.json"
    raw = source.read_bytes()
    source_hash = hashlib.sha256(raw).hexdigest()
    data = json.loads(raw)
    del raw
    cutoff = cutoff_for(project)
    eligible = {}
    duplicates = {}
    for key in ("prs", "issues"):
        records = [r for r in data.get(key) or [] if timestamp(r["created_at"]) <= timestamp(cutoff)]
        by_id, by_number = {}, {}
        for record in records:
            record = {key: record[key] for key in ("id", "number", "created_at")}
            previous = by_id.get(record["id"])
            if (previous is not None and previous != record) or (
                record["number"] in by_number and by_number[record["number"]] != record["id"]
            ):
                raise ValueError(f"Conflicting {key} IDs or numbers in {source}")
            by_id[record["id"]] = record
            by_number[record["number"]] = record["id"]
        eligible[key] = list(by_id.values())
        duplicates[key] = len(records) - len(by_id)
    repository = github_repo or REPO_OVERRIDES.get(name, name.replace("-", "/", 1))
    if len(repository.split("/")) != 2 or not all(repository.split("/")):
        raise ValueError("GitHub repository must be owner/name")
    metadata = {"schema_version": SCHEMA_VERSION, "dataset_name": name,
                "github_repository": repository, "cutoff": cutoff,
                "extension_target": project["extension_target"],
                "source_file": str(source.resolve()), "source_sha256": source_hash,
                "eligible_prs": len(eligible["prs"]), "eligible_issues": len(eligible["issues"]),
                "duplicate_prs_skipped": duplicates["prs"], "duplicate_issues_skipped": duplicates["issues"],
                "excluded_prs_after_cutoff": len(data.get("prs") or []) - len(eligible["prs"]) - duplicates["prs"],
                "excluded_issues_after_cutoff": len(data.get("issues") or []) - len(eligible["issues"]) - duplicates["issues"]}
    return metadata, eligible


def enrich_repository(client, metadata, eligible, output_dir, refresh=False):
    # Keep immutable cache generations; refresh does not destroy earlier progress.
    identity = json.dumps(metadata, sort_keys=True).encode()
    generation = hashlib.sha256(identity).hexdigest()[:20]
    if refresh:
        generation += "-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    cache_dir = output_dir / ".cache" / metadata["dataset_name"] / generation
    cutoff = timestamp(metadata["cutoff"])
    prs = {}
    for key, kind in (("prs", "pullRequest"), ("issues", "issue")):
        issue_timelines = [] if key == "issues" else None
        for index, record in enumerate(eligible[key], 1):
            print(f"{metadata['dataset_name']}: {kind} {index}/{len(eligible[key])} (#{record['number']})", flush=True)
            item, events = fetch_timeline(client, metadata["github_repository"], kind, record, cache_dir, cutoff)
            if key == "prs":
                prs[record["id"]] = reconstruct_pr(record, item, events, cutoff)
                prs[record["id"]]["reviews"] = fetch_reviews(
                    client, metadata["github_repository"], record, cache_dir, cutoff)
            elif timestamp(item["createdAt"]) <= cutoff:
                issue_timelines.append((item, events))
            else:
                raise ValueError(f"API creation time is after cutoff for issue #{record['number']}")
    attach_references(prs, issue_timelines, cutoff)
    destination = output_dir / f"{metadata['dataset_name']}.json"
    result = {**metadata, "reviews_collected": True, "status": "complete", "enriched_at": datetime.now(timezone.utc).isoformat(),
              "coverage": {
                  "general_references": "Outgoing PR mentions in exported issue timelines only",
                  "additional_links": "Issue connections in exported PR and issue timelines",
                  "reviews": "Submitted reviews at or before cutoff; pending reviews excluded. "
                      "Review state and body are observed at collection time; later dismissals/edits are not reconstructed.",
                  "historical_limitations": "Only surviving API events; actor logins and repository names are current. "
                      "Current closingIssuesReferences and willCloseTarget are not used as historical evidence. "
                      "closed_issue evidence records a closure event, not proof the issue remained closed. "
                      "This sidecar does not filter comments or commits in the original exports."},
              "prs": sorted(prs.values(), key=lambda pr: pr["number"])}
    atomic_json(destination, result)
    return destination


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=ROOT / "dataset/truck_factors.json")
    parser.add_argument("--input", type=Path, default=ROOT / "dataset/output")
    parser.add_argument("--output", type=Path, default=ROOT / "dataset/enrichment")
    parser.add_argument("--repo", help="Exact dataset name; omit to process all projects")
    parser.add_argument("--github-repo", help="Override owner/name for a single --repo (e.g. psf/requests)")
    parser.add_argument("--plan", action="store_true", help="Write manifest.json without making API requests")
    parser.add_argument("--refresh", action="store_true", help="Fetch fresh timelines instead of resuming cached pages")
    args = parser.parse_args(argv)
    # Output/cache paths must never overlap any source dataset file.
    source_dir, output_dir = args.input.resolve(), args.output.resolve()
    if source_dir == output_dir or source_dir in output_dir.parents or output_dir in source_dir.parents:
        parser.error("--output and --input directories must not overlap")
    if output_dir in args.dataset.resolve().parents:
        parser.error("--output must not contain the dataset metadata file")
    if args.github_repo and not args.repo:
        parser.error("--github-repo requires --repo")
    projects = json.loads(args.dataset.read_text())["projects"]
    if args.repo:
        projects = [project for project in projects if project["name"] == args.repo]
        if not projects:
            parser.error("No matching repository in truck_factors.json")
    prepared = [prepare(project, source_dir, args.github_repo) for project in projects]
    if args.plan:
        destination = output_dir / "manifest.json"
        atomic_json(destination, {"status": "planned", "repositories": [m for m, _ in prepared]})
        print(f"Planned {len(prepared)} repositories: {destination}")
        return 0
    try:
        from dotenv import load_dotenv
    except ImportError:
        pass
    else:
        load_dotenv(ROOT / ".env")
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if not token:
        parser.error("Set GITHUB_TOKEN or GH_TOKEN; .env loading also requires python-dotenv")
    client = GraphQLClient(token)
    failures = 0
    for metadata, eligible in prepared:
        try:
            destination = enrich_repository(client, metadata, eligible, output_dir, args.refresh)
            print(f"Saved {destination}", flush=True)
        except (ValueError, RuntimeError, OSError) as exc:
            failures += 1
            print(f"FAILED {metadata['dataset_name']}: {exc}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
