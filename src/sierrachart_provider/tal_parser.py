"""Binary parser for Sierra Chart `TradeActivityLogs/*.data` files (fills + order events).

Exact 1:1 port of the original TypeScript `trade-activity-log.parser.ts` and `orders.ts`
contracts so live/EOD fill deduplication (`oid:{ServiceOrderID}:{FillExecutionServiceID}`),
rolling live batches (`live:sierrachart:{account}:{YYYY-MM-DD}`), and SHA-1 order-event
dedup keys (`oev:{internalOrderId|serviceOrderId}:{sha1}`) match existing database rows
byte-for-byte.
"""

from __future__ import annotations

import hashlib
import math
import struct
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union

from .symbology import default_scid_price_scale

# Sierra Chart SCDateTime epoch: 1899-12-30T00:00:00.000Z in Unix milliseconds.
SC_EPOCH_MS = -2_209_161_600_000
_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# TLV tags (little-endian `[u32 tag][u32 len][len bytes]`).
TAG_RECORD_START = 100
TAG_TIME = 102              # SCDateTime int64 µs since 1899-12-30 UTC
TAG_SYMBOL = 103            # string (Symbol)
TAG_ACTION = 104            # string (OrderActionSource)
TAG_INTERNAL_ORDER_ID = 105 # int64 (InternalOrderID)
TAG_SERVICE_ORDER_ID = 106  # string (ServiceOrderID)
TAG_ORDER_TYPE = 107        # string ("Market"|"Limit"|"Stop"|...)
TAG_ORDER_QTY = 108         # double (Quantity)
TAG_SIDE = 109              # u8 (1=buy, 2=sell)
TAG_ORDER_PRICE = 110       # double, source-scaled (Price)
TAG_ORDER_STATUS = 112      # u8 raw SC status enum
TAG_FILL_PRICE = 113        # double, source-scaled (FillPrice)
TAG_FILLED_QTY_CUM = 114    # double, cumulative filled qty per order
TAG_ACCOUNT = 118           # string (TradeAccount)
TAG_FILL_EXEC_ID = 124      # string (FillExecutionServiceID)
TAG_POSITION_QTY = 125      # double, signed service position qty
TAG_NOTE = 130              # string, Trade Window config tag (e.g. "*.twconfig")
TAG_LINKED_ORDER_ID = 137   # string, self on acks / parent on attached children
TAG_CLIENT_ORDER_ID = 139   # string ("InternalOrderID.suffix")
TAG_PRICE2 = 156            # double, source-scaled; DBL_MAX when unset
TAG_TRANS_TIME = 160        # SCDateTime int64 µs (TransDateTime)
TAG_RECORD_END = 199

KNOWN_TAGS = frozenset(
    {
        TAG_RECORD_START,
        TAG_TIME,
        TAG_SYMBOL,
        TAG_ACTION,
        TAG_INTERNAL_ORDER_ID,
        TAG_SERVICE_ORDER_ID,
        TAG_ORDER_TYPE,
        TAG_ORDER_QTY,
        TAG_SIDE,
        TAG_ORDER_PRICE,
        TAG_ORDER_STATUS,
        TAG_FILL_PRICE,
        TAG_FILLED_QTY_CUM,
        TAG_ACCOUNT,
        TAG_FILL_EXEC_ID,
        TAG_POSITION_QTY,
        TAG_NOTE,
        TAG_LINKED_ORDER_ID,
        TAG_CLIENT_ORDER_ID,
        TAG_PRICE2,
        TAG_TRANS_TIME,
        TAG_RECORD_END,
    }
)

ORDER_EVENT_IGNORED_TAGS = frozenset(
    {
        TAG_RECORD_START,
        TAG_RECORD_END,
        101,  # record kind (1=order, 2=position, 3=fill)
        126,  # chart number
        127,  # chartbook filename
    }
)

_TLV_HEAD = struct.Struct("<II")
_I64_LE = struct.Struct("<q")
_F64_LE = struct.Struct("<d")


def _js_round(x: float) -> int:
    """Match JavaScript `Math.round(x)` (half-way values round toward +infinity)."""
    return int(math.floor(x + 0.5))


def _js_num_str(val: Optional[Union[int, float]]) -> str:
    """Format numbers identically to JavaScript `String(n)` for SHA-1 dedup hashing."""
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if math.isfinite(val) and val.is_integer() and abs(val) < 1e21:
        return str(int(val))
    return repr(val)


