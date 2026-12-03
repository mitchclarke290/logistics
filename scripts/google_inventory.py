#!/usr/bin/env python3
"""Read-only Google Ads inventory for a single customer. Never calls Meta."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent.parent
RUNS = WORKSPACE / "runs"
ADC_DEFAULT = "/Users/mitchellclarke/.config/gcloud/application_default_credentials.json"
PROD_MCC = "5671434588"


def digits_only(value: str) -> str:
    return "".join(ch for ch in (value or "") if ch.isdigit())


def load_developer_token() -> str:
    token = os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN", "").strip()
    if token:
        return token
    env_file = Path.home() / ".openclaw" / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if line.startswith("GOOGLE_ADS_DEVELOPER_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"')
    sys.exit("GOOGLE_ADS_DEVELOPER_TOKEN not set (env or ~/.openclaw/.env)")


def build_client(login_customer_id: str):
    from google.ads.googleads.client import GoogleAdsClient
    import google.auth

    login = digits_only(login_customer_id)
    if len(login) != 10:
        sys.exit(f"login_customer_id must be 10 digits, got {login_customer_id!r}")
    os.environ.setdefault("GOOGLE_APPLICATION_CREDENTIALS", ADC_DEFAULT)
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/adwords"])
    return GoogleAdsClient(
        credentials=creds,
        developer_token=load_developer_token(),
        login_customer_id=login,
        use_proto_plus=True,
    )


def gaql(client, customer_id: str, query: str):
    svc = client.get_service("GoogleAdsService")
    rows = []
    for batch in svc.search_stream(customer_id=digits_only(customer_id), query=query):
        rows.extend(batch.results)
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Export Google Ads campaign inventory. Read-only.")
    parser.add_argument("--customer", help="Google Ads customer id to inventory. Omit to list MCC clients.")
    parser.add_argument("--login", default=PROD_MCC, help="Manager account id. Default is the prod MCC.")
    parser.add_argument("--out", help="Output JSON path under runs/")
    args = parser.parse_args()
    if args.customer and args.customer.strip().startswith("act_"):
        sys.exit("Refusing a Meta ad account id. Google inventory stays on Google Ads customer ids.")
    client = build_client(args.login)
    RUNS.mkdir(parents=True, exist_ok=True)
    if not args.customer:
        rows = gaql(
            client,
            digits_only(args.login),
            """
            SELECT
              customer_client.id,
              customer_client.descriptive_name,
              customer_client.level,
              customer_client.status
            FROM customer_client
            WHERE customer_client.level <= 1
            LIMIT 5
            """,
        )
        payload = {
            "platform": "google",
            "login_customer_id": digits_only(args.login),
            "clients": [
                {
                    "id": str(row.customer_client.id),
                    "name": row.customer_client.descriptive_name,
                    "level": int(row.customer_client.level),
                    "status": row.customer_client.status.name,
                }
                for row in rows
            ],
        }
    else:
        customer = digits_only(args.customer)
        if len(customer) != 10:
            sys.exit(f"Google customer id must be 10 digits, got {args.customer!r}")
        rows = gaql(
            client,
            customer,
            """
            SELECT
              campaign.id,
              campaign.name,
              campaign.status,
              campaign.advertising_channel_type
            FROM campaign
            WHERE campaign.status != 'REMOVED'
            LIMIT 50
            """,
        )
        payload = {
            "platform": "google",
            "login_customer_id": digits_only(args.login),
            "customer_id": customer,
            "campaigns": [
                {
                    "id": str(row.campaign.id),
                    "name": row.campaign.name,
                    "status": row.campaign.status.name,
                    "channel": row.campaign.advertising_channel_type.name,
                }
                for row in rows
            ],
        }
    out = Path(args.out) if args.out else RUNS / (
        "google-clients.json" if not args.customer else f"google-inventory-{digits_only(args.customer)}.json"
    )
    if not str(out).startswith(str(RUNS)):
        sys.exit("Refusing to write inventory outside runs/")
    out.write_text(json.dumps(payload, indent=2) + "\n")
    count = len(payload.get("clients") or payload.get("campaigns") or [])
    print(f"Wrote {count} rows to {out}")


if __name__ == "__main__":
    main()
