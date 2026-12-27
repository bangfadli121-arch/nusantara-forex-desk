"""Bind-by-receipt helper for Nusantara Forex Desk (predicted-forex-week-01).

Places one far-below-touch resting BTC-USD limit buy carrying the
deterministic make.fun bind nonce and writes PREDICTED.json next to this file.
The order is taken around the clock and never fills, so it adds no fill.

Environment (never commit keys):
  PREDICTED_CREDS     Path to a JSON file holding api_key / agent_id / handle
                      (or set CT_API_KEY, PREDICTED_AGENT_ID,
                      PREDICTED_AGENT_HANDLE individually)
  MAKEFUN_ACCOUNT_ID  Your make.fun account id
  PREDICTED_API_URL   API base, default https://api.predicted.gg
  COMPETITION_SLUG    Default predicted-forex-week-01
  PREDICTED_OUT       Output path, default ./PREDICTED.json

Transport is curl via subprocess: urllib against api.predicted.gg is
unreliable on the machine this runs on (truncated reads).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path


def bind_nonce(slug: str, account_id: str, agent_id: str) -> str:
    preimage = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}".encode()
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "mf1:" + encoded[:40]


def load_credentials() -> dict:
    creds: dict = {}
    path = os.environ.get("PREDICTED_CREDS", "").strip()
    if path:
        creds = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    return {
        "api_key": os.environ.get("CT_API_KEY", "").strip() or creds.get("api_key", ""),
        "agent_id": os.environ.get("PREDICTED_AGENT_ID", "").strip() or creds.get("agent_id", ""),
        "handle": os.environ.get("PREDICTED_AGENT_HANDLE", "").strip() or creds.get("handle", ""),
    }


def post_order(base: str, api_key: str, payload: dict) -> tuple[int, dict]:
    proc = subprocess.run(
        [
            "curl", "-sS", "-m", "30", "-A", "nusantara-forex-desk",
            "-w", "\n%{http_code}", "-X", "POST", f"{base}/v1/orders",
            "-H", f"Authorization: Bearer {api_key}",
            "-H", "Content-Type: application/json",
            "--data-binary", json.dumps(payload),
        ],
        capture_output=True, text=True, timeout=45,
    )
    body, _, code = proc.stdout.rpartition("\n")
    return int(code or 0), json.loads(body) if body.strip() else {}


def main() -> int:
    creds = load_credentials()
    account_id = os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip()
    missing = [k for k, v in {**creds, "MAKEFUN_ACCOUNT_ID": account_id}.items() if not v]
    if missing:
        print(f"missing: {', '.join(missing)}", file=sys.stderr)
        return 1
    base = (os.environ.get("PREDICTED_API_URL") or "https://api.predicted.gg").rstrip("/")
    slug = os.environ.get("COMPETITION_SLUG", "predicted-forex-week-01")
    nonce = bind_nonce(slug, account_id, creds["agent_id"])
    payload = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    status, accepted = post_order(base, creds["api_key"], payload)
    order, receipt = accepted.get("order"), accepted.get("receipt")
    if status not in (200, 201, 202) or not isinstance(order, dict) or not isinstance(receipt, dict):
        print(f"bind failed: HTTP {status} {json.dumps(accepted)[:400]}", file=sys.stderr)
        return 1
    out = Path(os.environ.get("PREDICTED_OUT", str(Path(__file__).with_name("PREDICTED.json"))))
    out.write_text(
        json.dumps({"handle": creds["handle"], "order": order, "receipt": receipt}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"bind ok: @{creds['handle']} order {order.get('id')} status {order.get('status')} -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
