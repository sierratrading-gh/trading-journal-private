"""Unit tests for the Sierra Chart `.scid` binary reader, symbology, and contract resolver."""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from sierrachart_provider.scid_resolver import (  # noqa: E402
    ScidResolver,
    parse_contract_pins_env,
    parse_data_symbol_map_env,
    parse_price_scales_env,
)
from sierrachart_provider.scid_source import (  # noqa: E402
    HEADER_SIZE,
    RECORD_SIZE,
    SCID_EPOCH_OFFSET_US,
    ScidError,
    read_scid_window,
)
from sierrachart_provider.symbology import (  # noqa: E402
    canonical_contract,
    decode_futures_contract,
    default_scid_price_scale,
    scid_stem_candidates,
    with_root,
)

SENTINEL_OPEN = -1.9990009513251226e37
WIN_START = 1_773_611_700  # 2026-03-15T21:55:00Z
WIN_END = 1_773_695_100    # 2026-03-16T21:05:00Z


def make_header() -> bytes:
    return struct.pack("<4sIIHHI", b"SCID", HEADER_SIZE, RECORD_SIZE, 1, 0, 0) + b"\x00" * 36


def make_rec(
    unix_us: int,
    close: float,
    *,
    open_: float = 0.0,
    high: float | None = None,
    low: float | None = None,
    tvol: int = 1,
) -> bytes:
    dt = unix_us + SCID_EPOCH_OFFSET_US
    h = close + 25.0 if high is None else high
    lo = close - 25.0 if low is None else low
    return struct.pack("<q4f4I", dt, open_, h, lo, close, 1, tvol, 0, 0)


def write_scid(path: Path, records: bytes) -> str:
    path.write_bytes(make_header() + records)
    return str(path)


