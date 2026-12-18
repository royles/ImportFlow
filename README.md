# ImportFlow

ImportFlow is the front door for data in the Flow family. People drop in spreadsheets, CSV files and PDFs; ImportFlow checks them, works out what they are, stores tables as Parquet in Apache Iceberg and documents as raw objects in the lakehouse, finds how the new data relates to what is already there, and makes all of it readable by [ChartFlow](https://github.com/royles/chartflow), DocFlow and any MCP agent. UI, REST API and MCP share one port, built to run as a Cloudera AI application.

It is built on ChartFlow's foundation: the same sign-in (Argon2id passwords, sessions with CSRF, hashed bearer tokens per audience, an OAuth 2.1 server for MCP), DuckDB with the SQL guard, SSRF checks, a pinned Swagger UI with a strict CSP, and the same UI shell. Charting is removed.

## What it does

- **Upload wizard.** Drag and drop several files. Each is sent in chunks (8 MB by default, retried on failure), hashed with SHA-256 in the browser and checked on the server, so files of gigabytes work without holding them in memory. Then: what was detected and why, sheets and header rows, column names and types with confidence and examples, validation rules, a preview, and where it goes (create, append or replace; private or public; which warehouse or lakehouse).
- **Top of the file.** Exports often put notes above the table: where the data came from, when it was last updated, who owns it. ImportFlow reads the first 10 rows (`IMPORTFLOW_SAMPLE_ROWS`) of every CSV file and spreadsheet sheet, finds where the table really starts (row 0 is assumed, then scanning continues) and reads each line above it as metadata (source, title, last updated, owner, period, description). The wizard shows what was found and lets you move the header row; on saving, the lines are kept with the table (catalog, manifest, Iceberg table properties) and a new dataset's description is filled from them. Rules do this for every file. With an AI model set up (below) the same rows are also sent to it, and its answer is used only where it checks out against the data.
- **Models (admins).** Optional. One page, as in ChartFlow: credentials for Amazon Bedrock and for any OpenAI-compatible server (Cloudera AI Inference, vLLM, Ollama, OpenAI), then three roles: the primary **LLM**, a **vision model** for OCR and a **speech-to-text model** for voice snippets. Paste a key and save: it is encrypted, kept on the server and never shown again (a blank field keeps it). Addresses get the same SSRF checks as connections. Today only the LLM is used (reading the top of table files); vision and speech are configured for the features that will need them. With no model, everything falls back to rules.
- **Classification.** Content sniffing decides the format and the kind, not the extension. Structured data goes to the warehouse, unstructured to the lakehouse (rules below).
- **Formats.** First release: CSV/TSV, Excel `.xlsx`/`.xlsm`, Excel 97–2003 `.xls`, OpenDocument `.ods` (all sheets, header-row detection that skips title rows), and PDF (metadata, text per page, entities, keywords, summary, language; scanned PDFs flagged as needing OCR). Parquet, JSON/JSON Lines, Word, e-mail, images, audio and plain text are recognised too. Handlers are pluggable (`backend/formats/`): a class with `sniff`, `read` (tables) or `extract` (documents).
- **Catalog.** Datasets with owners, private or public visibility, per-user viewer or editor shares, tags, versions with lineage, profiles, validation results, download as CSV or Parquet (formula-escaped), and the original file of every version.
- **Linkage.** Every column is fingerprinted (MinHash, 64 permutations, banded for LSH) along with whole rows and document terms. ImportFlow then finds joins and foreign keys, duplicates and versions, similar or conflicting schemas, and PDFs that mention values in a table. Each link has a confidence and its evidence, and can be confirmed or rejected. Links form a relationship graph and proposed collections.
- **Merge actions.** Append, new version and unified view (a read-only view that stacks tables by column name with a `_source` column). They are proposed for review by default, record lineage, and can be undone newest first.
- **Review inbox.** When ImportFlow is unsure (ambiguous format, duplicate or new version, conflicting types, combine or not, which join key) it asks, with evidence, options with confidences, a recommendation and always "Keep standalone". The upload is never blocked: data is saved first and stays on its own until someone answers. Answers can be remembered as rules for similar cases, and any answer can be revisited (its effect is undone where possible).
- **Explore tables.** Browse every table you can see (columns and types, common values and range per column, sample rows), pick a measure and a grouping to have the SQL written for you, or write your own. Results are tables, never charts. Behind it: read-only SQL over every table the caller can see (DuckDB over the Iceberg files, guarded by sqlglot: one SELECT, known tables only, no file or system access, a row limit and a timeout).
- **Connections (admins).** S3-compatible object stores (presets for Amazon S3, MinIO, Dell ObjectScale/ECS, VAST Data and Apache Ozone), ADLS and GCS placeholders, Iceberg catalogs (SQL, REST, Hive, Glue), and Cloudera Data Warehouse (Impala or Hive). Register existing Iceberg or warehouse tables without copying, or import a file already in a bucket.
- **Audit log** of every upload, save, share, link decision, answer, merge, query and connection change, with the user and surface (UI, API or MCP); CSV export.

## Classification rules

1. Programs and scripts are refused (Windows PE, ELF, Mach-O, `#!`).
2. Every handler scores the first 64 KB plus the extension. Content decides; the extension only breaks ties. A file whose extension disagrees with strong content evidence (score ≥ 0.9) is stored under its real format, with a note.
3. Nothing scoring ≥ 0.5 means the file is refused as unsupported.
4. Structured (tables: CSV, spreadsheets, Parquet, JSON records) → warehouse: one Iceberg table per sheet, Parquet data files. Unstructured (PDF, Word, e-mail, images, audio, text) → lakehouse: the raw object plus two linked Iceberg tables, `<name>__documents` (one row per file: properties, summary, entities, OCR flag) and `<name>__pages` (text per page).
5. If the best structured and unstructured scores are within 0.15 (for example a `.txt` that is also cleanly delimited), the result is **ambiguous**: it is saved with the best guess (unstructured wins a tie, because a raw object loses nothing) and the review inbox asks; answering "load it as a table" creates the table too.
6. A PDF where at least half the pages hold images but fewer than 25 characters of text is **scanned**: stored, flagged `needs_ocr`, and left out of mention matching until OCR exists.

Assumptions: the table starts on the first of the first 10 rows that has the file's usual column count and is followed by rows of the same shape (row 0 if it does; shorter lines above it are metadata), and the header row is the first row of the table whose cells are mostly distinct text above rows that look like data; types are chosen from a sample (BIGINT, DOUBLE, DECIMAL, BOOLEAN, DATE, TIMESTAMP, VARCHAR) and values that will not convert become empty and are counted, never silently changed; a structured file keeps its original in the lakehouse unless "keep the original" is unticked.

## Storage layout and the contract for ChartFlow and DocFlow

Per lakehouse connection (the local one is `data/lakehouse/local/`):

| Path | What |
| --- | --- |
| `raw/<sha[:2]>/<sha256>/<file name>` | Original files, content-addressed (identical content is stored once) with the readable file name; SHA-256 kept in object metadata |
| `warehouse/<namespace>.db/<table>/` | Iceberg tables (Parquet data, Iceberg metadata), namespace `importflow` by default |
| `_importflow/manifest.json` | The manifest of every dataset kept in this lakehouse |

The manifest (`importflow.manifest/v1`) lists each dataset with its Iceberg identifiers, table and metadata locations, snapshot, columns and row counts, the CDW table if published, and for documents the raw object URI, content type and SHA-256. Consumers read it from:

- REST: `GET /api/contract/manifest` (filtered to the caller), `GET /api/contract/datasets/{id}`, `GET /api/datasets/{id}/preview`, `POST /api/query`, `GET /api/datasets/{id}/text`, `GET /api/datasets/{id}/raw`.
- Discovery: `GET /.well-known/flow-service.json` (public, no secrets) lists what ImportFlow provides and `needs`: the language, vision and speech models and the lakehouse and warehouse, each with `required`, `configured` and where to set it up, so a hub such as WeaveFlow can show what is missing.
- MCP: `get_manifest`, `list_datasets`, `describe_dataset`, `preview_dataset`, `list_query_tables`, `query_datasets`, `list_documents`, `get_document_text`, `list_relationships`, `list_collections`, `list_guidance`, `answer_guidance`, `upload_file` (base64 or text, up to `IMPORTFLOW_MCP_UPLOAD_MB`, default 10), `list_peers`, and for admins `list_connections`, `save_connection`, `test_connection`, `remove_connection`.
- Storage: any engine with access to the bucket can read the Iceberg tables directly (the lakehouse copy of the manifest is written by the system and lists every dataset in that lakehouse, so give bucket access only to services that may see all of it).

Auth for services: make a token for the user the service acts as on the Access page (`api` audience for REST, `mcp` for MCP) and send `Authorization: Bearer <token>`. Permissions are the same as that user's in the UI.

## Run on Cloudera AI

1. Create a project from this repository. Use a Python 3.10+ runtime; ImportFlow installs into that runtime's own Python and never creates a virtualenv or another interpreter.
2. Install the dependencies: the project's `cdsw-build.sh` runs `python3 -m pip install -r requirements.txt`, or run `scripts/install.py` in a session (it uses `sys.executable -m pip`).
3. Create an application with script `start.py`. It serves the UI, REST API and MCP on `127.0.0.1:$CDSW_APP_PORT`, the address Cloudera AI proxies. It also runs from a notebook cell.
4. Set environment variables on the application (see `.env.example`):
   - `IMPORTFLOW_ADMIN_USER` and `IMPORTFLOW_ADMIN_PASSWORD` (12+ characters): the first admin, created when there are no users. Without a password one is generated and printed once in the application log. Choose a name other than `admin`.
   - `IMPORTFLOW_SECRET_KEY` (32+ characters, optional): the key that encrypts saved secrets (AES-256-GCM). Without it a random key is generated into `data/secret.key` (owner-only) on first use, so pasted keys just work; set this variable instead to keep the key out of the data directory.
   - `IMPORTFLOW_PUBLIC_URL`: the application's https URL, used in OAuth metadata for MCP clients.
5. **Allow unauthenticated access** on the application if anything other than a browser session will call it: ChartFlow, DocFlow, scripts with bearer tokens and MCP clients. The Cloudera AI proxy otherwise redirects them to its own sign-in page, which they cannot follow. ImportFlow signs every request in itself (`/api/health` is the only open route), so this does not open the data.
6. Data lives in `IMPORTFLOW_DATA_DIR` (default `data/` in the project). Keep it on the project's persistent storage, or point the default lakehouse and warehouse at real connections (below).

`cdsw.workers` are not used: linking and manifest jobs run in a small thread pool inside the application (`IMPORTFLOW_JOB_WORKERS`, default 2). If you add workers later, they must call back to the application at `CDSW_MASTER_IP`; the MCP host allow-list already accepts loopback and `CDSW_MASTER_IP` (add others with `IMPORTFLOW_MCP_ALLOWED_HOSTS`).

To run elsewhere:

```bash
python3 -m pip install -r requirements.txt
CDSW_APP_PORT=8100 IMPORTFLOW_ADMIN_PASSWORD='choose-a-long-one' python3 start.py
```

### Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `IMPORTFLOW_MAX_UPLOAD_MB` | 2048 | Largest file |
| `IMPORTFLOW_CHUNK_MB` | 8 | Upload chunk size |
| `IMPORTFLOW_MAX_ROWS` / `IMPORTFLOW_MAX_COLUMNS` | 5,000,000 / 1000 | Per sheet |
| `IMPORTFLOW_STAGING_HOURS` | 24 | Unfinished uploads are deleted after this |
| `IMPORTFLOW_QUERY_MAX_ROWS` / `IMPORTFLOW_QUERY_TIMEOUT` | 5000 / 60 s | Query limits |
| `IMPORTFLOW_QUERY_SCAN_ROWS` | 2,000,000 | Most rows read from a remote or registered table per query |
| `IMPORTFLOW_FINGERPRINT_ROWS` | 200,000 | Rows sampled per table for fingerprints |
| `IMPORTFLOW_LINK_MIN_CONFIDENCE` | 0.35 | Links below this are not kept |
| `IMPORTFLOW_LINK_CONFIDENT` | 0.8 | At or above this a link is not questioned |
| `IMPORTFLOW_AUTO_APPLY_CONFIDENCE` | 0 (off) | Recommended merge options at or above this are applied without review |
| `IMPORTFLOW_CONNECTION_HOSTS` | | Private hosts or domains connections may use without being marked internal |
| `IMPORTFLOW_CONNECTION_PORTS` | 443, 8443, 9000, 9020, 9021, 9878, 10000, 10001, 21050, 28000 | Ports connections may use unless internal |
| `IMPORTFLOW_SAMPLE_ROWS` | 10 | Rows at the top of a table file that are examined (and sent to a model, if one is used) to find the table |
| `IMPORTFLOW_LLM_BASE_URL`, `IMPORTFLOW_LLM_MODEL` | | Defaults for the Models page: the OpenAI-compatible address and the LLM model id (used until a model is saved for the role). Also `IMPORTFLOW_VISION_MODEL` and `IMPORTFLOW_SPEECH_MODEL` |
| `IMPORTFLOW_LLM_API_KEY` or `_API_KEY_FILE` | | A default key, as a variable or a file path (a key saved on the Models page wins). Also `_PROVIDER` (`openai` or `bedrock`, for the LLM), `_REGION` (Bedrock), `_INTERNAL=1` (private address or plain http), `_TIMEOUT`, `_INTERPRET_TIMEOUT` (seconds an upload waits for the model, default 20; after a failure the model is skipped for a minute), `_MAX_TOKENS`, `_VERIFY_TLS`, `_CA_BUNDLE` |
| `IMPORTFLOW_SESSION_HOURS` | 12 | Web sessions |
| `IMPORTFLOW_AUTH` | on | `off` only for local development |

### Connecting real storage (live configuration)

All connections are admin-only (Connections page, `POST /api/connections`, or MCP `save_connection`). Secrets are encrypted at rest, never returned (only "set" or "not set"), rotated by saving a new value, and every change is audited. A connection can be tested (reaches the bucket, writes and deletes a probe object with the chosen encryption, lists the Iceberg catalog; for CDW, connects and runs a query), disabled, or made the default.

**S3-compatible lakehouse.** Choose the store preset, then:

| Field | Amazon S3 | MinIO | Dell ObjectScale / ECS | VAST Data | Apache Ozone |
| --- | --- | --- | --- | --- | --- |
| Endpoint URL | blank | `https://minio.example:9000` | `https://ecs.example:9021` | `https://vast.example` | `https://ozone-s3g.example:9878` |
| Addressing | virtual | path | path | path | path |
| Signature | V4 | V4 | V4 | V4 | V4 |
| Checksums | when supported | when required | when required | when required | when required |

Also: bucket and optional prefix, region, TLS verification (on unless internal) and an optional CA bundle path for private CAs, SSE (none, SSE-S3 `AES256`, or SSE-KMS with a key id), credentials (access key and secret, optional session token, or "from the environment" for instance roles), and multipart threshold and part size (64 MB / 16 MB; large objects are uploaded in parts with SHA-256 checksums when the store supports them). Bucket policy needs `s3:ListBucket`, `s3:GetObject`, `s3:PutObject` and `s3:DeleteObject` on the prefix.

**Iceberg catalog.** Default is SQL in a local SQLite file per connection (`data/iceberg/<connection>.db`), so nothing else is needed. For a shared catalog choose REST (URI, optional token or credential secret), Hive Metastore (`thrift://host:9083`), AWS Glue (region), or SQL with a PostgreSQL or MySQL URL (no password in the URL; use the credential secret).

**Cloudera Data Warehouse (Impala or Hive).** Paste the JDBC URL from the CDW virtual warehouse (host, port 443, HTTP path `cliservice` are filled in), choose LDAP user and password or a JWT token, the database, and the lakehouse whose bucket the warehouse can read. Publishing modes: `ctas_from_parquet` (ImportFlow writes Parquet to a staging prefix in that bucket and runs `CREATE TABLE … STORED AS ICEBERG AS SELECT` from an external table over it) or `shared_catalog` (CDW and ImportFlow share the Hive Metastore; ImportFlow writes the Iceberg table and runs `INVALIDATE METADATA` on Impala or `MSCK REPAIR TABLE` on Hive). The CDW user needs CREATE on the database and read access to the staging location (Ranger/IDBroker mapping to the bucket). Requires `impyla` (in `requirements.txt`).

**Private endpoints.** Hosts that resolve to private, loopback or reserved addresses are refused unless the connection is marked **internal** by the admin or listed in `IMPORTFLOW_CONNECTION_HOSTS`; link-local and cloud metadata addresses are always refused. Plain http and unverified TLS are allowed only for internal connections. Redirects are not followed.

**ADLS Gen2 and GCS** are saved and validated, but not yet read or written: use an S3 connection to GCS (`storage.googleapis.com`, HMAC keys, path style) today.

## Security

ImportFlow signs in every caller itself (`backend/security/`), as ChartFlow does:

| Surface | Who | How |
| --- | --- | --- |
| Web app | People | User name and password (Argon2id). HttpOnly SameSite cookie `importflow_session`; every change carries a CSRF token |
| REST `/api` | Services and scripts | `Authorization: Bearer` with an `api` token |
| MCP `/mcp` | Agents | `Authorization: Bearer` with an `mcp` token, from MCP sign-in (OAuth 2.1 with PKCE, dynamic registration, rotating refresh tokens) or the Access page |

Tokens are random, stored as hashes, scoped to one audience and revocable. Roles `ux`, `api`, `mcp` say where a user may connect; `admin` adds connections, users, the audit log and full visibility. Dataset rules are enforced in SQL for every list, read, query, link, collection, question and manifest: 404 for what you cannot see, 403 for what you cannot change. Sign-in throttling, the opt-in trusted-header SSO (`IMPORTFLOW_TRUSTED_USER_HEADER` + `IMPORTFLOW_TRUSTED_USER_HEADER_OPT_IN=yes` + `IMPORTFLOW_TRUSTED_PROXY_SECRET`) and `/docs` behave as in ChartFlow; leave header SSO off when unauthenticated access is on.

Models: a model sees only what a use says it sends (today the first 10 rows of a table file, which also yields suggested tags for the Save step, cells cut to 120 characters, and the file name), and only when an admin has set a model up. A user can untick "Let the model read the top of the file" per upload. The audit log records each call (purpose, model, characters sent, outcome), never the content. A model's reply is untrusted: it is parsed into a fixed shape, row numbers must lie inside the sample and the rows after them must look like a table, and every metadata value must appear in the line it claims to come from; anything else is dropped and the rules are used. Instructions inside a file are data, not commands, and a model has no tools. Model endpoints must be https (http only when marked internal), are never redirected, and private or link-local addresses are refused unless marked internal. Azure OpenAI is not supported yet (its URLs need a query string).

Uploads: names from the client are never used as paths (server ids for staging, sanitised names in object keys); size, type and content are checked before data is stored; archives inside Office files are checked for traversal and zip bombs; formulas and macros are never evaluated; raw downloads are attachments with `nosniff`, and HTML or SVG are served as octet-stream. DuckDB runs with external access off, allowed directories only and its configuration locked.

## Developing

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q
```

The tests use a sample file per format (`tests/samples.py`), moto's S3 server (path style with an endpoint override), and a fake CDW connection. The built UI in `frontend/dist` is committed; to change it run the API, then:

```bash
cd frontend && npm install
CDSW_APP_PORT=5173 IMPORTFLOW_API_URL=http://127.0.0.1:8100 npm run dev
npm run build
```

## Not in this release

- OCR for scanned PDFs (flagged only) and embeddings or semantic similarity. A model reads only the top of table files so far; other uses (column descriptions, document summaries, plain-language link explanations) are listed in the PR for review.
- Native ADLS Gen2 and GCS storage.
- Fuzzy matching of values that are spelled differently (matching is exact after normalising case, spaces and accents) and composite keys.
- Replace on CDW drops and recreates the published table, so CDW does not keep the earlier version (Iceberg in the lakehouse does, and undo uses it).
- Linkage compares a new dataset with up to 2000 others; at larger scale, use the LSH bands stored with each fingerprint to pick candidates first.
- `cdsw.workers` for large jobs.

## Built with

FastAPI, Uvicorn, Starlette, the MCP Python SDK, DuckDB, sqlglot, PyArrow, PyIceberg, SQLAlchemy, boto3, openpyxl, xlrd, pypdf, langdetect, argon2-cffi, cryptography, HTTPX, impyla, React and Vite. Each keeps its own licence.
