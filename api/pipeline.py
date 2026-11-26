"""Persistent processing jobs for public GitHub repositories.
Only explicit POST requests start work. One worker runs at a time.
"""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import uuid

from api.github import ROOT, atomic_json, inspect_repository, public_inspection
from data_preprocessing.generate_clusters import DEPENDS_LANGUAGES, primary_language, SEMARC_IMAGE

JOBS = ROOT / "results" / ".pipeline" / "jobs"
EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="repo-pipeline")
LOCK = threading.Lock()
PROVIDERS = {"ollama": "Local Ollama", "groq": "Groq", "genai": "Gemini"}
STAGES = ["validate", "collect", "authors", "cluster", "graph", "centrality", "analysis"]


def now():
    return datetime.now(timezone.utc).isoformat()


def job_path(job_id):
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Invalid processing job.")
    return JOBS / f"{job_id}.json"


def read_job(job_id):
    path = job_path(job_id)
    if not path.exists():
        raise ValueError("Processing job not found.")
    return json.loads(path.read_text())


def public_job(job):
    return {k: v for k, v in job.items() if not k.startswith("_")}


def list_jobs():
    return [public_job(json.loads(path.read_text())) for path in sorted(JOBS.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)][:25]


def recover_jobs():
    # Call only when the API starts, never from a request or the worker process.
    for path in JOBS.glob("*.json"):
        job = json.loads(path.read_text())
        if job["status"] in {"queued", "running"}:
            job.update(status="interrupted", message="The API restarted before processing finished. Retry to resume cached work.", updated_at=now())
            atomic_json(path, job)


