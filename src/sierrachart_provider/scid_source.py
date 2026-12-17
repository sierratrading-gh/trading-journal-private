"""Read Sierra Chart `.scid` intraday tick files into 1-second OHLCV bars.

Binary layout (56-byte header + 40-byte little-endian records):
    Header : 56 bytes  -- b"SCID", HeaderSize=56, RecordSize=40, Version, ...
    Record : 40 bytes  -- DateTime (int64 microseconds since 1899-12-30 UTC)
                          Open, High, Low, Close (float32)
                          NumTrades, TotalVolume, BidVolume, AskVolume (uint32)

Load-bearing tick semantics (validated against Databento `ohlcv-1s` on NQ/ES):
1. `High` and `Low` carry the ask/bid at the trade — NOT a bar range — so they MUST
   be ignored. Every bar's OHLC derives solely from `Close / price_scale`.
2. ~15-25% of records carry a large negative sentinel in `Open` (~-1.99e37) marking
   bid/ask-sync events paired with a trade at +1 µs. Their `Close` is still the trade
   price and their `TotalVolume` must be included (filtering to `Open == 0` undercounts
   session volume by ~20%).
3. Timestamps are approximately ascending but locally scrambled (+1 µs nudges and minor
   feed reordering), so we binary-search with an 8,192-record safety margin on each end
   and stably sort the windowed slice by microsecond timestamp before grouping into 1s bars.

Uses vectorized `numpy` when installed (default in Docker), with an identical pure-Python
`struct.iter_unpack` fallback so standalone host runs and tests work on any bare Python 3.9+.
"""

from __future__ import annotations

import os
import struct
from typing import Any, BinaryIO, Dict, List

HEADER_SIZE = 56
RECORD_SIZE = 40

# Microseconds between SCDateTime epoch (1899-12-30 UTC) and Unix epoch (1970-01-01 UTC).
SCID_EPOCH_OFFSET_US = 2_209_161_600_000_000
_US_PER_SECOND = 1_000_000

# Margin (in records) padded on both sides of binary-searched bounds to absorb local disorder.
_MARGIN_RECORDS = 8192

_RECORD_STRUCT = struct.Struct("<q4f4I")

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - exercised explicitly via force_pure_python=True
    _np = None


class ScidError(RuntimeError):
    """Raised when a `.scid` file cannot be opened or has an invalid header."""


def _read_datetime_at(f: BinaryIO, index: int) -> int:
    f.seek(HEADER_SIZE + index * RECORD_SIZE)
    return struct.unpack("<q", f.read(8))[0]


def _bisect_start(f: BinaryIO, n_records: int, target_us: int) -> int:
    """Lower-bound binary search: first record index whose DateTime >= `target_us`."""
    lo, hi = 0, n_records
    while lo < hi:
        mid = (lo + hi) // 2
        if _read_datetime_at(f, mid) < target_us:
            lo = mid + 1
        else:
            hi = mid
    return lo


