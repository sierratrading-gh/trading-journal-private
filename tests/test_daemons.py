"""Integration tests for `market_data_daemon.py` and `tal_tailer_daemon.py` wire behavior."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from sierrachart_provider.client import (  # noqa: E402
    JournalIngestClient,
    MarketDataProviderRunner,
)
from sierrachart_provider.market_data_daemon import SierraChartScidFetcher  # noqa: E402
from sierrachart_provider.scid_resolver import ScidResolver  # noqa: E402
from sierrachart_provider.tal_tailer_daemon import SierraChartTailer  # noqa: E402

from tests.test_scid import WIN_END, WIN_START, make_rec, write_scid  # noqa: E402
from tests.test_tal_parser import synthetic_fill_record  # noqa: E402


class FakeHttpResponse(io.BytesIO):
    def __init__(self, payload: Any, status: int = 200) -> None:
        raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
        super().__init__(raw)
        self.status = status

    def __enter__(self) -> "FakeHttpResponse":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


class TestScidDaemonAndTailer(unittest.TestCase):
    def test_hybrid_scid_fetcher_pushes_micro_via_parent_and_skips_settled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Only parent NQU6.CME.scid exists; request asks for MNQU26!
            s = WIN_START + 120
            write_scid(
                tdir / "NQU6.CME.scid",
                make_rec(s * 1_000_000, 2_000_000.0, tvol=12),  # 20000.00 * 100
            )

            calls: List[Dict[str, Any]] = []

            def fake_urlopen(req: urllib.request.Request, timeout: float = 30.0) -> FakeHttpResponse:
                headers = {k.lower(): v for k, v in req.header_items()}
                self.assertEqual(headers.get("x-api-key"), "secret_key_1234567890")
                body = json.loads(req.data.decode("utf-8")) if req.data else None
                calls.append({"method": req.get_method(), "url": req.full_url, "body": body})

                if "/api/ingest/market-data/requests" in req.full_url:
                    return FakeHttpResponse(
                        [
                            {
                                "id": "req-1",
                                "contractSymbol": "MNQU26",
                                "symbolRoot": "MNQ",
                                "tradingDate": "2026-03-16",
                                "windowStartUtc": "2026-03-15T21:55:00.000Z",
                                "windowEndUtc": "2026-03-16T21:05:00.000Z",
                                "isToday": True,
                                "reason": "missing",
                                "currentResolution": None,
                                "currentProvisional": True,
                            },
                            # Already settled 1s bars on disk -> hybrid mode must skip!
                            {
                                "id": "req-2",
                                "contractSymbol": "MNQU26",
                                "symbolRoot": "MNQ",
                                "tradingDate": "2026-03-13",
                                "windowStartUtc": "2026-03-12T21:55:00.000Z",
                                "windowEndUtc": "2026-03-13T21:05:00.000Z",
                                "isToday": False,
                                "reason": "missing",
                                "currentResolution": "1s",
                                "currentProvisional": False,
                            },
                        ]
                    )
                if req.full_url.endswith("/api/ingest/bars"):
                    return FakeHttpResponse({"accepted": True, "rowCount": len(body["bars"])})
                return FakeHttpResponse({"ok": True})

            client = JournalIngestClient(
                api_url="http://app:3001",
                api_key="secret_key_1234567890",
            )
            fetcher = SierraChartScidFetcher(resolver=ScidResolver(str(tdir)), scope="hybrid")
            runner = MarketDataProviderRunner(
                client=client,
                provider_id="sierrachart-scid",
                name="SierraChart (.scid 1s)",
                resolutions=["1s"],
                same_day=True,
                default_provisional=fetcher.default_provisional,
                fetch_handler=fetcher.fetch,
            )

            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                runner.send_heartbeat()
                fulfilled = runner.drain_once()

            self.assertEqual(fulfilled, 1)
            bar_posts = [c["body"] for c in calls if c["url"].endswith("/api/ingest/bars")]
            self.assertEqual(len(bar_posts), 1)
            self.assertEqual(bar_posts[0]["contractSymbol"], "MNQU26")
            self.assertEqual(bar_posts[0]["dataset"], "NQU6.CME.scid")
            self.assertTrue(bar_posts[0]["provisional"])
            self.assertEqual(bar_posts[0]["bars"][0]["close"], 20000.0)
            self.assertEqual(bar_posts[0]["bars"][0]["volume"], 12)

    def test_tailer_incremental_append_sim_routing_and_pause_backpressure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            state_file = tdir / "cursors.json"
            sim_log = tdir / "TradeActivityLog_2026-09-24_UTC.APEX-1.simulated.data"

            rec1 = synthetic_fill_record(
                order_id="100",
                fill_id="1",
                cum_qty=1,
                iso="2026-09-24T14:00:00.000Z",
            )
            sim_log.write_bytes(rec1)

            paused = True
            pushed_fills: List[Dict[str, Any]] = []

            def fake_urlopen(req: urllib.request.Request, timeout: float = 30.0) -> FakeHttpResponse:
                body = json.loads(req.data.decode("utf-8")) if req.data else {}
                if req.full_url.endswith("/api/ingest/fills"):
                    if paused:
                        return FakeHttpResponse(
                            {
                                "received": len(body["fills"]),
                                "inserted": 0,
                                "duplicatesSkipped": 0,
                                "skipped": 0,
                                "staleSkipped": 0,
                                "unknownRoots": [],
                                "accountsAffected": 0,
                                "paused": True,
                            }
                        )
                    pushed_fills.extend(body["fills"])
                    return FakeHttpResponse(
                        {
                            "received": len(body["fills"]),
                            "inserted": len(body["fills"]),
                            "duplicatesSkipped": 0,
                            "skipped": 0,
                            "staleSkipped": 0,
                            "unknownRoots": [],
                            "accountsAffected": 1,
                        }
                    )
                return FakeHttpResponse({"received": 0, "inserted": 0, "duplicatesSkipped": 0})

            client = JournalIngestClient(
                api_url="http://app:3001",
                api_key="secret_key_1234567890",
            )
            tailer = SierraChartTailer(
                client=client,
                activity_dir=str(tdir),
                state_file=str(state_file),
                now_fn=lambda: datetime(2026, 9, 24, 15, 0, 0, tzinfo=timezone.utc),
            )

            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                # 1. While paused, cursor must NOT advance and state file must NOT lock out rec1
                ins = tailer.poll_once()
                self.assertEqual(ins, 0)
                self.assertEqual(len(pushed_fills), 0)
                self.assertEqual(tailer.sizes, {})

                # 2. Once unpaused, rec1 lands under "APEX-1 (sim)" and cursor advances
                paused = False
                ins = tailer.poll_once()
                self.assertEqual(ins, 1)
                self.assertEqual(len(pushed_fills), 1)
                self.assertEqual(pushed_fills[0]["accountIdentifier"], "APEX-1 (sim)")
                self.assertTrue(state_file.is_file())

                # 3. Unchanged file size -> 0 network fill pushes
                ins = tailer.poll_once()
                self.assertEqual(ins, 0)
                self.assertEqual(len(pushed_fills), 1)

                # 4. Append second partial fill on same order (cum_qty 1 -> 3 => delta qty = 2)
                rec2 = synthetic_fill_record(
                    order_id="100",
                    fill_id="2",
                    cum_qty=3,
                    iso="2026-09-24T14:00:05.000Z",
                )
                sim_log.write_bytes(rec1 + rec2)
                ins = tailer.poll_once()
                self.assertEqual(ins, 1)
                self.assertEqual(len(pushed_fills), 2)
                self.assertEqual(pushed_fills[1]["fillId"], "2")
                self.assertEqual(pushed_fills[1]["qty"], 2)


if __name__ == "__main__":
    unittest.main()
