# COIS-3060 Final Project

Data collection and historical source clustering for the final project.

## Start the backend stack with Docker Compose

The root `compose.yaml` starts Neo4j, the SemArc worker, and `api.server`:

```sh
# First-time setup only: copy this template if .env does not already exist.
cp -n .env.example .env
# Edit .env and set NEO4J_PASSWORD to at least eight characters.
docker compose up --build -d --wait
```

Docker Desktop (or Docker Engine with Compose v2.24+) must be running. The
SemArc source must be present at `TSE2025SemArc/SemArc`; the initial build
downloads its Python/Java dependencies. SemArc runs as `linux/amd64`, including
on Apple Silicon. Stop a separately running host API or Neo4j first if it uses
the same ports, or set `API_PORT`, `NEO4J_HTTP_PORT`, and `NEO4J_BOLT_PORT` in
`.env` to unused host ports. If `API_PORT` changes, update the Vite proxy target
in `frontend/vite.config.ts` to match. Internal service ports stay unchanged.

| Service | Address | Storage |
| --- | --- | --- |
| API | `http://127.0.0.1:8000/api/health` | Host `dataset/` and `results/` |
| Neo4j Browser | `http://127.0.0.1:7474` | Named Docker volumes |
| Neo4j Bolt | `bolt://127.0.0.1:7687` | Same Neo4j database |
| SemArc | Internal worker; no published port | Shared host `dataset/` |

Log in to Neo4j Browser as `neo4j`, using `NEO4J_PASSWORD`. The API waits for
Neo4j and SemArc health checks before starting. Neo4j installs Graph Data
Science on first startup; its plugin is retained in a volume. The containerized
API uses `bolt://neo4j:7687`, overriding a host URI in `.env`. Database files
from a separately installed Neo4j instance are not imported automatically.

Run the frontend on the host in a separate terminal:

```sh
cd frontend
npm install
npm run dev
```

Vite's existing `/api` proxy reaches the published API port. Add `GITHUB_TOKEN`
to `.env` for repository collection, then select a configured Groq or Gemini
provider in the app. For local summaries, run Ollama on the host, pull
`qwen2.5:0.5b`, and make its listener reachable from Docker. Compose defaults to
`http://host.docker.internal:11434`; override `COMPOSE_OLLAMA_BASE_URL` if needed.
The API image includes both cloud provider dependencies. Restart it after
changing credentials with `docker compose up -d --force-recreate api`.

```sh
docker compose ps
docker compose logs -f api semarc neo4j
docker compose down
```

`down` retains database volumes; `down -v` deletes them. Startup launches the
services and does not automatically collect repositories or construct graphs.
Existing historical imports still need their prepared exports, author records,
enrichment, and clusters. To run a CLI tool with Compose networking and paths:

```sh
docker compose exec api python -m data_preprocessing.enrich_prs --repo ReactiveX-RxJava
docker compose exec api python -c 'from graph_construction.build_graph import build_knowledge_graph; build_knowledge_graph("ReactiveX-RxJava")'
docker compose exec api python -m graph_construction.graph_centrality
docker compose exec api python -m coverage.coverage ReactiveX-RxJava
```

In Compose, `SEMARC_URL` routes clustering to the internal worker, which shares
the API's dataset paths. No Docker socket is mounted in either container. Custom
clustering output paths must stay inside `/app/dataset` so both containers can
access them. Without `SEMARC_URL`, host CLI tools keep using `docker run`.

## Extract developers

```sh
python data_preprocessing/developers.py pallets-flask
```

Writes `dataset/authors/pallets-flask_authors.json` as an array of authors
identified by trimmed, lowercase commit author email. Each record includes
`name`, `email`, `github_id`, `files_touched`, `total_commits`,
`total_prs_opened`, `total_pr_comments`, and `total_issue_comments`.
Use `--dataset` and `--output` to override the input and output directories.

Unique commits from repository history and PRs are counted once by commit hash.
Files touched include both sources. PR/comment profiles are matched using exact
normalized emails or explicit GitHub noreply addresses; a known GitHub ID can
then attribute private-email activity when it maps to a single author email.
Different author emails remain separate records, even for the same person.
Unresolved GitHub IDs are `null`; unattributed activity is reported in the CLI.
People without commit author emails are not added as authors. Comment totals
count the exported `comments` arrays, excluding review bodies. All totals reflect
the supplied export; absent PR/issue data produces zero counts.

```sh
python -m unittest discover -s tests -p 'test_developers.py'
```

## Enrich historical pull requests with GitHub GraphQL

