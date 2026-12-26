# Poopak — backlog / deferred items

Last updated: 2026-12-26. See `audit/` (outside this repo) for the phase history and verification evidence.

## Deliberately deferred

### LLM captcha resolver (Phase 3, skipped by owner — keep for later)
- Opt-in per batch (`captcha_policy: off` default).
- Detect simple image/text captcha forms only; enterprise challenges (reCAPTCHA / hCaptcha / Turnstile) marked `unsupported`, never solved.
- Pipeline: deterministic OCR/preprocessing → provider-agnostic vision LLM (`CAPTCHA_LLM_PROVIDER`, `CAPTCHA_LLM_MODEL`, API key only in `.env`).
- Session cookie preservation, hidden-field replay, confidence threshold, `max_attempts_per_page = 2`.
- Daily attempt/token budget, allowed-domain policy, cost estimate, kill switch.
- `captcha_audit` collection: host, type, provider/model, attempts, outcome, tokens/cost, duration — no raw answers stored.
- Low-confidence/unsupported → human-review flag (not automated).

### Other deferred items
- Language / content-type search filters (needs language detection; content type not indexed in ES).
- Semantic/vector search hook.
- Binary PDF reports (current: printable HTML → browser Save as PDF).
- API hardening: rate limiting, audit collection, duplicate-token-on-refresh (PRG) (`WWW-Authenticate: Bearer` on 401 is done; MCP endpoint/file uploads share the token scope model).
- Schedule name uniqueness: unique DB index (currently check-then-insert + backfill).
- Alerts: configure real Telegram bot / Resend env values (webhook verified end-to-end; Telegram/email only unit-tested with mocked HTTP).
- LLM summaries/topic tags in enrichment (deterministic extraction only today).
- Playwright note: image builds `playwright==1.40.0` + Chromium in `/ms-playwright`; render/archive uses Chromium via Tor SOCKS, and falls back to Splash for HTML/PNG (no PDF) if Chromium fails or `PLAYWRIGHT_ENABLED=false`. Document archives are stored in `onion-crawler-files-prod` and served behind admin login.
- Ops hardening (backups, retention/quota, metrics dashboards, 2FA/RBAC) — **skipped: owner bought a new server; will move the stack there**. Revisit on the new host.
- Persian/RTL UI toggle — **not planned**: the interface language is English only.

## New-server migration checklist (when moving)
1. Restore Docker volumes: `onion-crawler-mongodb-prod`, `onion-crawler-elasticsearch-prod`, `onion-crawler-redis-prod`, `onion-crawler-files-prod` (screenshots + archives).
2. Copy `/opt/poopak/.env` (secrets) and `/root/poopak-admin-credentials.txt`; keep Caddy vhost snippet (`poopak.teal33t.space` → `poopak:80` on shared network).
3. Raise limits for the larger host: crawler-worker `mem_limit` (Playwright), `DISK_MIN_FREE_GB` / `DISK_SCREENSHOT_MIN_FREE_GB`, optional second crawler worker, `max_coverage` preset budgets.
4. Re-enable schedules/watchlists after importing seed lists; keep `SCHEDULER_TICK_SECONDS=20`.
5. Run `python manage.py reconcile_batches` after the first boot on the new host; then `python manage.py enrich_documents` if needed (enrichment backfill).
