# Poopak — Tor Hidden-Service Crawler & Intelligence Index

Poopak is a coverage-first crawler, search engine and intelligence workspace for **Tor v3 onion services**. It crawls onion pages through a Tor pool, stores every page with full provenance, indexes the content for full-text search, extracts deterministic OSINT indicators, and exposes the index through a web UI, a scoped JSON API and an MCP server.

The defaults are deliberately aggressive for coverage: **unlimited depth, onion-only, follow cross-onion links, record clearnet links but never crawl them**, bounded by configurable per-host, per-batch and time budgets so a small host stays healthy and a larger host only needs different numbers.

> **Scope / safety:** Poopak is an indexing and research tool. It does not bypass authentication or solve interactive captchas. Clearnet crawling is disabled and redirect guards prevent the crawler or renderer from leaving the onion network. Use it only for lawful research and follow your local laws and hosting provider's terms.

---

## Highlights

- **Coverage crawl engine** — seed batches with a frozen `CrawlPolicy`, atomic per-URL job frontier in MongoDB, resumable RQ slices (240 s default), per-host budgets and concurrency, host-down detection, redirect guard, disk guards, and evidence edges for every discovered link/mention/redirect.
- **Provenance for every document** — seed batch, depth, first discovery (parent page, anchor text, discovery type), redirect chain, content hash, labels, HTTP metadata and inbound/outbound `edges` with `is_followed`/reason.
- **Seed Studio & live watcher** — classify seed input before queueing, preview valid v3 onions vs legacy v2/clearnet/malformed/duplicates, start batches with presets/overrides/priority; watch progress, depth histogram, hosts, recent pages and log tail by polling.
- **Scheduling & watchlists** — interval or 5-field UTC cron schedules, watchlists that re-fetch targets and emit appeared/disappeared/changed events with content-hash/title comparison, and webhook/Telegram/Resend alerts.
- **Deterministic OSINT enrichment (no LLM)** — emails, BTC/ETH/XMR wallets, PGP fingerprints, social profiles, Telegram/Matrix handles and onion mentions stored on each document; cross-document `get_osint_profile` aggregation.
- **JavaScript rendering & archives** — headless Chromium (Playwright) through Tor SOCKS with a route guard that blocks non-onion requests; Splash fallback (`render.json` with onion domain restriction + final-URL validation). Per-document archive capture stores rendered DOM (`.html`), full-page screenshot (`.png`), and PDF (`.pdf`).
- **Dead-letter inbox** — failed pages and pages skipped when a host was declared down are flagged, indexed and shown at `/dashboard/dead-letter` with per-batch retry.
- **Search** — Elasticsearch full-text search with automatic MongoDB fallback; filters for alive status, label/tag, seed batch, captured-since days and max depth; saved searches per user.
- **Reports & sharing** — printable batch report, JSON report, CSV/JSON job exports, STIX 2.1 and MISP exports, and expiring read-only share links (hashed tokens).
- **Scoped API + MCP** — bearer API tokens (hashed at rest) with `read` / `submit` / `admin` scopes; `/api/v1` JSON API; MCP JSON-RPC 2.0 over `POST /mcp` and `manage.py mcp_stdio`, with 20 tools and 3 resource templates.
- **Tor pool live stats** — version, uptime, traffic counters and circuit/stream summaries from the Tor control port, shown in Settings.
- **2026 UI** — dark/light obsidian theme, responsive admin console, English-only interface with command palette (`Ctrl/Cmd+K`), notification toasts, toast on watched batch terminal states.

---

## Architecture

```
                 ┌──────────────────────────────┐
  Browser / MCP  │  Caddy or any TLS proxy      │
  / API client   │  → nginx → web-app (Flask)   │
                 └──────────────┬───────────────┘
                                │
        ┌───────────────────────┼───────────────────────────┐
        │                       │                           │
   MongoDB 7            Elasticsearch 8.11               Redis 7
   source of truth      search index (optional;          RQ queues (DB 0..3),
   (crawler db)         Mongo fallback always)           batch events/log tail
        │
        ├── crawler-worker  (batch slices, archive jobs, Playwright Chromium)
        ├── scheduler       (schedules, watchlists, stale-slice recovery)
        ├── detector-worker (SpaCy subjects + EXIF)
        ├── app-worker      (legacy/API crawl jobs)
        └── panel-worker    (web background jobs)

   torpool (Tor SOCKS 5566 + ControlPort 9051 internal)
   splash  (splash fallback render service)
   spacy   (NLP API)
```

