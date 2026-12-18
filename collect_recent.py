"""Collect recent GitHub activity for the bus factor evaluation.

Run this inside a GitHub Codespace (or anywhere with Git and a GitHub token),
from the project's top folder.
It uses only the Python standard library.

    python collect_recent.py --repo pallets/click
    python collect_recent.py --repo pallets/click --repo psf/requests

What it collects for each repository, over a date window (default: the last
18 months):

    commits          author login/email, date and files changed (from git)
    pull requests    author, merger, dates, files changed
    reviews          reviewer, date, state, and files of any inline comments
    PR comments      conversation comments on the PR
    issue comments   comments on issues that the PR closed
    file_creators    who first added each file (full git history)
    codeowners       the repository's CODEOWNERS file, if it has one

Output: dataset/recent/<owner>-<repo>.json

The GitHub token is read from GITHUB_TOKEN or GH_TOKEN, or from `gh auth
token`. Codespaces provides one automatically. Progress is checkpointed after
every page, so if the script stops (rate limit, network), run the same command
again and it continues where it left off.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

GRAPHQL_URL = "https://api.github.com/graphql"

# Accounts that are automation, not people. Their activity is dropped.
BOT_LOGINS = {"dependabot", "pre-commit-ci", "github-actions", "renovate",
              "codecov", "allcontributors", "web-flow", "ghost",
              "dependabot-preview", "mergify", "sourcery-ai", "copilot"}

# One page of pull requests with everything attached to them. Nested limits
# are kept small so a page stays well inside GitHub's query cost limits.
PR_QUERY = """
query($owner: String!, $name: String!, $cursor: String, $pageSize: Int!) {
  rateLimit { cost remaining resetAt }
  repository(owner: $owner, name: $name) {
    pullRequests(first: $pageSize, after: $cursor,
                 orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number state createdAt updatedAt mergedAt closedAt
        author { login }
        mergedBy { login }
        files(first: 100) { totalCount nodes { path } }
        reviews(first: 40) {
          nodes {
            author { login } state submittedAt
            comments(first: 20) { nodes { path createdAt } }
          }
        }
        comments(first: 60) { nodes { author { login } createdAt } }
        closingIssuesReferences(first: 3) {
          nodes {
            number
            author { login } createdAt
            comments(first: 30) { nodes { author { login } createdAt } }
          }
        }
      }
    }
  }
}
"""

# Default-branch history, used to map commit SHAs to GitHub logins.
HISTORY_QUERY = """
query($owner: String!, $name: String!, $cursor: String, $since: GitTimestamp!) {
  rateLimit { cost remaining resetAt }
  repository(owner: $owner, name: $name) {
    defaultBranchRef {
      target {
        ... on Commit {
          history(first: 100, after: $cursor, since: $since) {
            pageInfo { hasNextPage endCursor }
            nodes { oid author { email user { login } } }
          }
        }
      }
    }
  }
}
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def is_bot(login):
    """True for automation accounts such as dependabot[bot]."""
    if not login:
        return False
    name = login.lower()
    return name.endswith("[bot]") or name.endswith("-bot") or name in BOT_LOGINS


def login_of(node):
    """Return the lowercase login of an author node, or None for bots/ghosts."""
    login = ((node or {}).get("login") or "").lower()
    return None if not login or is_bot(login) else login


