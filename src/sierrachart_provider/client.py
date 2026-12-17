"""Self-contained HTTP + SSE client and demand runner for Trading Journal `/api/ingest/*`.

Uses only the Python standard library (`urllib.request`, `json`, `threading`) so both
Docker containers and standalone host scripts run without external SDK dependencies.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

_RES_SECONDS = {"1s": 1, "5s": 5, "1m": 60}


class IngestApiError(RuntimeError):
    """Raised when the Trading Journal API rejects or fails an ingest call."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def load_env_defaults(start_file: Optional[str] = None) -> None:
    """Populate unset environment variables from the nearest `.env` file up the tree.

    Never overwrites variables already present in `os.environ`.
    """
    anchor = Path(start_file).resolve() if start_file else Path.cwd().resolve()
    cur = anchor if anchor.is_dir() else anchor.parent
    for directory in [cur, *cur.parents]:
        env_file = directory / ".env"
        if env_file.is_file():
            try:
                for raw_line in env_file.read_text(encoding="utf-8").splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, val = line.split("=", 1)
                    key = key.strip()
                    val = val.strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                        val = val[1:-1]
                    if key and key not in os.environ:
                        os.environ[key] = val
            except OSError:
                pass
            return


def resolution_seconds(resolution: Optional[str]) -> int:
    return _RES_SECONDS.get(resolution or "1s", 60)


def is_strictly_better_bars(
    existing_resolution: Optional[str],
    existing_provisional: bool,
    candidate_resolution: str,
    candidate_provisional: bool,
) -> bool:
    """Mirror of `@trading-journal/shared` `isStrictlyBetterBars`."""
    if existing_resolution is None:
        return True
    if existing_provisional and not candidate_provisional:
        return True
    if not existing_provisional and candidate_provisional:
        return False
    return resolution_seconds(candidate_resolution) < resolution_seconds(existing_resolution)


def can_fulfill_request(
    req: Dict[str, Any],
    offered_resolution: str,
    offered_provisional: bool,
    supports_same_day: bool,
) -> bool:
    """Decide whether a provider with `(offered_resolution, offered_provisional)` should claim `req`."""
    if req.get("isToday") and not supports_same_day:
        return False
    reason = req.get("reason")
    if reason == "missing":
        return True
    if reason == "upgrade":
        return is_strictly_better_bars(
            req.get("currentResolution"),
            bool(req.get("currentProvisional", True)),
            offered_resolution,
            offered_provisional,
        )
    return False