### Services (production compose)

| Service | Role | Notes |
|---|---|---|
| `web-app` | Flask + Gunicorn (`gthread`, 2 workers × 2 threads) | Admin UI, share pages, `/api/v1`, `/mcp`, `/health` |
| `crawler-worker` | RQ worker on queues `high`, `batch_high`, `batch` | Runs batch slices, archive capture and legacy `high` jobs; includes Playwright Chromium |
| `scheduler` | `manage.py run_scheduler` | Due schedules/watchlists every `SCHEDULER_TICK_SECONDS`, reconciles stale batch slices |
| `detector-worker` | Subjects + EXIF jobs | SpaCy service + image EXIF extraction |
| `app-worker`, `panel-worker` | Legacy ingest/search/panel queues | Kept for the original crawler paths |
| `server` (nginx) | Static files + reverse proxy to `web-app:8000` | The checked-in `docker-compose.prod.override.yml` binds nginx to `127.0.0.1:8080` and joins a shared external Caddy network as `poopak` |
| `mongodb` | MongoDB 7 | Persistent volume `onion-crawler-mongodb-prod` |
| `elasticsearch` | Elasticsearch 8.11 | Volume `onion-crawler-elasticsearch-prod`; rebuildable from MongoDB |
| `redis` | Redis 7 | Queues + batch event/log tails; volume `onion-crawler-redis-prod` |
| `torpool` | Tor 0.4.9 on Alpine | SOCKS5 `torpool:5566`; ControlPort `torpool:9051` (internal); `torpool/entrypoint.sh` builds a fresh runtime torrc each start with a hashed password |
| `splash` | Splash renderer | Fallback DOM/PNG renderer when Playwright is unavailable/disabled |
| `spacy` | SpaCy API | Subject/entity extraction |

Volumes: `onion-crawler-mongodb-prod`, `onion-crawler-elasticsearch-prod`, `onion-crawler-redis-prod`, `onion-crawler-files-prod` (screenshots, seeds, EXIF and `archives/`). The `app_files` volume is mounted at `/application/files` in the web and worker containers.

---

## Crawl engine

### Policy (`CrawlPolicy`)

Every seed batch stores a policy snapshot; later preset changes do not alter a running batch. Defaults are the `coverage` preset:

| Field | Default | Meaning |
|---|---|---|
| `target_depth` | `null` (unlimited) | Unlimited breadth-first onion discovery; integer overrides are bounded by `MAX_TARGET_DEPTH` |
| `follow_cross_onion` | `true` | Follow links/redirects to other v3 onion hosts |
| `record_clearnet` | `true` | Keep clearnet links in document fields/edges for intelligence, never fetch them |
| `follow_clearnet` | `false` | API/MCP rejects attempts to enable clearnet crawling |
| `max_pages_per_host` | `300` | Host budget per batch |
| `max_pages_per_batch` | `50000` | Batch frontier budget |
| `max_duration_hours` | `72` | Wall-clock budget |
| `max_links_per_page` | `300` | Links recorded/followed per page |
| `max_redirect_hops` | `5` | Manual redirect chain limit |
| `concurrency_total` / `concurrency_per_host` | `12` / `2` | Parallel fetches |
| `per_host_delay_ms` | `1000` | Per-host politeness delay (with jitter) |
| `request_timeout` | `30` | Seconds per HTTP attempt |
| `max_attempts` | `2` | Fetch attempts per URL |
| `host_failure_attempts` | `2` | Consecutive failures before a host is declared down |
| `screenshot_policy` | `one_per_host` | `one_per_host`, `all_live` or `off` |
| `js_render` | `auto` | `auto` (JS-dependent pages only), `always` (every HTML page) or `off` |
| `recrawl_after_days` | `30` | Fresh 2xx/3xx documents are skipped on rediscovery |
| `inherit_labels` | `true` | Copy batch tags to discovered documents |
| `include_regex` / `exclude_regex` | empty | Optional URL allow/deny regexes |

Presets: `coverage` (defaults), `max_coverage` (600 pages/host, 100k pages/batch, 168 h, 20 concurrent / 3 per host), `single_page` (depth 0, 1 page/host, all_live screenshots). Numeric policy fields and URL regexes are validated (`POLICY_BOUNDS`).

