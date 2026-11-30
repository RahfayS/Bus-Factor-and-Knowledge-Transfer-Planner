"""Internal Compose worker. Only the API can reach it on the clustering network."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock

WORK_ROOT = Path(os.environ.get("SEMARC_WORK_ROOT", "/app/dataset"))
LANGUAGES = {"Python": "python", "Java": "java", "C/C++": "cpp"}
JOB_LOCK = Lock()


def cluster_commands(payload, root=None):
    """Construct fixed tool commands; requests cannot choose an executable."""
    work = Path(payload["work"]).resolve(strict=True)
    work.relative_to((root or WORK_ROOT).resolve(strict=True))
    project, language = payload["project"], payload["language"]
    if not isinstance(project, str) or not re.fullmatch(r"[\w.-]+", project) or project in {".", ".."}:
        raise ValueError("Invalid project name")
    if language not in LANGUAGES:
        raise ValueError("Unsupported clustering language")
    source = (work / "source" / project).resolve(strict=True)
    source.relative_to(work)
    if not source.is_dir() or not (work / "CodeSem.json").is_file():
        raise ValueError("Shared source files or CodeSem.json are missing")
    includes = ["--auto-include"] if language == "C/C++" else []
    depends = ["java", "-Xmx2g", "-jar", "ext_tools/depends-0.9.7.jar",
               "--detail", "--output-self-deps", "-f=json", "-s", "-p", "/",
               "-d", str(work / "deps"), *includes, LANGUAGES[language], str(source), "depends"]
    return work, source, depends


def run_tool(command):
    # Write potentially large tool output to disk and retain the useful tail on failure.
    with tempfile.TemporaryFile() as log:
        result = subprocess.run(command, cwd="/semarc", stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, timeout=7200)
        if result.returncode:
            log.seek(0, 2)
            log.seek(max(0, log.tell() - 12000))
            raise RuntimeError("SemArc tool failed (exit %s): %s" % (
                result.returncode, log.read().decode(errors="replace")))


def cluster(payload):
    work, source, depends = cluster_commands(payload)
    (work / "deps").mkdir(exist_ok=True)
    run_tool(depends)
    graphs = sorted((work / "deps").glob("*.json"))
    if len(graphs) != 1:
        raise RuntimeError("Expected exactly one Depends JSON graph")
    run_tool(["python", "SemArc.py", str(source), "--dependency-json", str(graphs[0]),
              "-s", "stopwords/stopwords.txt", "-c", str(work / "CodeSem.json"),
              "--cache_dir", str(work / "cache"), "-o", str(work / "results"), "--no_fig"])
    if not (work / "results" / payload["project"] / "cluster_result.json").is_file():
        raise RuntimeError("SemArc did not produce cluster_result.json")


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self.reply(200, {"status": "ok"})
        self.reply(404, {"error": "Not found"})

    def do_POST(self):
        if self.path != "/cluster":
            return self.reply(404, {"error": "Not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192:
                raise ValueError("Invalid request size")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("Expected a clustering request object")
            with JOB_LOCK:
                cluster(payload)
            self.reply(200, {"status": "completed"})
        except (ValueError, KeyError, TypeError) as exc:
            self.reply(400, {"error": str(exc)})
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.reply(500, {"error": str(exc)})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8081), Handler).serve_forever()
