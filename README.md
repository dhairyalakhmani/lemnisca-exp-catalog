<!-- Explains setup, source-file responsibilities, and the proposed durable storage design. -->
# Experiment Catalog

Greenfield prototype for operator-reviewed evidence. The browser and HTTP API return cited excerpts, not generated answers. No company records are needed for the demo. Do not expose this prototype publicly or point it at unreviewed material.

## Presentation demo

From the repository root, run `.venv\Scripts\python.exe examples\run_demo.py` and open `http://127.0.0.1:8765/`. The launcher prints separate, temporary reader and operator tokens in your terminal. It uses a disposable local database and synthetic maintenance evidence; it does not contact AWS or a hosted model.

1. Enter the reader token and ask `Status of DEMO-01?`, then `And the date?`. Use **Verify citation** to resolve the source excerpt through the API.
2. Enter the operator token and click **Check access**. Upload a small non-sensitive file with a new source ID, a title, a reviewed excerpt, and its exact locator. Confirm approval and publish.
3. Switch back to the reader token and search for a distinctive phrase in that excerpt. The new citation comes from the live database. The reader has no upload permission.

The browser uses same-origin `/api/v1` routes, with no embedded server URL or credentials. Set `CATALOG_OPERATOR_UPLOAD_BACKEND=local` with `CATALOG_PRIVATE_ROOT`, or `s3` with the configured bucket, durable staging root and separate upload worker. Browser originals are limited to 4 MiB; the operator CLI remains available for larger files. The operator identity needs the reserved `catalog-operator` permission and at least one data scope. Do not grant that permission to readers. Leave the backend unset to disable browser uploads. The demo is loopback-only and its uploads are discarded when the process exits.

## Run locally (PowerShell)

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e '.[test]'
New-Item -ItemType Directory -Force .local | Out-Null
$env:CATALOG_DATABASE_URL = 'sqlite:///.local/demo.db'
$env:CATALOG_PRIVATE_ROOT = "$PWD\.local\objects"
$token = .venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(32))"
$env:CATALOG_ENABLE_STATIC_TOKENS = '1' # Local development only
$env:CATALOG_ACCESS_KEYS = @{ $token = @('demo') } | ConvertTo-Json -Compress
.venv\Scripts\catalog-import init-db
.venv\Scripts\catalog-import publish examples\incoming examples\approved.json
.venv\Scripts\python -m uvicorn catalog.api:create_app --factory --host 127.0.0.1
```

Open `http://127.0.0.1:8000/` and use `$token` in the form. Search for `instrument`. Open `/docs` for the OpenAPI interface; use the same token under Authorize. From another terminal with the token in `$token`:

```powershell
Invoke-RestMethod 'http://127.0.0.1:8000/api/v1/search?q=instrument' -Headers @{Authorization="Bearer $token"}
```

## Storage and scope

The operator manifest explicitly names each approved excerpt and locator. Publication writes original bytes under a content-derived key in the private store; only approved excerpts are indexed or returned. `catalog-import withdraw DEMO-01` removes the active source from search and blocks citation resolution. Keep input and object storage roots separate. If using PostgreSQL, set `CATALOG_DATABASE_URL` to a `postgresql+psycopg://` connection URL; `init-db` creates the full-text index on PostgreSQL. Live PostgreSQL has not been verified here. SQLite is a local fallback with substring matching, not an equivalent retrieval benchmark.

Run `catalog-import inventory <folder>` to recursively list files with root-relative paths and inspect ZIP member listings without extracting or publishing them. Links and reparse points are skipped. Unreadable directories and other failures are reported in the JSON lines, and any failed entry makes the command exit nonzero. No database or AWS access is needed. `recognized_format` means the extension matched a known format; it does not imply extraction, approval, or a review queue.
## File responsibilities

| File | Responsibility |
|---|---|
| `src/catalog/db.py` | Defines records, database connection, and the PostgreSQL lexical index. |
| `src/catalog/ingest/inventory.py` | Lists files and ZIP members without extracting or publishing them. |
| `src/catalog/ingest/publish.py` | Implements the operator CLI, manifest validation, and activation of reviewed evidence. |
| `src/catalog/ingest/draft.py` | Proposes unpublished excerpts and locators from selected files. |
| `src/catalog/ingest/staging.py` | Streams originals into durable private staging before multipart upload. |
| `tests/test_draft.py` | Tests draft locators, approval and publication, and rejection of changed originals. |
| `src/catalog/ingest/uploads.py` | Queues originals, verifies S3 uploads, and recovers interrupted jobs. |
| `src/catalog/api.py` | Enforces access scopes and serves approved search results and citations. |
| `src/catalog/ui.py` | Provides the small browser client for those same API routes. |
| `tests/test_catalog.py` | Tests publication, access scopes, and withdrawal. |
| `tests/test_inventory.py` | Tests archive discovery and rejection of unsafe paths. |
| `tests/test_uploads.py` | Tests S3 recovery, retry and verification using a fake S3 client. |
| `examples/approved.json` | Synthetic publication manifest; JSON does not support comments. |
| `examples/incoming/log.txt` | Synthetic original supplied to the demo importer. |
| `pyproject.toml` | Declares packaging, dependencies, CLI entry point, and test settings. |
| `.gitignore` | Excludes generated outputs, private local objects, and local settings. |