### Flow

1. **Seed Studio** (`/dashboard/seeds`) classifies pasted text or uploaded files (v3 onion only; legacy v2/clearnet/malformed classified and skipped), previews rows, and commits selected seeds into a `seed_batches` record plus `crawl_jobs` (`queued`, deterministic `_id` per batch+URL).
2. `enqueue_batch_slice` gives the batch a fresh slice token and enqueues `run_batch_slice` on `batch_high` (priority `high`) or `batch`. Only one slice of a batch runs at a time; stale tokens exit immediately.
3. A slice (`BATCH_SLICE_SECONDS`, default 240 s) claims jobs atomically in `(priority, depth, _id)` order, respects per-host concurrency/delay/down state, fetches through the Tor SOCKS proxy with manual redirects and `redirect_guard`, extracts content/links/metadata/enrichment, optionally renders JS, upserts the document, records edges, enqueues discoveries, and queues screenshots.
4. Slice state lives in MongoDB, heartbeats in Redis; if a worker dies, `reconcile_batches` / the scheduler re-enqueues the slice. Per-host budgets use atomic increments; hosts with `host_failure_attempts` consecutive failures are marked down and queued jobs for them are skipped (and dead-lettered).
5. A batch ends as `completed` (`frontier_empty`), `budget_exhausted` (pages/time/disk), `failed` (3 crashed slices), `cancelled` or `paused`. Alerts fire on completion/failure via `ALERT_WEBHOOK_URL`, optional Telegram bot, optional Resend email.

### Document & provenance model

Collections include `documents`, `seed_batches`, `crawl_jobs`, `crawl_hosts`, `edges`, `crawl_schedules`, `watchlists`, `watch_state`, `watch_events`, `saved_searches`, `share_tokens`, `api_tokens`.

Documents store: URL/final URL, `onion_host`, `status`, `http`, `fetch_ms`, `size_bytes`, `title`, `body`, `html`, `links`, `images`, `emails`, `addresses`, `pgp`, `content_hash`, `labels`, `capture_id`, `seed_batch_id`, `depth`, `crawl_job_id`, `first_discovered` (type, batch, parent document/URL, anchor text, depth, time), redirect chain, `crawl_status`, `crawl_error`, `enrichment`, `render_engine`, `archive`/`archive_status`, plus scanner fields (`subjects`, `exif`). Redirect sources are stored canonically with their chain and linked to the final document by an edge.

Edges record every discovered target (links, onion mentions, redirects) with `from_document_id`, `to_url`/`to_document_id`, `anchor_text`, `kind`, `is_onion`, `is_followed`, `reason`, `depth` and `batch_id`.

---

## Automation: schedules, watchlists, alerts, reports

- **Schedules** (`/dashboard/schedules`): named recurring batches with seeds, labels, policy/preset, priority, interval minutes or 5-field UTC cron (`minute hour day month weekday`; lists, ranges, steps, Sunday `0`/`7`; day-of-month/day-of-week OR rule), enable/disable, run-now and delete. Due schedules create a normal seed batch tagged with `schedule_id`; overlapping runs are skipped (`skipped_active`).
- **Watchlists** (`/dashboard/watchlists`): monitored onion targets re-fetched as depth-0 batches (no link following, no screenshots) on an interval. Baseline runs are silent; later runs compare status, title and `content_hash` to emit `appeared`, `disappeared`, `changed` events into `watch_events`, with evaluation on batch finish (idempotent). Run-now, enable/disable, edit and delete.
- **Alerts**: webhook JSON (`batch.completed`, `batch.failed`, `batch.cancelled`, `batch.budget_exhausted`, `watchlist.changes`), optional Telegram Bot API and Resend email. Configure through `.env`; channels with empty settings are skipped.
- **Reports & sharing**: `/dashboard/jobs/<id>/report` printable HTML, `report.json`, CSV/JSON job exports, `/jobs/<id>/export/stix` (STIX 2.1 bundle, indicators per onion host), `/jobs/<id>/export/misp` (MISP event), batch-level CSV, and expiring read-only share links (`/share/<raw_token>`, HTML or `?format=json`). Share tokens are stored hashed, are revocable and expire; public reports strip internal fields.
- **Dead-letter inbox** (`/dashboard/dead-letter`): lists failed jobs and host-down skipped jobs (flagged `dead_letter: true`, with `dead_letter_attempts`), filterable by batch, paginated, with per-batch Retry buttons.

