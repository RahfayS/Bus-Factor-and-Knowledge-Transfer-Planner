"""Download pinned public inputs and reconstruct native file manifests."""

from utils import SCRIPT_DIR, WORK
import argparse
import hashlib
import shutil
import subprocess
import urllib.request
import zipfile
from pathlib import Path

INPUTS = {'bfsig.xlsx': 'https://ndownloader.figshare.com/files/40570853', 'bfsig-evaluation.xlsx': 'https://raw.githubusercontent.com/JetBrains-Research/file-importance/eb0f6a42be2493c374b7eecfc0448bae1b0da07b/Evaluations/EvaluationSheet.xlsx', 'bfsig-replication.zip': 'https://raw.githubusercontent.com/JetBrains-Research/file-importance/eb0f6a42be2493c374b7eecfc0448bae1b0da07b/Evaluations/Results-22-05-2023.zip'}
SHA256 = {'bfsig.xlsx': 'fe0dc91b8854433b4fb98a6370c57c2dc081d66f57fc522a32fa7980bde946ac', 'bfsig-evaluation.xlsx': 'de1939577fb8b1be730f914ec75561c74366ad287b9d278b605d4617e9543a2e', 'bfsig-replication.zip': '4cd947c163b46544405d75595061d1927907608130cdab7457b7b370031d6eeb'}
REPOS = {
    "quarkus": "quarkusio/quarkus", "flink": "apache/flink",
    "compose-jb": "JetBrains/compose-multiplatform",
    "mybatis-3": "mybatis/mybatis-3", "elasticsearch": "elastic/elasticsearch",
}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="require cached downloads")
    offline = parser.parse_args().offline
    WORK.mkdir(parents=True, exist_ok=True)
    for name, url in INPUTS.items():
        path = WORK / name
        if not path.exists():
            if offline:
                raise FileNotFoundError(f"Missing cached BFSig input: {path}")
            temp = path.with_suffix(path.suffix + ".part")
            with urllib.request.urlopen(url, timeout=90) as response, temp.open("wb") as output:
                shutil.copyfileobj(response, output)
            temp.replace(path)
        if hashlib.sha256(path.read_bytes()).hexdigest() != SHA256[name]:
            raise RuntimeError(f"Input changed since the original run: {name}")
    with zipfile.ZipFile(WORK / "bfsig-replication.zip") as archive:
        for key, repo in REPOS.items():
            folder = WORK / "native" / key
            folder.mkdir(parents=True, exist_ok=True)
            for name in ("commitinfo.log", "commitfileinfo.log", "filelist.log"):
                path = next(n for n in archive.namelist() if f"/{key}-2023" in n and n.endswith("/" + name))
                with archive.open(path) as source, (folder / name).open("wb") as output:
                    shutil.copyfileobj(source, output)
            log_path = folder / "manifest-run.log"
            with log_path.open("w") as log:
                result = subprocess.run(
                    ["bash", str(SCRIPT_DIR / "native_bfsig.sh"), str(folder), repo],
                    stdout=log, stderr=subprocess.STDOUT,
                )
            if result.returncode:
                tail = "\n".join(log_path.read_text(errors="replace").splitlines()[-12:])
                raise SystemExit(f"Could not prepare the native file list for {repo}. Log: {log_path}\n{tail}")

if __name__ == "__main__":
    main()
