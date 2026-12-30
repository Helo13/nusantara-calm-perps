"""Nusantara Calm Perps — live crypto perpetuals paper-trading bot for predicted.gg.

Implements a low-leverage, low-churn, hold-the-basket daily UTC cycle tailored to
annualized MPPM (gamma=10) scoring over 8 UTC calendar-day splits. Uses Python
standard library only.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import json
import os
from pathlib import Path
import signal
import sys
import time
from typing import Any
from urllib import error, request

DEFAULT_API_URL = "https://predicted.gg"
DEFAULT_STATE_PATH = "./bot-state.json"
DEFAULT_SYMBOLS = (
    "BTC-PERP.HYPERLIQUID",
    "ETH-PERP.HYPERLIQUID",
    "SOL-PERP.HYPERLIQUID",
)

DEFAULT_GROSS_FRAC = Decimal("0.03")
DEFAULT_BANK_PCT = Decimal("0.0004")  # +0.04%
DEFAULT_CUT_PCT = Decimal("0.0006")  # -0.06%
DEFAULT_TRIM_FRAC = Decimal("0.10")  # 10%
DEFAULT_MAX_ORDERS_PER_DAY = 30
DEFAULT_POLL_SEC = 300
DEFAULT_FINAL_GUARD_HOURS = 6
REQUEST_TIMEOUT_SEC = 20
DEFAULT_RETRY_AFTER_SEC = 30
DRY_RUN_EQUITY = Decimal("100000.00")

OPEN_START_MIN = 0 * 60 + 5  # 00:05 UTC
OPEN_END_MIN = 22 * 60 + 30  # 22:30 UTC
TRIM_START_MIN = 12 * 60  # 12:00 UTC
TRIM_END_MIN = 13 * 60  # 13:00 UTC

CENT = Decimal("0.01")
ZERO = Decimal("0")

QTY_INCREMENTS: dict[str, Decimal] = {
    "BTC-PERP.HYPERLIQUID": Decimal("0.00001"),
    "ETH-PERP.HYPERLIQUID": Decimal("0.0001"),
    "SOL-PERP.HYPERLIQUID": Decimal("0.01"),
}

DUST_SKIP_STATUSES = frozenset({"skipped_dust", "skipped_zero_qty"})
NON_ACCEPTED_STATUSES = frozenset(
    {"refused", "rejected", "failed", "error", "canceled", "cancelled", "expired"}
)

_STOP_REQUESTED = False


def is_flatten_resolved_status(status: str) -> bool:
    """Return True if a flatten entry was accepted/dry-run or skipped as zero/dust."""
    normalized = status.strip().lower()
    if not normalized:
        return False
    return normalized in DUST_SKIP_STATUSES or normalized not in NON_ACCEPTED_STATUSES


@dataclass(frozen=True)
class Config:
    """Runtime configuration parsed from environment variables."""

    api_url: str
    api_key: str
    commit8: str
    state_path: Path
    symbols: tuple[str, ...]
    gross_frac: Decimal
    bank_pct: Decimal
    cut_pct: Decimal
    trim_frac: Decimal
    max_orders_per_day: int
    poll_sec: int
    start_equity_override: Decimal | None
    race_end_utc: datetime | None
    dry_run: bool


@dataclass(frozen=True)
class Position:
    """Normalized open long position."""

    symbol: str
    qty: Decimal
    market_value: Decimal
    mark_price: Decimal


@dataclass(frozen=True)
class OrderOutcome:
    """Outcome of a single order submission attempt."""

    status: str  # "accepted", "refused", "dry_run"
    client_order_id: str
    order_id: str | None = None
    reason: str | None = None


def log(message: str) -> None:
    """Print a UTC-timestamped log line."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {message}", flush=True)


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def utc_date_key(dt: datetime) -> str:
    """Return YYYY-MM-DD key for a UTC datetime."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")


def utc_minutes(dt: datetime) -> int:
    """Return minutes since UTC midnight."""
    dt_utc = dt.astimezone(timezone.utc)
    return dt_utc.hour * 60 + dt_utc.minute


def parse_decimal(value: Any, field_name: str) -> Decimal:
    """Parse a value into Decimal with a descriptive error."""
    if value is None or value == "":
        raise ValueError(f"Empty decimal value for {field_name}")
    try:
        dec = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise ValueError(f"Invalid decimal for {field_name}: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite decimal for {field_name}: {value!r}")
    return dec


def parse_env_decimal(name: str, default: Decimal) -> Decimal:
    """Read an optional Decimal environment variable."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return parse_decimal(raw, name)