The enrichment command reads `dataset/truck_factors.json` and existing
`dataset/output/<project>.json` files. It writes separate sidecars to
`dataset/enrichment/<project>.json`; original exports are never rewritten.

Cutoffs are inclusive and come only from the project's `extension_target`:

| extension_target | Cutoff |
| --- | --- |
| `false` | `2015-08-25T23:59:59+00:00` |
| `true` | `2017-01-22T23:59:59+00:00` |

Preview the repositories, cutoffs, source hashes, and eligible record counts
without authentication or API calls (writes `dataset/enrichment/manifest.json`):

```sh
uv run python -m data_preprocessing.enrich_prs --plan
```

Configure `GITHUB_TOKEN` or `GH_TOKEN` in your environment. A project-root `.env`
is also loaded when `python-dotenv` is installed. To load `.env` explicitly with uv:

```sh
uv run --with python-dotenv python -m data_preprocessing.enrich_prs \
  --repo ReactiveX-RxJava
```

Omit `--repo` to enrich all projects. `--dataset`, `--input`, and `--output`
override the metadata file, source directory, and sidecar directory. For renamed
repositories, use an explicit current GitHub name, for example
`--repo kennethreitz-requests --github-repo psf/requests`. Records are matched by
repository and PR/issue number, then verified against their global database IDs.
PR exports can store the underlying issue ID instead of the PR ID returned by
GraphQL. One REST issue lookup per PR verifies this identity pair. The exported
`id` is preserved; `github_pr_id` and `github_issue_id` store the two API IDs.
Issue references are joined using `github_pr_id`, then attached to the original
exported record. Unrelated IDs still fail validation. Schema version 3 uses a new
cache generation automatically, so no manual cache deletion is needed.

Each sidecar contains metadata (`cutoff`, `extension_target`, `source_sha256`,
`enriched_at`, coverage notes, and counts) and a `prs` array keyed by the original
`id` and `number`. Each PR includes:

- `github_pr_id` and `github_issue_id`: verified API identities, separate from the
  original exported `id`.
- `state`: `OPEN`, `CLOSED`, or `MERGED` at the cutoff.
- `closed_at` and `closed_by`: the active closure at the cutoff; reopening clears
  these. Merging closes the PR and uses the merge actor for `closed_by` as well.
- `merged`, `merged_at`, and `merged_by`: derived from pre-cutoff merge events.
- `timeline_events`: surviving GraphQL events dated on or before the cutoff.
- `referenced_issues`: unique issue IDs with repository, issue number,
  `linked_at_cutoff`, and dated `evidence` entries. Evidence types are `mention`,
  `connected`, `disconnected`, and `closed_issue`. `linked_at_cutoff` is `null`
  when connection history supplies no evidence, otherwise it follows the last
  connection/disconnection event. A historical mention remains evidence even if
  the link was later disconnected.

Closure actors contain `id`, `username`, and `type`, or are `null` when unavailable.
General references are gathered from the exported issues' timelines, selecting
events whose **source is the PR and target is the issue**. Connections in exported
PR timelines can additionally identify issues outside the export. General
mentions to unexported issues are not exhaustively collected. `closed_issue`
records evidence that the PR triggered an issue closure; an issue may subsequently
have reopened.

Current `closingIssuesReferences` and `willCloseTarget` values are deliberately
not treated as historical facts: they cannot establish when a closing link
existed. Historical reconstruction uses the surviving dated events, not today's
PR state or text. Deleted/inaccessible events may be missing, and returned actor
logins and repository names are current. The command does not retroactively
filter comments or commits in the original exports.

Every API page is checkpointed under `dataset/enrichment/.cache/`, retaining only
events within the cutoff. Rerun the same
command to resume. Cache identity includes source hash, cutoff, repository, and
schema version. `--refresh` starts a separate fresh cache generation for that
invocation. Completed sidecars are written atomically only after all eligible
PRs and issues for that repository succeed. Failed repositories preserve any
previous sidecar and report a nonzero exit code; inspect its source hash before
using an older sidecar. Run one writer per repository/output directory at a time.

Run the offline enrichment tests:

```sh
uv run python -m unittest discover -s tests -p 'test_enrich_prs.py'
```

## Generate clusters

Cluster generation requires Docker and the `final-project-semarc` image.
With Docker running, build the image once from the project root:

```sh
docker build --platform linux/amd64 -t final-project-semarc \
  -f data_preprocessing/Dockerfile.semarc TSE2025SemArc/SemArc
```

To summarize source files with Groq, set `GROQ_API_KEY` in your environment
or a project-root `.env` file, then run:

```sh
uv run --extra groq python data_preprocessing/generate_clusters.py \
  --repo kennethreitz-requests --provider groq
```