class TestScidReader(unittest.TestCase):
    def _read_both_modes(self, scid_path: str, price_scale: float = 100.0):
        bars_default = read_scid_window(scid_path, WIN_START, WIN_END, price_scale=price_scale)
        bars_py = read_scid_window(
            scid_path,
            WIN_START,
            WIN_END,
            price_scale=price_scale,
            force_pure_python=True,
        )
        self.assertEqual(bars_default, bars_py)
        return bars_default

    def test_aggregates_ticks_to_1s_with_scale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = WIN_START + 3600
            recs = (
                make_rec(s * 1_000_000 + 0, 500000.0, tvol=10)
                + make_rec(s * 1_000_000 + 500_000, 500100.0, tvol=20)
                + make_rec((s + 1) * 1_000_000 + 100_000, 500250.0, tvol=5)
            )
            bars = self._read_both_modes(write_scid(Path(tmp) / "X.scid", recs), price_scale=100.0)
            self.assertEqual([b["ts"] for b in bars], [s, s + 1])
            self.assertEqual(
                (bars[0]["open"], bars[0]["high"], bars[0]["low"], bars[0]["close"], bars[0]["volume"]),
                (5000.0, 5001.0, 5000.0, 5001.0, 30),
            )
            self.assertEqual(
                (bars[1]["open"], bars[1]["high"], bars[1]["low"], bars[1]["close"], bars[1]["volume"]),
                (5002.5, 5002.5, 5002.5, 5002.5, 5),
            )

    def test_high_low_come_from_trade_price_not_bid_ask(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = WIN_START + 100
            recs = make_rec(s * 1_000_000, 500000.0, high=999999.0, low=1.0, tvol=3)
            bars = self._read_both_modes(write_scid(Path(tmp) / "X.scid", recs), price_scale=100.0)
            self.assertEqual(len(bars), 1)
            self.assertEqual(
                (bars[0]["open"], bars[0]["high"], bars[0]["low"], bars[0]["close"]),
                (5000.0, 5000.0, 5000.0, 5000.0),
            )

    def test_sentinel_open_records_use_close_price_and_volume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = WIN_START + 200
            recs = (
                make_rec(s * 1_000_000 + 0, 500000.0, tvol=2)
                + make_rec(s * 1_000_000 + 1, 500050.0, open_=SENTINEL_OPEN, tvol=4)
            )
            bars = self._read_both_modes(write_scid(Path(tmp) / "X.scid", recs), price_scale=100.0)
            self.assertEqual(bars[0]["open"], 5000.0)
            self.assertEqual(bars[0]["close"], 5000.5)
            self.assertEqual(bars[0]["high"], 5000.5)
            self.assertEqual(bars[0]["low"], 5000.0)
            self.assertEqual(bars[0]["volume"], 6)

    def test_out_of_order_within_second_resolves_by_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = WIN_START + 300
            recs = (
                make_rec(s * 1_000_000 + 800_000, 503000.0, tvol=1)
                + make_rec(s * 1_000_000 + 200_000, 502000.0, tvol=1)
            )
            bars = self._read_both_modes(write_scid(Path(tmp) / "X.scid", recs), price_scale=100.0)
            self.assertEqual(bars[0]["open"], 5020.0)
            self.assertEqual(bars[0]["close"], 5030.0)
            self.assertEqual(bars[0]["high"], 5030.0)
            self.assertEqual(bars[0]["low"], 5020.0)

    def test_records_outside_window_are_clipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inside = WIN_START + 500
            recs = (
                make_rec((WIN_START - 600) * 1_000_000, 400000.0)
                + make_rec(inside * 1_000_000, 500000.0, tvol=7)
                + make_rec((WIN_END + 600) * 1_000_000, 600000.0)
            )
            bars = self._read_both_modes(write_scid(Path(tmp) / "X.scid", recs), price_scale=100.0)
            self.assertEqual([b["ts"] for b in bars], [inside])
            self.assertEqual(bars[0]["volume"], 7)

    def test_no_scaling_when_scale_is_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = WIN_START + 10
            bars = self._read_both_modes(
                write_scid(Path(tmp) / "X.scid", make_rec(s * 1_000_000, 5000.25)),
                price_scale=1.0,
            )
            self.assertEqual(bars[0]["close"], 5000.25)

    def test_header_only_placeholder_is_empty_not_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "stub.scid"
            p.write_bytes(make_header())
            self.assertEqual(self._read_both_modes(str(p)), [])

    def test_torn_trailing_record_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            s = WIN_START + 20
            body = make_rec(s * 1_000_000, 500000.0, tvol=9) + b"\x01\x02\x03"
            bars = self._read_both_modes(write_scid(Path(tmp) / "X.scid", body))
            self.assertEqual(len(bars), 1)
            self.assertEqual(bars[0]["ts"], s)
            self.assertEqual(bars[0]["volume"], 9)

    def test_empty_window_returns_empty_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            recs = make_rec((WIN_START - 100_000) * 1_000_000, 500000.0)
            self.assertEqual(self._read_both_modes(write_scid(Path(tmp) / "X.scid", recs)), [])

    def test_bad_magic_and_missing_file_raise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.scid"
            bad.write_bytes(b"XXXX" + b"\x00" * 52 + make_rec(WIN_START * 1_000_000, 500000.0))
            with self.assertRaises(ScidError):
                read_scid_window(str(bad), WIN_START, WIN_END)
            with self.assertRaises(ScidError):
                read_scid_window(str(Path(tmp) / "nope.scid"), WIN_START, WIN_END)
            with self.assertRaises(ScidError):
                read_scid_window(str(bad), WIN_START, WIN_END, price_scale=0.0)


class TestSymbologyAndResolver(unittest.TestCase):
    def test_symbology_decoding_and_stems(self) -> None:
        dec = decode_futures_contract("MNQU6.CME", reference_year=2026)
        self.assertIsNotNone(dec)
        assert dec is not None
        self.assertEqual((dec.root, dec.month_code, dec.month, dec.year), ("MNQ", "U", 9, 2026))
        self.assertEqual(canonical_contract("MNQU6.CME", 2026), "MNQU26")
        self.assertEqual(scid_stem_candidates("NQU26", 2026), ["NQU6", "NQU26"])
        self.assertEqual(with_root("MNQU26", "NQ", 2026), "NQU26")
        self.assertEqual(default_scid_price_scale("MNQU26"), 100.0)
        self.assertEqual(default_scid_price_scale("GCZ26"), 1.0)

    def test_resolver_native_mtime_stub_and_micro_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            rec = make_rec(WIN_START * 1_000_000, 500000.0)

            # Empty 56-byte stub for MNQ (must be ignored)
            (tdir / "MNQU6.CME.scid").write_bytes(make_header())
            # Sync variant (must be ignored)
            write_scid(tdir / "NQU6.CME_bid_ask_trade_sync.scid", rec)
            # False stem prefix NQU60 (must NOT match NQU6)
            write_scid(tdir / "NQU60.CME.scid", rec)

            older = Path(write_scid(tdir / "NQU26_FUT_CME.scid", rec))
            newer = Path(write_scid(tdir / "NQU6.CME.scid", rec))
            os.utime(older, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
            os.utime(newer, ns=(1_800_000_000_000_000_000, 1_800_000_000_000_000_000))

            resolver = ScidResolver(data_dir=str(tdir))

            # Direct NQU26 resolves to newest non-stub non-sync match (`NQU6.CME.scid`)
            nq_res = resolver.resolve("NQU26", reference_year=2026)
            self.assertIsNotNone(nq_res)
            assert nq_res is not None
            self.assertEqual(nq_res.scid_filename, "NQU6.CME.scid")
            self.assertEqual(nq_res.price_scale, 100.0)

            # MNQU26 has only a 56-byte stub, so automatic micro->parent fallback picks NQU6.CME.scid!
            mnq_res = resolver.resolve("MNQU26", reference_year=2026)
            self.assertIsNotNone(mnq_res)
            assert mnq_res is not None
            self.assertEqual(mnq_res.scid_filename, "NQU6.CME.scid")
            self.assertEqual(mnq_res.matched_contract, "NQU26")
            self.assertEqual(mnq_res.price_scale, 100.0)

    def test_resolver_pins_and_env_parsers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            rec = make_rec(WIN_START * 1_000_000, 5000.0)
            write_scid(tdir / "CUSTOM_ES.scid", rec)

            pins = parse_contract_pins_env("ESM26=CUSTOM_ES.scid:25,MISSING26=GONE.scid:100")
            dmap = parse_data_symbol_map_env("MY_MICRO=ES")
            scales = parse_price_scales_env("GC=10")

            self.assertEqual(dmap, {"MY_MICRO": "ES"})
            self.assertEqual(scales, {"GC": 10.0})

            resolver = ScidResolver(
                data_dir=str(tdir),
                contract_pins=pins,
                data_symbol_map=dmap,
                price_scales=scales,
            )
            pinned = resolver.resolve("ESM26")
            self.assertIsNotNone(pinned)
            assert pinned is not None
            self.assertTrue(pinned.pinned)
            self.assertEqual(pinned.scid_filename, "CUSTOM_ES.scid")
            self.assertEqual(pinned.price_scale, 25.0)

            # Missing pinned file returns None rather than silently guessing
            self.assertIsNone(resolver.resolve("MISSING26"))


if __name__ == "__main__":
    unittest.main()