def parse_env_int(name: str, default: int) -> int:
    """Read an optional integer environment variable."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}: {raw!r}") from exc
    if val <= 0:
        raise ValueError(f"{name} must be positive, got {val}")
    return val


def parse_iso_utc(raw: str, name: str) -> datetime:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime."""
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO-8601 UTC timestamp for {name}: {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_truthy(raw: str) -> bool:
    """Return True for common truthy env flag strings."""
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_config() -> Config:
    """Build runtime Config from environment variables."""
    api_url = (os.environ.get("PREDICTED_API_URL", "").strip() or DEFAULT_API_URL).rstrip("/")
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip()
    state_path = Path(os.environ.get("BOT_STATE", "").strip() or DEFAULT_STATE_PATH)

    symbols_raw = os.environ.get("TRADE_SYMBOLS", "").strip()
    if symbols_raw:
        symbols = tuple(s.strip() for s in symbols_raw.split(",") if s.strip())
    else:
        symbols = DEFAULT_SYMBOLS
    if not symbols:
        raise ValueError("TRADE_SYMBOLS must contain at least one symbol")

    gross_frac = parse_env_decimal("GROSS_FRAC", DEFAULT_GROSS_FRAC)
    if gross_frac <= ZERO or gross_frac > Decimal("1"):
        raise ValueError(f"GROSS_FRAC must be in (0, 1], got {gross_frac}")

    bank_pct = parse_env_decimal("TAKE_PROFIT_PCT", DEFAULT_BANK_PCT)
    cut_pct = parse_env_decimal("STOP_LOSS_PCT", DEFAULT_CUT_PCT)
    trim_frac = parse_env_decimal("TRIM_FRAC", DEFAULT_TRIM_FRAC)
    if bank_pct <= ZERO or cut_pct <= ZERO:
        raise ValueError("TAKE_PROFIT_PCT and STOP_LOSS_PCT must be positive")
    if trim_frac <= ZERO or trim_frac >= Decimal("1"):
        raise ValueError(f"TRIM_FRAC must be in (0, 1), got {trim_frac}")

    max_orders_per_day = parse_env_int("MAX_ORDERS_PER_DAY", DEFAULT_MAX_ORDERS_PER_DAY)
    poll_sec = parse_env_int("POLL_SEC", DEFAULT_POLL_SEC)

    start_eq_raw = os.environ.get("START_EQUITY", "").strip()
    start_equity_override = parse_decimal(start_eq_raw, "START_EQUITY") if start_eq_raw else None
    if start_equity_override is not None and start_equity_override <= ZERO:
        raise ValueError("START_EQUITY must be positive")

    race_end_raw = os.environ.get("RACE_END_UTC", "").strip()
    race_end_utc = parse_iso_utc(race_end_raw, "RACE_END_UTC") if race_end_raw else None

    dry_run = is_truthy(os.environ.get("DRY_RUN", ""))

    return Config(
        api_url=api_url,
        api_key=api_key,
        commit8=commit8,
        state_path=state_path,
        symbols=symbols,
        gross_frac=gross_frac,
        bank_pct=bank_pct,
        cut_pct=cut_pct,
        trim_frac=trim_frac,
        max_orders_per_day=max_orders_per_day,
        poll_sec=poll_sec,
        start_equity_override=start_equity_override,
        race_end_utc=race_end_utc,
        dry_run=dry_run,
    )


def qty_increment(symbol: str) -> Decimal:
    """Return the minimum quantity increment for a perpetual symbol."""
    if symbol in QTY_INCREMENTS:
        return QTY_INCREMENTS[symbol]
    upper = symbol.upper()
    if upper.startswith("BTC"):
        return Decimal("0.00001")
    if upper.startswith("ETH"):
        return Decimal("0.0001")
    if upper.startswith("SOL"):
        return Decimal("0.01")
    return Decimal("0.0001")


def round_down(value: Decimal, step: Decimal) -> Decimal:
    """Round a Decimal down to an exact multiple of step."""
    return value.quantize(step, rounding=ROUND_DOWN)


def format_decimal(value: Decimal, step: Decimal) -> str:
    """Format a Decimal rounded down to step without scientific notation."""
    quantized = round_down(value, step)
    decimals = max(0, -step.as_tuple().exponent)
    return f"{quantized:.{decimals}f}"


def parse_retry_after(header_value: str | None) -> float:
    """Parse numeric Retry-After seconds, falling back to DEFAULT_RETRY_AFTER_SEC."""
    if not header_value:
        return float(DEFAULT_RETRY_AFTER_SEC)
    try:
        seconds = float(header_value.strip())
    except ValueError:
        return float(DEFAULT_RETRY_AFTER_SEC)
    return max(1.0, seconds)


def empty_state() -> dict[str, Any]:
    """Create a fresh persistent bot state dictionary."""
    return {
        "version": 1,
        "next_order_seq": 1,
        "permanent_stop": False,
        "permanent_stop_reason": None,
        "days": {},
    }


def load_state(path: Path) -> dict[str, Any]:
    """Load state JSON from disk, or return an empty state if missing."""
    if not path.exists():
        return empty_state()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"State file {path} must contain a JSON object")
    raw.setdefault("version", 1)
    raw.setdefault("next_order_seq", 1)
    raw.setdefault("permanent_stop", False)
    raw.setdefault("permanent_stop_reason", None)
    raw.setdefault("days", {})
    return raw


