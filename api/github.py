"""GitHub discovery and authoritative validation using the pipeline language rules."""
from __future__ import annotations
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

from data_preprocessing.generate_clusters import DEPENDS_LANGUAGES, primary_language

ROOT = Path(__file__).resolve().parents[1]
SUPPORTED_LANGUAGES = list(DEPENDS_LANGUAGES)


def repository_name(value):
    value = str(value).strip()
    if value.startswith("https://github.com/"):
        parsed = urlparse(value)
        if parsed.query or parsed.fragment:
            raise ValueError("Enter a repository URL without a query or fragment.")
        value = parsed.path.strip("/")
    value = value.removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", value) or value.split("/")[1] in {".", ".."}:
        raise ValueError("Enter a GitHub repository as owner/repository or its GitHub URL.")
    return value


def github_get(path, params=None, cache=None):
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("Invalid GitHub API path.")
    url = "https://api.github.com" + path + ("?" + urlencode(params) if params else "")
    cached = cache / (hashlib.sha256(url.encode()).hexdigest() + ".json") if cache else None
    if cached and cached.exists():
        return json.loads(cached.read_text())
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "Repo-Atlas", "X-GitHub-Api-Version": "2022-11-28"}
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        with urlopen(Request(url, headers=headers), timeout=25) as response:
            data = json.load(response)
    except HTTPError as exc:
        if exc.code in (403, 429):
            raise ValueError("GitHub rate limit or access restriction. Configure GITHUB_TOKEN (or GH_TOKEN), or wait for the limit to reset and retry.") from None
        if exc.code == 404:
            raise ValueError("Repository not found or not publicly accessible on GitHub.") from None
        if exc.code == 401:
            raise ValueError("GitHub rejected the configured token. Update GITHUB_TOKEN or GH_TOKEN on the server.") from None
        raise ValueError(f"GitHub could not complete this request (HTTP {exc.code}). Retry shortly.") from None
    except (URLError, TimeoutError):
        raise ValueError("Cannot reach GitHub. Check the server network connection and retry.") from None
    if cached:
        cached.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(cached, data)
    return data


def atomic_json(path, data):
    from tempfile import NamedTemporaryFile
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def summary(repo):
    return {"full_name": repo["full_name"], "description": repo.get("description") or "No description provided.",
            "language": repo.get("language"), "stars": repo.get("stargazers_count", 0),
            "html_url": "https://github.com/" + repo["full_name"], "archived": repo.get("archived", False)}


def search_repositories(query):
    query = query.strip()
    if not 2 <= len(query) <= 200:
        raise ValueError("Enter between 2 and 200 characters to search GitHub.")
    if query.startswith("https://github.com/") or re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", query):
        repo = github_get("/repos/" + repository_name(query))
        items = [repo] if not repo.get("private") else []
    else:
        data = github_get("/search/repositories", {"q": query + " is:public", "per_page": 10})
        if data.get("incomplete_results"):
            raise ValueError("GitHub returned an incomplete search. Try a more specific repository name.")
        items = data.get("items", [])
    return {"repositories": [summary(repo) for repo in items], "supported_languages": SUPPORTED_LANGUAGES}


def inspect_repository(value):
    repo = github_get("/repos/" + repository_name(value))
    if repo.get("private"):
        raise ValueError("Repository discovery currently supports public GitHub repositories.")
    full_name = repository_name(repo["full_name"])
    # Historical dataset imports retain their exact existing snapshot and exports.
    historical = ROOT / "dataset" / "historical_structures"
    existing = None
    for path in sorted((historical / "metadata").glob("*.json")):
        data = json.loads(path.read_text())
        if str(data.get("github_repository", "")).lower() == full_name.lower():
            existing = (path.stem, data)
            break
    if existing:
        dataset, metadata = existing
        structure = json.loads((historical / "structures" / f"{dataset}.json").read_text())
        sha = metadata["selected_commit"]
        snapshot_kind = "Existing historical snapshot"
    else:
        if not repo.get("size"):
            return {**summary(repo), "eligible": False, "reason": "This repository is empty.", "validated_language": None, "supported_languages": SUPPORTED_LANGUAGES}
        commit = github_get(f"/repos/{full_name}/commits/" + quote(repo["default_branch"], safe=""))
        sha = commit["sha"]
        tree = github_get(f"/repos/{full_name}/git/trees/{sha}", {"recursive": "1"})
        if tree.get("truncated"):
            raise ValueError("GitHub truncated this repository tree. Eligibility cannot be verified from incomplete data; use a smaller repository or prepare its dataset locally.")
        structure = {}
        for entry in tree.get("tree", []):
            if entry.get("type") == "blob" and entry.get("mode") in ("100644", "100755"):
                path = entry["path"]
                structure.setdefault(str(Path(path).parent), []).append(path)
        dataset = f"github-{repo['id']}-{repo['name']}"
        metadata = {"dataset_name": dataset, "github_repository": full_name,
                    "github_url": f"https://github.com/{full_name}.git", "selected_commit": sha,
                    "cutoff": datetime.now(timezone.utc).isoformat(), "cutoff_is_approximate": True,
                    "commit_date": commit["commit"]["committer"]["date"], "reference_branch": repo["default_branch"],
                    "file_count": sum(map(len, structure.values()))}
        snapshot_kind = "Current default-branch snapshot"
    language = primary_language(structure)
    eligible = language in DEPENDS_LANGUAGES
    reason = (f"{language} is supported by the clustering pipeline." if eligible else
              f"{language or 'Unknown'} is not supported. The pipeline requires Python, Java, or C/C++.")
    return {**summary(repo), "dataset": dataset, "eligible": eligible, "validated_language": language,
            "reason": reason, "supported_languages": SUPPORTED_LANGUAGES, "snapshot": sha,
            "snapshot_kind": snapshot_kind, "files": sum(map(len, structure.values())),
            "_metadata": metadata, "_structure": structure, "historical": bool(existing)}


def public_inspection(data):
    return {key: value for key, value in data.items() if not key.startswith("_")}
