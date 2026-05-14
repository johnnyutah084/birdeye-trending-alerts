# Birdeye Trending Alerts — Real-Time Solana Top-3 Monitor

![Discord Alerts Proof](Screenshot%202026-05-13%20220958.png)

> Submission for the **Birdeye Data BIP Competition — Sprint 4**.
>
> A production-grade, fully-asynchronous Python service that watches the Birdeye
> `/defi/token_trending` endpoint (Solana chain) and pushes rich Discord embed
> alerts the moment a token enters the **Top 3**, with intelligent per-token
> de-duplication so the channel never gets spammed.

---

## 1. Why this matters

Trending leaderboards on Birdeye are one of the strongest *first-mover* signals
in Solana DeFi: by the time a token surfaces in the Top 3, organic flow is
already accelerating. The opportunity cost of missing entries is measured in
minutes, not hours — but the signal is only useful if it is **timely, clean,
and reliable**. This service is built to deliver exactly that, on uptime
that survives transient network and rate-limit failures without manual
intervention.

---

## 2. Architecture

The service is composed of three single-responsibility classes wired together
under `asyncio`. Every I/O path is non-blocking; the entire process runs in a
single event loop on a single thread.

```
┌──────────────────┐    fetch_trending()   ┌──────────────────────┐
│   Orchestrator   │ ────────────────────► │    BirdeyeClient     │
│  (poll loop +    │ ◄──────── tokens ──── │ (aiohttp + backoff)  │
│   cooldown map)  │                       └──────────────────────┘
│                  │
│                  │    send_alert(token)  ┌──────────────────────┐
│                  │ ────────────────────► │  NotificationEngine  │
│                  │                       │  (Discord embeds)    │
└──────────────────┘                       └──────────────────────┘
```

| Component             | Responsibility                                                                                          |
| --------------------- | ------------------------------------------------------------------------------------------------------- |
| `BirdeyeClient`       | Authenticated `aiohttp` client. Owns `X-API-KEY` and `x-chain: solana` headers. Pure data access.       |
| `NotificationEngine`  | Formats trending tokens into rich Discord embeds and POSTs them to the configured webhook.              |
| `Orchestrator`        | Drives the poll loop, owns the in-memory cooldown state, emits heartbeats, handles graceful shutdown.   |

This separation means each layer can be unit-tested or swapped (e.g. Telegram
notifier, alternate chain) without touching the others.

---

## 3. Resilience

The loop is engineered to be **unbreakable** under realistic adverse conditions.

### Exponential backoff (HTTP 429 / 5xx)

Both the Birdeye client and the Discord notifier implement the same backoff
strategy:

- `delay = min(60s, 2 ** min(attempt, 6)) + uniform(0, 1.0)` jitter
- Triggered on `HTTP 429`, any `HTTP 5xx`, and any `aiohttp.ClientError` /
  `asyncio.TimeoutError`.
- For Discord 429s, the webhook's `retry_after` field is honored exactly.
- Retries are **unbounded** — the loop never exits because of upstream
  flakiness.

This keeps the service well under Birdeye's free-tier limit of **1 request /
second** (the orchestrator polls every 5s) while still recovering instantly
from upstream blips.

### Crash isolation

Every poll cycle is wrapped in `try / except Exception` with full
`log.exception(...)` reporting. A failure in one tick can never propagate up
and kill the process — the next tick fires on schedule.

### Graceful shutdown

`SIGINT` and `SIGTERM` are wired to an `asyncio.Event`. On signal, the
orchestrator finishes its current tick, prints the total successful API call
count, and exits cleanly with rc=0 — making the service safe to run under
`systemd`, Docker, or `nohup`.

---

## 4. Signal integrity (anti-spam)

A naive trending watcher would re-alert the same token on every poll, drowning
the Discord channel. This service uses a deliberate **in-memory cooldown
table**:

- State: `dict[str, float]` mapping `token_address → last_alert_timestamp`.
- Rule: a token is alerted only if `(now - last_alert) >= 3600s` (60 minutes).
- Stale entries are garbage-collected each tick once the window expires, so the
  map stays bounded by trending churn.
- State is process-local on purpose — restart resets the table, which is the
  desired behavior for a live signal feed (you want to know what is trending
  *now*, not relitigate yesterday).

The result is a high signal-to-noise channel: each token entry is announced
**once per hour at most**, regardless of how often it bounces in and out of the
Top 3.

---

## 5. Observability — Heartbeats

Every successful Birdeye API call emits a structured log line of the form:

```
2026-05-14 01:26:31,859 [INFO] birdeye_bot: Heartbeat #1: Birdeye API call OK — 20 tokens received.
```

This makes uptime auditing trivial:

```bash
grep "Heartbeat" bot.log | wc -l       # total successful calls
tail -f bot.log | grep "Heartbeat"     # live monitoring
```

A clean, monotonically-increasing counter gives the bounty judges a one-line
proof of the **50+ API calls** required for the submission.

---

## 6. Setup & Run

```bash
git clone https://github.com/johnnyutah084/birdeye-trending-alerts.git
cd birdeye-trending-alerts

python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env       # then fill in BIRDEYE_API_KEY + DISCORD_WEBHOOK_URL
python bot.py
```

### Configuration (`.env`)

| Key                   | Description                                          |
| --------------------- | ---------------------------------------------------- |
| `BIRDEYE_API_KEY`     | Birdeye API key (`X-API-KEY` header).                |
| `DISCORD_WEBHOOK_URL` | Full Discord webhook URL for the target channel.     |

### Tunables (top of `bot.py`)

| Constant           | Default | Meaning                              |
| ------------------ | ------- | ------------------------------------ |
| `POLL_INTERVAL_S`  | `5.0`   | Seconds between polls.               |
| `TOP_N`            | `3`     | Ranks eligible to trigger an alert.  |
| `COOLDOWN_S`       | `3600`  | Per-token alert suppression window.  |
| `MAX_BACKOFF_S`    | `60`    | Cap for exponential backoff.         |

### Run as a daemon

```bash
nohup ./venv/bin/python bot.py > bot.log 2>&1 &
```

---

## 7. File structure

```
birdeye-trending-alerts/
├── bot.py              # Service: BirdeyeClient + NotificationEngine + Orchestrator
├── requirements.txt    # aiohttp, python-dotenv
├── .env.example        # Template for required credentials
├── .gitignore          # Excludes .env, venv/, __pycache__, *.log
└── README.md
```

Secrets (`.env`), the local virtualenv (`venv/`), bytecode caches
(`__pycache__/`), and runtime logs (`*.log`) are all `.gitignore`'d — nothing
sensitive ever leaves the host.

---

## 8. License

MIT.