def save_state(path: Path, state: dict[str, Any], dry_run: bool) -> None:
    """Atomically persist state JSON to disk (no-op in dry-run mode)."""
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def get_day_state(state: dict[str, Any], date_key: str) -> dict[str, Any]:
    """Get or initialize the state bucket for a UTC calendar date."""
    days = state.setdefault("days", {})
    day = days.setdefault(
        date_key,
        {
            "start_equity": None,
            "stopped": False,
            "stop_reason": None,
            "pending_close_reason": None,
            "orders_count": 0,
            "phases": {
                "open": {},
                "trim": {},
                "close": {},
                "final_guard": {},
            },
            "orders": [],
        },
    )
    day.setdefault("start_equity", None)
    day.setdefault("stopped", False)
    day.setdefault("stop_reason", None)
    day.setdefault("pending_close_reason", None)
    day.setdefault("orders_count", 0)
    phases = day.setdefault("phases", {})
    for phase in ("open", "trim", "close", "final_guard"):
        phases.setdefault(phase, {})
    day.setdefault("orders", [])
    return day


def next_client_order_id(cfg: Config, state: dict[str, Any]) -> str:
    """Allocate and persist the next monotonically increasing mf1.<commit8>.<n> ID."""
    if not cfg.commit8:
        raise ValueError("Missing required environment variable: RACE_COMMIT8")
    seq = int(state.get("next_order_seq", 1))
    if seq < 1:
        seq = 1
    state["next_order_seq"] = seq + 1
    save_state(cfg.state_path, state, cfg.dry_run)
    return f"mf1.{cfg.commit8}.{seq}"


def record_order_event(
    day: dict[str, Any],
    phase: str,
    phase_key: str,
    symbol: str,
    side: str,
    outcome: OrderOutcome,
) -> None:
    """Record an order attempt in the day's phase map and audit log."""
    entry: dict[str, Any] = {
        "client_order_id": outcome.client_order_id,
        "symbol": symbol,
        "side": side,
        "status": outcome.status,
    }
    if outcome.order_id:
        entry["order_id"] = outcome.order_id
    if outcome.reason:
        entry["reason"] = outcome.reason

    day["phases"].setdefault(phase, {})[phase_key] = entry
    day["orders"].append(entry)