def prerequisites(inspection, provider):
    if provider not in PROVIDERS:
        raise ValueError("Choose a supported summary provider.")
    blockers = []
    dataset, sha = inspection.get("dataset"), inspection.get("snapshot")
    if inspection.get("historical"):
        for kind in ("output", "enrichment"):
            if not (ROOT / "dataset" / kind / f"{dataset}.json").exists():
                blockers.append(f"This historical snapshot needs dataset/{kind}/{dataset}.json. Prepare it using the existing export/enrichment commands.")
    elif not (os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")):
        blockers.append("Set GITHUB_TOKEN or GH_TOKEN on the server to collect repository history. Search and language validation do not require a token.")
    cluster = ROOT / "dataset" / "semarc_clusters" / str(dataset) / str(sha) / "cluster_result.json"
    if not cluster.exists():
        if not shutil.which("docker"):
            blockers.append("Install Docker and build the final-project-semarc image to cluster repository source.")
        else:
            try:
                result = subprocess.run(["docker", "image", "inspect", SEMARC_IMAGE], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
                if result.returncode:
                    blockers.append("Start Docker and build the final-project-semarc image (see README).")
            except (OSError, subprocess.TimeoutExpired):
                blockers.append("Docker is unavailable. Start Docker and verify the final-project-semarc image.")
        if provider == "groq":
            if not os.getenv("GROQ_API_KEY"):
                blockers.append("Set GROQ_API_KEY for the selected Groq provider.")
            if importlib.util.find_spec("langchain_groq") is None:
                blockers.append("Install the Groq dependencies with uv sync --extra groq.")
        elif provider == "genai":
            if not (os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")):
                blockers.append("Set GOOGLE_API_KEY or GEMINI_API_KEY for the selected Gemini provider.")
            if importlib.util.find_spec("langchain_google_genai") is None:
                blockers.append("Install the Gemini dependencies with uv sync --extra genai.")
        else:
            from urllib.request import ProxyHandler, build_opener
            try:
                with build_opener(ProxyHandler({})).open("http://127.0.0.1:11434/api/tags", timeout=3) as response:
                    models = json.load(response).get("models", [])
                if not any(m["name"] == "qwen2.5:0.5b" for m in models):
                    blockers.append("Pull the local model with ollama pull qwen2.5:0.5b.")
            except (OSError, ValueError):
                blockers.append("Start Ollama with the qwen2.5:0.5b model, or select a configured cloud provider.")
    if not all(os.getenv(key) for key in ("NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD")):
        blockers.append("Configure NEO4J_URI, NEO4J_USERNAME and NEO4J_PASSWORD on the server.")
    return blockers


def validate_selection(repository, provider="ollama"):
    inspection = inspect_repository(repository)
    return {**public_inspection(inspection), "blockers": prerequisites(inspection, provider) if inspection["eligible"] else [], "provider": provider}


def start_job(repository, provider="ollama", snapshot=None):
    inspection = inspect_repository(repository)
    if not inspection["eligible"]:
        raise ValueError(inspection["reason"])
    if snapshot and snapshot != inspection["snapshot"]:
        raise ValueError("The repository snapshot changed. Select it again to validate the new source before processing.")
    blockers = prerequisites(inspection, provider)
    if blockers:
        raise ValueError(" ".join(blockers))
    with LOCK:
        for path in JOBS.glob("*.json"):
            job = json.loads(path.read_text())
            if job["status"] in {"queued", "running"} and job["dataset"] == inspection["dataset"]:
                return job
        job = {"id": uuid.uuid4().hex, "repository": inspection["full_name"], "dataset": inspection["dataset"],
               "status": "queued", "stage": "validate", "message": "Waiting for the processing worker.",
               "provider": provider, "language": inspection["validated_language"], "snapshot": inspection["snapshot"],
               "created_at": now(), "updated_at": now(), "completed_stages": [], "_inspection": inspection}
        atomic_json(job_path(job["id"]), job)
        EXECUTOR.submit(run_job, job["id"])
        return public_job(job)


def update(job_id, **changes):
    job = read_job(job_id)
    job.update(**changes, updated_at=now())
    atomic_json(job_path(job_id), job)
    return job


def run_job(job_id):
    job = read_job(job_id)
    inspection, provider = job["_inspection"], job["provider"]
    dataset = inspection["dataset"]
    completed = []
    try:
        def stage(name, message):
            update(job_id, status="running", stage=name, message=message, completed_stages=list(completed))
        stage("validate", "Verifying the selected snapshot and database connection.")
        language = primary_language(inspection["_structure"])
        if language not in DEPENDS_LANGUAGES:
            raise ValueError("The selected snapshot does not use a supported primary language.")
        from utils import connect_to_db
        db = connect_to_db()
        db.close()
        completed.append("validate")
        stage("collect", "Preparing repository history and snapshot files.")
        if not inspection["historical"]:
            from api.collect_repository import collect_repository
            collect_repository(inspection, lambda message: update(job_id, message=message))
            historical = ROOT / "dataset" / "historical_structures"
            atomic_json(historical / "structures" / f"{dataset}.json", inspection["_structure"])
            atomic_json(historical / "metadata" / f"{dataset}.json", inspection["_metadata"])
        completed.append("collect")
        stage("authors", "Resolving developers and counting their recorded activities.")
        from data_preprocessing.developers import gather_authors
        data = json.loads((ROOT / "dataset" / "output" / f"{dataset}.json").read_text())
        authors, _ = gather_authors(data)
        atomic_json(ROOT / "dataset" / "authors" / f"{dataset}_authors.json", authors)
        completed.append("authors")
        stage("cluster", "Summarizing source and generating architecture components. This can take several minutes.")
        from data_preprocessing.generate_clusters import Ollama, Groq, GenAI, process_repo, validate_clusters, LANGUAGE_EXTENSIONS
        output = ROOT / "dataset" / "semarc_clusters"
        cluster = output / dataset / inspection["snapshot"] / "cluster_result.json"
        if cluster.exists():
            saved = json.loads(cluster.read_text())
            files = {path for paths in inspection["_structure"].values() for path in paths if Path(path).suffix in LANGUAGE_EXTENSIONS[language]}
            validate_clusters(saved, files)
            if not all(item.get("label") for item in saved["structure"]):
                raise ValueError("Existing clusters lack labels. Generate labels before retrying this pipeline.")
        else:
            output.mkdir(parents=True, exist_ok=True)
            summarizer = {"ollama": Ollama, "groq": Groq, "genai": GenAI}[provider]()
            summarizer.check_model()
            process_repo(dataset, inspection["_metadata"], language, output, summarizer)
        completed.append("cluster")
        stage("graph", "Constructing the repository knowledge graph in Neo4j.")
        from graph_construction.build_graph import build_knowledge_graph
        build_knowledge_graph(dataset)
        completed.append("graph")
        stage("centrality", "Calculating weighted component contributions.")
        from graph_construction.graph_centrality import weighted_degree
        db = connect_to_db()
        try:
            weighted_degree(db)
        finally:
            db.close()
        completed.append("centrality")
        stage("analysis", "Calculating the project bus factor.")
        from coverage.coverage import project_bus_factor
        project_bus_factor(dataset)
        completed.append("analysis")
        update(job_id, status="completed", message="Repository graph and bus-factor analysis are ready.", completed_stages=completed)
    except Exception as exc:
        # Store a concise actionable message, never dump credentials or subprocess environments.
        message = str(exc)
        for key in ("GITHUB_TOKEN", "GH_TOKEN", "GROQ_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY", "NEO4J_PASSWORD"):
            secret = os.getenv(key)
            if secret:
                message = message.replace(secret, "[redacted]")
        update(job_id, status="failed", message=message[:1800] or "Processing failed. Check the local API terminal and retry.", completed_stages=completed)
