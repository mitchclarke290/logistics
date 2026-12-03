#!/usr/bin/env python3
"""Prove Google Ads and Meta credentials without mutating either platform."""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from google_inventory import PROD_MCC, build_client, gaql

WORKSPACE = Path(__file__).resolve().parent.parent
RUNS = WORKSPACE / "runs"
MEMORY = WORKSPACE / "memory"


def load_meta_token() -> str:
    token = os.environ.get("META_ACCESS_TOKEN", "").strip()
    if token:
        return token
    env_file = Path.home() / ".openclaw" / ".env"
    for line in env_file.read_text().splitlines():
        if line.startswith("META_ACCESS_TOKEN="):
            token = line.split("=", 1)[1].strip().strip('"')
            if token:
                return token
    raise SystemExit("META_ACCESS_TOKEN is not set")


def meta_accounts() -> list[dict]:
    token = load_meta_token()
    fields = "id,account_id,name,account_status,disable_reason,spend_cap,amount_spent,balance,currency"
    query = urllib.parse.urlencode({"fields": fields, "limit": "3"})
    request = urllib.request.Request(
        f"https://graph.facebook.com/v25.0/me/adaccounts?{query}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.loads(response.read().decode())
    return payload.get("data") or []


def google_clients() -> list[dict]:
    client = build_client(PROD_MCC)
    rows = gaql(
        client,
        PROD_MCC,
        """
        SELECT
          customer_client.id,
          customer_client.descriptive_name,
          customer_client.level
        FROM customer_client
        WHERE customer_client.level <= 1
        LIMIT 3
        """,
    )
    return [
        {
            "id": str(row.customer_client.id),
            "name": row.customer_client.descriptive_name,
            "level": int(row.customer_client.level),
        }
        for row in rows
    ]


def main() -> None:
    RUNS.mkdir(parents=True, exist_ok=True)
    MEMORY.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d-%H%M")
    meta = meta_accounts()
    google = google_clients()
    report = {
        "checked_at": datetime.now(ZoneInfo("America/New_York")).isoformat(),
        "meta_accounts_seen": len(meta),
        "google_clients_seen": len(google),
        "meta_sample": [
            {"id": row.get("id"), "name": row.get("name"), "account_status": row.get("account_status")}
            for row in meta
        ],
        "google_sample": google,
    }
    run_path = RUNS / f"{stamp}-auth-check.json"
    memory_path = MEMORY / "last-auth.json"
    text = json.dumps(report, indent=2) + "\n"
    run_path.write_text(text)
    memory_path.write_text(text)
    print(f"meta={len(meta)} google={len(google)} wrote {run_path}")


if __name__ == "__main__":
    main()