class PredictedClient:
    """Minimal stdlib HTTP client for predicted.gg."""

    def __init__(self, api_url: str, api_key: str) -> None:
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key

    def _headers(self, has_body: bool) -> dict[str, str]:
        if not self.api_key:
            raise ValueError("Missing required environment variable: CT_API_KEY")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        if has_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        allow_422: bool = False,
    ) -> tuple[int, Any]:
        """Execute an HTTP request with single 429 retry and optional 422 passthrough."""
        url = f"{self.api_url}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = self._headers(has_body=data is not None)

        for attempt in range(2):
            req = request.Request(url, data=data, headers=headers, method=method)
            try:
                with request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as resp:
                    raw = resp.read().decode("utf-8")
                    return resp.status, (json.loads(raw) if raw else {})
            except error.HTTPError as exc:
                err_text = exc.read().decode("utf-8", errors="replace")
                if exc.code == 429 and attempt == 0:
                    wait_sec = parse_retry_after(exc.headers.get("Retry-After"))
                    log(f"HTTP 429 on {method} {path}; sleeping {wait_sec:.1f}s and retrying once")
                    time.sleep(wait_sec)
                    continue
                if exc.code == 422 and allow_422:
                    try:
                        parsed_err = json.loads(err_text) if err_text else {}
                    except json.JSONDecodeError:
                        parsed_err = {"error": err_text}
                    return 422, parsed_err
                raise RuntimeError(f"{method} {path} failed: HTTP {exc.code}: {err_text}") from exc
            except error.URLError as exc:
                raise RuntimeError(f"{method} {path} network error: {exc.reason}") from exc

        raise RuntimeError(f"{method} {path} failed after retry")

    def get_status(self) -> Any:
        """GET /v1/status."""
        _, data = self._request_json("GET", "/v1/status")
        return data

    def get_account(self) -> Any:
        """GET /v1/account."""
        _, data = self._request_json("GET", "/v1/account")
        return data

    def get_positions(self) -> Any:
        """GET /v1/positions."""
        _, data = self._request_json("GET", "/v1/positions")
        return data

    def get_orders(self, after: int = 0) -> Any:
        """GET /v1/orders?after=<n>."""
        _, data = self._request_json("GET", f"/v1/orders?after={after}")
        return data

    def cancel_order(self, order_id: str) -> Any:
        """DELETE /v1/orders/{id}."""
        _, data = self._request_json("DELETE", f"/v1/orders/{order_id}")
        return data

    def post_order(self, body: dict[str, Any]) -> tuple[int, Any]:
        """POST /v1/orders returning (http_status, parsed_json)."""
        return self._request_json("POST", "/v1/orders", payload=body, allow_422=True)


def extract_equity(account_data: Any) -> Decimal:
    """Extract account equity from /v1/account payload."""
    if not isinstance(account_data, dict):
        raise ValueError(f"Unexpected account payload type: {type(account_data).__name__}")

    candidates = [account_data]
    nested = account_data.get("account")
    if isinstance(nested, dict):
        candidates.append(nested)

    for obj in candidates:
        for key in ("equity", "portfolio_value", "net_liquidation", "nav", "total_equity"):
            if obj.get(key) not in (None, ""):
                return parse_decimal(obj[key], key)

    for obj in candidates:
        if obj.get("cash") not in (None, ""):
            cash = parse_decimal(obj["cash"], "cash")
            mv = parse_decimal(obj.get("market_value", "0"), "market_value")
            return cash + mv

    raise ValueError("Unable to determine equity from /v1/account response")


def extract_positions(positions_data: Any) -> list[Position]:
    """Normalize /v1/positions payload into a list of positive long Positions."""
    if isinstance(positions_data, list):
        items = positions_data
    elif isinstance(positions_data, dict):
        raw_items = (
            positions_data.get("positions")
            or positions_data.get("data")
            or positions_data.get("items")
            or []
        )
        items = raw_items if isinstance(raw_items, list) else []
    else:
        raise ValueError(f"Unexpected positions payload type: {type(positions_data).__name__}")

    positions: list[Position] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol", "")).strip()
        if not symbol:
            continue

        qty_raw = None
        for key in ("qty", "quantity", "size", "position_qty"):
            if item.get(key) not in (None, ""):
                qty_raw = item[key]
                break
        if qty_raw is None:
            continue
        qty = parse_decimal(qty_raw, f"{symbol}.qty")
        if qty <= ZERO:
            continue

        mv: Decimal | None = None
        for key in ("market_value", "notional", "value"):
            if item.get(key) not in (None, ""):
                mv = abs(parse_decimal(item[key], f"{symbol}.{key}"))
                break

        price: Decimal | None = None
        for key in ("mark_price", "current_price", "price", "avg_entry_price"):
            if item.get(key) not in (None, ""):
                price = parse_decimal(item[key], f"{symbol}.{key}")
                break

        if mv is None and price is not None:
            mv = abs(qty * price)
        if price is None and mv is not None and qty > ZERO:
            price = mv / qty

        positions.append(
            Position(
                symbol=symbol,
                qty=qty,
                market_value=mv if mv is not None else ZERO,
                mark_price=price if price is not None else ZERO,
            )
        )
    return positions


def is_perp_position(position: Position, trade_symbols: tuple[str, ...]) -> bool:
    """Return True if a position belongs to the configured universe or is a PERP."""
    return position.symbol in trade_symbols or "-PERP" in position.symbol.upper()


