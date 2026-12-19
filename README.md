# URL Shortener: a system design project

A URL shortener (like bit.ly) built to learn **production system design**: caching, write buffering, graceful degradation, abuse protection, and observability. It's a small codebase, but every part is built the way a real high-traffic service would build it.

```
POST /shorten  {"original_url": "https://github.com/"}
→ {"short_url": "https://sho.rt/eDrBKGa", "management_token": "..."}

GET /eDrBKGa   → 307 redirect to https://github.com/
```

---

## Table of contents

1. [What makes this project special](#what-makes-this-project-special)
2. [Tech stack](#tech-stack)
3. [Architecture](#architecture)
4. [How the cache works](#how-the-cache-works)
5. [How clicks are counted](#how-clicks-are-counted-write-behind-buffering)
6. [How short codes are generated](#how-short-codes-are-generated)
7. [What happens when Redis goes down](#what-happens-when-redis-goes-down)
8. [Security and abuse protection](#security-and-abuse-protection)
9. [Observability](#observability)
10. [Data model](#data-model)
11. [API reference](#api-reference)
12. [Setup guide](#setup-guide)
13. [Configuration](#configuration)
14. [Testing](#testing)
15. [Project structure](#project-structure)
16. [Design trade-offs](#design-trade-offs)
17. [What I'd build next](#what-id-build-next)

---

## What makes this project special

| Problem a real shortener faces | How this project solves it |
|---|---|
| Redirects are ~100× more frequent than creates | **Cache-aside with Redis**: hot links never touch the database |
| Lots of requests for codes that don't exist | **Negative caching**: "not found" is cached too |
| A viral link gets 10k hits the moment it goes cold | **Stampede lock**: only one request loads it from the DB |
| Counting every click with an `UPDATE` would hammer one DB row | **Write-behind buffering**: clicks are counted in Redis and flushed in batches |
| Redis can crash | **Graceful degradation + circuit breaker**: the site keeps working, just slower |
| Sequential IDs let anyone enumerate every link | **Scrambled Base62 codes**: a bijection that hides order |
| Anyone could delete anyone's link | **Per-link management tokens** (hashed) + admin API key |
| Spam bots creating millions of links | **Redis rate limiter** per IP |
| A deleted link served forever from a stale cache | **TTL on every cache entry** + `SET NX` race protection |
| Blocking DB calls freeze an async server | **Fully async I/O** (SQLAlchemy async + asyncpg + redis.asyncio) |
| "Is it up?" vs "can it serve traffic?" | **Separate liveness and readiness probes** |
| Debugging production | **Prometheus metrics + request-ID logging** |

---

## Tech stack

| Layer | Technology | Why |
|---|---|---|
| API framework | **FastAPI** + **Uvicorn** | Async, typed, auto-validated requests |
| Validation / config | **Pydantic v2**, **pydantic-settings** | Request validation; typed settings that fail fast at startup |
| Database | **PostgreSQL** (Supabase) / SQLite for local dev | Source of truth |
| ORM / driver | **SQLAlchemy 2 (async)**, **asyncpg**, **psycopg 3** (migrations) | Non-blocking DB access |
| Migrations | **Alembic** | Versioned schema changes |
| Cache / buffer / rate limit | **Redis 7** (`redis.asyncio`) | In-memory speed |
| Metrics | **prometheus-client** | Request rate, latency, cache hit ratio |
| Containers | **Docker**, **Docker Compose** | Reproducible deploys |
| Tests | **pytest**, **fakeredis**, **TestClient** | Fast tests, no real Redis needed |
| CI | **GitHub Actions** | Tests on SQLite *and* real Postgres |

---

## Architecture

```mermaid
flowchart LR
    U[User / Browser] -->|HTTP| LB[Load balancer / proxy]
    LB --> API1[FastAPI worker 1]
    LB --> API2[FastAPI worker 2]

    subgraph App["Application (stateless, scale horizontally)"]
        API1
        API2
    end

    API1 <-->|cache, click buffer, rate limit| R[(Redis)]
    API2 <--> R
    API1 <-->|source of truth| DB[(PostgreSQL)]
    API2 <--> DB

    BG["Background jobs in each worker:<br/>• flush clicks every 10s<br/>• purge old expired links hourly"] -.-> R
    BG -.-> DB

    P[Prometheus] -->|scrape /metrics| API1
```

**Layers inside the code:**

```mermaid
flowchart TB
    A["api/ — routes.py, health.py<br/>HTTP only: parse request, auth headers, rate limit"] --> B
    B["services/ — url_service.py<br/>Business logic: create, resolve, delete, flush, purge"] --> C
    B --> D
    C["services/cache_service.py<br/>Every Redis call, with circuit breaker"] --> R[(Redis)]
    D["models/ + db/<br/>SQLAlchemy async session"] --> DB[(Postgres)]
    E["core/ — config, exceptions, shortener, security, metrics, logging"] -.-> A & B
```

Domain errors (`URLNotFoundError`, `RateLimitExceededError`, …) are plain Python exceptions raised in the service layer. They are mapped to HTTP status codes in **one place** (`app/main.py`), so the business logic never knows about HTTP.

---

## How the cache works

The redirect path (`GET /{code}`) is the hot path, so it uses the **cache-aside** pattern: look in Redis first, and only go to the database on a miss.

```mermaid
flowchart TD
    S([GET /abc1234]) --> C{Redis has url:abc1234?}

    C -->|"URL (hit)"| CLICK[Record click] --> RED([307 redirect])
    C -->|__MISSING__| NF([404 Not Found])
    C -->|__EXPIRED__| GONE([410 Gone])

    C -->|miss| L{Acquire fill lock<br/>SET lock NX PX 2000}
    L -->|someone else has it| W[Wait up to 100 ms<br/>for them to fill the cache] --> W2{Filled?}
    W2 -->|yes| CLICK
    W2 -->|no| DBQ
    L -->|got it / Redis down| DBQ[(Query Postgres)]

    DBQ --> F{Row found?}
    F -->|no| NEG[Cache __MISSING__ for 60s] --> NF
    F -->|expired| NEGE[Cache __EXPIRED__ for 60s] --> GONE
    F -->|yes| POS["Cache URL with SET NX<br/>TTL = min(1h + jitter, time until expiry)"] --> CLICK
```

### Key ideas

**1. Negative caching.** If someone hammers `/doesnotexist`, the first request stores `__MISSING__` in Redis for 60 s. All later requests are answered from Redis, which protects the DB from junk traffic and scanners.

**2. Every entry has a TTL.**
- Permanent links: **1 hour + random jitter (0–5 min)**. The jitter stops thousands of keys from expiring at the same second, which would cause a burst of DB queries.
- Expiring links: cached only until their own expiry, so an expired link is never served.
- The TTL also limits how long any stale entry can survive, for example if a delete happened while Redis was briefly unreachable.

**3. Stampede protection.** When a popular link isn't cached, hundreds of concurrent requests would all miss and all hit the DB (the "thundering herd" problem). Here only the request that wins `SET lock:fill:<code> NX` queries the DB; the others wait briefly and read the value it cached.

**4. Race-safe fills (`SET NX`).** This race used to be possible:

```mermaid
sequenceDiagram
    participant R1 as Redirect request
    participant D as Delete request
    participant DB as Postgres
    participant C as Redis
    R1->>DB: SELECT (row still alive)
    D->>DB: UPDATE deleted_at = now()
    D->>C: SET url:x = __MISSING__
    R1->>C: SET url:x = old URL  ❌ deleted link is back!
```

Cache fills now use `SET ... NX` ("only if the key doesn't exist"), so the late write is ignored and the delete marker wins. ✅

**5. Creating a link clears the cache.** If someone visited `/my-alias` before it existed, `__MISSING__` is cached. Creating the alias deletes that key immediately, so the new link works right away.

**6. Eviction policy: `volatile-lfu`.** When Redis is full, it evicts the **least frequently used** keys, **but only keys that have a TTL**. Cache entries have TTLs, so popular links stay and rarely used ones go. Click counters have **no** TTL, so Redis never throws away clicks that haven't reached the database yet.

---

## How clicks are counted (write-behind buffering)

Updating `clicks = clicks + 1` in Postgres on every redirect would lock the same row thousands of times per second for a viral link. Instead, clicks are buffered and written in batches:

```mermaid
flowchart LR
    subgraph HOT["Hot path: every redirect"]
        R[Redirect] --> I["INCR clicks:abc<br/>SADD dirty_clicks abc"]
    end

    subgraph BGJ["Background: every 10 seconds"]
        F[Flush job] --> P["SPOP dirty_clicks 100<br/>GETDEL clicks:code"]
        P --> U["One batched UPDATE:<br/>clicks = clicks + delta"]
        U -->|DB error| RB[Put counts back in Redis]
    end

    I -.-> P
```

- **Fast:** a redirect does one Redis round trip (pipelined `INCR` + `SADD`), with no DB write.
- **Safe with many workers:** `SPOP` atomically hands each code to exactly one flusher, so several workers or replicas can flush at the same time without double counting.
- **No lost clicks on DB errors:** if the DB write fails, the counts go back into Redis (or into memory if Redis is down too).
- **Accurate stats:** `GET /stats/{code}` returns *DB clicks + clicks still waiting in the buffer*.
- **Graceful shutdown:** the app does a final flush when it stops.

---

## How short codes are generated

Two options are supported:

- **Custom alias:** `{"custom_alias": "my-link"}`, 3–16 characters `[A-Za-z0-9_-]`, unique, and not a reserved word (`health`, `stats`, `metrics`, …).
- **Generated code:** derived from the row's auto-increment ID.

Plain `base62(id)` would give `1, 2, 3, …`, so anyone could count through every link you've ever stored. Instead the ID is **scrambled** first:

```
code = base62( (id × MULTIPLIER) mod 62^7 ), padded to 7 characters
```

```mermaid
flowchart LR
    A["INSERT row → id = 1"] --> B["1 × 2176477521739 mod 62⁷"] --> C["base62 → 'CjINSl5'"]
    A2["id = 2"] --> B2["…"] --> C2["'eDrBKGa'"]
```

- Because `MULTIPLIER` is **coprime with 62**, this is a **bijection**: two IDs can never produce the same code, so there's no collision check against other generated codes.
- 62⁷ ≈ **3.5 trillion** codes at 7 characters; past that it moves to 8 characters automatically.
- If a custom alias already took the 7-character code, it uses the 8-character code for the same ID (a separate bijection, so still unique).
- If an alias is created at the exact same moment, the unique index rejects the commit and creation retries.

> This is **obfuscation, not encryption**: it hides order and volume; it doesn't make links secret.

---

## What happens when Redis goes down

Redis is treated as an **optimization, not a dependency**. The service keeps working without it:

```mermaid
stateDiagram-v2
    [*] --> Closed
    Closed --> Open: Redis command fails or times out (200 ms)
    Open --> Open: requests skip Redis entirely (no waiting)
    Open --> Closed: after 5 s cooldown, next call tries Redis again
    Closed --> Closed: Redis OK
```

| Feature | Redis up | Redis down |
|---|---|---|
| Redirects | Served from cache | Served from Postgres |
| Click counting | Redis buffer | **In-memory buffer**, flushed the same way |
| Rate limiting | Enforced | **Fails open** (allows traffic rather than blocking everyone) |
| `/health/ready` | `ok` | `degraded` (still 200, still serving) |

The **circuit breaker** is the important part: without it, every request during an outage would wait for a Redis timeout before falling back. With it, only the first request pays that cost. The Redis client also **reconnects by itself**, so the app heals without a restart.

---

## Security and abuse protection

**Ownership without user accounts.** Creating a link returns a random 256-bit `management_token` **once**. The database stores only its SHA-256 hash, so a database leak doesn't expose tokens. To delete:

```bash
curl -X DELETE https://sho.rt/urls/eDrBKGa -H "Authorization: Bearer <management_token>"
# or, as an operator:
curl -X DELETE https://sho.rt/urls/eDrBKGa -H "X-API-Key: <ADMIN_API_KEY>"
```

Token comparisons use `hmac.compare_digest` (constant-time, no timing attacks).

**Other protections:**

| Protection | Detail |
|---|---|
| Rate limiting | Fixed-window counter in Redis: `RATE_LIMIT_SHORTEN_PER_MINUTE` per client IP → `429` + `Retry-After` |
| Real client IP | Uvicorn `--proxy-headers`; `X-Forwarded-For` is trusted only from `FORWARDED_ALLOW_IPS` |
| Redirect loops | Can't shorten a URL pointing back to this service |
| Blocked domains | `BLOCKED_HOSTS` blocks a domain and all its subdomains |
| Input validation | Only `http`/`https`, max 2048 chars, alias pattern enforced |
| Host-header injection | Short links are built from `PUBLIC_BASE_URL`, never from the request's `Host` |
| Soft delete | Deleted codes are kept, so nobody can re-register a deleted code and hijack old links |
| No API explorer in prod | `/docs`, `/redoc`, `/openapi.json` are disabled when `APP_ENV=production` |
| Container | Runs as a non-root user |

---

## Observability

- **Request IDs:** every response has an `X-Request-ID` header (taken from upstream if safe, otherwise generated), and every log line includes it, so you can trace one request across logs.
- **Prometheus metrics** at `/metrics`, combined across all uvicorn workers:

| Metric | Tells you |
|---|---|
| `http_requests_total{method,route,status}` | Traffic and error rate per endpoint |
| `http_request_duration_seconds` | Latency histogram (p50/p95/p99) |
| `url_cache_lookups_total{result}` | `hit` / `miss` / `negative_hit` / `bypass`, i.e. the cache hit ratio |
| `url_redirects_total{outcome}` | `ok` / `not_found` / `expired` |
| `url_clicks_flushed_total` | Click buffer throughput |
| `redis_errors_total{operation}` | Redis health |
| `rate_limited_total` | Abuse pressure |

Routes are labelled by template (`/{short_code}`), not the raw path, so metric cardinality stays bounded.

- **Health probes**

| Endpoint | Meaning | Checks |
|---|---|---|
| `GET /health/live` | Is the process alive? (restart if not) | Nothing external, so a DB outage doesn't restart every container |
| `GET /health/ready` | Should it receive traffic? | DB (required) + Redis (optional → `degraded`) |

---

## Data model

```mermaid
erDiagram
    URLS {
        bigint id PK "auto-increment"
        varchar16 short_code UK "indexed"
        varchar2048 original_url
        bigint clicks "flushed from Redis"
        varchar64 management_token_hash "SHA-256"
        timestamptz created_at
        timestamptz last_accessed_at
        timestamptz expires_at "indexed, for the purge job"
        timestamptz deleted_at "soft delete"
    }
```

- `BIGINT` IDs and counters: no overflow at 2.1 billion.
- A **purge job** hard-deletes links that expired more than `EXPIRED_RETENTION_DAYS` (90) ago, in batches, so the table doesn't grow forever.

**Redis keys:**

| Key | Value | TTL |
|---|---|---|
| `url:{code}` | target URL, `__MISSING__` or `__EXPIRED__` | 1h + jitter / until expiry / 60s |
| `clicks:{code}` | pending click count | none (never evicted) |
| `dirty_clicks` | set of codes with pending clicks | none |
| `lock:fill:{code}` | stampede lock | 2s |
| `ratelimit:shorten:{ip}:{window}` | request count | 60s |

---

## API reference

| Method | Path | Description | Success | Errors |
|---|---|---|---|---|
| `POST` | `/shorten` | Create a short link | `201` | `400` blocked/reserved, `409` alias taken, `422` invalid, `429` rate limited |
| `GET` | `/{code}` | Redirect | `307` | `404`, `410` expired |
| `GET` | `/stats/{code}` | Click stats | `200` | `404` |
| `DELETE` | `/urls/{code}` | Delete (token or admin key) | `204` | `401`, `403`, `404` |
| `GET` | `/health/live` | Liveness | `200` | |
| `GET` | `/health/ready` | Readiness | `200` | `503` DB down |
| `GET` | `/metrics` | Prometheus metrics | `200` | |

**Create request:**

```json
{
  "original_url": "https://example.com/some/long/path",
  "custom_alias": "my-link",
  "expires_in_seconds": 3600
}
```

`custom_alias` and `expires_in_seconds` are optional.

**Create response:**

```json
{
  "short_code": "my-link",
  "short_url": "https://sho.rt/my-link",
  "original_url": "https://example.com/some/long/path",
  "expires_at": "2026-12-19T19:00:00Z",
  "management_token": "Lbg-qTxt...  (save this: it is shown only once)"
}
```

> Why **307** and not 301? A 301 is cached by the browser forever, so repeat clicks would never reach the server and couldn't be counted. 307 keeps analytics accurate, at the cost of more traffic.

---

## Setup guide

### Prerequisites

- Python **3.11+**
- Docker Desktop (for Redis, or to run everything)
- Optional: a PostgreSQL database (e.g. a free Supabase project). SQLite works for local development.

### Option A: run locally (development)

```bash
# 1. Clone
git clone https://github.com/<your-username>/url_shortner.git
cd url_shortner

# 2. Virtual environment
python -m venv .venv
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
# macOS / Linux:
source .venv/bin/activate

# 3. Dependencies (includes test tools)
pip install -r requirements-dev.txt

# 4. Configuration
cp .env.example .env          # Windows: copy .env.example .env
# then edit .env (DATABASE_URL defaults to local SQLite)

# 5. Start Redis (optional: the app works without it)
docker run -d --name redis -p 6379:6379 redis:7-alpine \
  redis-server --maxmemory 256mb --maxmemory-policy volatile-lfu

# 6. Create the database schema
alembic upgrade head

# 7. Run the API
uvicorn app.main:app --reload
```

Open **http://localhost:8000/docs** for the interactive API explorer.

**Try it:**

```bash
curl -X POST http://localhost:8000/shorten \
  -H "Content-Type: application/json" \
  -d '{"original_url": "https://github.com/"}'

curl -i http://localhost:8000/<short_code>        # 307 redirect
curl http://localhost:8000/stats/<short_code>      # click count
```

### Option B: Docker Compose (production-like)

```bash
cp .env.example .env
# Set in .env:
#   DATABASE_URL=postgresql://...      (Postgres: SQLite is rejected in production mode)
#   PUBLIC_BASE_URL=http://localhost:8000
#   ADMIN_API_KEY=<long random string>

docker compose up --build
```

```mermaid
flowchart LR
    R[redis<br/>healthy?] --> A[api<br/>2 uvicorn workers]
    M[migrate<br/>alembic upgrade head<br/>runs once, exits 0] --> A
```

Compose starts Redis, runs **migrations once** as a separate job, and only then starts the API. Migrations are never run by the API containers themselves, so multiple replicas can't race each other.

### Using Supabase / Postgres

Paste your connection string into `.env`. Any of these forms work; the app picks the right driver (asyncpg for the app, psycopg 3 for Alembic):

```
DATABASE_URL=postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require
```

Then run `alembic upgrade head`.

---

## Configuration

All settings come from environment variables or `.env` (real env vars win). The app **refuses to start** if something required is missing or invalid.

| Variable | Default | Purpose |
|---|---|---|
| `APP_ENV` | `development` | `production` rejects SQLite, requires `PUBLIC_BASE_URL`, hides `/docs` |
| `DATABASE_URL` | **required** | Postgres or SQLite URL |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis connection |
| `PUBLIC_BASE_URL` | none | Origin used in short links (required in production) |
| `LOG_LEVEL` | `INFO` | Logging level |
| `CACHE_TTL_SECONDS` | `3600` | Cache lifetime for permanent links |
| `CACHE_TTL_JITTER_SECONDS` | `300` | Random extra TTL to spread expiries |
| `NEGATIVE_CACHE_TTL_SECONDS` | `60` | How long "not found" / "expired" is cached |
| `REDIS_SOCKET_TIMEOUT_SECONDS` | `0.2` | Give up on Redis quickly |
| `REDIS_CIRCUIT_COOLDOWN_SECONDS` | `5` | Skip Redis this long after a failure |
| `CLICK_FLUSH_INTERVAL_SECONDS` | `10` | How often clicks are written to the DB |
| `CLICK_FLUSH_BATCH_SIZE` | `100` | Codes per flush batch |
| `RATE_LIMIT_SHORTEN_PER_MINUTE` | `30` | Per-IP create limit (`0` = off) |
| `ADMIN_API_KEY` | none | Operator key for deleting any link |
| `BLOCKED_HOSTS` | `[]` | JSON list, e.g. `["evil.example"]` |
| `CODE_MIN_LENGTH` | `7` | Generated code length |
| `CODE_MULTIPLIER` | built-in | Scrambling multiplier: odd, not divisible by 31. **Never change after launch.** |
| `EXPIRED_RETENTION_DAYS` | `90` | Purge links expired longer than this (`0` = off) |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `10` / `10` | Connection pool per worker |
| `WEB_CONCURRENCY` | `2` | Uvicorn workers (Docker) |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Proxies trusted for `X-Forwarded-For` (Docker) |

---

## Testing

```bash
pytest -q                     # SQLite + fakeredis, no services needed

# Against real Postgres (catches dialect differences SQLite hides):
TEST_DATABASE_URL=postgresql://user:pass@localhost:5432/test pytest -q
```

The suite (47 tests) covers: redirects, aliases, expiry (`410`), negative caching, TTLs, the delete/fill race, stampede protection, write-behind flushing, Redis-down fallback, the circuit breaker, rate limiting, auth on delete, code scrambling (including a bijection check), config validation, health probes and metrics.

**CI** (`.github/workflows/ci.yml`) runs the tests on **both SQLite and PostgreSQL 16**, and checks that migrations apply and roll back cleanly.

---

## Project structure

```
url_shortner/
├── app/
│   ├── main.py                 # App setup, lifespan, background jobs, middleware, error mapping
│   ├── api/
│   │   ├── routes.py           # /shorten, /{code}, /stats, DELETE /urls
│   │   └── health.py           # /health/live, /health/ready, /metrics
│   ├── core/
│   │   ├── config.py           # Typed settings, fail-fast validation, DB URL normalisation
│   │   ├── shortener.py        # Base62 + scrambled code generation
│   │   ├── security.py         # Management tokens, hashing, constant-time compare
│   │   ├── exceptions.py       # Domain errors
│   │   ├── metrics.py          # Prometheus metrics
│   │   └── logging.py          # Request-ID logging
│   ├── db/
│   │   ├── database.py         # Async engine + session
│   │   └── redis.py            # Redis client + circuit breaker
│   ├── models/url.py           # SQLAlchemy model
│   ├── schemas/url.py          # Pydantic request/response models
│   └── services/
│       ├── url_service.py      # Core logic: create, resolve, stats, delete, flush, purge
│       ├── cache_service.py    # All Redis operations (cache, locks, clicks, rate limit)
│       └── local_clicks.py     # In-memory click buffer for Redis outages
├── alembic/                    # Database migrations
├── tests/                      # pytest suite
├── scripts/manual_shortener.py # Interactive CLI tester
├── .github/workflows/ci.yml    # CI pipeline
├── Dockerfile
├── docker-compose.yml
├── requirements.txt            # Production dependencies
├── requirements-dev.txt        # + test tools
└── .env.example                # Documented configuration template
```

---

## Design trade-offs

Every design decision gives something up. These are the deliberate ones:

| Decision | Gain | Cost |
|---|---|---|
| Buffer clicks, flush every 10s | Far fewer DB writes; no hot-row locking | Up to 10s of clicks lost if Redis *and* the app crash together; DB click count lags slightly |
| 307 instead of 301 redirects | Every click is counted | More traffic reaches the server |
| Cache TTL of 1h | Bounded staleness; evictable under `volatile-lfu` | Popular links re-read from the DB about once an hour |
| Rate limiter fails open | A Redis outage doesn't block all users | No rate limiting during the outage |
| Soft delete | Deleted codes can't be hijacked | Rows stay in the table |
| Purge expired links after 90 days | Table stays bounded | Old expired codes become available as aliases again |
| Scrambled sequential IDs (not random) | Guaranteed unique, no retry loop | Obfuscation only: not cryptographically hidden |
| Fixed-window rate limit | One Redis round trip, simple | Allows short bursts at window edges (a sliding window would be smoother) |
| Redis is optional | Higher availability | Slower and more DB load while Redis is down |

---

## What I'd build next

- **Click analytics pipeline:** emit click events (referrer, country, device) to Kafka / Redis Streams, then into an OLAP store (ClickHouse), instead of a single counter.
- **CDN / edge caching** for redirects closest to users.
- **Range-based ID allocation:** each server reserves blocks of IDs so creates don't all depend on one DB sequence.
- **Read replicas** for `/stats` and cache misses.
- **Malicious URL scanning** (e.g. Google Safe Browsing) before accepting a link.
- **User accounts + API keys** for link management dashboards.
- **Sliding-window or token-bucket rate limiting.**