The default Groq model is `openai/gpt-oss-20b`. Override it with `--model`.

To use Gemini, set `GOOGLE_API_KEY` or `GEMINI_API_KEY` in your environment
or a project-root `.env` file, then run:

```sh
uv run --extra genai python data_preprocessing/generate_clusters.py \
  --repo ReactiveX-RxJava --provider genai
```

Gemini defaults to `gemini-3.1-flash-lite`. Override it with `--model`.
`load_genai(model, temperature=0.0)` initializes the LangChain Google GenAI
chat model without generating a completion. It uses the Gemini Developer API;
if both keys are set, `GOOGLE_API_KEY` takes precedence.

To use local Ollama instead, pull `qwen2.5:0.5b`, start Ollama, and run:

```sh
uv run python data_preprocessing/generate_clusters.py \
  --repo kennethreitz-requests
```

Omit `--repo` to process all dataset repositories. Use `--output` to select
the results directory (default: `dataset/semarc_clusters`).

## Rate limits and resuming

Groq and Gemini rate-limit errors (HTTP 429) retry until successful or you press Ctrl+C.
The script respects the server's suggested wait, falling back to exponential
backoff of 1–60 seconds, and logs each retry. Authentication and other
non-rate-limit failures still stop the affected repository normally.

All providers save each completed source chunk atomically under
`<output>/<project>/<commit>/summary_cache/<configuration-hash>.json`.
Rerun the same command with the same output directory to reuse completed files
and chunks within partially summarized files. Checkpoints survive interruptions,
API errors, and SemArc failures. They contain summaries and source hashes,
without source excerpts or API keys.

Changing the provider, model, temperature, prompt, chunk size, or cache version
selects a separate cache. Changed source files are summarized again; malformed
checkpoints produce a warning and are regenerated. Only run one writer for a
given repository and configuration at a time. Delete its checkpoint to force
fresh summaries.

Once all summaries are ready, `CodeSem.json` is saved in the result directory
before SemArc starts. Cluster artifacts are written after successful validation.
Summaries from runs made before checkpointing was added cannot be recovered.

After clustering, the selected model generates a concise 2–6 word component
`label` for each group in `cluster_result.json`, using every member file's cached
summary chunks. Numeric group `name` values and file membership are preserved.
Labels are saved atomically after all groups succeed. If labeling fails, the
validated clustering artifacts remain available, and the repository is reported
as failed. All summaries are sent without truncation; context-size errors report
the affected cluster.

To label an existing result without cloning source or running Docker/SemArc:

```sh
uv run --extra groq python data_preprocessing/generate_clusters.py \
  --label-clusters dataset/semarc_clusters/ReactiveX-RxJava/8c3ccfcd93feba311e9542a9709987e29572731e/cluster_result.json \
  --provider groq
```

This regenerates all labels using the selected provider and model. It discovers
the JSON cache in the adjacent `summary_cache` directory when exactly one exists.
If multiple configurations exist, select one with `--summary-cache PATH`.
The summary cache may have been generated by a different model from the labeling
model. Standalone labeling cannot be combined with `--repo` or `--output`.
From Python, call `create_cluster_labels(cluster_result_path, summarizer,
summary_cache_path=None)` to save and return the labeled result.

Run the recovery tests with no API calls or Docker services:

```sh
uv run --extra groq --extra genai python -m unittest discover -s tests
```

## Developer comments on pull requests

Graph construction creates `(Developer)-[:COMMENTS]->(PR)` once per developer–PR
pair, matching existing nodes by GitHub ID. Its `comments` property is a list of
that developer's comment body texts in export order, including repeated texts
from separate comments. Missing bodies become empty strings. Comments without
an author ID or a matching Developer node are skipped. Review bodies are excluded.
The integer `n_comments` property counts the entries in that list. Rerunning the
import updates both properties on the existing relationship.

## Pull request reviews

Enrichment fetches every page of `GET /repos/{owner}/{repo}/pulls/{number}/reviews`
and stores a `reviews` array on each enriched PR. Both historical enrichment and
new repository imports include submitted reviews dated on or before the selected
cutoff. Pending drafts and reviews without a submission timestamp are excluded;
dismissed reviews and reviews with empty bodies count. Review pages are cached
so interrupted collections can resume. State, body, and repository association
reflect the API observation and may have changed since the historical cutoff.
Inline code review comments require a separate endpoint and are not collected.