---

## OSINT enrichment & MCP

### Deterministic enrichment

On extraction (and via `python manage.py enrich_documents --limit N` backfill), each HTML/text document gets an `enrichment` object (`version: 1`):

- validated email addresses
- BTC / ETH / XMR wallets (from extracted addresses)
- PGP fingerprints and armored key count
- social profiles (`platform`, `handle`, `url`) from Twitter/X, Facebook, Instagram, GitHub, GitLab, YouTube, Reddit, Telegram, Matrix, Keybase, Medium, LinkedIn, TikTok, Mastodon links
- Telegram handles and Matrix IDs (`@name:server`)
- onion hosts mentioned in body text

Indexes cover `enrichment.emails`, `.wallets.{btc,eth,monero}`, `.telegram` and `.onion_mentions`. `EnrichmentService.osint_profile(query, max_documents)` detects whether the query is an onion host/URL, email, wallet, messenger handle or free text and aggregates contacts, wallets, PGP fingerprints, related onion hosts, labels and document citations across matching documents. Method label: `deterministic extraction (no LLM)`.

### MCP server

MCP is JSON-RPC 2.0 with protocol version `2025-03-26`. **Tools:**

`search_index`, `get_document`, `get_screenshot`, `list_directory`, `get_stats`, `get_document_links`, `get_subjects`, `get_provenance`, `get_osint_profile`, `export_document_json`, `get_relationship_graph`, `submit_seed`, `get_job_status`, `cancel_job`, `pause_job`, `resume_job`, `retry_job`, `run_scanner`, `schedule_recrawl`, `watch_job`.

**Resources:** `poopak://documents/{id}`, `poopak://documents/{id}/screenshot`, `poopak://batches/{id}/events`.

Scopes: `read` (all read tools and resources), `submit` (`submit_seed`, `schedule_recrawl`), `admin` (`cancel/pause/resume/retry`, `run_scanner`). Tokens are created in `/dashboard/api-tokens` (shown once, stored SHA-256 hashed, optional expiry).

**HTTP:** `POST /mcp` with `Authorization: Bearer <token>`. `401` responses carry `WWW-Authenticate: Bearer`; notifications return `202`; `GET`/`DELETE`/`PUT` return `405`.

**stdio:** `python manage.py mcp_stdio --token <token>` (or `POOPAK_MCP_TOKEN` env var); protocol output goes to stdout, logs to stderr.

Example MCP client config (HTTP):

```json
{
  "mcpServers": {
    "poopak": {
      "type": "http",
      "url": "https://your-poopak-host/mcp",
      "headers": { "Authorization": "Bearer pk_..." }
    }
  }
}
```

Example stdio config:

```json
{
  "mcpServers": {
    "poopak": {
      "command": "docker",
      "args": ["exec", "-i", "-e", "POOPAK_MCP_TOKEN=pk_...", "onion-web-app-prod", "python", "manage.py", "mcp_stdio"]
    }
  }
}
```

---

## Rendering, archives & Tor stats

- **Playwright/Chromium:** the application image installs `playwright==1.40.0` and Chromium 120 under `/ms-playwright`. A single render worker thread owns one browser per slice/archive job, serializing renders; Chromium launches with SOCKS5 proxy `socks5://torpool:5566`, ignores TLS errors for onion HTTPS, and a context route handler aborts every non-onion HTTP(S) request. `js_render=auto` heuristically detects JS-dependent pages (SPA roots, `<noscript>`, tiny visible body, "enable JavaScript" copy).
- **Splash fallback:** when Playwright is disabled (`PLAYWRIGHT_ENABLED=false`), unavailable or fails, rendering uses Splash `render.json?html=1[&png=1]` with `allowed_domains=onion` (onion hosts/subresources only), validates that the final URL is still a v3 onion, and validates PNG base64. Splash cannot produce PDFs.
- **Archives:** `POST /dashboard/hs/<id>/archive` (button on document page) enqueues `archive_document`; the crawler worker renders the document URL, writes `<doc_id>.html`, `<doc_id>.png` (full page) and `<doc_id>.pdf` (Playwright) under `/application/files/archives/`, and stores `archive` metadata (`engine`, `captured_at`, bytes, DOM sha1) plus `archive_status` (`queued`, `running`, `done`, `failed`) on the document. A queue failure resets status to `failed` with an error.
- **Archive serving:** `/archives/<path>` requires admin login. HTML is always an attachment with `Content-Security-Policy: sandbox; default-src 'none'`; PNG is inline; PDF is inline with `sandbox` CSP (use `?download=1` to force download); all responses set `X-Content-Type-Options: nosniff`. Path traversal and unsupported extensions return 404.
- **Tor pool stats:** Tor ControlPort 9051 listens only on the internal Docker network; `torpool/entrypoint.sh` copies the base torrc to `/etc/tor/torrc.runtime` on every start and appends `ControlPort` + `HashedControlPassword` derived from `TOR_CONTROL_PASSWORD` (falling back to `REDIS_PASSWORD` in the override compose file). Settings shows live Tor version, uptime, read/written traffic, circuit counts by status/purpose and stream counts. Failures return "Unavailable" without affecting crawling.