## Manual evidence publication

Only operators can publish evidence. Use `catalog-import publish <root> <reviewed-manifest.json>` (add `--s3` to upload and verify the original before publication), or `catalog-import publish-stored <reviewed-manifest.json>` for an eligible registered S3 original. There is no automatic submission. When enabled, the operator-only HTTP upload endpoint also requires reviewed evidence. An original without published evidence is not searchable in chat. Inventory and optional local drafts do not publish anything.

## Where evidence comes from today

`examples/approved.json` is still a hand-written example manifest. To generate an **unapproved** manifest from the synthetic original instead:

```powershell
.venv\Scripts\python -m pip install -e '.[test,extract]'
New-Item -ItemType Directory -Force .local | Out-Null
.venv\Scripts\catalog-import draft examples\incoming log.txt --id DEMO-01 --scope demo --title 'Synthetic equipment log' --output .local\draft.json
```

The draft command requires no database or AWS access. Keep its output private. Review warnings and check the excerpt text and locations against the original, remove any evidence or original not approved for the intended storage and audience, then set `approved` to `true` only for eligible content. Publish the reviewed manifest using the same `publish` command from the demo (or `publish --s3`). Keep `source_sha256` unchanged: both publication paths reject a modified original. Legacy manual manifests without a checksum still work but do not benefit from that check. The checksum binds file bytes, not the correctness of the reviewer’s edits. The database receives only the published excerpts; publication does not run extraction itself.

Supported draft inputs are TXT (line), CSV (logical record), PDF (text layer, page), XLSX (visible sheet and cell range for cached values), and DOCX (body paragraphs and table rows). These are bounded excerpts, not exhaustive extraction. The 20 MiB draft input cap is separate from the S3 upload limit. PDF scans, spreadsheet charts/images and formula evaluation, JPEG, MP4, HTML, and archive member extraction are not supported by this command. Use only selected, authorized non-sensitive files; do not batch-draft the company archive.

## Publish reviewed excerpts from an existing S3 original

For originals already registered in the catalog, `catalog-import publish-stored <manifest.json>` publishes reviewed, non-sensitive excerpts without re-uploading the original. This is an operator-only path for curated content, not an automatic extractor. Use an existing active revision or a never-published registration; do not use it to restore withdrawn evidence.

Set `CATALOG_DATABASE_URL`, `CATALOG_S3_BUCKET`, and `CATALOG_S3_BUCKET_OWNER` (the 12-digit AWS account ID). The operator needs checksum-enabled `HeadObject` access to the exact S3 version; the command does not need S3 write access. Prepare a private JSON object with `source_id`, `catalog_version_id`, the original's `source_sha256`, `approved_non_sensitive: true`, and an `evidence` list of `{"locator": "page 2", "text": "<reviewed non-sensitive excerpt>"}` entries. Verify each locator and excerpt against the original before approval.

The command checks the stored version, size, and full SHA-256, then publishes a new active catalog revision with those excerpts. The manifest is the complete evidence list for that revision, not a patch: include any existing approved excerpts you want to retain. This path does not accept run facts. The source's existing scope still governs access.

## Verified run lookup

Run `catalog-import init-db` on an existing catalog before serving requests with this version. It creates missing tables, including `run_facts` and `source_withdrawals`, without changing existing rows. Withdrawals made before this upgrade for never-published registrations cannot be inferred from the old schema; reapply any known withdrawals before enabling `publish-stored`.

During draft review, optionally add `run_facts` to the manifest entry. A reviewer must verify that each cited excerpt supports its value for that exact run. Keep the generated `source_sha256` and use locators that remain in the approved `evidence` list. The importer validates the shape and citation link; it does not infer facts or verify their interpretation.

```json
"run_facts": [
  {"run_id": "R-17", "kind": "status", "value": "completed", "locator": "line 1"},
  {"run_id": "R-17", "kind": "run_date", "value": "2026-11-15", "locator": "line 2"}
]
```

