# API-SICARX

Backend for the online store of **Ferretería y Refaccionaria Charly**, live at
[ferreteriacharly.com](https://ferreteriacharly.com). It sits between the store's SICAR X ERP and the
[Next.js storefront and admin panel](https://github.com/AMiguelV05/Ferreteria-Charly-Ecommerce), and serves a catalog
of 78,314 hardware and auto-parts products.

## Features

- **Catalog and PIM:** products, brands, categories, attributes, variant groups and a vehicle-compatibility catalog,
  with admin-curated fields that SICAR X does not have, plus bulk import from spreadsheets.
- **SICAR X sync:** a background worker pulls catalog, prices and stock from the ERP and writes only the rows that
  changed.
- **Search:** Typesense index rebuilt from PostgreSQL, with synonyms and autocomplete. If Typesense is not configured
  or fails, search falls back to PostgreSQL.
- **Store:** cart, orders, coupons, reviews, wishlists, addresses, stock alerts and abandoned-cart reminders.
- **Payments and shipping:** Mercado Pago checkout and webhooks; envia.com shipping quotes.
- **Supplier integration:** URREA B2B web service for availability and product data, synced in streaming batches.
- **Auth:** customer accounts (email or Google sign-in) and admin accounts, each with its own JWT secret;
  customer tokens support secret rotation.
- **Notifications:** the API sends signed webhooks (through an outbox table, with retries) to the storefront, which
  sends the emails with Resend, and to the admin dashboard.
- **Hardening:** rate limiting (SlowAPI), audit log for admin actions, Sentry error tracking.

## Architecture

```mermaid
flowchart LR
    FE[Next.js storefront and admin] -->|REST /v1| API[FastAPI api]
    API -->|signed webhooks| FE
    API --> DB[(PostgreSQL)]
    API --> TS[(Typesense)]
    API <--> MP[Mercado Pago]
    API <--> ENVIA[envia.com]
    API --> R2[(Cloudflare R2)]
    W[Worker: APScheduler jobs] --> DB
    W --> TS
    W <--> SICAR[SICAR X ERP]
    W <--> URREA[URREA web service]
    GHA[GitHub Actions] -->|pg_dump| R2
```

| Service | Command | Role |
| --- | --- | --- |
| `api` | `uvicorn app.main:app` | REST API under `/v1` for the storefront and admin panel |
| `worker` | `python -m app.worker.sync_task` | Scheduled jobs: SICAR X and URREA sync, search indexing, webhook outbox, stock alerts, abandoned orders and carts, cleanup |
| `migrate` | `alembic upgrade head` | Database migrations (run once before `api` and `worker` start) |

The code follows a routes, services, models and schemas layout under `app/`, with SQLAlchemy 2 (async, asyncpg)
and Pydantic v2.

## Tech stack

Python | FastAPI | SQLAlchemy 2 (asyncpg) | PostgreSQL | Alembic | APScheduler | httpx | Typesense | SlowAPI |
Sentry | Docker | Railway | Cloudflare R2 | GitHub Actions | pytest

## Running locally

Requires Docker.

```bash
cp .env.example .env          # then fill in the values (see below)
docker compose up --build     # starts db, typesense, migrate, api and worker
```

- `docker compose` starts a new, empty PostgreSQL 16 database. To work with real data, restore a `pg_dump` into it.
- The settings in `.env.example` are required at startup. The worker needs real SICAR X credentials to sync the
  catalog; the other integrations need their own keys to work.
- The API listens on `http://localhost:8000`. Interactive docs at `/docs` are only served when
  `ENVIRONMENT` is not `production` (`.env.example` sets it to `development`).

## Tests

The suite runs against a real PostgreSQL database (`TEST_DATABASE_URL`, or `DATABASE_URL` with the database name
changed to `sicarx_test`), never the development database. Each test runs in a transaction that is rolled back.
The Typesense integration tests are skipped unless Typesense is configured.

```bash
pip install -r requirements.txt
alembic upgrade head          # against the test database
pytest
```

## CI and deployment

- **Tests:** GitHub Actions runs migrations and `pytest` against PostgreSQL 16 and Typesense on every push and pull
  request to `main`.
- **Deploy:** Railway builds the `Dockerfile` into two services: `api` (runs `alembic upgrade head` before each
  deploy) and `worker`.
- **Backups:** a GitHub Actions workflow runs `pg_dump` with a read-only role and uploads it to Cloudflare R2: every
  5 minutes for orders, customers and payments, and once a day for the full database. A pruning script keeps the
  bucket inside the R2 free tier.

## Results

- 78,314-product catalog kept in sync with the ERP.
- Railway resource usage reduced: PostgreSQL -73%, Typesense -55%, egress -55%.
