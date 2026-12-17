"""Unit tests for `tal_parser.py` validated against the real `TradeActivityLog_sample.data` fixture."""

from __future__ import annotations

import re
import struct
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from sierrachart_provider.tal_parser import (  # noqa: E402
    SC_EPOCH_MS,
    TAG_ACCOUNT,
    TAG_ACTION,
    TAG_FILLED_QTY_CUM,
    TAG_FILL_EXEC_ID,
    TAG_FILL_PRICE,
    TAG_RECORD_END,
    TAG_RECORD_START,
    TAG_SERVICE_ORDER_ID,
    TAG_SIDE,
    TAG_SYMBOL,
    TAG_TIME,
    build_fill_dedup_key,
    build_order_event_dedup_key,
    parse_order_events,
    parse_trade_activity_log,
)

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "TradeActivityLog_sample.data"


def tlv(tag: int, value: bytes = b"") -> bytes:
    return struct.pack("<II", tag, len(value)) + value


def f64(val: float) -> bytes:
    return struct.pack("<d", val)


def sc_time(iso_str: str) -> bytes:
    cleaned = iso_str[:-1] + "+00:00" if iso_str.endswith("Z") else iso_str
    ms = int(datetime.fromisoformat(cleaned).astimezone(timezone.utc).timestamp() * 1000)
    micros = (ms - SC_EPOCH_MS) * 1000
    return struct.pack("<q", micros)


def synthetic_fill_record(
    *,
    order_id: str,
    fill_id: str,
    cum_qty: float,
    iso: str,
    side: int = 1,
    price: float = 500000.0,
    symbol: str = "MESU6.CME",
    account: str = "ACCT-1",
    action: str = "Rithmic Direct - DTC (Filled)",
) -> bytes:
    return b"".join(
        [
            tlv(TAG_RECORD_START),
            tlv(TAG_TIME, sc_time(iso)),
            tlv(TAG_SYMBOL, symbol.encode("latin1")),
            tlv(TAG_ACTION, action.encode("latin1")),
            tlv(TAG_SERVICE_ORDER_ID, order_id.encode("latin1")),
            tlv(TAG_SIDE, bytes([side])),
            tlv(TAG_FILL_PRICE, f64(price)),
            tlv(TAG_FILLED_QTY_CUM, f64(cum_qty)),
            tlv(TAG_ACCOUNT, account.encode("latin1")),
            tlv(TAG_FILL_EXEC_ID, fill_id.encode("latin1")),
            tlv(TAG_RECORD_END),
        ]
    )


