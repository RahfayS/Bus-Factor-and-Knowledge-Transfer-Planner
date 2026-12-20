# Repo Atlas

Repo Atlas builds a knowledge graph from GitHub activity and source-code components. Use it to estimate project and component bus factors, explore the effect of losing key contributors, and identify candidates for knowledge transfer.

## Repository structure

| Path | Contents |
| --- | --- |
| [`repo_selection/`](repo_selection/) | Screens GitHub repositories and collects evaluation cohorts. |
| [`data_preprocessing/`](data_preprocessing/) | Enriches pull requests, resolves developers, and prepares source clusters and component similarities. |
| [`graph_construction/`](graph_construction/) and [`coverage/`](coverage/) | Import the Neo4j graph and calculate contribution scores and bus factors for the dashboard. |
| [`evaluation/`](evaluation/) | Historical bus-factor comparisons, signal ablations, knowledge-transfer judging, and the frozen replay workflow. |
| [`api/`](api/) and [`frontend/`](frontend/) | Python API and React dashboard. |
| [`docker/`](docker/) and [`compose.yaml`](compose.yaml) | API container, SemArc worker, and Neo4j stack. |
| `TSE2025SemArc/` and `Truck-Factor/` | Separate checkouts for source clustering and the baseline tool. |
| `dataset/` and `results/` | Local exports, prepared data, evaluation inputs, and generated results. Both directories are gitignored. |

[`run_pipeline.py`](run_pipeline.py) is the entry point for frozen evaluation replay and historical dataset processing. The [pipeline reference](docs/pipeline-reference.md) covers individual preprocessing steps, graph relationships, and scoring details.

## Setup

### Clone the repositories

Install Git, then run these commands. The Docker build expects both tool checkouts inside the Repo Atlas checkout at the paths shown.

```sh
git clone https://github.com/RahfayS/Bus-Factor-and-Knowledge-Transfer-Planner.git
cd Bus-Factor-and-Knowledge-Transfer-Planner
git clone https://github.com/RahfayS/TSE2025SemArc.git TSE2025SemArc
git clone https://github.com/aserg-ufmg/Truck-Factor.git Truck-Factor
```

The SemArc fork supplies the clustering code under `TSE2025SemArc/SemArc/`. Truck-Factor supplies the baseline that the API image builds with Maven. The frozen evaluation replay runs from a Repo Atlas clone with the replay dependencies installed.

### Configure credentials

From the Repo Atlas root, copy [`.env.example`](.env.example) on first setup. Set the values needed for your workflow in `.env`.

```sh
cp -n .env.example .env
```

| Variable | When to set it |
| --- | --- |
| `GITHUB_TOKEN` (or `GH_TOKEN`) | Collect a GitHub repository or fetch uncached pull request and review evidence. |
| `GOOGLE_API_KEY` (or `GEMINI_API_KEY`) | Generate source summaries and component labels with Gemini, or run a fresh knowledge-transfer judge. |
| `GROQ_API_KEY` | Generate source summaries and component labels with Groq. |
| `NEO4J_PASSWORD` | Start the Compose database. Use a local password of at least eight characters. Compose sets the username to `neo4j`. |

Choose one summarization provider when processing a repository. Local Ollama can summarize and label source with `qwen2.5:0.5b` without a cloud key. Frozen evaluation replay uses archived evidence and judgments, so it requires no credentials or database.

## The three evaluations

### Bus factor

The bus factor estimates how many key developers need to leave before coverage or contribution falls past a defined threshold. The historical study compares predicted counts and developer sets with historical reference labels. **Repo Atlas Coverage** uses implementation and verified file-level review evidence to identify who knows each file, then removes developers until fewer than half the eligible files remain covered. The study compares Coverage with the commit-authorship-based **Truck-Factor** baseline on the same snapshots. The historical comparison also reports the dashboard's weighted-activity estimator. Developer-set F1 and count error capture different aspects of agreement with the reference.

### Signal ablation

The ablation measures how much each activity signal changes the bus-factor estimates. It covers commits, PR openings, PR closures, submitted PR reviews, PR discussion comments, and issue comments. The dashboard experiment drops one weight at a time and measures changes in developer-set F1 and count error. The file-level experiment compares full Coverage with each signal removed and with each signal used alone. It uses prepared evidence that maps activity to files.

### LLM-as-a-judge knowledge transfer

The judge rates whether eligible developers are plausible recipients of knowledge about a target component. Gemini sees evidence for each candidate with strategy names and rankings hidden. It cites supporting evidence or abstains when evidence is insufficient. The study compares recipient readiness, contribution gain, relative coverage growth, and semantic similarity plus coverage growth with random and most-active eligible baselines. It covers 12 historical Avelino repositories and 492 scored components. The cohort includes RxJava, which informed the choice of the fixed readiness rule. The ratings measure plausibility from the available evidence. Actual transfer outcomes would require observing developers after a transfer.

## Run the evaluations