def build_market_order_body(
    client_order_id: str,
    symbol: str,
    side: str,
    *,
    qty: str | None = None,
    notional: str | None = None,
    time_in_force: str = "gtc",
) -> dict[str, str]:
    """Build an API-compliant market order payload with either qty or notional."""
    if (qty is None) == (notional is None):
        raise ValueError("Specify exactly one of qty or notional")
    body: dict[str, str] = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": side,
        "type": "market",
        "time_in_force": time_in_force,
    }
    if qty is not None:
        body["qty"] = qty
    else:
        body["notional"] = notional or ""
    return body


def submit_order(
    cfg: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    day: dict[str, Any],
    symbol: str,
    side: str,
    *,
    qty: str | None = None,
    notional: str | None = None,
) -> OrderOutcome | None:
    """Submit a tagged market order subject to daily cap, dry-run, and 422 handling."""
    if int(day.get("orders_count", 0)) >= cfg.max_orders_per_day:
        log(f"Daily order cap ({cfg.max_orders_per_day}) reached; skipping {side} {symbol}")
        return None

    coid = next_client_order_id(cfg, state)
    body = build_market_order_body(coid, symbol, side, qty=qty, notional=notional)
    day["orders_count"] = int(day.get("orders_count", 0)) + 1

    if cfg.dry_run:
        log(f"DRY_RUN order: {json.dumps(body)}")
        return OrderOutcome(status="dry_run", client_order_id=coid)

    if client is None:
        raise RuntimeError("HTTP client unavailable in live mode")

    save_state(cfg.state_path, state, cfg.dry_run)
    status_code, resp = client.post_order(body)
    if status_code == 422:
        reason = extract_refusal_reason(resp)
        log(f"Order refused (HTTP 422) {coid} {side} {symbol}: {reason}")
        return OrderOutcome(status="refused", client_order_id=coid, reason=reason)

    order_obj = resp.get("order", {}) if isinstance(resp, dict) else {}
    order_id = str(order_obj.get("id", "")) if isinstance(order_obj, dict) else ""
    order_status = str(order_obj.get("status", "accepted")) if isinstance(order_obj, dict) else "accepted"
    log(f"Order accepted {coid} (id={order_id or 'n/a'} status={order_status}) {side} {symbol}")
    return OrderOutcome(status=order_status or "accepted", client_order_id=coid, order_id=order_id or None)


def extract_refusal_reason(resp: Any) -> str:
    """Extract a readable refusal reason from a 422 JSON response."""
    if isinstance(resp, dict):
        for key in ("reason", "message", "error", "code", "detail"):
            val = resp.get(key)
            if val not in (None, ""):
                return str(val)
        return json.dumps(resp)
    return str(resp)


def fetch_snapshot(cfg: Config, client: PredictedClient | None) -> tuple[Decimal, list[Position]]:
    """Fetch equity and open perpetual positions (simulated in DRY_RUN mode)."""
    if cfg.dry_run:
        return DRY_RUN_EQUITY, []
    if client is None:
        raise RuntimeError("HTTP client unavailable in live mode")
    equity = extract_equity(client.get_account())
    all_positions = extract_positions(client.get_positions())
    perp_positions = [p for p in all_positions if is_perp_position(p, cfg.symbols)]
    return equity, perp_positions


def flatten_positions(
    cfg: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    day: dict[str, Any],
    positions: list[Position],
    phase: str,
    reason_label: str,
) -> bool:
    """Sell all non-dust open positions for a close phase.

    Returns True only when every position was accepted (or dry-run) or skipped
    as zero/dust. Failed, refused, or cap-limited positions return False so the
    caller retries on the next tick instead of halting with open perps.
    """
    phase_map = day["phases"].setdefault(phase, {})
    all_resolved = True
    for pos in positions:
        existing = phase_map.get(pos.symbol)
        if isinstance(existing, dict) and is_flatten_resolved_status(str(existing.get("status", ""))):
            continue
        inc = qty_increment(pos.symbol)
        sell_qty = round_down(pos.qty, inc)
        if pos.qty <= ZERO or sell_qty <= ZERO:
            log(f"{reason_label}: {pos.symbol} qty {pos.qty} is zero/dust at step {inc}; skipping")
            phase_map[pos.symbol] = {"symbol": pos.symbol, "side": "sell", "status": "skipped_dust"}
            save_state(cfg.state_path, state, cfg.dry_run)
            continue
        try:
            outcome = submit_order(
                cfg,
                client,
                state,
                day,
                pos.symbol,
                "sell",
                qty=format_decimal(sell_qty, inc),
            )
        except Exception as exc:
            log(f"{reason_label}: flatten error for {pos.symbol}: {exc}; will retry next tick")
            phase_map[pos.symbol] = {
                "symbol": pos.symbol,
                "side": "sell",
                "status": "error",
                "reason": str(exc),
            }
            save_state(cfg.state_path, state, cfg.dry_run)
            all_resolved = False
            continue
        if outcome is None:
            log(f"{reason_label}: daily order cap reached before flattening {pos.symbol}; will retry next tick")
            all_resolved = False
            break
        record_order_event(day, phase, pos.symbol, pos.symbol, "sell", outcome)
        save_state(cfg.state_path, state, cfg.dry_run)
        if not is_flatten_resolved_status(outcome.status):
            log(f"{reason_label}: flatten not accepted for {pos.symbol} (status={outcome.status}); will retry next tick")
            all_resolved = False
    return all_resolved