---

## Search, filters & saved searches

Search (`/search/<phrase>/` and `POST /`) uses Elasticsearch when available and falls back to MongoDB text search on any ES failure. Filters (query params on web and `GET /api/v1/search`):

| Param | Values | Meaning |
|---|---|---|
| `status` | `alive` | HTTP 200 only |
| `label` | tag string | Documents with the label |
| `batch` | 24-hex batch id | Documents from one seed batch |
| `since` | integer days | Seen/captured in the last N days |
| `depth` | integer | Maximum crawl depth |

Filter bar and pagination preserve filters; signed-in users can save named searches (`/saved/`) and delete them. `/directory/` lists documents, `/services/` lists onion hosts with page counts and alive/offline tabs, `/export_all` exports CSV.

---

## Web UI & admin console

All application routes require a signed-in user (Flask-Login, strong session protection, captcha on login, CSRF protection on forms). Public-looking pages (overview/search/directory/services/FAQ/report) share the 2026 design system; the admin console is at `/dashboard/`:

- **Dashboard** — totals, alive/offline counts, status breakdown, top hosts, latest documents, active batches, date-range statistics form.
- **Crawl jobs** — batch list with progress, exporter, links to the live watcher.
- **Live watcher** — polling status JSON (`/dashboard/jobs/<id>/status`) drives progress bars, counters, depth histogram, hosts panel, recent pages, log tail; controls: pause, resume, cancel, retry, requeue as a new batch (override depth/budgets); reports/STIX/MISP/share links; policy snapshot display.
- **Seed Studio** — paste/upload seeds, classify, select rows, choose preset/depth/screenshot/JS render policy, priority, labels, optional include/exclude regexes and budgets.
- **Dead letter** — failed/skipped jobs and affected batches with Retry batch.
- **Schedules** — create/edit/toggle/run/delete schedules with cron or interval.
- **Watchlists** — targets, states, events, result batches, run/toggle/delete.
- **Scanner** — enqueue SpaCy subject detection or EXIF metadata extraction for a document; document inspection (`/dashboard/hs/<id>`) shows screenshot, metadata, provenance panel, archive panel, subjects, EXIF, body, raw HTML and extracted link graph.
- **API tokens** — create/revoke scoped tokens with optional expiry; raw token shown once.
- **Settings** — runtime, data stores, crawler services (including archive dir and Playwright state), live Tor pool stats, policy constants.

UI extras: dark/light theme persisted in `localStorage`, command palette (`Ctrl/Cmd+K` or header button) backed by `palette-data` JSON, toasts (`window.poopakToast`) and auto-dismissing flash messages, watcher terminal-state toast, saved-search links in the admin sidebar/footer/palette. The interface language is **English only**.

---

## API v1

Base path `/api/v1`; bearer token required. Responses are JSON; errors use `{"error": {"code": "...", "message": "..."}}`. `401` carries `WWW-Authenticate: Bearer`; missing/insufficient scope returns `403 insufficient_scope`.

| Method & path | Scope | Description |
|---|---|---|
| `GET /stats` | `read` | Document alive/total, services, last crawl, batch totals |
| `GET /search?q=&page=&status=&label=&batch=&since=&depth=` | `read` | Search with filters; 20/page |
| `GET /batches` | `read` | Recent batches with progress |
| `GET /batches/<id>` | `read` | Watcher snapshot |
| `POST /seeds` | `submit` | Create a seed batch from JSON `urls`, `label`, `labels`, `preset`, `policy`, `priority`; rejects `follow_clearnet: true` |
| `POST /batches/<id>/pause\|resume\|cancel\|retry` | `admin` | Control a batch (`200`/`409`) |