Run IDs are matched exactly, ignoring ASCII letter case. Status must be one of `planned`, `in_progress`, `completed`, `stopped`, `failed`, or `cancelled`. Dates use `YYYY-MM-DD` and refer to the date of the run, not when the report was written. Local publication and the S3 worker insert facts together with their cited evidence when activating a revision.

- `GET /api/v1/runs/R-17` returns status and run date independently, with a citation for each verified value. A field can be `verified`, `unknown`, or `conflict`; if neither field has visible facts, the API returns 404. Conflicts return two representative citations without choosing a value.
- `POST /api/v1/chat` recognizes explicit questions such as `What is the status of R-17?` and `When did R-17 take place?` and uses exact lookup, not full-text search. Other questions use cited search, with optional extractive answers. Facts from withdrawn, inactive, or unauthorized sources do not participate.

### Optional extractive answers

Hosted answers are off by default. Enable them only in an approved deployment where both user questions and explicitly reviewed evidence can be sent to the provider. Install the `answers` extra, configure provider credentials in the deployment, set `CATALOG_ENABLE_HOSTED_ANSWERS=1`, and set `CATALOG_HOSTED_ANSWER_EVIDENCE` to a JSON array of exact evidence IDs approved for external processing. Do not allowlist experimental procedures, sensitive biological details, or confidential material. A new evidence revision needs fresh approval. Keep upstream request and response bodies out of logs.

Chat sends only the current question and at most four eligible excerpts of up to 1,000 characters each. It sends no originals, titles, locators, or conversation history. A successful response has `status: answered`, `mode: extractive_answer`, and an `answer` array of `{quote, evidence_id}` objects pointing to the returned `citations`. The server checks that each quote occurs verbatim in the cited excerpt and rechecks that all input evidence is still visible before returning the answer. This verifies attribution, not whether a selected quote fully answers the question. If the selector abstains, chat returns `insufficient_evidence`; on provider failure or invalid output, it can return ordinary search matches, but not an answer. Verified run lookups and the search endpoint do not call the provider.

### Verified run follow-ups

After a cited run lookup, `/api/v1/chat` returns `follow_up_run_id`. Send it on the next turn with a question such as `And the date?` or `And the status?`. If the first request used `source_id`, send the same filter on the follow-up. The browser carries only the last run ID and resets it when the credential changes. The API rechecks active evidence and access each time; the run ID grants no access. An explicit run ID in the new question takes precedence. Open-ended questions still return cited excerpts, not synthesized answers.

## Hybrid search for open-ended questions

With hybrid search enabled, `/api/v1/search` and open-ended `/api/v1/chat` combine two shortlists: PostgreSQL full-text matches and cosine-similarity matches from a pgvector HNSW index. Reciprocal rank fusion deduplicates and ranks the combined candidates; the API returns only the requested number of cited excerpts. A paraphrase can match through the vector path even with no keyword hit. These are search results, not generated answers. Exact verified run lookups are unchanged.

Enable this only for explicitly reviewed, non-sensitive sources. Hybrid evidence search is limited to that allowlist, including keyword fallback; an allowlisted source still must be in the caller's access scope and on its active version. Use a trusted local copy of a 384-dimensional symmetric Sentence Transformers model (for example, `all-MiniLM-L6-v2`). The app does not download a model or send queries or excerpts to a model service.

```powershell
.venv\Scripts\python -m pip install -e '.[semantic]'
# After init-db, on PostgreSQL with the pgvector extension available:
.venv\Scripts\catalog-import init-semantic
$env:CATALOG_EMBEDDING_MODEL_DIR = 'C:\models\approved-embedding-model'
$env:CATALOG_EMBEDDING_REVISION = 'approved-model-v1'
$env:CATALOG_SEMANTIC_SOURCES = '["DEMO-01"]'
.venv\Scripts\catalog-import index-semantic --batch-size 32
```

Repeat `index-semantic` until it reports zero, and run it again after publication to pick up new excerpts. Use a new revision identifier when model weights or configuration change and backfill before switching the API. Unindexed eligible excerpts can still match by keyword. SQLite and deployments without an embedding model keep the original keyword path. If vector retrieval fails at runtime, the API reports `cited_search` rather than `hybrid_search`. Set `CATALOG_MIN_SEMANTIC_SIMILARITY` to a calibrated cosine similarity in `(0, 1]` (default `0.35`) before starting the API. Both regular and deep vector search apply it before rank fusion. Benchmark recall and the cutoff on approved queries before enabling in production; approximate search with selective permission filters can miss relevant results.

## Search retry and opt-in deep search

Set `CATALOG_DEEP_SEARCH_SOURCES` to a JSON array of explicitly approved, non-sensitive source IDs (for example, `["DEMO-01"]`) before starting the API. An empty or unset list disables recovery. If hybrid search is enabled, recovery uses the intersection with its source allowlist. Access scopes, active versions, and any explicit `source_id` still apply.

