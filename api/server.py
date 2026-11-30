"""Local graph explorer and explicit repository processing bridge between the Vite frontend and the existing Neo4j graph.
Run from the project root: .venv/bin/python -m api.server
"""
from __future__ import annotations

import json
import math
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv
from neo4j import GraphDatabase, READ_ACCESS, Query
from neo4j.graph import Node, Relationship, Path as GraphPath

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
NODE_LIMIT = 2500
EDGE_LIMIT = 12000


def driver():
    uri = os.getenv("NEO4J_URI")
    if not uri:
        raise ValueError("Set NEO4J_URI, NEO4J_USERNAME and NEO4J_PASSWORD in the project .env, then restart the API.")
    return GraphDatabase.driver(uri, auth=(os.getenv("NEO4J_USERNAME"), os.getenv("NEO4J_PASSWORD")), connection_timeout=8)


def valid_repo(repo):
    if not repo or not re.fullmatch(r"[\w.-]+", repo) or repo in (".", ".."):
        raise ValueError("Choose a valid repository name.")
    return repo


def serialize(value):
    if isinstance(value, (Node, Relationship)):
        return {k: serialize(v) for k, v in dict(value).items()}
    if isinstance(value, dict):
        return {str(k): serialize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [serialize(v) for v in value]
    if hasattr(value, "iso_format"):
        return value.iso_format()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def pack(records):
    nodes, edges, rows = {}, {}, []

    def visit(value):
        if isinstance(value, Node):
            props = serialize(value)
            kind = next((label for label in ("Component", "Developer", "File", "PR", "Issue") if label in value.labels), next(iter(value.labels), "Node"))
            nodes[value.element_id] = {"id": value.element_id, "type": kind, "label": str(props.get("name") or props.get("title") or props.get("username") or props.get("email") or props.get("id") or kind), "properties": props}
        elif isinstance(value, Relationship):
            visit(value.start_node)
            visit(value.end_node)
            edges[value.element_id] = {"id": value.element_id, "source": value.start_node.element_id, "target": value.end_node.element_id, "type": value.type, "properties": serialize(value)}
        elif isinstance(value, GraphPath):
            for item in (*value.nodes, *value.relationships):
                visit(item)
        elif isinstance(value, dict):
            for item in value.values():
                visit(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                visit(item)

    for record in records:
        row = dict(record)
        visit(row)
        rows.append(serialize(row))
    truncated = len(nodes) > NODE_LIMIT or len(edges) > EDGE_LIMIT
    visible = dict(list(nodes.items())[:NODE_LIMIT])
    links = [e for e in edges.values() if e["source"] in visible and e["target"] in visible][:EDGE_LIMIT]
    return {"nodes": list(visible.values()), "edges": links, "rows": rows[:100], "truncated": truncated}


SCOPE = """
MATCH (c:Component)-[:HAS]->(f:File)
WHERE f.id STARTS WITH $prefix
WITH collect(DISTINCT c) AS components, collect(DISTINCT f) AS files
OPTIONAL MATCH (pr:PR)-[:MODIFIES]->(c:Component) WHERE c IN components
WITH components, files, collect(DISTINCT pr) AS prs
OPTIONAL MATCH (d:Developer)-[]->(target) WHERE target IN files OR target IN prs
WITH components, files, prs, collect(DISTINCT d) AS developers
OPTIONAL MATCH (pr:PR)-[:REFERENCES]->(i:Issue) WHERE pr IN prs
WITH components, files, prs, developers, collect(DISTINCT i) AS issues
WITH components + files + prs + developers + issues AS scoped
UNWIND scoped AS n
WITH DISTINCT n
"""


def graph(repo):
    with driver() as db, db.session(default_access_mode=READ_ACCESS) as session:
        records = list(session.run(Query(SCOPE + "RETURN n ORDER BY labels(n)[0], elementId(n)", timeout=30), prefix=repo + ":"))
        # Balance types so large file sets do not crowd out people or PRs.
        groups = {}
        for record in records:
            n = record["n"]
            groups.setdefault(next(iter(n.labels), "Node"), []).append(record)
        selected = []
        for group in groups.values():
            selected.extend(group[:max(1, NODE_LIMIT // max(1, len(groups)))])
        selected_ids = {r["n"].element_id for r in selected}
        for record in records:
            if len(selected) >= NODE_LIMIT:
                break
            if record["n"].element_id not in selected_ids:
                selected.append(record)
        ids = [r["n"].element_id for r in selected]
        links = list(session.run(Query("MATCH (a)-[r]->(b) WHERE elementId(a) IN $ids AND elementId(b) IN $ids RETURN a,r,b LIMIT $limit", timeout=30), ids=ids, limit=EDGE_LIMIT + 1))
        result = pack([*selected, *links])
        result.update(repo=repo, total_nodes=len(records), truncated=len(selected) < len(records) or len(links) > EDGE_LIMIT)
        result.pop("rows", None)
        return result


def neighbors(node_id, relationship=None):
    with driver() as db, db.session(default_access_mode=READ_ACCESS) as session:
        records = list(session.run(Query("""
            MATCH (n)-[r]-(neighbor) WHERE elementId(n) = $id
            AND ($relationship IS NULL OR type(r) = $relationship)
            RETURN n, r, neighbor LIMIT 1001
        """, timeout=15), id=node_id, relationship=relationship))
        result = pack(records[:1000])
        result["truncated"] |= len(records) > 1000
        result.pop("rows", None)
        return result


def bus_factor(entries, p):
    for entry in entries:
        score = entry.get("contribution")
        if score is not None and (not math.isfinite(score) or not 0 <= score <= 1):
            raise ValueError("Contribution scores must be finite fractions in [0, 1]. Recompute centrality.")
    entries = sorted((e for e in entries if (e.get("contribution") or 0) > 0), key=lambda e: (
        -e["contribution"], e.get("github_id") is None,
        e.get("github_id") or 0, e.get("email") or "",
    ))
    selected = []
    for entry in entries:
        selected.append(entry)
        if math.fsum(e["contribution"] for e in selected) > p:
            break
    if selected and math.fsum(e["contribution"] for e in selected) <= p:
        raise ValueError("Contribution scores do not exceed the threshold. Recompute centrality.")
    return {"bus_factor": len(selected), "developers": selected, "contribution_loss": math.fsum(e["contribution"] for e in selected), "contributors": len(entries)}


DEFAULT_WEIGHTS = {
    "commit_weight": 5.0, "pr_weight_open": 4.0, "pr_weight_close": 4.0,
    "review_weight": 3.0, "comment_weight": 2.0, "issue_weight": 1.0,
}
ACTIVITY_FIELDS = {
    "commit_weight": "n_commits", "pr_weight_open": "n_prs_open",
    "pr_weight_close": "n_prs_close", "comment_weight": "n_comments",
    "issue_weight": "n_issue_comments", "review_weight": "n_reviews",
}


def validate_weights(weights=None):
    result = {**DEFAULT_WEIGHTS, **(weights or {})}
    if result.keys() != DEFAULT_WEIGHTS.keys():
        raise ValueError("Unknown contribution weight.")
    for key, value in result.items():
        if not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 20:
            raise ValueError(f"{key} must be a finite number between 0 and 20.")
    return result


def weighted_entries(entries, weights):
    """Reweight raw activities, then normalize within this project or component."""
    scored = []
    for entry in entries:
        if any(entry.get(field) is None for field in ACTIVITY_FIELDS.values()):
            raise ValueError("Raw activity counts are missing. Regenerate project contribution scores.")
        counts = [entry[field] for field in ACTIVITY_FIELDS.values()]
        if any(not isinstance(n, (int, float)) or not math.isfinite(n) or n < 0 for n in counts):
            raise ValueError("Activity counts must be finite nonnegative numbers.")
        score = math.fsum(entry[field] * weights[key] for key, field in ACTIVITY_FIELDS.items())
        scored.append({**entry, "weighted_score": score})
    total = math.fsum(entry["weighted_score"] for entry in scored)
    return [{**entry, "contribution": entry["weighted_score"] / total if total else 0.0} for entry in scored]


# Read raw activities using the same paths and deduplication as weighted_degree.
# No stored centrality properties or relationships are changed by slider adjustments.
COMPONENT_ACTIVITIES = """
MATCH (c:Component)
WHERE EXISTS { MATCH (c)-[:HAS]->(f:File) WHERE f.id STARTS WITH $prefix }
CALL (c) {
    MATCH (d:Developer)-[r:COMMIT]->(f:File)<-[:HAS]-(c)
    WITH d, sum(coalesce(r.n_commits, 0)) AS n
    RETURN d, n AS commits, 0 AS prs_open, 0 AS prs_close, 0 AS comments, 0 AS issue_comments, 0 AS reviews
    UNION ALL
    MATCH (d:Developer)-[:OPENS]->(pr:PR)-[:MODIFIES]->(c)
    WITH d, count(DISTINCT pr) AS n
    RETURN d, 0 AS commits, n AS prs_open, 0 AS prs_close, 0 AS comments, 0 AS issue_comments, 0 AS reviews
    UNION ALL
    MATCH (d:Developer)-[:CLOSED]->(pr:PR)-[:MODIFIES]->(c)
    WITH d, count(DISTINCT pr) AS n
    RETURN d, 0 AS commits, 0 AS prs_open, n AS prs_close, 0 AS comments, 0 AS issue_comments, 0 AS reviews
    UNION ALL
    MATCH (d:Developer)-[r:COMMENTS]->(:PR)-[:MODIFIES]->(c)
    WITH DISTINCT d, r
    WITH d, sum(coalesce(r.n_comments, 0)) AS n
    RETURN d, 0 AS commits, 0 AS prs_open, 0 AS prs_close, n AS comments, 0 AS issue_comments, 0 AS reviews
    UNION ALL
    MATCH (d:Developer)-[r:ISSUE_COMMENT]->(:Issue)<-[:REFERENCES]-(:PR)-[:MODIFIES]->(c)
    WITH DISTINCT d, r
    WITH d, sum(coalesce(r.n_comments, 0)) AS n
    RETURN d, 0 AS commits, 0 AS prs_open, 0 AS prs_close, 0 AS comments, n AS issue_comments, 0 AS reviews
    UNION ALL
    MATCH (d:Developer)-[r:REVIEW]->(:PR)-[:MODIFIES]->(c)
    WITH d, count(DISTINCT r) AS n
    RETURN d, 0 AS commits, 0 AS prs_open, 0 AS prs_close, 0 AS comments, 0 AS issue_comments, n AS reviews
}
RETURN elementId(c) AS component_id, elementId(d) AS developer_id,
       d.id AS github_id, coalesce(d.name, d.email, d.username) AS name, d.email AS email,
       sum(commits) AS n_commits, sum(prs_open) AS n_prs_open,
       sum(prs_close) AS n_prs_close, sum(comments) AS n_comments,
       sum(issue_comments) AS n_issue_comments, sum(reviews) AS n_reviews
"""


def analysis(repo, p, weights=None):
    if not math.isfinite(p) or not 0 <= p < 1:
        raise ValueError("The contribution threshold must be between 0 and 1 (exclusive of 1).")
    weights = validate_weights(weights)
    directory = ROOT / "results" / repo
    project = None
    notes = []
    if not any(weights.values()):
        notes.append("All activity weights are zero. No contributions are counted, so bus factors are zero.")
    saved = directory / "project.json"
    if saved.exists():
        data = json.loads(saved.read_text())
        if data.get("reviews_collected") is not True:
            notes.append("Project scores predate review collection. Re-enrich reviews, rebuild the graph, and regenerate project scores.")
        elif "project_contribution_scores" in data:
            try:
                entries = weighted_entries(data["project_contribution_scores"], weights)
                project = {**bus_factor(entries, p), "source": "Reweighted project activity counts"}
            except ValueError as exc:
                notes.append(str(exc))
    if project is None:
        notes.append(f"Project scores unavailable for these weights. Run: python -m coverage.coverage {repo}")
    components = []
    try:
        with driver() as db:
            metadata, _, _ = db.execute_query(Query("""
                MATCH (c:Component) WHERE EXISTS { MATCH (c)-[:HAS]->(f:File) WHERE f.id STARTS WITH $prefix }
                RETURN elementId(c) AS id, c.name AS name, c.total_files AS files,
                       (c.reviews_collected = true AND $repo IN coalesce(c.review_repositories, [])) AS reviews_collected
            """, timeout=30), prefix=repo + ":", repo=repo, routing_="r")
            records, _, _ = db.execute_query(Query(COMPONENT_ACTIVITIES, timeout=30), prefix=repo + ":", routing_="r")
            by_component = {}
            for record in records:
                entry = dict(record)
                by_component.setdefault(entry.pop("component_id"), []).append(entry)
            missing_reviews = False
            for component in metadata:
                if component.get("reviews_collected") is not True:
                    missing_reviews = True
                    continue
                entries = weighted_entries(by_component.get(component["id"], []), weights)
                components.append({**dict(component), **bus_factor(entries, p), "source": "Reweighted Neo4j activity counts"})
            if missing_reviews:
                notes.append("Some components lack review collection. Re-enrich reviews and rebuild the graph before calculating their scores.")
    except Exception:
        components = []
        notes.append("Live component activity unavailable. Reconnect to Neo4j to recalculate component weights.")
        # Older saved component results only contain the selected contributors,
        # so they cannot be reweighted or normalized as a complete component.
        if weights == DEFAULT_WEIGHTS:
            for path in sorted((directory / "component").glob("*.json")):
                data = json.loads(path.read_text())
                if data.get("reviews_collected") is True and data.get("p") == p:
                    components.append({"id": data["component"], "name": data["component"], "files": None, "contributors": None, **data, "source": "Saved component result (default weights)"})
    return {"repo": repo, "p": p, "weights": weights, "project": project, "components": sorted(components, key=lambda c: c["bus_factor"]), "notes": notes}


def summarize_component_impact(graph_data, entries, p):
    """Simulate identity-based removal; preserve original score denominators."""
    selected = bus_factor(entries, p)
    removed_ids = {entry["developer_id"] for entry in selected["developers"]}
    contributors = [{**entry, "id": entry["developer_id"], "removed": entry["developer_id"] in removed_ids} for entry in entries]
    files = {node["id"]: {"id": node["id"], "name": node["label"], "authors": {}}
             for node in graph_data["nodes"] if node["type"] == "File"}
    # Multiple records for one relationship must not count the same commit twice.
    seen = set()
    for edge in graph_data["edges"]:
        if edge["type"] != "COMMIT" or edge["target"] not in files or edge["id"] in seen:
            continue
        seen.add(edge["id"])
        commits = edge["properties"].get("n_commits") or 0
        if commits > 0:
            authors = files[edge["target"]]["authors"]
            authors[edge["source"]] = authors.get(edge["source"], 0) + commits
    coverage = []
    for file in files.values():
        before = file["authors"]
        after = {key: value for key, value in before.items() if key not in removed_ids}
        status = "unmapped" if not before else "uncovered" if not after else "reduced" if len(after) < len(before) else "retained"
        coverage.append({"id": file["id"], "name": file["name"], "status": status,
                         "before_authors": len(before), "after_authors": len(after),
                         "before_commits": sum(before.values()), "after_commits": sum(after.values())})
    total = math.fsum(entry["weighted_score"] for entry in entries)
    lost = math.fsum(entry["weighted_score"] for entry in selected["developers"])
    before_covered = sum(file["before_authors"] > 0 for file in coverage)
    after_covered = sum(file["after_authors"] > 0 for file in coverage)
    coverage.sort(key=lambda f: ({"uncovered": 0, "reduced": 1, "unmapped": 2, "retained": 3}[f["status"]], f["name"]))
    # Only the drawing is bounded; all counts above use the full component data.
    visible_nodes = graph_data["nodes"][:NODE_LIMIT]
    visible_ids = {node["id"] for node in visible_nodes}
    visible_edges = [edge for edge in graph_data["edges"] if edge["source"] in visible_ids and edge["target"] in visible_ids][:EDGE_LIMIT]
    return {"removed_ids": sorted(removed_ids), "removed_developers": selected["developers"],
            "contributors": contributors, "contribution_loss": selected["contribution_loss"],
            "before": {"weighted_score": total, "contributors": sum(entry["weighted_score"] > 0 for entry in entries), "covered_files": before_covered},
            "after": {"weighted_score": total - lost, "contributors": sum(entry["weighted_score"] > 0 and entry["developer_id"] not in removed_ids for entry in entries), "covered_files": after_covered},
            "file_count": len(coverage), "newly_uncovered": sum(file["status"] == "uncovered" for file in coverage),
            "reduced_files": sum(file["status"] == "reduced" for file in coverage),
            "unmapped_files": sum(file["status"] == "unmapped" for file in coverage), "files": coverage,
            "graph": {"nodes": visible_nodes, "edges": visible_edges,
                      "truncated": len(visible_nodes) < len(graph_data["nodes"]) or len(visible_edges) < len(graph_data["edges"])}}


def component_impact(repo, component_id, p, weights=None):
    if not component_id or len(component_id) > 250:
        raise ValueError("Select a valid component to simulate.")
    if not math.isfinite(p) or not 0 <= p < 1:
        raise ValueError("The contribution threshold must be between 0 and 1 (exclusive of 1).")
    weights = validate_weights(weights)
    with driver() as db:
        metadata, _, _ = db.execute_query(Query("""
            MATCH (c:Component) WHERE elementId(c) = $id
            AND EXISTS { MATCH (c)-[:HAS]->(f:File) WHERE f.id STARTS WITH $prefix }
            RETURN c
        """, timeout=20), id=component_id, prefix=repo + ":", routing_="r")
        if not metadata:
            raise ValueError("Component not found in the selected repository. Reconnect to Neo4j and refresh analysis.")
        component = metadata[0]["c"]
        if component.get("reviews_collected") is not True or repo not in (component.get("review_repositories") or []):
            raise ValueError("This component lacks review collection. Re-enrich reviews and rebuild the graph before simulating developer loss.")
        activity_query = COMPONENT_ACTIVITIES.replace("WHERE EXISTS {", "WHERE elementId(c) = $component_id AND EXISTS {", 1)
        activities, _, _ = db.execute_query(Query(activity_query, timeout=30), component_id=component_id, prefix=repo + ":", routing_="r")
        entries = weighted_entries([dict(record) for record in activities], weights)
        records, _, _ = db.execute_query(Query("""
            MATCH (c:Component)-[h:HAS]->(f:File)
            WHERE elementId(c) = $id AND f.id STARTS WITH $prefix
            OPTIONAL MATCH (d:Developer)-[r:COMMIT]->(f)
            RETURN f, h, d, r
        """, timeout=30), id=component_id, prefix=repo + ":", routing_="r")
        nodes = {component_id: {"id": component_id, "type": "Component", "label": component["name"], "properties": serialize(component)}}
        edges = {}
        for record in records:
            file, developer, relationship = record["f"], record["d"], record["r"]
            nodes[file.element_id] = {"id": file.element_id, "type": "File", "label": file["name"], "properties": serialize(file)}
            has_id = record["h"].element_id
            edges[has_id] = {"id": has_id, "type": "HAS", "source": component_id, "target": file.element_id, "properties": {}}
            if developer is not None:
                nodes[developer.element_id] = {"id": developer.element_id, "type": "Developer", "label": str(developer.get("name") or developer.get("email") or developer.get("username") or developer.element_id), "properties": serialize(developer)}
                edges[relationship.element_id] = {"id": relationship.element_id, "type": "COMMIT", "source": developer.element_id, "target": file.element_id, "properties": {"n_commits": relationship.get("n_commits", 0)}}
        for entry in entries:
            dev_id = entry["developer_id"]
            nodes.setdefault(dev_id, {"id": dev_id, "type": "Developer", "label": str(entry["name"] or entry["email"] or dev_id), "properties": {}})
            # Derived links represent the active weights, not stored centrality.
            if entry["weighted_score"] > 0:
                edge_id = "impact:" + dev_id
                edges[edge_id] = {"id": edge_id, "type": "WEIGHTED_CONTRIBUTION", "source": dev_id, "target": component_id, "properties": {"contribution": entry["contribution"]}}
        graph_data = {"nodes": list(nodes.values()), "edges": list(edges.values())}
        result = summarize_component_impact(graph_data, entries, p)
        return {**result, "component": {"id": component_id, "name": component["name"]}, "repo": repo, "p": p, "weights": weights}


def query_graph(query, repo):
    query = query.strip().rstrip(";")
    if not query or len(query) > 12000:
        raise ValueError("Enter a read-only Cypher query of up to 12,000 characters.")
    # Procedures and LOAD CSV are excluded even if their declared query type is read.
    if re.search(r"\b(CALL|LOAD|EXPLAIN|PROFILE)\b", query, re.I):
        raise ValueError("Use MATCH / RETURN queries. Procedures, imports and query directives are disabled.")
    with driver() as db, db.session(default_access_mode=READ_ACCESS) as session:
        params = {"repo": repo, "repoPrefix": repo + ":"}
        summary = session.run(Query("EXPLAIN " + query, timeout=10), **params).consume()
        if summary.query_type != "r":
            raise ValueError("Only read-only queries are allowed. This explorer cannot modify the graph.")
        result = session.run(Query(query, timeout=15), **params)
        records = []
        for record in result:
            records.append(record)
            if len(records) >= 1001:
                break
        result.consume()
        packed = pack(records[:1000])
        packed["truncated"] |= len(records) > 1000
        return packed


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, data):
        payload = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        url = urlparse(self.path)
        args = parse_qs(url.query)
        try:
            if url.path == "/api/health":
                return self.reply(200, {"status": "ok"})
            if url.path == "/api/github/search":
                from api.github import search_repositories
                return self.reply(200, search_repositories(args.get("q", [""])[0]))
            if url.path == "/api/github/validate":
                from api.pipeline import validate_selection
                return self.reply(200, validate_selection(args.get("repository", [""])[0], args.get("provider", ["ollama"])[0]))
            if url.path == "/api/pipeline/jobs":
                from api.pipeline import list_jobs
                return self.reply(200, {"jobs": list_jobs()})
            if url.path.startswith("/api/pipeline/jobs/"):
                from api.pipeline import read_job, public_job
                return self.reply(200, public_job(read_job(url.path.rsplit("/", 1)[-1])))
            if url.path == "/api/repositories":
                with driver() as db:
                    records, _, _ = db.execute_query(Query("MATCH (f:File) WHERE f.id CONTAINS $separator RETURN DISTINCT split(f.id, $separator)[0] AS name ORDER BY name", timeout=15), separator=":", routing_="r")
                names = [r["name"] for r in records]
                labels = {}
                for path in (ROOT / "dataset" / "historical_structures" / "metadata").glob("*.json"):
                    if path.stem in names:
                        try:
                            labels[path.stem] = json.loads(path.read_text()).get("github_repository") or path.stem
                        except (OSError, ValueError):
                            pass
                return self.reply(200, {"repositories": names, "labels": labels})
            if url.path == "/api/neighbors":
                node_id = args.get("id", [""])[0]
                if not node_id or len(node_id) > 250:
                    raise ValueError("Choose a node to expand.")
                return self.reply(200, neighbors(node_id, args.get("relationship", [None])[0]))
            repo = valid_repo(args.get("repo", [""])[0])
            if url.path == "/api/graph":
                return self.reply(200, graph(repo))
            if url.path == "/api/component-impact":
                return self.reply(200, component_impact(repo, args.get("component_id", [""])[0], float(args.get("p", ["0.5"])[0]), {key: float(args.get(key, [str(default)])[0]) for key, default in DEFAULT_WEIGHTS.items()}))
            if url.path == "/api/analysis":
                return self.reply(200, analysis(repo, float(args.get("p", ["0.5"])[0]), {key: float(args.get(key, [str(default)])[0]) for key, default in DEFAULT_WEIGHTS.items()}))
            self.reply(404, {"error": "Endpoint not found."})
        except ValueError as exc:
            self.reply(400, {"error": str(exc)})
        except Exception:
            self.reply(503, {"error": "Cannot read Neo4j. Check the server .env settings and database availability, then retry."})

    def do_POST(self):
        if self.path not in {"/api/query", "/api/pipeline"}:
            return self.reply(404, {"error": "Endpoint not found."})
        # The API is local-only. Block cross-site browser requests to its query endpoint.
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return self.reply(403, {"error": "Cross-site requests are disabled."})
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 16000:
                raise ValueError("Query request is empty or too large.")
            body = json.loads(self.rfile.read(size))
            if self.path == "/api/pipeline":
                from api.pipeline import start_job
                return self.reply(202, start_job(body.get("repository", ""), body.get("provider", "ollama"), body.get("snapshot")))
            self.reply(200, query_graph(body.get("query", ""), valid_repo(body.get("repo", ""))))
        except ValueError as exc:
            self.reply(400, {"error": str(exc)})
        except Exception as exc:
            # Neo4j messages contain useful syntax locations, but not connection details.
            from neo4j.exceptions import CypherSyntaxError
            message = ("Repository processing could not start. Check the local API terminal and retry." if self.path == "/api/pipeline" else str(exc.message) if isinstance(exc, CypherSyntaxError) else "Query failed. Check the database connection and Cypher query.")
            self.reply(400, {"error": message})


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    print(f"Repo Atlas API running at http://{args.host}:{args.port}", flush=True)
    from api.pipeline import recover_jobs
    recover_jobs()
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