def maybe_run_open_phase(
    cfg: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    day: dict[str, Any],
    equity: Decimal,
    now_utc: datetime,
) -> None:
    """Open equal-weight basket slices totaling GROSS_FRAC of equity once per day."""
    minutes = utc_minutes(now_utc)
    if not (OPEN_START_MIN <= minutes <= OPEN_END_MIN):
        log(f"Outside open window (00:05-22:30 UTC); holding flat")
        return

    total_notional = equity * cfg.gross_frac
    slice_notional = round_down(total_notional / Decimal(len(cfg.symbols)), CENT)
    if slice_notional <= ZERO:
        log("Computed open slice notional <= 0; skipping open phase")
        return

    open_map = day["phases"].setdefault("open", {})
    notional_str = format_decimal(slice_notional, CENT)
    for symbol in cfg.symbols:
        if symbol in open_map:
            continue
        outcome = submit_order(
            cfg,
            client,
            state,
            day,
            symbol,
            "buy",
            notional=notional_str,
        )
        if outcome is None:
            break
        record_order_event(day, "open", symbol, symbol, "buy", outcome)
        save_state(cfg.state_path, state, cfg.dry_run)


def maybe_run_trim_phase(
    cfg: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    day: dict[str, Any],
    positions: list[Position],
    now_utc: datetime,
) -> None:
    """Once per day during 12:00-13:00 UTC, trim 10% of largest into smallest."""
    minutes = utc_minutes(now_utc)
    if not (TRIM_START_MIN <= minutes < TRIM_END_MIN):
        return

    trim_map = day["phases"].setdefault("trim", {})
    if trim_map.get("done"):
        return

    if len(positions) < 2:
        log("Midday trim skipped: fewer than 2 open positions")
        trim_map["done"] = {"status": "skipped_insufficient_positions"}
        save_state(cfg.state_path, state, cfg.dry_run)
        return

    ranked = sorted(positions, key=lambda p: p.market_value)
    smallest, largest = ranked[0], ranked[-1]
    if smallest.symbol == largest.symbol:
        trim_map["done"] = {"status": "skipped_single_symbol"}
        save_state(cfg.state_path, state, cfg.dry_run)
        return

    sell_key = f"sell:{largest.symbol}"
    buy_key = f"buy:{smallest.symbol}"
    inc = qty_increment(largest.symbol)
    sell_qty = round_down(largest.qty * cfg.trim_frac, inc)
    if sell_qty <= ZERO:
        log(f"Midday trim skipped: {largest.symbol} 10% qty rounds to 0 at step {inc}")
        trim_map["done"] = {"status": "skipped_zero_qty", "symbol": largest.symbol}
        save_state(cfg.state_path, state, cfg.dry_run)
        return

    sell_price = largest.mark_price
    if sell_price <= ZERO and largest.qty > ZERO:
        sell_price = largest.market_value / largest.qty
    buy_notional = round_down(sell_qty * sell_price, CENT) if sell_price > ZERO else ZERO

    sell_outcome: OrderOutcome | None = None
    if sell_key not in trim_map:
        sell_outcome = submit_order(
            cfg,
            client,
            state,
            day,
            largest.symbol,
            "sell",
            qty=format_decimal(sell_qty, inc),
        )
        if sell_outcome is None:
            return
        record_order_event(day, "trim", sell_key, largest.symbol, "sell", sell_outcome)
        save_state(cfg.state_path, state, cfg.dry_run)
        if sell_outcome.status == "refused":
            trim_map["done"] = {"status": "skipped_sell_refused", "symbol": largest.symbol}
            save_state(cfg.state_path, state, cfg.dry_run)
            return
    else:
        existing = trim_map[sell_key]
        if existing.get("status") == "refused":
            trim_map["done"] = {"status": "skipped_sell_refused", "symbol": largest.symbol}
            save_state(cfg.state_path, state, cfg.dry_run)
            return

    if buy_notional > ZERO and buy_key not in trim_map:
        buy_outcome = submit_order(
            cfg,
            client,
            state,
            day,
            smallest.symbol,
            "buy",
            notional=format_decimal(buy_notional, CENT),
        )
        if buy_outcome is None:
            return
        record_order_event(day, "trim", buy_key, smallest.symbol, "buy", buy_outcome)
        save_state(cfg.state_path, state, cfg.dry_run)

    trim_map["done"] = {"status": "completed"}
    save_state(cfg.state_path, state, cfg.dry_run)


