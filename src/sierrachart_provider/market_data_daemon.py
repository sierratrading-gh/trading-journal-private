#!/usr/bin/env python3
"""Sierra Chart `.scid` 1-second market-data provider daemon for Trading Journal.

Watches `/api/ingest/stream` (SSE) and `/api/ingest/market-data/requests` for open
session requests, resolves the local `.scid` file (including automatic micro→parent
fallback such as `MNQU26` -> `NQU6.CME.scid`), aggregates 1-second OHLCV bars, and
pushes them to `POST /api/ingest/bars`.

`SCID_SCOPE` modes:
- `all` (default): serves both today's open session (`provisional=True`) and historical
  sessions (`provisional=False`) directly from local `.scid` files.
- `hybrid`: designed to pair seamlessly with `databento-delayed`. Serves today's live
  session AND any recent session still inside Databento's ~8h historical delay with
  `provisional=True` so charts work immediately with zero intraday gap, while letting
  Databento upgrade settled sessions to authoritative `provisional=False` bars (and
  backfill older un-charted contracts).
- `today`: strictly serves `isToday == True` requests (`provisional=True`).
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .client import (
    FetchOutcome,
    JournalIngestClient,
    MarketDataProviderRunner,
    load_env_defaults,
)
from .scid_resolver import ScidResolver
from .scid_source import ScidError, read_scid_window

VALID_SCOPES = ("all", "hybrid", "today")


def parse_iso_utc(iso_str: str) -> datetime:
    cleaned = iso_str.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class SierraChartScidFetcher:
    """Fulfills Trading Journal market-data requests from local `.scid` files."""

    def __init__(self, resolver: ScidResolver, scope: str = "all") -> None:
        if scope not in VALID_SCOPES:
            raise ValueError(f"SCID_SCOPE must be one of {VALID_SCOPES}, got {scope!r}")
        self.resolver = resolver
        self.scope = scope

    @property
    def default_provisional(self) -> bool:
        return self.scope in ("hybrid", "today")

    def fetch(self, req: Dict[str, Any]) -> FetchOutcome:
        is_today = bool(req.get("isToday"))
        if self.scope == "today" and not is_today:
            return FetchOutcome(status="skip", detail="SCID_SCOPE=today skips prior sessions")

        # In hybrid mode, if Core already has settled 1s bars on disk (e.g. user clicked
        # manual Re-fetch on an old session), leave the re-fetch for Databento so provisional
        # bars don't race against authoritative history.
        if (
            self.scope == "hybrid"
            and not is_today
            and req.get("currentResolution") == "1s"
            and req.get("currentProvisional") is False
        ):
            return FetchOutcome(status="skip", detail="settled 1s bars already on disk")

        contract = str(req["contractSymbol"])
        trading_date = str(req["tradingDate"])
        ref_year = int(trading_date[:4]) if len(trading_date) >= 4 and trading_date[:4].isdigit() else 2026

        resolution = self.resolver.resolve(contract, reference_year=ref_year)
        if resolution is None:
            if self.scope in ("hybrid", "today"):
                return FetchOutcome(
                    status="skip",
                    detail=f"no local .scid file for {contract}; deferring to historical provider",
                )
            return FetchOutcome(
                status="failed",
                resolution="1s",
                error=f"No .scid file matching {contract} in {self.resolver.data_dir}",
            )

        win_start = int(parse_iso_utc(req["windowStartUtc"]).timestamp())
        win_end = int(parse_iso_utc(req["windowEndUtc"]).timestamp())

        try:
            bars = read_scid_window(
                resolution.scid_path,
                start_epoch=win_start,
                end_epoch=win_end,
                price_scale=resolution.price_scale,
            )
        except ScidError as exc:
            if self.scope == "hybrid" and not is_today:
                return FetchOutcome(status="skip", detail=f".scid unreadable ({exc}); deferring")
            return FetchOutcome(
                status="failed",
                resolution="1s",
                dataset=resolution.scid_filename,
                error=str(exc)[:400],
            )

        provisional = True if is_today else self.default_provisional
        if not bars:
            if is_today or self.scope in ("hybrid", "today"):
                return FetchOutcome(
                    status="skip",
                    detail=f"0 ticks in {resolution.scid_filename} for {trading_date} window",
                )
            return FetchOutcome(
                status="gap",
                resolution="1s",
                dataset=resolution.scid_filename,
            )

        return FetchOutcome(
            status="ready",
            bars=bars,
            resolution="1s",
            provisional=provisional,
            dataset=resolution.scid_filename,
        )


def main(argv: Optional[List[str]] = None) -> int:
    load_env_defaults(__file__)
    parser = argparse.ArgumentParser(description="Sierra Chart (.scid 1s) market-data provider")
    parser.add_argument("--api-url", default=None, help="Trading Journal URL (default: JOURNAL_API_URL)")
    parser.add_argument("--ingest-key", default=None, help="Ingest secret (default: INGEST_API_KEY)")
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("SIERRACHART_DATA_DIR", ""),
        help="Path to Sierra Chart Data folder containing .scid files",
    )
    parser.add_argument(
        "--scope",
        choices=VALID_SCOPES,
        default=(os.environ.get("SCID_SCOPE") or "all").strip().lower(),
        help="Session scope: all | hybrid | today (default: SCID_SCOPE or 'all')",
    )
    parser.add_argument(
        "--sweep-sec",
        type=float,
        default=float(os.environ.get("PROVIDER_SWEEP_SEC", "120")),
    )
    parser.add_argument("--once", action="store_true", help="Fulfill open requests once and exit")
    args = parser.parse_args(argv)

    data_dir = (args.data_dir or "").strip()
    if not data_dir:
        print(
            "[sierrachart-scid] SIERRACHART_DATA_DIR is not set; exiting.",
            file=sys.stderr,
        )
        return 1

    client = JournalIngestClient(api_url=args.api_url, api_key=args.ingest_key)
    resolver = ScidResolver.from_env(data_dir=data_dir)
    fetcher = SierraChartScidFetcher(resolver=resolver, scope=args.scope)

    scope_label = {
        "all": "SierraChart (.scid 1s)",
        "hybrid": "SierraChart (.scid 1s same-day/intraday)",
        "today": "SierraChart (.scid 1s same-day)",
    }[args.scope]

    runner = MarketDataProviderRunner(
        client=client,
        provider_id="sierrachart-scid",
        name=scope_label,
        resolutions=["1s"],
        same_day=True,
        default_provisional=fetcher.default_provisional,
        fetch_handler=fetcher.fetch,
        sweep_interval_sec=args.sweep_sec,
    )

    if args.once:
        runner.send_heartbeat()
        runner.drain_once()
        return 0

    runner.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