The [BFSig replay](evaluation/bfsig/README.md) reruns the five-repository comparison, six-signal ablation, and standalone Truck-Factor baseline.

### Option 1. Reproduce the published results with the ZIP

With Python 3.12 or newer and [uv](https://docs.astral.sh/uv/), run from the repository root:

```sh
uv sync --locked --no-install-project --extra evaluation-plots
uv run --no-sync python run_pipeline.py reproduce-evaluations \
  --archive results/evaluation-inputs.zip
```

Provide the matching evaluation ZIP at the path passed to `--archive`. The command also accepts an HTTP(S) URL. It verifies the ZIP, restores its inputs under `results/evaluation_inputs/`, and writes the verified results to `results/reproduced_evaluations/`. This option uses archived GitHub evidence and Gemini responses and requires neither API credentials nor Docker.

| Output directory | Contents |
| --- | --- |
| `knowledge_coverage/` | RepoAtlas Coverage versus Truck-Factor, with `repoAtlas_v_truckFactor.csv` at the root and the identity rescore in `identity_rescore/`. |
| `reference_comparison/` | Historical benchmark tables, report, and figures. |
| `rq2_signal_ablation/` | File-level and dashboard ablations, with both dashboard cohorts grouped under `dashboard/`. |
| `transfer_readiness/` | The 12-repository Avelino study and its 492 scored components. |

Use `--study coverage`, `--study historical`, `--study rq2`, or `--study transfer` for an individual study. Use a new `--output` directory to rerun a replay.

### Option 2. Collect and evaluate a fresh cohort

Complete the clone setup above, configure GitHub, Gemini, and Neo4j credentials in `.env`, and have Git, Docker, Java, and Maven available. Start Neo4j with Graph Data Science and build the SemArc image:

```sh
docker compose up -d --build --wait neo4j semarc
uv sync --locked --no-install-project --extra genai
uv run --no-sync python -m evaluation.fresh_run \
  --candidates candidates.txt --cutoff 2026-01-01T00:00:00Z
```

Put one public GitHub software repository (`owner/repository`) per line in `candidates.txt`, or pass `--repo owner/repository` once per candidate. Choose a cutoff in the past. The script uses the existing eligibility screening and GitHub collector, builds fresh components and graphs, runs RepoAtlas and Truck-Factor, scores dashboard and file-level signal ablations, and requests new blinded Gemini judgments. Results go to `results/fresh_evaluation/`. Rerun with the same arguments to reuse completed checkpoints, or choose another `--output` for a separate run.

The fresh run uses a newly selected cohort and current GitHub evidence. Its signal tables describe prediction changes, since fresh candidates have no historical maintainer labels. Use the ZIP replay to reproduce the published historical scores exactly. See the [pipeline reference](docs/pipeline-reference.md) for the underlying collection, graph, and scoring stages.

## Run the web application

Start Docker Desktop or Docker Engine with Docker Compose v2.24+, and install Node.js with npm for the frontend. Compose starts **Neo4j** with Graph Data Science, the **SemArc** worker, and the **Python API**. The SemArc image targets `linux/amd64`, including when Docker runs it on Apple Silicon.

With both tool checkouts in place and `NEO4J_PASSWORD` set in `.env`, run these commands from the project root.

```sh
docker compose up --build -d --wait
npm ci --prefix frontend
npm run dev --prefix frontend
```

| Service | Default address |
| --- | --- |
| Dashboard | [http://127.0.0.1:5173](http://127.0.0.1:5173), or the Local URL printed by Vite |
| API health check | [http://127.0.0.1:8000/api/health](http://127.0.0.1:8000/api/health) |
| Neo4j Browser | [http://127.0.0.1:7474](http://127.0.0.1:7474), with username `neo4j` and your `NEO4J_PASSWORD` |
| Neo4j Bolt | `bolt://127.0.0.1:7687` |

On a fresh database, the dashboard shows a sample graph. To import a repository, set the GitHub token and your chosen provider credentials, then select **Add repository**, choose the repository and source-summary provider, and click **Process repository**. When the job completes, open its graph or bus-factor analysis. For Ollama, run it on the host, use `ollama pull qwen2.5:0.5b`, and make its listener reachable from Docker. Compose uses `http://host.docker.internal:11434` by default. Set `COMPOSE_OLLAMA_BASE_URL` in `.env` if your listener uses another address.

The API reads `.env` when its container starts. After editing credentials, recreate it with `docker compose up -d --force-recreate api`. If you change `API_PORT`, update the Vite proxy in [`frontend/vite.config.ts`](frontend/vite.config.ts) to match. To inspect or stop the stack, run the following commands. `docker compose down` retains the Neo4j volumes.

```sh
docker compose ps
docker compose logs --tail=100 api semarc neo4j
docker compose down
```

## AI disclosure

The generative AI coding tool GPT-6.2 Sol was used to implement Repo Atlas, specifically for the development of source code.