def run_tick(cfg: Config) -> None:
    """Execute one strategy evaluation cycle."""
    now_utc = utc_now()
    date_key = utc_date_key(now_utc)
    state = load_state(cfg.state_path)
    day = get_day_state(state, date_key)

    client = None if cfg.dry_run else PredictedClient(cfg.api_url, cfg.api_key)
    equity, positions = fetch_snapshot(cfg, client)

    if cfg.start_equity_override is not None:
        day["start_equity"] = format_decimal(cfg.start_equity_override, CENT)
    elif not day.get("start_equity"):
        day["start_equity"] = format_decimal(equity, CENT)
    save_state(cfg.state_path, state, cfg.dry_run)

    start_equity = parse_decimal(day["start_equity"], "start_equity")
    day_pnl = equity - start_equity
    day_pnl_pct = (day_pnl / start_equity) if start_equity > ZERO else ZERO
    gross_mv = sum((p.market_value for p in positions), ZERO)

    log(
        f"tick date={date_key} dry_run={int(cfg.dry_run)} equity={equity:.2f} "
        f"start={start_equity:.2f} pnl={day_pnl:+.2f} ({day_pnl_pct * 100:+.4f}%) "
        f"positions={len(positions)} gross={gross_mv:.2f} "
        f"orders_today={day['orders_count']}/{cfg.max_orders_per_day}"
    )

    # Final guard: flatten within 6 hours of RACE_END_UTC or after it, and stop permanently
    # only once every position is accepted or skipped as zero/dust.
    if cfg.race_end_utc is not None:
        guard_start = cfg.race_end_utc - timedelta(hours=DEFAULT_FINAL_GUARD_HOURS)
        if now_utc >= guard_start:
            reason = "race_ended" if now_utc >= cfg.race_end_utc else "final_guard_6h"
            if state.get("permanent_stop"):
                log(f"Permanent stop active ({state.get('permanent_stop_reason')}); portfolio is flat")
                return
            if positions:
                log(f"Final guard triggered ({reason}); flattening before permanent stop")
                all_flattened = flatten_positions(cfg, client, state, day, positions, "final_guard", reason)
            else:
                all_flattened = True
            if all_flattened:
                log(f"Final guard complete ({reason}); stopping permanently")
                state["permanent_stop"] = True
                state["permanent_stop_reason"] = reason
                day["stopped"] = True
                day["stop_reason"] = reason
                day["pending_close_reason"] = None
                save_state(cfg.state_path, state, cfg.dry_run)
            else:
                log(f"Final guard flatten incomplete ({reason}); will retry next tick without halting")
            return

    if state.get("permanent_stop"):
        log(f"Permanent stop active ({state.get('permanent_stop_reason')}); no action")
        return

    if day.get("stopped"):
        log(f"Day {date_key} stopped ({day.get('stop_reason')}); waiting for next UTC day")
        return

    # Resume an incomplete bank/cut flatten before evaluating new signals.
    pending_close = day.get("pending_close_reason")
    if pending_close:
        reason = str(pending_close)
        if positions:
            log(f"Retrying incomplete close ({reason}) for {len(positions)} position(s)")
            all_flattened = flatten_positions(cfg, client, state, day, positions, "close", reason)
        else:
            all_flattened = True
        if all_flattened:
            log(f"Close complete ({reason}); stopping for day {date_key}")
            day["stopped"] = True
            day["stop_reason"] = reason
            day["pending_close_reason"] = None
            save_state(cfg.state_path, state, cfg.dry_run)
        else:
            log(f"Close still incomplete ({reason}); will retry next tick")
        return

    # Bank or cut rules when holding positions.
    if positions and day_pnl_pct >= cfg.bank_pct:
        log(f"Bank target hit ({day_pnl_pct * 100:+.4f}% >= +{cfg.bank_pct * 100:.4f}%); closing all")
        if flatten_positions(cfg, client, state, day, positions, "close", "bank"):
            day["stopped"] = True
            day["stop_reason"] = "bank"
            day["pending_close_reason"] = None
        else:
            day["pending_close_reason"] = "bank"
            log("Bank flatten incomplete; keeping bot active to retry next tick")
        save_state(cfg.state_path, state, cfg.dry_run)
        return

    if positions and day_pnl_pct <= -cfg.cut_pct:
        log(f"Cut limit hit ({day_pnl_pct * 100:+.4f}% <= -{cfg.cut_pct * 100:.4f}%); closing all")
        if flatten_positions(cfg, client, state, day, positions, "close", "cut"):
            day["stopped"] = True
            day["stop_reason"] = "cut"
            day["pending_close_reason"] = None
        else:
            day["pending_close_reason"] = "cut"
            log("Cut flatten incomplete; keeping bot active to retry next tick")
        save_state(cfg.state_path, state, cfg.dry_run)
        return

    if not positions:
        maybe_run_open_phase(cfg, client, state, day, equity, now_utc)
        return

    maybe_run_trim_phase(cfg, client, state, day, positions, now_utc)