def sc_micros_to_iso_utc(micros: int) -> str:
    """Match JavaScript `new Date(SC_EPOCH_MS + Math.floor(micros / 1000)).toISOString()`."""
    ms = SC_EPOCH_MS + (micros // 1000)
    dt = _UNIX_EPOCH + timedelta(milliseconds=ms)
    msec = dt.microsecond // 1000
    return (
        f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
        f"T{dt.hour:02d}:{dt.minute:02d}:{dt.second:02d}.{msec:03d}Z"
    )


def walk_tlv(buf: Union[bytes, bytearray, memoryview]) -> Iterator[Tuple[int, bytes]]:
    """Walk the TLV stream, stopping cleanly at the last complete field (mid-append safe)."""
    mv = memoryview(buf)
    n = len(mv)
    i = 0
    while i + 8 <= n:
        tag, length = _TLV_HEAD.unpack_from(mv, i)
        start = i + 8
        if length > n - start:
            break
        yield tag, bytes(mv[start : start + length])
        i = start + length


def tal_records(buf: Union[bytes, bytearray, memoryview]) -> Iterator[Dict[int, bytes]]:
    """Group TLV fields into records bounded by `TAG_RECORD_START` (last-wins per tag)."""
    cur: Optional[Dict[int, bytes]] = None
    for tag, value in walk_tlv(buf):
        if tag == TAG_RECORD_START:
            if cur is not None:
                yield cur
            cur = {}
        if cur is not None:
            cur[tag] = value
    if cur is not None:
        yield cur


def _as_str(v: bytes) -> str:
    return v.decode("latin1")


def _as_u8(v: bytes) -> int:
    return v[0] if len(v) >= 1 else 0


def _as_i64(v: bytes) -> Optional[int]:
    return _I64_LE.unpack(v)[0] if len(v) == 8 else None


def _as_f64(v: bytes) -> float:
    return _F64_LE.unpack(v)[0] if len(v) == 8 else float("nan")


def _parse_seq(fill_exec_id: str) -> Optional[Union[int, float]]:
    """Match JavaScript `Number(rec.fillExecId) || undefined`."""
    s = fill_exec_id.strip()
    if not s:
        return None
    try:
        iv = int(s, 10)
        return iv if iv != 0 else None
    except ValueError:
        pass
    try:
        fv = float(s)
        return fv if math.isfinite(fv) and fv != 0.0 else None
    except ValueError:
        return None


def parse_trade_activity_log(
    buf: Union[bytes, bytearray, memoryview],
    forced_account: Optional[str] = None,
    price_scales: Optional[Dict[str, float]] = None,
) -> List[Dict[str, Any]]:
    """Extract normalized per-fill execution dicts from a `TradeActivityLog` buffer.

    Recovers individual partial-fill quantities via per-order cumulative deltas in file
    order (ignoring double-logged position lines and Rithmic duplicate `(Filled)`
    re-reports where cumulative filled quantity does not advance).
    """
    by_fill: Dict[str, Dict[str, Any]] = {}
    max_cum_by_order: Dict[str, float] = {}

    for rec in tal_records(buf):
        action = _as_str(rec[TAG_ACTION]) if TAG_ACTION in rec else ""
        is_fill = (
            "(Filled)" in action
            or "(Partial fill)" in action
            or "Trade simulation fill" in action
        )
        if not is_fill:
            continue

        fill_exec_id = _as_str(rec[TAG_FILL_EXEC_ID]).strip() if TAG_FILL_EXEC_ID in rec else ""
        if not fill_exec_id:
            continue

        service_order_id = (
            _as_str(rec[TAG_SERVICE_ORDER_ID]).strip() if TAG_SERVICE_ORDER_ID in rec else ""
        )
        cum_qty = _as_f64(rec[TAG_FILLED_QTY_CUM]) if TAG_FILLED_QTY_CUM in rec else float("nan")
        prev_cum = max_cum_by_order.get(service_order_id, 0.0)
        if not (math.isfinite(cum_qty) and cum_qty > prev_cum):
            continue

        max_cum_by_order[service_order_id] = cum_qty
        key = f"{service_order_id} {fill_exec_id}"
        existing = by_fill.get(key)
        if existing is not None:
            existing["qty"] += cum_qty - prev_cum
            continue

        by_fill[key] = {
            "service_order_id": service_order_id,
            "fill_exec_id": fill_exec_id,
            "symbol": _as_str(rec[TAG_SYMBOL]).strip().upper() if TAG_SYMBOL in rec else "",
            "side": _as_u8(rec[TAG_SIDE]) if TAG_SIDE in rec else 0,
            "price": _as_f64(rec[TAG_FILL_PRICE]) if TAG_FILL_PRICE in rec else float("nan"),
            "qty": cum_qty - prev_cum,
            "time_micros": _as_i64(rec[TAG_TIME]) if TAG_TIME in rec else None,
            "account": _as_str(rec[TAG_ACCOUNT]).strip() if TAG_ACCOUNT in rec else "",
        }

    fills: List[Dict[str, Any]] = []
    for item in by_fill.values():
        qty = _js_round(item["qty"])
        side = "buy" if item["side"] == 1 else ("sell" if item["side"] == 2 else None)
        account = forced_account or item["account"]
        time_micros = item["time_micros"]
        raw_price = item["price"]

        if (
            not (qty > 0)
            or side is None
            or not item["symbol"]
            or not account
            or time_micros is None
            or not math.isfinite(raw_price)
        ):
            continue

        scale = default_scid_price_scale(item["symbol"], price_scales) or 1.0
        fill: Dict[str, Any] = {
            "source": "sierrachart",
            "accountIdentifier": account,
            "contractSymbol": item["symbol"],
            "side": side,
            "qty": qty,
            "price": raw_price / scale,
            "execTimeUtc": sc_micros_to_iso_utc(time_micros),
            "fillId": item["fill_exec_id"],
        }
        if item["service_order_id"]:
            fill["orderId"] = item["service_order_id"]
        seq = _parse_seq(item["fill_exec_id"])
        if seq is not None:
            fill["seq"] = seq
        fills.append(fill)

    fills.sort(
        key=lambda f: (
            f["execTimeUtc"],
            f.get("orderId", ""),
            f.get("fillId", ""),
        )
    )
    return fills


def status_of_action(action: str) -> str:
    """Coarse order-lifecycle stage derived from `OrderActionSource`."""
    if "(New)" in action:
        return "accepted"
    if "(Order update)" in action:
        return "modified"
    if "(Cancel/Replace complete)" in action:
        return "replaced"
    if "(Canceled)" in action:
        return "canceled"
    if "(Partial fill)" in action:
        return "partial_fill"
    if "(Filled)" in action:
        return "filled"
    if "User order entry" in action:
        return "submitted"
    if "Held" in action:
        return "held"
    if "reject" in action.lower():
        return "rejected"
    return "other"


def _order_price(rec: Dict[int, bytes], tag: int, scale: float) -> Optional[float]:
    if tag not in rec:
        return None
    raw = _as_f64(rec[tag])
    if not math.isfinite(raw) or raw == 0.0 or raw > 1e300:
        return None
    return raw / scale


def parse_order_events(
    buf: Union[bytes, bytearray, memoryview],
    forced_account: Optional[str] = None,
    price_scales: Optional[Dict[str, float]] = None,
) -> List[Dict[str, Any]]:
    """Extract normalized order-lifecycle event dicts from a `TradeActivityLog` buffer."""
    events: List[Dict[str, Any]] = []
    seq = 0

    for rec in tal_records(buf):
        seq += 1
        if TAG_ORDER_TYPE not in rec:
            continue
        if TAG_SERVICE_ORDER_ID not in rec and TAG_INTERNAL_ORDER_ID not in rec:
            continue

        time_micros = _as_i64(rec[TAG_TIME]) if TAG_TIME in rec else None
        if time_micros is None:
            continue

        symbol = _as_str(rec[TAG_SYMBOL]).strip().upper() if TAG_SYMBOL in rec else ""
        account = forced_account or (
            _as_str(rec[TAG_ACCOUNT]).strip() if TAG_ACCOUNT in rec else ""
        )
        if not symbol or not account:
            continue

        scale = default_scid_price_scale(symbol, price_scales) or 1.0
        action = _as_str(rec[TAG_ACTION]) if TAG_ACTION in rec else ""
        side_raw = _as_u8(rec[TAG_SIDE]) if TAG_SIDE in rec else 0
        internal_id = _as_i64(rec[TAG_INTERNAL_ORDER_ID]) if TAG_INTERNAL_ORDER_ID in rec else None
        qty_raw = _as_f64(rec[TAG_ORDER_QTY]) if TAG_ORDER_QTY in rec else float("nan")
        filled_qty_raw = (
            _as_f64(rec[TAG_FILLED_QTY_CUM]) if TAG_FILLED_QTY_CUM in rec else float("nan")
        )
        pos_qty_raw = _as_f64(rec[TAG_POSITION_QTY]) if TAG_POSITION_QTY in rec else float("nan")
        trans_micros = _as_i64(rec[TAG_TRANS_TIME]) if TAG_TRANS_TIME in rec else None

        raw_tags: Dict[str, str] = {}
        for tag, val in rec.items():
            if tag in KNOWN_TAGS or tag in ORDER_EVENT_IGNORED_TAGS:
                continue
            raw_tags[str(tag)] = val[:32].hex()

        ev: Dict[str, Any] = {
            "source": "sierrachart",
            "accountIdentifier": account,
            "contractSymbol": symbol,
            "status": status_of_action(action),
            "action": action,
            "eventTimeUtc": sc_micros_to_iso_utc(time_micros),
            "seq": seq,
        }

        if internal_id is not None:
            ev["internalOrderId"] = str(internal_id)

        if TAG_SERVICE_ORDER_ID in rec:
            svc_id = _as_str(rec[TAG_SERVICE_ORDER_ID]).strip()
            if svc_id:
                ev["serviceOrderId"] = svc_id

        if TAG_CLIENT_ORDER_ID in rec:
            cli_id = _as_str(rec[TAG_CLIENT_ORDER_ID]).strip()
            if cli_id:
                ev["clientOrderId"] = cli_id

        if TAG_LINKED_ORDER_ID in rec:
            lnk_id = _as_str(rec[TAG_LINKED_ORDER_ID]).strip()
            if lnk_id:
                ev["linkedServiceOrderId"] = lnk_id

        if TAG_FILL_EXEC_ID in rec:
            fexec_id = _as_str(rec[TAG_FILL_EXEC_ID]).strip()
            if fexec_id:
                ev["fillExecutionId"] = fexec_id

        order_type = _as_str(rec[TAG_ORDER_TYPE]).strip()
        if order_type:
            ev["orderType"] = order_type

        if side_raw == 1:
            ev["side"] = "buy"
        elif side_raw == 2:
            ev["side"] = "sell"

        if math.isfinite(qty_raw) and qty_raw > 0:
            ev["qty"] = _js_round(qty_raw)

        if math.isfinite(filled_qty_raw) and filled_qty_raw > 0:
            ev["filledQty"] = _js_round(filled_qty_raw)

        price = _order_price(rec, TAG_ORDER_PRICE, scale)
        if price is not None:
            ev["price"] = price

        price2 = _order_price(rec, TAG_PRICE2, scale)
        if price2 is not None:
            ev["price2"] = price2

        fill_price = _order_price(rec, TAG_FILL_PRICE, scale)
        if fill_price is not None:
            ev["fillPrice"] = fill_price

        if TAG_ORDER_STATUS in rec:
            ev["statusCode"] = _as_u8(rec[TAG_ORDER_STATUS])

        if TAG_NOTE in rec:
            note = _as_str(rec[TAG_NOTE]).strip()
            if note:
                ev["note"] = note

        if math.isfinite(pos_qty_raw):
            ev["positionQty"] = _js_round(pos_qty_raw)

        if trans_micros is not None:
            ev["transTimeUtc"] = sc_micros_to_iso_utc(trans_micros)

        if raw_tags:
            ev["rawTags"] = raw_tags

        events.append(ev)

    return events


def build_fill_dedup_key(fill: Dict[str, Any]) -> str:
    """Mirror of `apps/api/src/common/fills.ts` `buildDedupKey`."""
    order_id = str(fill.get("orderId") or "").strip()
    fill_id = str(fill.get("fillId") or "").strip()
    if order_id and fill_id:
        return f"oid:{order_id}:{fill_id}"
    ext_id = str(fill.get("externalId") or "").strip()
    if ext_id:
        return f"ext:{ext_id}"
    return (
        f"syn:{fill['contractSymbol']}|{fill['execTimeUtc']}|"
        f"{fill['side']}|{fill['qty']}|{_js_num_str(fill['price'])}"
    )


def build_order_event_dedup_key(ev: Dict[str, Any]) -> str:
    """Mirror of `apps/api/src/common/orders.ts` `buildOrderEventDedupKey`."""
    parts = "|".join(
        [
            str(ev["accountIdentifier"]),
            str(ev["contractSymbol"]),
            str(ev["action"]),
            str(ev["eventTimeUtc"]),
            str(ev.get("transTimeUtc") or ""),
            str(ev.get("internalOrderId") or ""),
            str(ev.get("serviceOrderId") or ""),
            str(ev.get("orderType") or ""),
            str(ev.get("side") or ""),
            _js_num_str(ev.get("qty")),
            _js_num_str(ev.get("filledQty")),
            _js_num_str(ev.get("price")),
            _js_num_str(ev.get("price2")),
            _js_num_str(ev.get("fillPrice")),
            _js_num_str(ev.get("statusCode")),
            str(ev.get("fillExecutionId") or ""),
            str(ev.get("linkedServiceOrderId") or ""),
            _js_num_str(ev.get("positionQty")),
            str(ev.get("note") or ""),
        ]
    )
    digest = hashlib.sha1(parts.encode("utf-8")).hexdigest()
    prefix = ev.get("internalOrderId") or ev.get("serviceOrderId") or "?"
    return f"oev:{prefix}:{digest}"
