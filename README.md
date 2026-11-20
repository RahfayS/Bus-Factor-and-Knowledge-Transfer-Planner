# COIS-3060 Final Project

Data collection and historical source clustering for the final project.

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
