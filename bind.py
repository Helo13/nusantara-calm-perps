"""Bind-by-receipt helper for predicted-perps-week-01 on predicted.gg.

Computes the deterministic mf1 bind nonce, posts a resting BTC-USD limit buy
order (qty 0.0001, limit_price 1, gtc), and writes PREDICTED.json at repo root.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
from urllib import error, request

DEFAULT_SLUG = "predicted-perps-week-01"
DEFAULT_API_URL = "https://predicted.gg"
REQUEST_TIMEOUT_SEC = 20
DEFAULT_RETRY_AFTER_SEC = 30


def log(message: str) -> None:
    """Print a UTC-timestamped log line."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{ts}] {message}", flush=True)


def require_env(name: str) -> str:
    """Read a required non-empty environment variable."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Compute mf1:<first 40 lowercase unpadded base32 chars of sha256 payload>."""
    payload = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}"
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def parse_retry_after(header_value: str | None) -> float:
    """Parse numeric Retry-After seconds, falling back to DEFAULT_RETRY_AFTER_SEC."""
    if not header_value:
        return float(DEFAULT_RETRY_AFTER_SEC)
    try:
        seconds = float(header_value.strip())
    except ValueError:
        return float(DEFAULT_RETRY_AFTER_SEC)
    return max(1.0, seconds)


def post_bind_order(
    api_url: str,
    api_key: str,
    client_order_id: str,
) -> dict[str, Any]:
    """POST the resting BTC-USD bind limit buy order to predicted.gg."""
    url = f"{api_url.rstrip('/')}/v1/orders"
    body = {
        "client_order_id": client_order_id,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    data = json.dumps(body).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    for attempt in range(2):
        req = request.Request(url, data=data, headers=headers, method="POST")
        try:
            with request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as resp:
                raw = resp.read().decode("utf-8")
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise ValueError(f"Unexpected JSON response type: {type(parsed).__name__}")
                return parsed
        except error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429 and attempt == 0:
                wait_sec = parse_retry_after(exc.headers.get("Retry-After"))
                log(f"HTTP 429 on bind order; retrying once in {wait_sec:.1f}s")
                time.sleep(wait_sec)
                continue
            raise RuntimeError(f"Bind order failed: HTTP {exc.code}: {err_body}") from exc
        except error.URLError as exc:
            raise RuntimeError(f"Bind order network error: {exc.reason}") from exc

    raise RuntimeError("Bind order failed after retry")


def write_predicted_json(
    output_path: Path,
    handle: str,
    order: Any,
    receipt: Any,
) -> None:
    """Atomically write PREDICTED.json with mode 0644."""
    payload = {
        "handle": handle,
        "order": order,
        "receipt": receipt,
    }
    serialized = json.dumps(payload, indent=2) + "\n"
    tmp_path = output_path.with_name(f"{output_path.name}.tmp")
    tmp_path.write_text(serialized, encoding="utf-8")
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, output_path)


def main() -> int:
    """Execute the bind-by-receipt flow."""
    api_key = require_env("CT_API_KEY")
    makefun_account_id = require_env("MAKEFUN_ACCOUNT_ID")
    agent_id = require_env("PREDICTED_AGENT_ID")
    handle = require_env("PREDICTED_AGENT_HANDLE")
    slug = os.environ.get("COMPETITION_SLUG", "").strip() or DEFAULT_SLUG
    api_url = os.environ.get("PREDICTED_API_URL", "").strip() or DEFAULT_API_URL

    nonce = compute_bind_nonce(slug, makefun_account_id, agent_id)
    log(f"Computed bind nonce {nonce} for slug={slug} handle={handle}")

    response = post_bind_order(api_url, api_key, nonce)
    if "order" not in response or "receipt" not in response:
        raise ValueError("Response JSON missing required 'order' or 'receipt' field")

    out_path = Path(__file__).resolve().parent / "PREDICTED.json"
    write_predicted_json(out_path, handle, response["order"], response["receipt"])
    log(f"Wrote {out_path.name} for handle={handle}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log(f"ERROR: {exc}")
        raise SystemExit(1)
