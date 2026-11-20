from config import AUTHOR_DIR,COMPONENTS_DIR,DATASET_DIR, OUTPUT_DIR
from neo4j import GraphDatabase
from dotenv import load_dotenv
import json
import os


# python -m graph_construction.build_graph

def connect_to_db():
    """
    Makes connection to Neo4J graph database
    """
    load_dotenv()

    # Get configuration values
    URI = os.getenv("NEO4J_URI")
    USERNAME = os.getenv("NEO4J_USERNAME")
    PASSWORD = os.getenv("NEO4J_PASSWORD")
    try:
        driver = GraphDatabase.driver(URI,auth=(USERNAME,PASSWORD))
        driver.verify_connectivity()
        print("Connection succeeded")
        return driver
    except Exception as e:
        print("Connection failed")
        raise e

def create_developer(driver,authors:dict):
    query = """
    MERGE (d:Developer {
        name: $name,
        id: $id,
        total_commits: $total_commits,
        total_prs_opened: $total_prs_opened,
        total_pr_comments: $total_pr_comments,
        files_touched: $files_touched,
        total_issue_comments: $total_issue_comments
    })
    RETURN d
    """

    if authors["github_id"] is None:
        return

    records, summary, keys = driver.execute_query(
        query,
        name=authors["name"],
        id=authors["github_id"],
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


def gather_files(repo,repo_data,structure):
    """Count unique commits and author emails for historical snapshot paths only.

    Authors without an email do not contribute to n_contributors, but their
    commits still count. Paths in the historical structure start with zero counts
    even when they have no recorded history.
    """
    files = {
        name: {"contributors": set(), "commits": set()}
        for paths in structure.values() for name in paths
    }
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
            name = change.get("file")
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


def build_knowledge_graph(repo:str):

    driver = connect_to_db()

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

    structure_path = os.path.join(DATASET_DIR,"historical_structures","structures",f"{repo}.json")
    with open(structure_path,"r",encoding="utf-8") as f:
        structure = json.load(f)

    # Access PR data
    prs = repo_data.get("prs")
    issues = repo_data.get("issues")

    # --- Create Nodes ---
    # Create authors nodes
    #for author in authors:
    #    create_developer(driver,author)

    # Create Component Nodes
    #for component in components["structure"]:
    #    create_component(driver,component)

    #for file in gather_files(repo,repo_data,structure):
    #    create_file(driver,file)

    # Create PRs
    #for pr in prs:
    #    create_pr(driver,pr)

    #for issue in issues:
    #    create_issue(driver,issue)

    # --- Create Edges ---
    for component in components["structure"]:
        create_has(driver,repo,component)
    
    for pr in prs:
        create_opens(driver,pr)


if __name__ == "__main__":
    build_knowledge_graph("ReactiveX-RxJava")
