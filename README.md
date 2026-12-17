# Trading Journal — Sierra Chart Provider (`trading-journal-private`)

Standalone external **market-data** (`.scid` 1-second OHLCV) and **live trade-activity** (`TradeActivityLogs/*.data` fills & order-lifecycle events) providers for [Trading Journal](../trading-journal).

Both services mount Sierra Chart's host folders strictly **read-only (`:ro`)** and push normalized data over Trading Journal's authenticated `/api/ingest/*` gateway (`x-api-key` / `INGEST_API_KEY`).

---

## Architecture

| Service | Provider ID | Kind | Role |
| --- | --- | --- | --- |
| `sierrachart-market-data` | `sierrachart-scid` | `market-data` | Listens on `GET /api/ingest/stream` (SSE), resolves canonical CME contracts (including automatic `MNQ -> NQ`, `MES -> ES`, `M2K -> RTY`, `MYM -> YM` micro-to-parent fallback), binary-searches `.scid` files, and pushes 1-second OHLCV bars to `POST /api/ingest/bars`. |
| `sierrachart-trade-activity` | `sierrachart-tailer` | `trade-activity` | Polls `TradeActivityLogs/TradeActivityLog_<YYYY-MM-DD>_UTC.<account>[.simulated].data`, recovers per-fill quantities via cumulative order deltas, and streams live executions + order-lifecycle events to `POST /api/ingest/fills` and `POST /api/ingest/order-events`. |

### Security & Networking
- **Loopback-only host exposure:** Core binds `127.0.0.1:3001` on the Windows host.
- **Internal Docker bridge (`trading-journal-net`):** In Docker, these containers join Core's `trading-journal-net` network and talk directly to `http://app:3001` without crossing the host firewall or LAN.
- **256-bit `INGEST_API_KEY`:** `scripts/setup.mjs` generates or reuses a 64-hex-char shared secret across both `../trading-journal/.env` and `./.env`.

---

## Upgrading an Existing Windows Trading Journal Setup (Zero Data Loss)

Assuming `trading-journal` and `trading-journal-private` sit side-by-side (e.g. `C:\dev\trading\trading-journal` and `C:\dev\trading\trading-journal-private`):

### 1. Pull Core & Clone Private Repo
```powershell
cd C:\dev\trading\trading-journal
git pull

cd C:\dev\trading
git clone <your-private-repo-url> trading-journal-private
cd C:\dev\trading\trading-journal-private
```

### 2. Run the Automated Migration Wizard
Run this **before** restarting Core (if your old `db` container is still running, the script will also automatically rescue any pinned `.scid` contract maps and data-symbol mappings before Core's Prisma migration drops the legacy tables):

```powershell
node scripts/setup.mjs --migrate
```
*(Or run `node scripts/setup.mjs` interactively to review/edit folder paths and mode.)*

What `setup.mjs --migrate` does automatically:
1. Backs up `..\trading-journal\.env` to `..\trading-journal\.env.bak`.
2. Preserves **all** your existing Core settings (`DATABENTO_API_KEY`, `OPENROUTER_API_KEY` / `ANTHROPIC_API_KEY`, Whisper settings, etc.).
3. Removes the obsolete `COMPOSE_FILE=docker-compose.yml;docker-compose.sierrachart.yml` line from `..\trading-journal\.env`.
4. Imports your `SIERRACHART_HOST_DATA_DIR` and `SIERRACHART_HOST_TRADE_ACTIVITY_DIR` into `trading-journal-private\.env`.
5. Generates and syncs a 256-bit `INGEST_API_KEY` across both `.env` files.
6. Sets `SCID_SCOPE="hybrid"` + `COMPOSE_PROFILES="md-databento-delayed"` if you have a `DATABENTO_API_KEY` (or `SCID_SCOPE="all"` if you run Sierra Chart without Databento).

### 3. Rebuild & Start Core, Then Start Sierra Chart Providers
```powershell
# 1) Upgrade Core (runs non-destructive Prisma migration; all trades, notes, tags, fills, order events & Parquet files are preserved)
cd C:\dev\trading\trading-journal
docker compose up -d --build --remove-orphans

# 2) Start Sierra Chart market-data + live fills/orders providers
cd C:\dev\trading\trading-journal-private
docker compose up -d --build
```

### 4. Verify in the UI
Open `http://localhost:3001` -> **Settings -> Data**:
- Under **Connected Providers**, you will see:
  - **SierraChart (.scid 1s ...)** — `healthy`
  - **SierraChart Live Fills & Orders** — `healthy`
  - *(Plus **Databento Historical 1s** if `DATABENTO_API_KEY` is configured)*

---

## One-Command Startup Helper (Windows PowerShell)

[`scripts/tj.ps1`](scripts/tj.ps1) starts, stops, restarts, or checks both `trading-journal` (Core) and `trading-journal-private` (Sierra Chart providers) in one command.

### Local Setup (`tj` command from anywhere)

1. Copy the script to your Windows user home folder (default assumes repos live under `~\dev\trading-journal` and `~\dev\trading-journal-private`; edit `$CoreDir` / `$PrivateDir` inside `~\tj.ps1` if yours are elsewhere):
   ```powershell
   Copy-Item .\scripts\tj.ps1 $HOME\tj.ps1
   ```
2. Add a `tj` function to your PowerShell profile (`$PROFILE`) and reload it:
   ```powershell
   New-Item -ItemType Directory -Force -Path (Split-Path $PROFILE) | Out-Null
   Add-Content -Path $PROFILE -Value "`nfunction tj { & '$HOME\tj.ps1' @args }"
   . $PROFILE
   ```
   *(Windows PowerShell 5.1 and PowerShell 7 use separate `$PROFILE` files — run step 2 in whichever terminal you use.)*

### Usage

```powershell
tj              # Start both stacks (docker compose up -d)
tj -Build       # Rebuild images & start both (use after git pull or code changes)
tj down         # Stop both stacks
tj restart      # Restart both stacks
tj status       # Show `docker compose ps` for both stacks
```

*(You can also run `.\scripts\tj.ps1` directly from this repo without copying it to `$HOME`.)*

---

## Running Natively on Windows (Without Docker for Providers)

If you ever prefer running the Python daemons directly on Windows against a local or Dockerized Core (`http://127.0.0.1:3001`):

```powershell
pip install -e ".[fast]"
python -m sierrachart_provider.market_data_daemon
python -m sierrachart_provider.tal_tailer_daemon
```

## Running Unit Tests

```bash
python3 -m unittest discover -s tests -v
```