---

## Quick start

### Requirements

- Docker Engine 24+ and Docker Compose v2
- **8 GB RAM recommended** (Elasticsearch 1.4 GB, SpaCy 1.28 GB, Splash 1 GB, crawler-worker 1 GB with Chromium, plus Redis/MongoDB/web/workers), 4 vCPU or more
- 20 GB+ disk for images and logs, plus space for screenshots/archives/crawl data (monitor free space with `DISK_MIN_FREE_GB` and `DISK_SCREENSHOT_MIN_FREE_GB`)
- Outbound network access for Tor, and optional access to GitHub/Docker Hub for images

### Production

```bash
git clone <repository-url> poopak
cd poopak
cp .env.example .env
# edit .env: set strong MONGO_ROOT_PASSWORD, REDIS_PASSWORD, SECRET_KEY,
# and your PUBLIC_BASE_URL / alert channels as needed

docker compose -f docker-compose.prod.yml up -d --build
curl -fsS http://localhost/health
```

The base production compose exposes nginx on host ports `80/443` and includes Tor, Splash, SpaCy, MongoDB, Elasticsearch, Redis, web/app, all workers, nginx, and the web-app image build (which downloads Playwright Chromium).

The checked-in `docker-compose.prod.override.yml` is a deployment overlay for running behind a **shared external Caddy** (it binds nginx to `127.0.0.1:8080`, adds the external `external_proxy_network` network with alias `poopak`, moves Redis to the official `redis:7.2` image, adds resource limits, the `scheduler` service and the `app_files` volume). For a fresh host, either adapt that overlay to your own proxy/Host or use the base compose plus your own TLS reverse proxy:

```bash
docker compose \
  -f docker-compose.prod.yml \
  -f docker-compose.prod.override.yml \
  up -d --build
```

For a custom deployment, set `PUBLIC_BASE_URL` in `.env` (used for share links and alert links) and route your TLS proxy/domain to the nginx container (`poopak:80` in the shared-Caddy pattern).

#### Create the first admin user

The `users` collection stores `{ "_id": "<username>", "password": "<pbkdf2 hash>" }`. Create one inside the app container:

```bash
docker exec -i onion-web-app-prod python - <<'PY'
from application.infrastructure.database import get_database
from application.repositories.user_repository import UserRepository

repo = UserRepository(get_database())
repo.create({"_id": "admin", "password": "change-this-password"})
PY
```

Sign in at `/auth/login` (login includes a captcha). Keep `.env` and any credential files off git — secrets belong on the host only.

### Development

```bash
cp .env.example .env
docker compose -f docker-compose.dev.yml up -d --build
# app: http://localhost (nginx), source is bind-mounted for Flask reload
```

Dev compose includes running MongoDB on `localhost:27017`, Redis on `6379`, Elasticsearch on `9200`, `mongoclient` (mongo-express) on `:3000`, and the same web/worker services with `flask run --reload`. `Makefile` has convenience targets (`make dev-up`, `make dev-logs`, `make health`, `make stats`) using the legacy `docker-compose` command; prefer `docker compose` on modern installations.

### Environment variables

Copy `.env.example` to `.env`; never commit `.env`. Key variables:

