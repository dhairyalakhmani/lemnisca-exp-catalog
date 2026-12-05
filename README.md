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
| `src/catalog/ingest/publish.py` | Implements the operator CLI and reviewed publication to the local prototype store. |
| `src/catalog/api.py` | Enforces access scopes and serves approved search results and citations. |
| `src/catalog/ui.py` | Provides the small browser client for those same API routes. |
| `tests/test_catalog.py` | Tests publication, access scopes, and withdrawal. |
| `tests/test_inventory.py` | Tests archive discovery and rejection of unsafe paths. |
| `examples/approved.json` | Synthetic publication manifest; JSON does not support comments. |
| `examples/incoming/log.txt` | Synthetic original supplied to the demo importer. |
| `pyproject.toml` | Declares packaging, dependencies, CLI entry point, and test settings. |
| `.gitignore` | Excludes generated outputs, private local objects, and local settings. |

## Proposed S3 pipeline (not implemented)

The prototype writes a temporary local file and uses `os.replace` before committing the database publication. A crash between those actions can leave an unreferenced file. It does not upload to S3 or provide durable background recovery.

1. **Stage and persist the job.** An operator approves a manifest. Persist its immutable source ID, expected digest, length, approval and idempotency key in PostgreSQL. A worker claims the job with an expiring lease. Until an object is verified in S3, retries require a retained input on a durable, backed-up staging volume; never acknowledge a workstation-only file as durably stored.
2. **Upload and verify.** Stream the original to a private S3 key derived from the approval scope and SHA-256 digest. Use a conditional create to prevent replacing an existing object, including on multipart completion. Supply an S3-supported checksum and check the stored length and checksum before accepting the upload. Do not interpret an ETag as a checksum. For multipart uploads distinguish composite checksums from full-object checksums; use a supported full-object checksum or verify by streaming the object and comparing the original SHA-256. Use retries with backoff and configure cleanup for incomplete multipart uploads.
3. **Publish only after verification.** Record the bucket, key, exact S3 version ID, digest, verified status, and approved evidence in PostgreSQL. Switch the active source version in a single database transaction after all checks pass. Keep the old approved version active until that commit. Use a per-source revision guard so a delayed retry cannot replace a newer publication or undo a withdrawal.
4. **Reconcile across crashes.** S3 and PostgreSQL do not share a transaction. If the upload succeeded but the worker died before recording it, the retry verifies and adopts the same object instead of uploading a second copy. If publication committed but the worker lost the response, the same job reports success. Reconcile unreferenced objects with a grace period and an active-job check; never apply blind expiry to published originals.
5. **Protect and recover.** Use block public access, encryption with company-approved keys, versioning, short-lived worker credentials, and separate writer and reader roles. Expose only approved excerpts or previews by default, not whole originals. Back up PostgreSQL with point-in-time recovery and test restoring catalog references against the exact S3 object versions. Use separate backup or replication where required by the recovery policy.

Before deployment, test worker termination mid-upload, after S3 verification and before catalog commit, and after commit; also test retries, checksum mismatches, expired leases, concurrent revisions, and restore. No failed or partial upload should ever become visible in search.

Not yet implemented: extraction from archives, format-specific extraction, review queue, S3 adapter, managed schema migrations, semantic search, validated observation queries, persistent chat, model synthesis, opt-in deep search, and production identity integration.

```powershell
.venv\Scripts\python -m pytest -q
```