- **Automatic retry:** When normal search returns fewer than two excerpts (or zero when the limit is one), the API can make one bounded keyword pass with administrative aliases, such as `downtime` → `offline`, `unavailable`, or `outage`. `retried` says whether that pass ran. Match count is a heuristic, not a confidence score. Verified run lookups don't use this path.
- **Deep search:** When results are still sparse, the browser offers **Search deeper**. API clients can opt in with `POST /api/v1/deep-searches` using the same body as `/api/v1/chat`, then poll `GET /api/v1/deep-searches/{id}` or cancel with `DELETE` on that URL. The job considers up to 128 candidates per ranking list and returns up to eight citations. It does not scan raw S3 files or generate an answer. Citation visibility is checked again when results are fetched.
- **Operational limits:** The prototype keeps jobs in memory, with two worker threads, one active job per token, a 30-second cooperative budget, and a short expiry for results. Cancellation discards job results; it does not instantly interrupt an in-flight query or model call. Run one API process for this feature: jobs are not shared among replicas and do not survive restarts. A missing result does not establish absence.

## S3 upload worker

For AWS preflight, acceptance checks, and rollout requirements, see the [staging runbook](STAGING.md).

Use the local commands above for an offline demo. For S3, set `CATALOG_DATABASE_URL` to durable PostgreSQL, `CATALOG_S3_BUCKET` to a company-approved, private, versioning-enabled bucket, and `CATALOG_STAGING_ROOT` to the existing private staging directory. `init-db` adds queue tables to a database from the committed local prototype; it does not migrate a database that already ran the experimental single-PUT queue. For that experimental schema, drain jobs before switching and use a fresh database for the new worker unless the queue tables have been migrated. The worker needs `s3:PutObject` for multipart writes, `s3:ListMultipartUploadParts` to resume, and `s3:GetObject` and `s3:GetObjectVersion` for verification under `originals/`. It also needs `s3:ListBucket` so S3 returns 404 rather than 403 for a missing key. Use short-lived AWS credentials, bucket default encryption, and Block Public Access. If you use SSE-KMS, grant the worker the required KMS permissions. Do not grant object deletion to the worker. The query API needs no AWS credentials.

```powershell
.venv\Scripts\catalog-import init-db
.venv\Scripts\catalog-import publish --s3 examples\incoming examples\approved.json
.venv\Scripts\catalog-import worker
# In another terminal with the same database configuration:
.venv\Scripts\catalog-import upload-status JOB_ID
# After addressing the cause of a terminal failure:
.venv\Scripts\catalog-import retry-upload JOB_ID
```

- **Durable staging:** Set `CATALOG_STAGING_ROOT` to an existing private, durable directory shared by the operator and all workers. The original is streamed, hashed, and synced there before the queue commit; PostgreSQL stores metadata only. Preserve the staging volume across process and host replacement. This S3 path has no 20 MiB cutoff. It accepts non-empty files up to a conservative 5 TiB application ceiling; set `CATALOG_MAX_UPLOAD_BYTES` to a lower policy limit and enforce volume quotas separately. The unchanged offline demo still has its local limit.
- **Unified multipart:** The worker uses the same workflow for every file, including one-part files. PostgreSQL records the upload ID; S3's paginated part list reconciles accepted parts by length and SHA-256. Retries reread the spool but only transmit missing or mismatched parts. A temporary file holds at most one part per worker. Conditional completion prevents replacing an existing object, and the worker streams back the exact S3 version to verify the original length and full SHA-256 before publication. That verification makes one additional full-object read.
- **Recovery and visibility:** A worker claims an expiring lease. Transient failures retry with backoff and jitter; abandoned leases can be reclaimed. Only the latest source intent and current lease can activate evidence. The catalog update and job completion commit together; a failed upload leaves the prior active revision intact. Run the worker under a process supervisor. No raw-file serving is enabled.
- **Operational limits:** Configure S3 `AbortIncompleteMultipartUpload` lifecycle cleanup with a window longer than your retry and recovery window. A crash between S3 initiating an upload and the job saving its ID can leave an incomplete upload for this rule to clean up. A crash can also leave a staging file or a completed but unreferenced object; reconcile these separately with a grace period and an active-job check. Failed jobs retain their staging files for retry. Do not expire published versions blindly. Test live AWS IAM/KMS, PostgreSQL concurrency, and restore of exact S3 references before using real data.

Also not implemented: extraction beyond the adapters above, review queue, managed schema migrations, validated observation queries, persistent chat, model synthesis, durable multi-process deep search, and production identity integration.

```powershell
.venv\Scripts\python -m pytest -q
```
