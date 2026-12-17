#!/usr/bin/env python3
"""Sierra Chart `TradeActivityLogs/*.data` live fills & order-events tailer daemon.

Polls the read-only `TradeActivityLogs` directory (polling rather than `inotify` so
Docker Desktop bind mounts on Windows work reliably across the Hyper-V/WSL2 boundary)
and pushes new executions to `POST /api/ingest/fills` and order-lifecycle events to
`POST /api/ingest/order-events`.

Safety & deduplication guarantees:
1. Simulated logs (`TradeActivityLog_<YYYY-MM-DD>_UTC.<account>.simulated.data`) route
   automatically to `<account> (sim)` so sim practice never contaminates live accounts.
2. Persists processed file byte sizes in `TAILER_STATE_FILE` so unchanged files are not
   re-read across polls or container restarts.
3. Respects Core's `liveIngestPaused` flag (`Settings -> Reconcile`): when Core returns
   `{"paused": true}`, file cursors and in-memory seen sets are NOT advanced, so fills
   occurring while paused still land once resumed.
4. Batches large payloads in 5,000-row chunks well below Core's 20,000-item DTO cap.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from .client import IngestApiError, JournalIngestClient, load_env_defaults
from .scid_resolver import parse_price_scales_env
from .tal_parser import (
    build_order_event_dedup_key,
    parse_order_events,
    parse_trade_activity_log,
)

FILE_RE = re.compile(r"^TradeActivityLog_(\d{4}-\d{2}-\d{2})_UTC\.(.+?)(\.simulated)?\.data$")
BATCH_CHUNK_SIZE = 5_000
MIN_POLL_MS = 250


class SierraChartTailer:
    """Polls `TradeActivityLogs` and streams live fills + order events to Trading Journal."""

    def __init__(
        self,
        client: JournalIngestClient,
        activity_dir: str,
        poll_ms: int = 1500,
        state_file: Optional[str] = None,
        price_scales: Optional[Dict[str, float]] = None,
        heartbeat_interval_sec: float = 30.0,
        now_fn: Optional[Callable[[], datetime]] = None,
        provider_id: str = "sierrachart-tailer",
    ) -> None:
        self.client = client
        self.activity_dir = activity_dir
        self.poll_sec = max(MIN_POLL_MS, int(poll_ms)) / 1000.0
        self.state_file = state_file
        self.price_scales = price_scales or {}
        self.heartbeat_interval_sec = heartbeat_interval_sec
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self.provider_id = provider_id

        self.sizes: Dict[str, int] = {}
        self.seen_fills: Dict[str, Set[str]] = {}
        self.seen_order_events: Dict[str, Set[str]] = {}

        self._stop = threading.Event()
        self._last_heartbeat_mono = 0.0
        self._health_status = "healthy"
        self._health_detail = f"Watching {self.activity_dir}"
        self._total_fills_inserted = 0
        self._total_events_inserted = 0

        self._load_state()

    def log(self, msg: str) -> None:
        print(f"[{self.provider_id}] {msg}", file=sys.stderr, flush=True)

    def _load_state(self) -> None:
        if not self.state_file:
            return
        p = Path(self.state_file)
        if not p.is_file():
            return
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            raw_sizes = data.get("sizes") if isinstance(data, dict) else None
            if isinstance(raw_sizes, dict):
                for k, v in raw_sizes.items():
                    if isinstance(k, str) and isinstance(v, int) and v >= 0:
                        self.sizes[k] = v
        except Exception as exc:
            self.log(f"could not read cursor state {self.state_file}: {exc}")

    def _save_state(self) -> None:
        if not self.state_file:
            return
        p = Path(self.state_file)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(p.suffix + ".tmp")
            tmp.write_text(
                json.dumps({"sizes": self.sizes, "updatedAt": self._now_fn().isoformat()}, indent=2),
                encoding="utf-8",
            )
            os.replace(str(tmp), str(p))
        except OSError as exc:
            self.log(f"could not persist cursor state {self.state_file}: {exc}")

    def send_heartbeat(self, force: bool = False) -> None:
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_heartbeat_mono) < self.heartbeat_interval_sec:
            return
        self._last_heartbeat_mono = now_mono
        try:
            self.client.heartbeat(
                provider_id=self.provider_id,
                kind="trade-activity",
                name="SierraChart Live Fills & Orders",
                resolutions=[],
                same_day=True,
                status=self._health_status,
                status_detail=self._health_detail,
            )
        except Exception as exc:
            self.log(f"heartbeat warning: {exc}")

    def _active_days(self, all_days: bool = False) -> Optional[Set[str]]:
        if all_days:
            return None
        now = self._now_fn().astimezone(timezone.utc)
        yesterday = now - timedelta(days=1)
        return {now.strftime("%Y-%m-%d"), yesterday.strftime("%Y-%m-%d")}

    def poll_once(self, *, all_days: bool = False, fill_mode: str = "live") -> int:
        """Scan eligible `.data` files once and push new fills/order events. Returns fills inserted."""
        days = self._active_days(all_days=all_days)
        try:
            entries = sorted(os.listdir(self.activity_dir))
        except OSError as exc:
            self._health_status = "degraded"
            self._health_detail = f"Cannot read {self.activity_dir}: {exc}"[:200]
            self.log(self._health_detail)
            return 0

        inserted_this_poll = 0
        state_dirty = False
        any_paused = False

        for filename in entries:
            m = FILE_RE.match(filename)
            if not m:
                continue
            day_str, acct_from_name, sim_suffix = m.group(1), m.group(2), m.group(3)
            if days is not None and day_str not in days:
                continue

            try:
                res = self._process_file(
                    filename=filename,
                    forced_account=f"{acct_from_name} (sim)" if sim_suffix else None,
                    fill_mode=fill_mode,
                )
                inserted_this_poll += res["fills_inserted"]
                if res["cursor_advanced"]:
                    state_dirty = True
                if res["paused"]:
                    any_paused = True
                    break
            except IngestApiError as exc:
                self._health_status = "degraded"
                self._health_detail = f"API error ({filename}): {exc}"[:200]
                self.log(f"tailing {filename} failed: {exc}")
            except Exception as exc:
                self._health_status = "degraded"
                self._health_detail = f"Error ({filename}): {exc}"[:200]
                self.log(f"tailing {filename} failed: {exc}")

        if state_dirty:
            self._save_state()

        if any_paused:
            self._health_status = "healthy"
            self._health_detail = "Paused in Settings -> Reconcile (holding file cursors)"
        elif self._health_status != "degraded" or inserted_this_poll > 0:
            self._health_status = "healthy"
            self._health_detail = (
                f"Live ({self._total_fills_inserted} fills, {self._total_events_inserted} order events synced)"
                if (self._total_fills_inserted or self._total_events_inserted)
                else "Watching TradeActivityLogs (up to date)"
            )

        return inserted_this_poll

    def _process_file(
        self,
        filename: str,
        forced_account: Optional[str],
        fill_mode: str,
    ) -> Dict[str, Any]:
        source_key = f"sierrachart:{filename}"
        full_path = os.path.join(self.activity_dir, filename)
        st = os.stat(full_path)
        size = st.st_size
        prev_size = self.sizes.get(source_key, 0)

        # If the file shrunk (truncated/rewritten), reset seen caches for this file.
        if size < prev_size:
            self.seen_fills.pop(source_key, None)
            self.seen_order_events.pop(source_key, None)
            prev_size = 0

        if size <= prev_size:
            return {"fills_inserted": 0, "cursor_advanced": False, "paused": False}

        with open(full_path, "rb") as f:
            buf = f.read(size)

        fills = parse_trade_activity_log(
            buf,
            forced_account=forced_account,
            price_scales=self.price_scales,
        )
        seen_f = self.seen_fills.setdefault(source_key, set())
        fresh_fills = [
            f for f in fills if f"{f.get('orderId', '')} {f.get('fillId', '')}" not in seen_f
        ]

        fills_inserted = 0
        for start in range(0, len(fresh_fills), BATCH_CHUNK_SIZE):
            chunk = fresh_fills[start : start + BATCH_CHUNK_SIZE]
            resp = self.client.push_fills(source="sierrachart", fills=chunk, mode=fill_mode)
            if resp.get("paused") is True:
                self.log(f"{filename}: live ingestion paused in Settings — holding cursor.")
                return {"fills_inserted": fills_inserted, "cursor_advanced": False, "paused": True}

            for f in chunk:
                seen_f.add(f"{f.get('orderId', '')} {f.get('fillId', '')}")

            ins = int(resp.get("inserted", 0))
            dups = int(resp.get("duplicatesSkipped", 0))
            skipped = int(resp.get("skipped", 0))
            stale = int(resp.get("staleSkipped", 0))
            accts = int(resp.get("accountsAffected", 0))
            fills_inserted += ins
            self._total_fills_inserted += ins
            if ins > 0 or skipped > 0 or stale > 0:
                self.log(
                    f"{filename}: +{ins} fills ({dups} dup, {skipped} skipped, {stale} stale) "
                    f"across {accts} account(s)."
                )

        order_events = parse_order_events(
            buf,
            forced_account=forced_account,
            price_scales=self.price_scales,
        )
        seen_ev = self.seen_order_events.setdefault(source_key, set())
        fresh_events: List[tuple[str, Dict[str, Any]]] = []
        for ev in order_events:
            dkey = build_order_event_dedup_key(ev)
            if dkey not in seen_ev:
                fresh_events.append((dkey, ev))

        for start in range(0, len(fresh_events), BATCH_CHUNK_SIZE):
            pair_chunk = fresh_events[start : start + BATCH_CHUNK_SIZE]
            ev_chunk = [pair[1] for pair in pair_chunk]
            resp = self.client.push_order_events(source="sierrachart", events=ev_chunk)
            if resp.get("paused") is True:
                self.log(f"{filename}: order-event ingestion paused in Settings — holding cursor.")
                return {"fills_inserted": fills_inserted, "cursor_advanced": False, "paused": True}

            for dkey, _ in pair_chunk:
                seen_ev.add(dkey)

            ins_ev = int(resp.get("inserted", 0))
            dups_ev = int(resp.get("duplicatesSkipped", 0))
            self._total_events_inserted += ins_ev
            if ins_ev > 0:
                self.log(f"{filename}: +{ins_ev} order events ({dups_ev} dup).")

        self.sizes[source_key] = size
        return {"fills_inserted": fills_inserted, "cursor_advanced": True, "paused": False}

    def run_forever(self) -> None:
        def _handle_sig(_signum: int, _frame: Any) -> None:
            self.log("shutting down...")
            self._stop.set()

        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)

        self.log(
            f"watching {self.activity_dir} every {int(self.poll_sec * 1000)}ms -> {self.client.base_url}"
        )
        self.send_heartbeat(force=True)

        while not self._stop.is_set():
            inserted = self.poll_once()
            self.send_heartbeat(force=inserted > 0)
            self._stop.wait(self.poll_sec)


def main(argv: Optional[List[str]] = None) -> int:
    load_env_defaults(__file__)
    parser = argparse.ArgumentParser(
        description="Sierra Chart TradeActivityLogs live fills & order-events tailer"
    )
    parser.add_argument("--api-url", default=None, help="Trading Journal URL (default: JOURNAL_API_URL)")
    parser.add_argument("--ingest-key", default=None, help="Ingest secret (default: INGEST_API_KEY)")
    parser.add_argument(
        "--activity-dir",
        default=os.environ.get("SIERRACHART_TRADE_ACTIVITY_DIR", ""),
        help="Path to Sierra Chart TradeActivityLogs folder",
    )
    parser.add_argument(
        "--poll-ms",
        type=int,
        default=int(os.environ.get("LIVE_INGEST_POLL_MS", "1500")),
        help="Polling interval in milliseconds (default: 1500, min: 250)",
    )
    parser.add_argument(
        "--state-file",
        default=os.environ.get("TAILER_STATE_FILE", ""),
        help="Optional JSON file path to persist processed byte cursors",
    )
    parser.add_argument("--once", action="store_true", help="Poll once and exit")
    parser.add_argument(
        "--backfill-all",
        action="store_true",
        help="Scan all historical TradeActivityLog_*.data files once using mode='backfill' and exit",
    )
    args = parser.parse_args(argv)

    activity_dir = (args.activity_dir or "").strip()
    if not activity_dir:
        print(
            "[sierrachart-tailer] SIERRACHART_TRADE_ACTIVITY_DIR is not set; exiting.",
            file=sys.stderr,
        )
        return 1

    client = JournalIngestClient(api_url=args.api_url, api_key=args.ingest_key)
    tailer = SierraChartTailer(
        client=client,
        activity_dir=activity_dir,
        poll_ms=args.poll_ms,
        state_file=(args.state_file or "").strip() or None,
        price_scales=parse_price_scales_env(os.environ.get("SCID_PRICE_SCALES")),
    )

    if args.backfill_all:
        tailer.send_heartbeat(force=True)
        tailer.poll_once(all_days=True, fill_mode="backfill")
        tailer.send_heartbeat(force=True)
        return 0

    if args.once:
        tailer.send_heartbeat(force=True)
        tailer.poll_once()
        tailer.send_heartbeat(force=True)
        return 0

    tailer.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
