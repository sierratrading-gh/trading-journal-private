"""CME futures symbology, `.scid` stem candidates, micro→parent fallback, and price scaling."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional

MONTH_CODES: Dict[str, int] = {
    "F": 1,
    "G": 2,
    "H": 3,
    "J": 4,
    "K": 5,
    "M": 6,
    "N": 7,
    "Q": 8,
    "U": 9,
    "V": 10,
    "X": 11,
    "Z": 12,
}

# Known CME micro → e-mini / full-sized parent data roots.
# Sierra Chart users commonly chart the liquid parent contract (e.g. NQ, ES) while
# routing orders to the micro (MNQ, MES), so only the parent `.scid` exists on disk.
MICRO_PARENT_ROOTS: Dict[str, str] = {
    "MES": "ES",
    "MNQ": "NQ",
    "MYM": "YM",
    "M2K": "RTY",
    "MGC": "GC",
    "SIL": "SI",
    "MHG": "HG",
    "MCL": "CL",
    "MBT": "BTC",
    "MET": "ETH",
    "M6E": "6E",
    "M6A": "6A",
    "M6B": "6B",
}

# CME equity-index futures roots (+ micros) whose Sierra Chart Rithmic/DTC feed stores ×100.
SCID_X100_ROOTS = frozenset({"ES", "MES", "NQ", "MNQ", "RTY", "M2K", "YM", "MYM"})

_NORM_RE = re.compile(r"^[A-Z0-9]+")
_CONTRACT_RE = re.compile(r"^([A-Z0-9]{1,3})([FGHJKMNQUVXZ])(\d{1,2})$")
_LEAD_ALPHA_RE = re.compile(r"^[A-Z]+")


@dataclass(frozen=True)
class DecodedContract:
    raw: str
    root: str
    month_code: str
    month: int
    year: int


def normalize_symbol(symbol: str) -> str:
    """Strip any exchange suffix and uppercase: `'esm26.CME'` -> `'ESM26'`."""
    m = _NORM_RE.match(symbol.strip().upper())
    return m.group(0) if m else ""


def _resolve_year(year_digits: str, reference_year: int) -> int:
    if len(year_digits) >= 2:
        return 2000 + int(year_digits[-2:])
    d = int(year_digits)
    base = (reference_year // 10) * 10 + d
    best = base
    best_dist = float("inf")
    for cand in (base - 10, base, base + 10):
        dist = abs(cand - reference_year)
        if dist < best_dist:
            best_dist = dist
            best = cand
    return best


def decode_futures_contract(symbol: str, reference_year: int = 2026) -> Optional[DecodedContract]:
    """Decode a futures symbol like `'ESM26'` / `'ESM6'` / `'MNQZ25'`."""
    norm = normalize_symbol(symbol)
    m = _CONTRACT_RE.match(norm)
    if not m:
        return None
    root, month_code, year_digits = m.group(1), m.group(2), m.group(3)
    if not any("A" <= ch <= "Z" for ch in root):
        return None
    month = MONTH_CODES.get(month_code)
    if month is None:
        return None
    return DecodedContract(
        raw=norm,
        root=root,
        month_code=month_code,
        month=month,
        year=_resolve_year(year_digits, reference_year),
    )


def extract_root(symbol: str) -> str:
    """Extract the instrument root of a contract symbol (e.g. `'MNQU6.CME'` -> `'MNQ'`)."""
    norm = normalize_symbol(symbol)
    decoded = decode_futures_contract(norm)
    if decoded is not None:
        return decoded.root
    m = _LEAD_ALPHA_RE.match(norm)
    return m.group(0) if m else norm


def canonical_contract(symbol: str, reference_year: int = 2026) -> str:
    decoded = decode_futures_contract(symbol, reference_year)
    if decoded is None:
        return normalize_symbol(symbol)
    return f"{decoded.root}{decoded.month_code}{decoded.year % 100:02d}"


def scid_stem_candidates(symbol: str, reference_year: int = 2026) -> List[str]:
    """Filename stems a canonical contract may appear under in Sierra Chart's Data folder.

    Example: `'NQU26'` -> `['NQU6', 'NQU26']`.
    """
    decoded = decode_futures_contract(symbol, reference_year)
    if decoded is None:
        norm = normalize_symbol(symbol)
        return [norm] if norm else []
    single = f"{decoded.root}{decoded.month_code}{decoded.year % 10}"
    double = f"{decoded.root}{decoded.month_code}{decoded.year % 100:02d}"
    double_unpadded = f"{decoded.root}{decoded.month_code}{decoded.year % 100}"
    stems: List[str] = []
    for cand in (single, double, double_unpadded):
        if cand not in stems:
            stems.append(cand)
    return stems


def suggest_parent_root(trade_root: str) -> Optional[str]:
    """Return known parent root for a micro root (e.g. `'MNQ'` -> `'NQ'`), or `None`."""
    r = trade_root.strip().upper()
    if r in MICRO_PARENT_ROOTS:
        return MICRO_PARENT_ROOTS[r]
    return None


def with_root(canonical: str, new_root: str, reference_year: int = 2026) -> Optional[str]:
    """Re-render a canonical contract under a different root (`with_root('MNQU26', 'NQ') == 'NQU26'`)."""
    decoded = decode_futures_contract(canonical, reference_year)
    if decoded is None:
        return None
    return f"{new_root.strip().upper()}{decoded.month_code}{decoded.year % 100:02d}"


def default_scid_price_scale(
    symbol: str,
    root_overrides: Optional[Dict[str, float]] = None,
) -> float:
    """Divisor to recover real prices from Sierra Chart `.scid` / `TradeActivityLog` values."""
    root = extract_root(symbol)
    if root_overrides and root in root_overrides:
        return root_overrides[root]
    return 100.0 if root in SCID_X100_ROOTS else 1.0