Graph construction creates `(Developer)-[:REVIEW]->(PR)` once per review ID,
preserving multiple submissions from one reviewer. Properties are `review_id`,
`state`, `body`, `submitted_at`, `commit_id`, `author_association`, and `html_url`.
The `repository` property records import provenance for stale-review cleanup.
Reviewer-only Developer nodes are created by GitHub ID without requiring an
email or commit history. Reruns update matching reviews and remove stale review
edges for the imported PR. Unresolvable submitted reviewer identities fail
enrichment instead of silently understating contributions.

Each review has default weight **3**. Project scoring counts a review once;
component scoring counts it once for each component modified by its PR. The
dashboard's **PR reviews** slider adjusts this weight independently. Reviews
affect contribution-loss simulations, while file author coverage uses commits.

Old enrichment, graph data, and saved scores must be regenerated to include
reviews. Missing collection is reported as unavailable rather than zero reviews.
For an existing repository, run these commands in order from the project root:

```sh
uv run python -m data_preprocessing.enrich_prs --repo ReactiveX-RxJava
uv run python -c 'from graph_construction.build_graph import build_knowledge_graph; build_knowledge_graph("ReactiveX-RxJava")'
uv run python -m graph_construction.graph_centrality
uv run python -m coverage.coverage ReactiveX-RxJava
```

The new cache generation preserves earlier enrichment checkpoints. Existing
source exports and clustering results can be reused. Refresh the dashboard after
regenerating scores. Offline review tests run with
`python -m unittest discover -s tests -p 'test_review*.py'`.

## Developer comments on issues

Graph construction creates `(Developer)-[:COMMENT]->(Issue)` once per
developer–issue pair, matching existing nodes by GitHub ID. The `comments`
property contains that developer's comment body texts in export order, including
repeated texts from separate comments; missing bodies become empty strings.
The integer `n_comments` property counts entries in that list. Comments without
an author ID or a matching Developer node are skipped. Rerunning the import
replaces both properties on the existing relationship.

## Developer commits to files

Graph construction creates `(Developer)-[:COMMIT]->(File)` for each resolved
developer and historical snapshot file. Repository commits and PR commits are
combined and deduplicated by `commit_hash`. Normalized author emails must map to
one GitHub ID in the author records; multiple emails for that ID are combined.
Unresolved or ambiguous authors and files outside the snapshot are skipped.
File paths match exactly first, then use the same unambiguous historical RxJava
layout fallback as PR-to-component relationships. Relationships retain the
snapshot File node ID; ambiguous aliases and test-to-main-source matches are
skipped. This fallback does not establish Git rename ancestry.

Each relationship stores `n_commits` as an integer count of distinct commits,
`average_addition` and `average_deletion` as the average per-file
`addition_count` and `deletion_count` across those commits, and `subjects` as a
list containing one subject per commit. Missing line counts are treated as zero;
missing subjects become empty strings. Subjects preserve repository-then-PR
export order, including repeated subjects from distinct commits. Both nodes must
already exist; reruns replace the properties without duplicating relationships.

File nodes are created or refreshed from every historical snapshot path before
relationships are imported. Their `n_commits` and `n_contributors` totals use
the same path resolver. File contributors count distinct normalized author
emails, including authors without resolved GitHub IDs; COMMIT relationships
require a resolved GitHub ID, so their totals need not sum to the File totals.

## Developer closure of pull requests

Graph construction uses `closed_by.id` from `dataset/enrichment/<project>.json`
to create `(Developer)-[:CLOSED]->(PR)`, matching existing Developer and PR nodes
by ID. Each relationship stores `closed_at`, `state`, and `closed_by.username`
as `username`. Missing closure actors or actor IDs are skipped. Merged PRs also
receive this relationship because enrichment records the merge actor as
`closed_by`. Reruns update the properties without duplicating the relationship.

## PR-to-issue references

Graph construction reads `dataset/enrichment/<project>.json` and creates
`(PR)-[:REFERENCES]->(Issue)` for each enriched PR's `referenced_issues` entry.
The PR is matched using its original exported `id`; issues are matched using
their global `id`, never their repository-local issue number. Both nodes must
already exist. Duplicate references and reruns do not create duplicate edges.
Every listed reference is included, even when `linked_at_cutoff` is false or
null, because historical mentions and disconnected links remain evidence of a
reference. Generate the enrichment file before running graph construction.

## PR-to-component relationships

Graph construction matches PR commit file paths to cluster membership before
creating `(PR)-[:MODIFIES]->(Component)` edges. Each edge counts distinct commit
hashes touching that component and stores the resolved contributor GitHub IDs.