def _aggregate_numpy(
    raw: bytes,
    start_us: int,
    end_us: int,
    price_scale: float,
) -> List[Dict[str, Any]]:
    np = _np
    np_dtype = np.dtype(
        [
            ("dt", "<i8"),
            ("open", "<f4"),
            ("high", "<f4"),
            ("low", "<f4"),
            ("close", "<f4"),
            ("ntr", "<u4"),
            ("tvol", "<u4"),
            ("bvol", "<u4"),
            ("avol", "<u4"),
        ]
    )
    if np_dtype.itemsize != RECORD_SIZE:  # pragma: no cover
        raise ScidError(f"record dtype itemsize {np_dtype.itemsize} != {RECORD_SIZE}")

    recs = np.frombuffer(raw, dtype=np_dtype, count=len(raw) // RECORD_SIZE)
    dt_all = recs["dt"]
    mask = (dt_all >= start_us) & (dt_all <= end_us)
    if not mask.any():
        return []

    dt = dt_all[mask]
    prices = recs["close"][mask].astype(np.float64) / float(price_scale)
    vols = recs["tvol"][mask].astype(np.int64)

    order = np.argsort(dt, kind="stable")
    dt_sorted = dt[order]
    prices_sorted = prices[order]
    vols_sorted = vols[order]

    sec_sorted = (dt_sorted - SCID_EPOCH_OFFSET_US) // _US_PER_SECOND

    change = np.empty(len(sec_sorted), dtype=np.bool_)
    change[0] = True
    if len(sec_sorted) > 1:
        change[1:] = sec_sorted[1:] != sec_sorted[:-1]
    starts = np.flatnonzero(change)
    ends = np.empty_like(starts)
    if len(starts) > 1:
        ends[:-1] = starts[1:] - 1
    ends[-1] = len(sec_sorted) - 1

    ts_list = sec_sorted[starts].tolist()
    opens = prices_sorted[starts].tolist()
    closes = prices_sorted[ends].tolist()
    highs = np.maximum.reduceat(prices_sorted, starts).tolist()
    lows = np.minimum.reduceat(prices_sorted, starts).tolist()
    volumes = np.add.reduceat(vols_sorted, starts).tolist()

    return [
        {
            "ts": int(ts),
            "open": float(o),
            "high": float(h),
            "low": float(lo),
            "close": float(c),
            "volume": int(v),
        }
        for ts, o, h, lo, c, v in zip(ts_list, opens, highs, lows, closes, volumes)
    ]


def _aggregate_pure_python(
    raw: bytes,
    start_us: int,
    end_us: int,
    price_scale: float,
) -> List[Dict[str, Any]]:
    scale = float(price_scale)
    usable_len = (len(raw) // RECORD_SIZE) * RECORD_SIZE
    ticks = [
        (dt, float(close) / scale, int(tvol))
        for dt, _open, _high, _low, close, _ntr, tvol, _bvol, _avol in _RECORD_STRUCT.iter_unpack(
            memoryview(raw)[:usable_len]
        )
        if start_us <= dt <= end_us
    ]
    if not ticks:
        return []

    # Python's Timsort is guaranteed stable, preserving file order on identical timestamps.
    ticks.sort(key=lambda item: item[0])

    bars: List[Dict[str, Any]] = []
    cur_sec = (ticks[0][0] - SCID_EPOCH_OFFSET_US) // _US_PER_SECOND
    cur_open = ticks[0][1]
    cur_high = ticks[0][1]
    cur_low = ticks[0][1]
    cur_close = ticks[0][1]
    cur_vol = ticks[0][2]

    for dt, price, vol in ticks[1:]:
        sec = (dt - SCID_EPOCH_OFFSET_US) // _US_PER_SECOND
        if sec == cur_sec:
            if price > cur_high:
                cur_high = price
            if price < cur_low:
                cur_low = price
            cur_close = price
            cur_vol += vol
        else:
            bars.append(
                {
                    "ts": int(cur_sec),
                    "open": cur_open,
                    "high": cur_high,
                    "low": cur_low,
                    "close": cur_close,
                    "volume": int(cur_vol),
                }
            )
            cur_sec = sec
            cur_open = price
            cur_high = price
            cur_low = price
            cur_close = price
            cur_vol = vol

    bars.append(
        {
            "ts": int(cur_sec),
            "open": cur_open,
            "high": cur_high,
            "low": cur_low,
            "close": cur_close,
            "volume": int(cur_vol),
        }
    )
    return bars


def read_scid_window(
    scid_path: str,
    start_epoch: int,
    end_epoch: int,
    price_scale: float = 1.0,
    *,
    force_pure_python: bool = False,
) -> List[Dict[str, Any]]:
    """Read `[start_epoch, end_epoch]` (inclusive UTC seconds) from `scid_path` as 1s OHLCV dicts."""
    if not price_scale:
        raise ScidError("price_scale must be non-zero")

    try:
        fsize = os.path.getsize(scid_path)
    except OSError as exc:
        raise ScidError(f"cannot stat {scid_path}: {exc}") from exc

    if fsize < HEADER_SIZE + RECORD_SIZE:
        # 56-byte header-only placeholder Sierra Chart creates for unfetched symbols -> empty, not error.
        if fsize >= 4:
            try:
                with open(scid_path, "rb") as f:
                    magic = f.read(4)
                if magic != b"SCID":
                    raise ScidError(f"{scid_path}: bad magic {magic!r} (not a .scid)")
            except OSError as exc:
                raise ScidError(f"cannot read {scid_path}: {exc}") from exc
        return []

    start_us = int(start_epoch) * _US_PER_SECOND + SCID_EPOCH_OFFSET_US
    end_us = int(end_epoch) * _US_PER_SECOND + SCID_EPOCH_OFFSET_US

    try:
        with open(scid_path, "rb") as f:
            magic = f.read(4)
            if magic != b"SCID":
                raise ScidError(f"{scid_path}: bad magic {magic!r} (not a .scid)")

            # Snapshot whole-record count once so torn trailing bytes on a live file are ignored.
            n_records = (fsize - HEADER_SIZE) // RECORD_SIZE
            if n_records <= 0:
                return []

            start_idx = max(0, _bisect_start(f, n_records, start_us) - _MARGIN_RECORDS)
            end_idx = min(n_records, _bisect_start(f, n_records, end_us) + _MARGIN_RECORDS)
            if end_idx <= start_idx:
                return []

            count = end_idx - start_idx
            f.seek(HEADER_SIZE + start_idx * RECORD_SIZE)
            raw = f.read(count * RECORD_SIZE)
    except ScidError:
        raise
    except OSError as exc:
        raise ScidError(f"error reading {scid_path}: {exc}") from exc

    if not raw:
        return []

    if _np is not None and not force_pure_python:
        return _aggregate_numpy(raw, start_us, end_us, price_scale)
    return _aggregate_pure_python(raw, start_us, end_us, price_scale)