| Variable | Default / notes |
|---|---|
| `MONGO_ROOT_USER`, `MONGO_ROOT_PASSWORD` | MongoDB root credentials; app DB `crawler` |
| `REDIS_PASSWORD` | Redis auth; also fallback for `TOR_CONTROL_PASSWORD` in the override overlay |
| `SECRET_KEY` | Flask session/CSRF signing key — set a long random value |
| `MONGODB_HOST` / `MONGODB_PORT` / `MONGODB_DATABASE` | Defaults `mongodb`, `27017`, `crawler` |
| `ELASTICSEARCH_ENABLED` | `true`; `ELASTICSEARCH_HOSTS=http://elasticsearch:9200`, `ELASTICSEARCH_INDEX=onion_documents`, `ELASTICSEARCH_TIMEOUT=30` |
| `PUBLIC_BASE_URL` | Public base URL for share/alert links (e.g. `https://your-host`) |
| `BATCH_SLICE_SECONDS` | `240` seconds per crawl slice |
| `STALE_SLICE_SECONDS` | `600` seconds before a slice heartbeat is considered stale |
| `DISK_MIN_FREE_GB` | `2` — stop claiming new work below this free disk |
| `DISK_SCREENSHOT_MIN_FREE_GB` | `4` — skip screenshots below this free disk |
| `SCHEDULER_TICK_SECONDS` | `20` seconds between scheduler checks |
| `TOR_CONTROL_PASSWORD` | Optional; if unset the override overlay uses `REDIS_PASSWORD`; only a hash is written to the runtime torrc |
| `PLAYWRIGHT_ENABLED` | `true`; set `false` to force Splash fallback (no PDF archives) |
| `CAPTCHA_ENABLE` | `true` (login captcha) |
| `ALERT_WEBHOOK_URL` | Optional JSON webhook for batch/watchlist events |
| `ALERT_TELEGRAM_BOT_TOKEN`, `ALERT_TELEGRAM_CHAT_ID` | Optional Telegram alerts |
| `ALERT_EMAIL_RESEND_KEY`, `ALERT_EMAIL_FROM`, `ALERT_EMAIL_TO` | Optional Resend email alerts |
| `ERROR_TRACKING_ENABLED`, `SENTRY_DSN` | Optional Sentry-style error tracking |

`application/config/__init__.py` also exposes `TOR_POOL_URL`/`TOR_POOL_PORT` (default `torpool:5566`), `TOR_CONTROL_HOST`/`TOR_CONTROL_PORT` (default `torpool:9051`), `SEED_UPLOAD_DIR`, `SCREENSHOT_UPLOAD_DIR`, `EXIF_PATH`, `ARCHIVE_UPLOAD_DIR` (`/application/files/archives/`), `ITEMS_PER_PAGE` and `APP_VERSION`.

---

## Maintenance & operations

### CLI (`application/manage.py`)

Run commands inside `onion-web-app-prod` or `onion-crawler-worker-prod`:

```bash
docker exec onion-web-app-prod python manage.py --help
docker exec onion-web-app-prod python manage.py reconcile_batches
docker exec onion-web-app-prod python manage.py reindex_elasticsearch --batch-size 1000
docker exec onion-crawler-worker-prod python manage.py enrich_documents --limit 5000
docker exec onion-web-app-prod python manage.py run_scheduler
docker exec -i -e POOPAK_MCP_TOKEN=pk_... onion-web-app-prod python manage.py mcp_stdio
```

Worker commands (`run_crawler_worker`, `run_scheduler`, `run_detector_worker`, `run_app_worker`, `run_panel_worker`) are normally run by the compose services.

### Logs & health

```bash
docker compose -f docker-compose.prod.yml -f docker-compose.prod.override.yml ps
docker logs -f onion-web-app-prod
docker logs -f onion-crawler-worker-prod
docker logs -f onion-torpool-prod
curl -fsS http://127.0.0.1:8080/health
# {"status":"healthy","service":"onion-crawler","components":{"mongodb":"healthy","redis":"healthy","elasticsearch":"healthy"}}
```

### Backups

Persistent volumes hold all state: `onion-crawler-mongodb-prod` (primary data), `onion-crawler-elasticsearch-prod` (rebuildable index), `onion-crawler-redis-prod` (ephemeral queues/events), and `onion-crawler-files-prod` (screenshots, archives, seeds, EXIF). For a logical MongoDB backup:

```bash
docker exec onion-mongodb-prod sh -c \
  'mongodump --db "$MONGO_INITDB_DATABASE" --gzip --archive=/tmp/poopak-mongo.archive \
   -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin'
docker cp onion-mongodb-prod:/tmp/poopak-mongo.archive ./poopak-mongo.archive.gz
```

For volume-level copies stop the stack, tar each volume with a helper container, and store the tarballs off-host. Restore volumes before starting the stack; recreate MongoDB/Elasticsearch data or run `reindex_elasticsearch` after a logical restore.

### Disk space

Crawling, screenshots and archives grow unbounded unless retention or disk guards stop them. The runner checks free space (`DISK_MIN_FREE_GB`, `DISK_SCREENSHOT_MIN_FREE_GB`) and stops when disk is tight; set higher thresholds on a small host and prune old images/build cache when rebuilding (the Playwright image is ~2 GB). Archive files are served from `onion-crawler-files-prod` and have no automatic retention policy.

---

## Testing

