<!-- Explains setup, source-file responsibilities, and the proposed durable storage design. -->
# Experiment Catalog

Greenfield prototype for operator-reviewed evidence. The browser and HTTP API return cited excerpts, not generated answers. No company records are needed for the demo. Do not expose this prototype publicly or point it at unreviewed material.

## Run locally (PowerShell)

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e '.[test]'
New-Item -ItemType Directory -Force .local | Out-Null
$env:CATALOG_DATABASE_URL = 'sqlite:///.local/demo.db'
$env:CATALOG_PRIVATE_ROOT = "$PWD\.local\objects"
$token = .venv\Scripts\python -c "import secrets; print(secrets.token_urlsafe(32))"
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

Run `catalog-import inventory <folder>` to list files and ZIP members without extracting or publishing them. `needs_review` is an inventory status, not a claim that the format can be parsed.

## File responsibilities

| File | Responsibility |
|---|---|
| `src/catalog/db.py` | Defines records, database connection, and the PostgreSQL lexical index. |
| `src/catalog/ingest/inventory.py` | Lists files and ZIP members without extracting or publishing them. |
| `src/catalog/ingest/publish.py` | Implements the operator CLI, manifest validation, and activation of reviewed evidence. |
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

## Where evidence comes from today

`examples/approved.json` contains a human-written `evidence` list with text and locators. `examples/incoming/log.txt` is the original. The importer reads the original as bytes for storage and checksumming; it neither extracts the excerpt from that file nor verifies the locator. The operator is responsible for checking both against the exact original before approving the manifest. `activate()` in `src/catalog/ingest/publish.py` writes the manifest excerpts to the evidence table and associates them with the source version. Search reads those rows, not the original object. Archive inventory does not extract evidence either. Format-specific parsers that propose excerpts and locators for approval are a separate milestone.

## S3 upload worker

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

Also not implemented: format-specific extraction, review queue, managed schema migrations, semantic search, validated observation queries, persistent chat, model synthesis, opt-in deep search, and production identity integration.

```powershell
.venv\Scripts\python -m pytest -q
```