class TestParseTradeActivityLog(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = FIXTURE_PATH.read_bytes()
        cls.fills = parse_trade_activity_log(cls.raw)

    def test_extracts_63_fills_totalling_70_contracts(self) -> None:
        self.assertEqual(len(self.fills), 63)
        self.assertEqual(sum(f["qty"] for f in self.fills), 70)

    def test_well_formed_normalized_fills(self) -> None:
        iso_re = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
        for f in self.fills:
            self.assertEqual(f["source"], "sierrachart")
            self.assertEqual(f["accountIdentifier"], "DEMO-ACCT-0000-00")
            self.assertIn(f["side"], ("buy", "sell"))
            self.assertIsInstance(f["qty"], int)
            self.assertGreater(f["qty"], 0)
            self.assertGreater(f["price"], 0.0)
            self.assertLess(f["price"], 100_000.0)
            self.assertRegex(f["execTimeUtc"], iso_re)
            self.assertTrue(f.get("orderId"))
            self.assertTrue(f.get("fillId"))

    def test_fill_dedup_keys_match_csv_importer(self) -> None:
        keys = [build_fill_dedup_key(f) for f in self.fills]
        self.assertEqual(len(set(keys)), 63)
        for k in keys:
            self.assertRegex(k, r"^oid:\d+:\d+$")

    def test_nets_every_account_contract_exactly_flat(self) -> None:
        net: dict[str, int] = {}
        for f in self.fills:
            key = f"{f['accountIdentifier']}|{f['contractSymbol']}"
            net[key] = net.get(key, 0) + (f["qty"] if f["side"] == "buy" else -f["qty"])
        self.assertEqual(
            sorted(net.keys()),
            ["DEMO-ACCT-0000-00|MESU6.CME", "DEMO-ACCT-0000-00|MNQU6.CME"],
        )
        self.assertTrue(all(v == 0 for v in net.values()))

    def test_recovers_partial_fill_quantities_via_cumulative_deltas(self) -> None:
        order = sorted(
            [f for f in self.fills if f.get("orderId") == "2802089261"],
            key=lambda f: f.get("fillId", ""),
        )
        self.assertEqual([f["fillId"] for f in order], ["1923850", "1923851", "1923852", "1923853"])
        self.assertEqual([f["qty"] for f in order], [1, 1, 2, 1])
        self.assertTrue(all(f["side"] == "sell" and f["contractSymbol"] == "MNQU6.CME" for f in order))

    def test_descales_cme_index_futures_x100(self) -> None:
        first = next((f for f in self.fills if f.get("fillId") == "1921080"), None)
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(first["contractSymbol"], "MESU6.CME")
        self.assertEqual(first["side"], "sell")
        self.assertEqual(first["qty"], 1)
        self.assertAlmostEqual(first["price"], 7367.5, places=6)
        self.assertEqual(first["orderId"], "2802068975")

    def test_tolerates_mid_record_truncation_and_empty_buffers(self) -> None:
        cut = len(self.raw) // 2 + 7
        partial = parse_trade_activity_log(self.raw[:cut])
        self.assertGreater(len(partial), 0)
        self.assertLessEqual(len(partial), 63)
        self.assertEqual(parse_trade_activity_log(b""), [])
        self.assertEqual(parse_trade_activity_log(b"\x01\x02\x03"), [])
        self.assertEqual(parse_trade_activity_log(self.raw), self.fills)

    def test_ignores_rithmic_duplicate_filled_rereport_and_supports_sim_fills(self) -> None:
        buf = b"".join(
            [
                synthetic_fill_record(
                    order_id="777",
                    fill_id="20",
                    cum_qty=2,
                    iso="2026-09-24T14:00:00.000Z",
                ),
                synthetic_fill_record(
                    order_id="777",
                    fill_id="21",
                    cum_qty=5,
                    iso="2026-09-24T14:00:00.100Z",
                ),
                # Broker re-reports already-filled order under lower exec id with unchanged cum_qty=5
                synthetic_fill_record(
                    order_id="777",
                    fill_id="10",
                    cum_qty=5,
                    iso="2026-09-24T14:00:10.000Z",
                ),
                # Trade Simulation Mode fill line
                synthetic_fill_record(
                    order_id="888",
                    fill_id="30",
                    cum_qty=1,
                    iso="2026-09-24T14:01:00.000Z",
                    action="Trade simulation fill. Bid: 5000.00 Ask: 5000.25 Last: 5000.00",
                ),
            ]
        )
        parsed = parse_trade_activity_log(buf, forced_account="ACCT-1 (sim)")
        self.assertEqual([(f["fillId"], f["qty"]) for f in parsed], [("20", 2), ("21", 3), ("30", 1)])
        self.assertTrue(all(f["accountIdentifier"] == "ACCT-1 (sim)" for f in parsed))


class TestParseOrderEvents(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = FIXTURE_PATH.read_bytes()
        cls.events = parse_order_events(cls.raw)

    def test_extracts_502_order_events_with_exact_status_counts(self) -> None:
        self.assertEqual(len(self.events), 502)
        by_status: dict[str, int] = {}
        for ev in self.events:
            by_status[ev["status"]] = by_status.get(ev["status"], 0) + 1
        self.assertEqual(
            by_status,
            {
                "accepted": 152,
                "canceled": 19,
                "filled": 114,
                "modified": 27,
                "other": 74,
                "partial_fill": 12,
                "replaced": 28,
                "submitted": 76,
            },
        )

    def test_stop_order_descaling_notes_and_pre_ack_ids(self) -> None:
        stop = [e for e in self.events if e.get("serviceOrderId") == "2802130976"]
        self.assertEqual(len(stop), 5)
        for e in stop:
            self.assertEqual(e["orderType"], "Stop")
            self.assertEqual(e["contractSymbol"], "MNQU6.CME")
            self.assertEqual(e["side"], "sell")
            self.assertAlmostEqual(e["price"], 29549.5, places=6)

        noted = [e for e in self.events if e.get("note") == "APEX-7.twconfig"]
        self.assertEqual(len(noted), 410)

        submitted = [e for e in self.events if e["status"] == "submitted"]
        self.assertEqual(len(submitted), 76)
        self.assertTrue(
            all(e.get("internalOrderId") and not e.get("serviceOrderId") for e in submitted)
        )

    def test_sha1_dedup_keys_and_raw_tags_and_sim_routing(self) -> None:
        keys = [build_order_event_dedup_key(e) for e in self.events]
        self.assertEqual(len(set(keys)), 502)
        self.assertEqual([build_order_event_dedup_key(e) for e in parse_order_events(self.raw)], keys)
        for k in keys:
            self.assertRegex(k, r"^oev:\d+:[0-9a-f]{40}$")

        self.assertTrue(any(e.get("rawTags") for e in self.events))
        for e in self.events:
            for v in (e.get("rawTags") or {}).values():
                self.assertRegex(v, r"^[0-9a-f]*$")

        sim = parse_order_events(self.raw, forced_account="DEMO-ACCT-0000-00 (sim)")
        self.assertEqual(len(sim), 502)
        self.assertTrue(all(e["accountIdentifier"] == "DEMO-ACCT-0000-00 (sim)" for e in sim))


if __name__ == "__main__":
    unittest.main()