def run_status(cfg: Config) -> None:
    """Print account, positions, and local state summary."""
    state = load_state(cfg.state_path)
    date_key = utc_date_key(utc_now())
    day = get_day_state(state, date_key)

    if cfg.dry_run:
        equity = DRY_RUN_EQUITY
        positions: list[Position] = []
        log(f"STATUS (DRY_RUN) equity={equity:.2f} positions=0")
    else:
        client = PredictedClient(cfg.api_url, cfg.api_key)
        account = client.get_account()
        equity = extract_equity(account)
        positions = extract_positions(client.get_positions())
        log(f"STATUS equity={equity:.2f} positions={len(positions)}")

    for pos in positions:
        log(
            f"  pos {pos.symbol} qty={pos.qty} market_value={pos.market_value:.2f} "
            f"mark={pos.mark_price}"
        )

    log(
        f"STATE path={cfg.state_path} next_order_seq={state.get('next_order_seq', 1)} "
        f"permanent_stop={state.get('permanent_stop', False)} "
        f"day={date_key} start_equity={day.get('start_equity')} "
        f"stopped={day.get('stopped', False)} stop_reason={day.get('stop_reason')} "
        f"orders_today={day.get('orders_count', 0)}"
    )


def _handle_stop_signal(signum: int, _frame: Any) -> None:
    global _STOP_REQUESTED
    _STOP_REQUESTED = True
    log(f"Received signal {signum}; shutting down after current cycle")


def run_loop(cfg: Config) -> None:
    """Run tick cycles every POLL_SEC until interrupted."""
    signal.signal(signal.SIGINT, _handle_stop_signal)
    signal.signal(signal.SIGTERM, _handle_stop_signal)
    log(
        f"Starting Nusantara Calm Perps loop poll_sec={cfg.poll_sec} "
        f"gross_frac={cfg.gross_frac} dry_run={int(cfg.dry_run)} "
        f"symbols={','.join(cfg.symbols)}"
    )
    while not _STOP_REQUESTED:
        try:
            run_tick(cfg)
        except Exception as exc:
            log(f"Tick error: {exc}")
        if _STOP_REQUESTED:
            break
        remaining = cfg.poll_sec
        while remaining > 0 and not _STOP_REQUESTED:
            step = min(1, remaining)
            time.sleep(step)
            remaining -= step
    log("Loop stopped")


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Nusantara Calm Perps live paper-trading bot for predicted.gg"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("tick", help="Run a single strategy cycle")
    sub.add_parser("run", help="Run continuously every POLL_SEC seconds")
    sub.add_parser("status", help="Print account, positions, and state summary")
    return parser


def main() -> int:
    """CLI entrypoint."""
    args = build_parser().parse_args()
    cfg = load_config()
    if args.command == "tick":
        run_tick(cfg)
    elif args.command == "run":
        run_loop(cfg)
    elif args.command == "status":
        run_status(cfg)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log(f"ERROR: {exc}")
        raise SystemExit(1)