Unit tests live in `application/tests` and are excluded from the Docker build context (`.dockerignore`). Run them against the production image with the test directory bind-mounted:

```bash
docker run --rm --network none \
  -v "$PWD/application/tests:/application/tests:ro" \
  --entrypoint python onion-web-app:prod \
  -m unittest discover -s /application/tests -t /
```

Current suite: **117 tests** covering URL policy/canonicalization, extractors, redirect guard, batch engine, alerts/exports, cron/filter/share/API token helpers, deterministic enrichment, JS render policy/Splash hardening, archive queue failure, Tor control protocol parsing, MCP protocol/scope enforcement, screenshot path validation.

---

## Security model

- **Admin UI:** Flask-Login sessions with strong session protection, login captcha, CSRF tokens on forms; no API token grants HTML admin access.
- **API/MCP tokens:** `pk_...` raw tokens shown once, stored as SHA-256 hashes, with `read`/`submit`/`admin` scopes and optional expiry; MCP `resources/read` requires `read`. `401` responses include `WWW-Authenticate: Bearer`.
- **Share links:** `ps_...` raw tokens shown once, hashed at rest, TTL + expiry index, revocable; shared reports strip internal fields (submitter, schedule/watchlist IDs, errors, source).
- **Onion-only enforcement:** seed classification accepts only v3 onion (56 base32 chars + `.onion`), fetch redirect guard validates each hop, API/MCP reject `follow_clearnet`, Chromium blocks non-onion requests, Splash fallback restricts domains and rejects non-onion final URLs.
- **Secrets:** only in host `.env` (and optional deployment credential file outside git); never in git, database, logs or documentation. Deployment/audit investigation notes live outside git.
- **Archive/HTML safety:** untrusted DOM snapshots are never rendered inline on the Poopak origin (attachment + sandbox CSP); PDFs inline with sandbox CSP; screenshots served behind login; `nosniff` on archive responses; archive filenames restricted to 24-hex document IDs.
- **Network isolation:** production compose uses an `internal` network for data services; only nginx/Tor egress and the reverse proxy need external connectivity. Tor ControlPort 9051 is internal only (not published; password auth hashed at runtime).

---

## Project layout

```
application/
├── config/              Settings (env-driven) + policy constants
├── crawler/             url_policy, curl, html_extractors, batch_runner,
│                        batch_events, screenshot, browser_render, archive_service, spider
├── infrastructure/      MongoDB connection, Redis/RQ queues, logging
├── mcp/                 MCP context, tools (20), JSON-RPC server
├── models/              User model
├── repositories/        Mongo repositories + indexes/backfills
├── services/            seed, job, scheduler, watch, alert, export, share,
│                        saved_search, api_token, enrichment, tor_stats, detection, ...
├── tests/               unittest suite
├── utils/               exceptions
└── web/                 Flask app factory, auth, search, dashboard, scanner,
                         api/v1, mcp (/mcp), share (/share/<token>),
                         templates/ (2026 UI), static/ (CSS/JS/icons/fonts)
torpool/                 Alpine Tor image, torrc, entrypoint (SOCKS + runtime ControlPort)
web-server/              nginx config
docker-compose.dev.yml   development stack
docker-compose.prod.yml  production stack
docker-compose.prod.override.yml  shared-Caddy deployment overlay (adapt for your host)
Dockerfile (application/)  multi-stage Python 3.8 image + Playwright Chromium
.env.example             configuration template
TODO.md                  backlog, deferred LLM captcha resolver, migration checklist
```

---

## Roadmap & known limits

See [`TODO.md`](TODO.md) for the current backlog. Deliberately deferred or open items include:

- **LLM captcha resolver** (opt-in, simple image captchas only, budget/kill switch/audit; deferred by owner)
- Language/content-type search filters; semantic/vector search hook; binary PDF report generation
- API hardening (rate limiting, audit collection); per-job dead-letter retry; archive retention
- Real Telegram/Resend alert credentials live testing (code paths tested with mocks; webhook live-verified)
- LLM summaries/topic tags in enrichment (current enrichment is deterministic only)
- Ops hardening on a dedicated host (backups, retention, 2FA/RBAC, monitoring)

Search login/session protection, strong-scoped API/MCP tokens, and onion-only redirect guards are implemented; see deployment investigation notes outside this repository for verification evidence.

---

## License

GPLv3 — see the repository license. Poopak is an experimental research crawler; use responsibly.