class JournalIngestClient:
    """Authenticated client for Trading Journal `/api/ingest/*` routes."""

    def __init__(
        self,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout_sec: float = 30.0,
    ) -> None:
        raw_url = (api_url or os.environ.get("JOURNAL_API_URL") or "http://127.0.0.1:3001").strip()
        self.base_url = raw_url.rstrip("/")
        self.api_key = (api_key or os.environ.get("INGEST_API_KEY") or "").strip()
        self.timeout_sec = timeout_sec
        if len(self.api_key) < 16:
            raise ValueError(
                "INGEST_API_KEY must be set and at least 16 characters long "
                "(run `node scripts/setup.mjs` or set INGEST_API_KEY in .env)."
            )

    def _headers(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        headers = {
            "x-api-key": self.api_key,
            "Accept": "application/json",
            "User-Agent": "trading-journal-sierrachart-provider/0.1",
        }
        if extra:
            headers.update(extra)
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        query: Optional[Dict[str, Any]] = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        if query:
            filtered = {k: str(v) for k, v in query.items() if v is not None}
            if filtered:
                url = f"{url}?{urllib.parse.urlencode(filtered)}"

        body: Optional[bytes] = None
        extra_headers: Dict[str, str] = {}
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            extra_headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body, headers=self._headers(extra_headers), method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            raise IngestApiError(
                f"{method} {path} failed with HTTP {exc.code}: {detail or exc.reason}",
                status_code=exc.code,
            ) from exc
        except urllib.error.URLError as exc:
            raise IngestApiError(f"{method} {path} connection error: {exc.reason}") from exc

    def heartbeat(
        self,
        provider_id: str,
        kind: str,
        name: str,
        resolutions: Optional[List[str]] = None,
        same_day: bool = False,
        status: str = "healthy",
        status_detail: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "id": provider_id,
            "kind": kind,
            "name": name,
            "resolutions": resolutions or [],
            "sameDay": bool(same_day),
            "status": status,
            "statusDetail": status_detail,
        }
        return self._request_json("POST", "/api/ingest/providers/heartbeat", payload=payload)

    def list_requests(
        self,
        include_upgrades: bool = True,
        same_day: Optional[bool] = None,
        limit: int = 250,
    ) -> List[Dict[str, Any]]:
        query: Dict[str, Any] = {
            "includeUpgrades": "true" if include_upgrades else "false",
            "limit": limit,
        }
        if same_day is not None:
            query["sameDay"] = "true" if same_day else "false"
        res = self._request_json("GET", "/api/ingest/market-data/requests", query=query)
        return list(res or [])

    def push_bars(
        self,
        contract_symbol: str,
        trading_date: str,
        provider: str,
        bars: Optional[List[Dict[str, Any]]] = None,
        resolution: str = "1s",
        dataset: str = "",
        provisional: bool = False,
        status: str = "ready",
        error: Optional[str] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "contractSymbol": contract_symbol,
            "tradingDate": trading_date,
            "provider": provider,
            "dataset": dataset,
            "resolution": resolution,
            "provisional": bool(provisional),
            "status": status,
            "force": bool(force),
        }
        if error is not None:
            payload["error"] = error
        if bars is not None:
            payload["bars"] = bars
        return self._request_json("POST", "/api/ingest/bars", payload=payload)

    def push_fills(
        self,
        source: str,
        fills: List[Dict[str, Any]],
        mode: str = "live",
    ) -> Dict[str, Any]:
        return self._request_json(
            "POST",
            "/api/ingest/fills",
            payload={"source": source, "mode": mode, "fills": fills},
        )

    def push_order_events(
        self,
        source: str,
        events: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        return self._request_json(
            "POST",
            "/api/ingest/order-events",
            payload={"source": source, "events": events},
        )

    def iter_sse_events(self, read_timeout_sec: float = 65.0) -> Iterator[Dict[str, Any]]:
        """Stream real-time demand frames from `GET /api/ingest/stream` (SSE)."""
        url = f"{self.base_url}/api/ingest/stream"
        req = urllib.request.Request(
            url,
            headers=self._headers({"Accept": "text/event-stream", "Cache-Control": "no-cache"}),
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=read_timeout_sec) as resp:
            data_lines: List[str] = []
            for raw_bytes in resp:
                line = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    if data_lines:
                        raw_payload = "\n".join(data_lines)
                        data_lines.clear()
                        try:
                            yield json.loads(raw_payload)
                        except json.JSONDecodeError:
                            print(
                                f"[sierrachart] ignored malformed SSE payload: {raw_payload[:120]}",
                                file=sys.stderr,
                            )
                    continue
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())


@dataclass
class FetchOutcome:
    """Result returned by a market-data provider's `fetch_handler(request_dict)` callback."""

    status: str  # 'ready' | 'gap' | 'failed' | 'skip'
    bars: Optional[List[Dict[str, Any]]] = None
    resolution: str = "1s"
    provisional: bool = False
    dataset: str = ""
    error: Optional[str] = None
    detail: Optional[str] = None


class MarketDataProviderRunner:
    """Coordinates heartbeats, SSE demand wakeups, and request fulfillment."""

    def __init__(
        self,
        client: JournalIngestClient,
        provider_id: str,
        name: str,
        resolutions: List[str],
        same_day: bool,
        default_provisional: bool,
        fetch_handler: Callable[[Dict[str, Any]], FetchOutcome],
        sweep_interval_sec: float = 120.0,
        heartbeat_interval_sec: float = 30.0,
    ) -> None:
        self.client = client
        self.provider_id = provider_id
        self.name = name
        self.resolutions = resolutions
        self.same_day = same_day
        self.default_provisional = default_provisional
        self.fetch_handler = fetch_handler
        self.sweep_interval_sec = sweep_interval_sec
        self.heartbeat_interval_sec = heartbeat_interval_sec

        self._stop = threading.Event()
        self._wake = threading.Event()
        self._health_status = "healthy"
        self._health_detail: Optional[str] = "Idle — ready for demand"

    def log(self, msg: str) -> None:
        print(f"[{self.provider_id}] {msg}", file=sys.stderr, flush=True)

    def send_heartbeat(self) -> None:
        try:
            self.client.heartbeat(
                provider_id=self.provider_id,
                kind="market-data",
                name=self.name,
                resolutions=self.resolutions,
                same_day=self.same_day,
                status=self._health_status,
                status_detail=self._health_detail,
            )
        except Exception as exc:
            self.log(f"heartbeat warning: {exc}")

    def drain_once(self) -> int:
        """Fetch and fulfill all currently eligible requests once. Returns count pushed."""
        best_res = min(self.resolutions, key=resolution_seconds)
        requests = self.client.list_requests(include_upgrades=True)
        fulfilled = 0

        for req in requests:
            if self._stop.is_set():
                break
            effective_prov = True if req.get("isToday") else self.default_provisional
            if not can_fulfill_request(req, best_res, effective_prov, self.same_day):
                continue

            contract = req["contractSymbol"]
            trading_date = req["tradingDate"]
            try:
                outcome = self.fetch_handler(req)
            except Exception as exc:
                self.log(f"error fetching {contract} {trading_date}: {exc}")
                self._health_status = "degraded"
                self._health_detail = f"Last error ({contract} {trading_date}): {str(exc)[:160]}"
                outcome = FetchOutcome(status="failed", resolution=best_res, error=str(exc)[:300])

            if outcome.status == "skip":
                if outcome.detail:
                    self.log(f"skipped {contract} {trading_date}: {outcome.detail}")
                continue

            res = self.client.push_bars(
                contract_symbol=contract,
                trading_date=trading_date,
                provider=self.provider_id,
                bars=outcome.bars if outcome.status == "ready" else None,
                resolution=outcome.resolution,
                dataset=outcome.dataset,
                provisional=outcome.provisional,
                status=outcome.status,
                error=outcome.error,
            )
            accepted = res.get("accepted", False)
            row_count = res.get("rowCount", 0)
            self.log(
                f"{contract} {trading_date} -> status={outcome.status} "
                f"rows={row_count} accepted={accepted}"
            )
            if outcome.status in ("ready", "gap"):
                fulfilled += 1
                self._health_status = "healthy"
                self._health_detail = f"Last sync: {contract} {trading_date} ({row_count} bars)"

        return fulfilled

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(self.heartbeat_interval_sec):
            self.send_heartbeat()

    def _sse_loop(self) -> None:
        backoff = 2.0
        while not self._stop.is_set():
            try:
                for event in self.client.iter_sse_events():
                    if self._stop.is_set():
                        return
                    backoff = 2.0
                    kind = event.get("kind")
                    if kind in ("connected", "market-data.requested"):
                        self._wake.set()
            except Exception as exc:
                if self._stop.is_set():
                    return
                self.log(f"SSE stream disconnected ({exc}); reconnecting in {backoff:.0f}s")
                self._stop.wait(backoff)
                backoff = min(backoff * 2.0, 30.0)

    def run_forever(self) -> None:
        def _handle_sig(_signum: int, _frame: Any) -> None:
            self.log("shutting down...")
            self._stop.set()
            self._wake.set()

        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)

        self.log(f"starting ({self.name}) -> {self.client.base_url}")
        self.send_heartbeat()

        hb_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        sse_thread = threading.Thread(target=self._sse_loop, daemon=True)
        hb_thread.start()
        sse_thread.start()

        self._wake.set()
        while not self._stop.is_set():
            self._wake.wait(timeout=self.sweep_interval_sec)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.drain_once()
            except IngestApiError as exc:
                self._health_status = "degraded"
                self._health_detail = str(exc)[:200]
                self.log(f"API error during sweep: {exc}")
            except Exception as exc:
                self._health_status = "error"
                self._health_detail = str(exc)[:200]
                self.log(f"unexpected sweep error: {exc}")
            self.send_heartbeat()