Exact file paths take precedence. For older RxJava layouts, a compatibility
fallback removes the module prefix before `src/main/java/` and treats the package
roots `rx/`, `org/rx/reactive/`, and `io/reactivex/` as aliases. Subpackages and
filenames must still agree, and ambiguous aliases are skipped. Test-source paths
are not matched to main-source paths. This infers layout compatibility, not Git
rename ancestry; moved subpackages, renamed files, and files absent from the
clustered snapshot remain unmatched.

## Repo Atlas frontend

A local React + TypeScript application built with Vite and Tailwind CSS. Its
canvas-based graph explorer uses the existing Neo4j node and relationship schema;
construction and centrality algorithms are unchanged. Neo4j credentials stay in
the Python process.

Install dependencies from the repository root:

```sh
uv sync
npm install --prefix frontend
```

Configure `NEO4J_URI`, `NEO4J_USERNAME`, and `NEO4J_PASSWORD` in the project `.env`
(the same settings used by `utils.connect_to_db`). With Neo4j running and the
existing graph constructed, start these in two terminals from the project root:

```sh
uv run python -m api.server
```

```sh
npm run dev --prefix frontend
```

Open the Local URL printed by Vite (normally http://127.0.0.1:5173). Vite proxies
`/api` to the loopback Python server on port 8000. The application automatically
loads repositories identified by existing `File.id` prefixes. If the API or graph
is unavailable, an explicitly labeled illustrative sample is shown. Use
**Refresh graph** to reconnect. The repository selector also opens the sample.

### Explore and query

- Zoom with the mouse wheel or toolbar, drag to pan, and drag individual nodes.
- Search by node name, select a match, and inspect properties and directed
  relationships. Neighbor entries also show relationship properties.
- Toggle node types and individual relationship types. **Highlight neighbors**
  dims unrelated nodes when a node is selected.
- **Expand all relationships** loads additional neighbors of the selected node,
  including neighbors absent from the initial overview. Reset restores the
  repository overview. Export the visible canvas as a PNG from its toolbar.
- The Cypher workspace provides four repository-scoped examples and custom
  read-only queries, with graph and table result views. Cmd/Ctrl+Enter runs a
  query. `$repo` and `$repoPrefix` (for example, `ReactiveX-RxJava:`) are provided
  automatically. Custom Cypher can read the entire connected database; add an
  explicit repository predicate when needed. Sample mode only runs the examples.

The overview follows existing component `HAS` file membership, PR `MODIFIES`
component edges, developers linked to those files or PRs, and referenced issues.
It shows up to 2,500 nodes and 12,000 relationships, with a visible limitation
notice when capped. Expansion returns up to 1,000 relationships; custom queries
return up to 1,000 records, 2,500 nodes, 12,000 relationships, and the first 100
table rows. These limits keep browser exploration usable. Queries have a
15-second timeout. The server checks an `EXPLAIN` plan before execution, rejects
write query types and procedures/imports, and uses Neo4j read sessions. For
additional enforcement, use a Neo4j account granted only read permissions.

### Bus factor analysis

Project analysis reads `results/<repo>/project.json` produced by the existing
calculator. Generate or refresh it with:

```sh
uv run python -m coverage.coverage ReactiveX-RxJava
```

The project result must include `project_contribution_scores` to support changing
the contribution-loss threshold. Component analysis reads raw activities through the same graph paths and
deduplication rules as `graph_construction.graph_centrality.weighted_degree`.
Activity-weight sliders independently control commits, PRs opened, PRs closed,
PR reviews, PR comments, and issue comments from 0 to 20 in steps of 0.5. Changing a weight
automatically recalculates weighted activity, normalizes shares within each
project/component, reorders contributors, and recalculates bus factors after a
250 ms debounce. **Reset weights** restores 5, 4, 4, 3, 2, 1. All-zero weights
produce zero bus factors with an explanatory notice. Graph data is never modified.
If Neo4j is unavailable, saved component JSON results are used only at the default
weights and matching saved threshold. Missing results are reported in the UI.

The threshold slider recomputes the smallest descending set of contributors
whose cumulative original contribution fractions **strictly exceed** the chosen
threshold, without renormalizing. Default weights are commits 5, PRs opened 4,
PRs closed 4, PR reviews 3, PR comments 2, and issue comments 1. The active weights are included
in exported analysis JSON. Bots and separate author
identities are preserved. Expand a component row to see its contributors or
return to its node in the graph. Export analysis as JSON.

### Verification

```sh
npm run build --prefix frontend
uv run python -m unittest api.test_server
```

The API is intended for local development and binds to `127.0.0.1`. A production
hosting setup would need a Python API deployment and a frontend `/api` reverse
proxy; `vite preview` alone does not run the API.