def get_token():
    """Find a GitHub token from the environment or the gh CLI."""
    for key in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(key, "").strip():
            return os.environ[key].strip()
    try:
        return subprocess.check_output(["gh", "auth", "token"], text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        sys.exit("No GitHub token found. In Codespaces run: gh auth login")


def graphql(token, query, variables, attempts=6):
    """Run one GraphQL query with retries and rate-limit waits."""
    body = json.dumps({"query": query, "variables": variables}).encode()
    for attempt in range(1, attempts + 1):
        request = urllib.request.Request(GRAPHQL_URL, data=body, headers={
            "Authorization": f"bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "bus-factor-evaluation",
        })
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            # 502/504: query too heavy or GitHub busy. 403/429: rate limited.
            wait = 60 if error.code in (403, 429) else 5 * attempt
            print(f"  HTTP {error.code}, retry {attempt} in {wait}s", flush=True)
            time.sleep(wait)
            continue
        except (urllib.error.URLError, TimeoutError) as error:
            print(f"  Network error ({error}), retry {attempt}", flush=True)
            time.sleep(5 * attempt)
            continue
        if result.get("errors"):
            message = "; ".join(e.get("message", "") for e in result["errors"])
            if "rate limit" in message.lower():
                print("  Rate limited, waiting 60s", flush=True)
                time.sleep(60)
                continue
            raise RuntimeError(message)
        wait_for_rate_limit(result["data"].get("rateLimit"))
        return result["data"]
    raise RuntimeError("GitHub API kept failing; run the command again later to resume")


def wait_for_rate_limit(limit):
    """Sleep until the hourly budget resets when it is nearly used up."""
    if not limit or limit["remaining"] > 100:
        return
    reset = datetime.fromisoformat(limit["resetAt"].replace("Z", "+00:00"))
    seconds = max(0, (reset - datetime.now(timezone.utc)).total_seconds()) + 5
    print(f"  Rate budget low, sleeping {seconds:.0f}s until reset", flush=True)
    time.sleep(seconds)


def git(*args, cwd):
    """Run git and return its stdout as text."""
    return subprocess.check_output(["git", *args], cwd=cwd, text=True,
                                   errors="replace")


# ---------------------------------------------------------------------------
# Git side: commits and file creators
# ---------------------------------------------------------------------------

def collect_git(owner, name, since, until, clone_dir):
    """Clone without file contents and read commits plus file creators."""
    url = f"https://github.com/{owner}/{name}.git"
    print(f"Cloning {url} (history only)", flush=True)
    subprocess.run(["git", "clone", "--quiet", "--bare", "--filter=blob:none",
                    url, str(clone_dir)], check=True)

    # Commits in the window, without merges, with the files they changed.
    # --no-renames avoids downloading file contents for rename detection.
    log = git("log", "HEAD", "--no-merges", "--no-renames", "--name-only",
              f"--since={since.isoformat()}", f"--until={until.isoformat()}",
              "--format=%x00%H%x1f%ae%x1f%an%x1f%aI", cwd=clone_dir)
    commits = []
    for block in log.split("\x00")[1:]:
        header, _, rest = block.partition("\n")
        sha, email, author, date = header.split("\x1f")
        files = [line for line in rest.splitlines() if line.strip()]
        commits.append({"sha": sha, "email": email.strip().lower(),
                        "name": author, "date": date, "files": files,
                        "login": None})

    # Who first added each file, over the full history (for the baseline's
    # "first authorship" term). Later additions of the same path win last.
    added = git("log", "HEAD", "--no-renames", "--diff-filter=A", "--reverse",
                "--name-only", "--format=%x00%ae%x1f%aI", cwd=clone_dir)
    creators = {}
    for block in added.split("\x00")[1:]:
        header, _, rest = block.partition("\n")
        email, date = header.split("\x1f")
        for path in rest.splitlines():
            if path.strip() and path not in creators:
                creators[path] = {"email": email.strip().lower(), "date": date}

    codeowners = None
    for path in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"):
        try:
            codeowners = git("show", f"HEAD:{path}", cwd=clone_dir)
            break
        except subprocess.CalledProcessError:
            continue
    print(f"  {len(commits)} commits, {len(creators)} file creators, "
          f"CODEOWNERS {'found' if codeowners else 'not found'}", flush=True)
    return commits, creators, codeowners


# ---------------------------------------------------------------------------
# API side: commit logins and pull requests
# ---------------------------------------------------------------------------

def collect_logins(token, owner, name, since, state):
    """Map commit SHAs and emails to GitHub logins via branch history."""
    logins = state.setdefault("sha_logins", {})
    cursor = state.get("history_cursor")
    if state.get("history_done"):
        return logins
    print("Mapping commits to GitHub logins", flush=True)
    while True:
        data = graphql(token, HISTORY_QUERY, {"owner": owner, "name": name,
                                              "cursor": cursor,
                                              "since": since.isoformat()})
        history = data["repository"]["defaultBranchRef"]["target"]["history"]
        for node in history["nodes"]:
            user = (node.get("author") or {}).get("user")
            if user and user.get("login"):
                logins[node["oid"]] = user["login"].lower()
        cursor = history["pageInfo"]["endCursor"]
        state["history_cursor"] = cursor
        if not history["pageInfo"]["hasNextPage"]:
            state["history_done"] = True
            return logins


def simplify_pr(node):
    """Keep only the fields the evaluation uses, with bots removed."""
    reviews = []
    for review in (node.get("reviews") or {}).get("nodes") or []:
        reviewer = login_of(review.get("author"))
        if reviewer:
            reviews.append({
                "login": reviewer, "state": review.get("state"),
                "date": review.get("submittedAt"),
                "comment_paths": [c["path"] for c in
                                  (review.get("comments") or {}).get("nodes") or []
                                  if c.get("path")],
            })
    comments = [{"login": login_of(c.get("author")), "date": c.get("createdAt")}
                for c in (node.get("comments") or {}).get("nodes") or []]
    issue_comments = []
    for issue in (node.get("closingIssuesReferences") or {}).get("nodes") or []:
        people = [{"login": login_of(issue.get("author")), "date": issue.get("createdAt")}]
        people += [{"login": login_of(c.get("author")), "date": c.get("createdAt")}
                   for c in (issue.get("comments") or {}).get("nodes") or []]
        issue_comments += [p for p in people if p["login"]]
    files = node.get("files") or {}
    return {
        "number": node["number"], "state": node.get("state"),
        "author": login_of(node.get("author")),
        "merged_by": login_of(node.get("mergedBy")),
        "created_at": node.get("createdAt"), "merged_at": node.get("mergedAt"),
        "updated_at": node.get("updatedAt"),
        "files": [f["path"] for f in files.get("nodes") or []],
        "files_truncated": (files.get("totalCount") or 0) > 100,
        "reviews": reviews,
        "comments": [c for c in comments if c["login"]],
        "issue_comments": issue_comments,
    }


def collect_prs(token, owner, name, since, state, save):
    """Page through PRs, newest update first, until older than the window."""
    prs = state.setdefault("prs", {})
    if state.get("prs_done"):
        return prs
    cursor, page_size = state.get("pr_cursor"), 25
    print(f"Collecting pull requests (resuming with {len(prs)})" if prs
          else "Collecting pull requests", flush=True)
    while True:
        try:
            data = graphql(token, PR_QUERY, {"owner": owner, "name": name,
                                             "cursor": cursor, "pageSize": page_size})
        except RuntimeError as error:
            if page_size > 5 and ("timeout" in str(error).lower()
                                  or "resource limits" in str(error).lower()):
                page_size = max(5, page_size // 2)
                print(f"  Query too heavy, page size now {page_size}", flush=True)
                continue
            raise
        connection = data["repository"]["pullRequests"]
        oldest = None
        for node in connection["nodes"]:
            oldest = node["updatedAt"]
            if datetime.fromisoformat(oldest.replace("Z", "+00:00")) < since:
                continue
            prs[str(node["number"])] = simplify_pr(node)
        cursor = connection["pageInfo"]["endCursor"]
        state["pr_cursor"] = cursor
        save()
        print(f"  {len(prs)} PRs so far (last updated {oldest})", flush=True)
        done = (not connection["pageInfo"]["hasNextPage"] or oldest is None or
                datetime.fromisoformat(oldest.replace("Z", "+00:00")) < since)
        if done:
            state["prs_done"] = True
            save()
            return prs


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def collect(repo, args, token):
    """Collect one repository and write its JSON file."""
    owner, name = repo.split("/", 1)
    output = args.output / f"{owner}-{name}.json"
    partial = output.with_suffix(".partial.json")
    until = datetime.now(timezone.utc)
    since = until - timedelta(days=round(args.months * 30.44))

    state = json.loads(partial.read_text()) if partial.exists() else {}
    if state:
        since = datetime.fromisoformat(state["since"])
        until = datetime.fromisoformat(state["until"])
        print(f"Resuming {repo} from checkpoint", flush=True)
    state.update(since=since.isoformat(), until=until.isoformat())

    def save():
        partial.write_text(json.dumps(state))

    if "commits" not in state:
        with tempfile.TemporaryDirectory() as tmp:
            commits, creators, codeowners = collect_git(
                owner, name, since, until, Path(tmp) / "repo.git")
        state.update(commits=commits, file_creators=creators, codeowners=codeowners)
        save()

    sha_logins = collect_logins(token, owner, name, since, state)
    save()
    # Attach logins to commits; learn email -> login for the file creators.
    email_logins = {}
    for commit in state["commits"]:
        commit["login"] = sha_logins.get(commit["sha"])
        if commit["login"]:
            email_logins.setdefault(commit["email"], commit["login"])
    for info in state["file_creators"].values():
        info["login"] = email_logins.get(info["email"])

    prs = collect_prs(token, owner, name, since, state, save)

    result = {
        "repository": repo, "since": state["since"], "until": state["until"],
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "commits": [c for c in state["commits"]
                    if not is_bot(c["login"]) and "[bot]" not in c["email"]
                    and c["email"] != "noreply@github.com"],
        "prs": sorted(prs.values(), key=lambda pr: pr["number"]),
        "file_creators": state["file_creators"],
        "codeowners": state["codeowners"],
    }
    output.write_text(json.dumps(result, indent=1))
    partial.unlink(missing_ok=True)
    print(f"Saved {output}: {len(result['commits'])} commits, "
          f"{len(result['prs'])} PRs, "
          f"{sum(len(p['reviews']) for p in result['prs'])} reviews\n", flush=True)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", action="append", required=True,
                        help="owner/name, e.g. pallets/click; repeat for more")
    parser.add_argument("--months", type=float, default=18,
                        help="How far back to collect (default 18)")
    parser.add_argument("--output", type=Path, default=Path("dataset/recent"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    token = get_token()
    for repo in args.repo:
        if repo.count("/") != 1:
            parser.error(f"Use owner/name, not {repo!r}")
        collect(repo, args, token)


if __name__ == "__main__":
    main()
