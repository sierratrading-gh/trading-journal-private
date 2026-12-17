"""Resolve canonical futures contracts (e.g. `MNQU26`) to local Sierra Chart `.scid` files."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .symbology import (
    default_scid_price_scale,
    extract_root,
    scid_stem_candidates,
    suggest_parent_root,
    with_root,
)

# A Sierra Chart `.scid` header is 56 bytes; files at or under 56 bytes are empty stubs.
SCID_HEADER_BYTES = 56
# Bid/ask-sync variants store interleaved depth events, not plain trade ticks — skip.
SYNC_MARKER = "bid_ask_trade_sync"


@dataclass(frozen=True)
class ScidFileInfo:
    filename: str
    path: str
    size_bytes: int
    mtime_ns: int


@dataclass(frozen=True)
class ScidResolution:
    scid_filename: str
    scid_path: str
    price_scale: float
    pinned: bool
    matched_contract: str


def matches_stem(lower_filename: str, lower_stem: str) -> bool:
    """True when `lower_filename` starts with `lower_stem` followed by `.`, `_`, or `-`.

    Ensures `'nqu6'` matches `'nqu6.cme.scid'` and `'nqu6_fut_cme.scid'`,
    but never `'nqu60.scid'`.
    """
    if not lower_filename.startswith(lower_stem):
        return False
    if len(lower_filename) <= len(lower_stem):
        return False
    nxt = lower_filename[len(lower_stem)]
    return nxt in (".", "_", "-")


def parse_price_scales_env(raw: Optional[str]) -> Dict[str, float]:
    """Parse `SCID_PRICE_SCALES='NQ=100,GC=1'` into `{'NQ': 100.0, 'GC': 1.0}`."""
    out: Dict[str, float] = {}
    if not raw:
        return out
    for item in raw.split(","):
        part = item.strip()
        if not part or "=" not in part:
            continue
        root, val = part.split("=", 1)
        root_key = root.strip().upper()
        try:
            scale = float(val.strip())
        except ValueError:
            continue
        if root_key and scale != 0:
            out[root_key] = scale
    return out


def parse_data_symbol_map_env(raw: Optional[str]) -> Dict[str, str]:
    """Parse `SCID_DATA_SYMBOL_MAP='MNQ=NQ,MES=ES'` into `{'MNQ': 'NQ', 'MES': 'ES'}`."""
    out: Dict[str, str] = {}
    if not raw:
        return out
    for item in raw.split(","):
        part = item.strip()
        if not part or "=" not in part:
            continue
        trade_root, data_root = part.split("=", 1)
        tr = trade_root.strip().upper()
        dr = data_root.strip().upper()
        if tr and dr:
            out[tr] = dr
    return out


def parse_contract_pins_env(raw: Optional[str]) -> Dict[str, Tuple[str, Optional[float]]]:
    """Parse `SCID_CONTRACT_PINS='MNQU26=NQU6.CME.scid:100,ESM26=ESM6.CME.scid'`."""
    out: Dict[str, Tuple[str, Optional[float]]] = {}
    if not raw:
        return out
    for item in raw.split(","):
        part = item.strip()
        if not part or "=" not in part:
            continue
        canon, rhs = part.split("=", 1)
        canon_key = canon.strip().upper()
        rhs = rhs.strip()
        if not canon_key or not rhs:
            continue
        scale: Optional[float] = None
        filename = rhs
        if ":" in rhs:
            maybe_file, maybe_scale = rhs.rsplit(":", 1)
            try:
                parsed = float(maybe_scale.strip())
                if parsed != 0:
                    filename = maybe_file.strip()
                    scale = parsed
            except ValueError:
                pass
        if filename:
            out[canon_key] = (filename, scale)
    return out


class ScidResolver:
    """Resolves canonical contract symbols to active `.scid` files in Sierra Chart's Data folder."""

    def __init__(
        self,
        data_dir: str,
        contract_pins: Optional[Dict[str, Tuple[str, Optional[float]]]] = None,
        data_symbol_map: Optional[Dict[str, str]] = None,
        price_scales: Optional[Dict[str, float]] = None,
        auto_micro_fallback: bool = True,
    ) -> None:
        self.data_dir = data_dir
        self.contract_pins = contract_pins or {}
        self.data_symbol_map = data_symbol_map or {}
        self.price_scales = price_scales or {}
        self.auto_micro_fallback = auto_micro_fallback
        self._cache: Dict[str, ScidResolution] = {}

    @classmethod
    def from_env(cls, data_dir: Optional[str] = None) -> "ScidResolver":
        resolved_dir = (data_dir or os.environ.get("SIERRACHART_DATA_DIR") or "").strip()
        auto_fb_raw = (os.environ.get("SCID_AUTO_MICRO_FALLBACK") or "true").strip().lower()
        return cls(
            data_dir=resolved_dir,
            contract_pins=parse_contract_pins_env(os.environ.get("SCID_CONTRACT_PINS")),
            data_symbol_map=parse_data_symbol_map_env(os.environ.get("SCID_DATA_SYMBOL_MAP")),
            price_scales=parse_price_scales_env(os.environ.get("SCID_PRICE_SCALES")),
            auto_micro_fallback=auto_fb_raw not in ("false", "0", "no"),
        )

    def list_scid_files(self) -> List[ScidFileInfo]:
        """Return all non-empty, non-sync `.scid` files in `data_dir`, newest `mtime` first."""
        if not self.data_dir:
            return []
        try:
            names = os.listdir(self.data_dir)
        except OSError as exc:
            print(
                f"[sierrachart-scid] cannot read Sierra Chart Data dir {self.data_dir!r}: {exc}",
                file=sys.stderr,
            )
            return []

        items: List[ScidFileInfo] = []
        for name in names:
            lower = name.lower()
            if not lower.endswith(".scid") or SYNC_MARKER in lower:
                continue
            full_path = os.path.join(self.data_dir, name)
            try:
                st = os.stat(full_path)
            except OSError:
                continue
            if not os.path.isfile(full_path) or st.st_size <= SCID_HEADER_BYTES:
                continue
            items.append(
                ScidFileInfo(
                    filename=name,
                    path=full_path,
                    size_bytes=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                )
            )
        items.sort(key=lambda info: (-info.mtime_ns, info.filename))
        return items

    def _file_usable(self, path: str) -> bool:
        try:
            return os.path.isfile(path) and os.path.getsize(path) > SCID_HEADER_BYTES
        except OSError:
            return False

    def _match_in_list(
        self,
        contract: str,
        files: List[ScidFileInfo],
        reference_year: int,
    ) -> Optional[ScidFileInfo]:
        stems = [s.lower() for s in scid_stem_candidates(contract, reference_year)]
        if not stems:
            return None
        for info in files:
            lower_name = info.filename.lower()
            if any(matches_stem(lower_name, stem) for stem in stems):
                return info
        return None

    def resolve(self, canonical: str, reference_year: int = 2026) -> Optional[ScidResolution]:
        """Resolve `canonical` (e.g. `'MNQU26'`) to its live `.scid` file and price divisor."""
        if not self.data_dir:
            return None
        canon = canonical.strip().upper()

        # 1. Explicit user pin (`SCID_CONTRACT_PINS`) takes precedence.
        if canon in self.contract_pins:
            filename, pin_scale = self.contract_pins[canon]
            full_path = os.path.join(self.data_dir, filename)
            if not self._file_usable(full_path):
                print(
                    f"[sierrachart-scid] pinned .scid for {canon} missing or empty: {filename}",
                    file=sys.stderr,
                )
                return None
            scale = pin_scale if pin_scale is not None else default_scid_price_scale(canon, self.price_scales)
            return ScidResolution(
                scid_filename=filename,
                scid_path=full_path,
                price_scale=scale,
                pinned=True,
                matched_contract=canon,
            )

        # 2. Reuse cached auto-resolution while its file remains usable on disk.
        cached = self._cache.get(canon)
        if cached is not None and self._file_usable(cached.scid_path):
            return cached

        # 3. Scan Data dir: native contract stems first, then mapped/parent data root fallback.
        files = self.list_scid_files()
        native = self._match_in_list(canon, files, reference_year)
        if native is not None:
            res = ScidResolution(
                scid_filename=native.filename,
                scid_path=native.path,
                price_scale=default_scid_price_scale(canon, self.price_scales),
                pinned=False,
                matched_contract=canon,
            )
            self._cache[canon] = res
            return res

        trade_root = extract_root(canon)
        data_root = self.data_symbol_map.get(trade_root)
        if data_root is None and self.auto_micro_fallback:
            data_root = suggest_parent_root(trade_root)

        if data_root:
            data_canon = with_root(canon, data_root, reference_year)
            if data_canon:
                via_parent = self._match_in_list(data_canon, files, reference_year)
                if via_parent is not None:
                    scale = (
                        self.price_scales[trade_root]
                        if trade_root in self.price_scales
                        else default_scid_price_scale(data_canon, self.price_scales)
                    )
                    res = ScidResolution(
                        scid_filename=via_parent.filename,
                        scid_path=via_parent.path,
                        price_scale=scale,
                        pinned=False,
                        matched_contract=data_canon,
                    )
                    self._cache[canon] = res
                    return res

        return None
