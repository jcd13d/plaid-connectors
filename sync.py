"""Daily transaction sync.

Reads tokens.json, calls /transactions/sync per institution using the saved
cursor, and appends new transactions to data/YYYY-MM.csv (one row per txn,
filed by transaction date). Modified/removed transactions are appended to
data/_changes.log for later review.
"""

import csv
import json
import logging
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

import plaid
from plaid.api import plaid_api
from plaid.model.transactions_sync_request import TransactionsSyncRequest

load_dotenv()

ROOT = Path(__file__).parent
TOKENS_PATH = ROOT / "tokens.json"
DATA_DIR = ROOT / "data"
LOG_PATH = ROOT / "sync.log"

CSV_FIELDS = [
    "transaction_id",
    "account_id",
    "institution_name",
    "date",
    "authorized_date",
    "name",
    "merchant_name",
    "amount",
    "iso_currency_code",
    "pending",
    "pfc_primary",
    "pfc_detailed",
    "payment_channel",
    "transaction_type",
]

PLAID_ENV_HOSTS = {
    "sandbox": plaid.Environment.Sandbox,
    "production": plaid.Environment.Production,
}


def setup_logging() -> None:
    logging.basicConfig(
        filename=LOG_PATH,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    # Also echo to stderr so cron mail catches errors
    logging.getLogger().addHandler(logging.StreamHandler(sys.stderr))


def make_client() -> plaid_api.PlaidApi:
    config = plaid.Configuration(
        host=PLAID_ENV_HOSTS[os.environ.get("PLAID_ENV", "production")],
        api_key={
            "clientId": os.environ["PLAID_CLIENT_ID"],
            "secret": os.environ["PLAID_SECRET"],
        },
    )
    return plaid_api.PlaidApi(plaid.ApiClient(config))


def flatten(txn, institution_name: str) -> dict:
    pfc = txn.get("personal_finance_category") or {}
    return {
        "transaction_id": txn["transaction_id"],
        "account_id": txn["account_id"],
        "institution_name": institution_name,
        "date": str(txn["date"]),
        "authorized_date": str(txn.get("authorized_date") or ""),
        "name": txn.get("name", ""),
        "merchant_name": txn.get("merchant_name") or "",
        "amount": txn["amount"],
        "iso_currency_code": txn.get("iso_currency_code") or "",
        "pending": txn.get("pending", False),
        "pfc_primary": pfc.get("primary", "") if pfc else "",
        "pfc_detailed": pfc.get("detailed", "") if pfc else "",
        "payment_channel": txn.get("payment_channel", ""),
        "transaction_type": txn.get("transaction_type", ""),
    }


def append_rows(rows: list[dict]) -> int:
    """Append rows to monthly CSVs keyed off transaction date. Returns total written."""
    DATA_DIR.mkdir(exist_ok=True)
    by_month: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        ym = r["date"][:7]  # YYYY-MM
        by_month[ym].append(r)

    written = 0
    for ym, batch in by_month.items():
        path = DATA_DIR / f"{ym}.csv"
        new_file = not path.exists()
        with path.open("a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            if new_file:
                w.writeheader()
            for r in batch:
                w.writerow(r)
                written += 1
    return written


def log_changes(institution_name: str, modified: list, removed: list) -> None:
    if not modified and not removed:
        return
    DATA_DIR.mkdir(exist_ok=True)
    with (DATA_DIR / "_changes.log").open("a") as f:
        ts = datetime.now(timezone.utc).isoformat()
        for txn in modified:
            f.write(
                f"{ts}\t{institution_name}\tMODIFIED\t{txn['transaction_id']}\t{txn.get('name','')}\t{txn['amount']}\n"
            )
        for txn in removed:
            f.write(
                f"{ts}\t{institution_name}\tREMOVED\t{txn['transaction_id']}\n"
            )


def sync_item(client: plaid_api.PlaidApi, item: dict) -> tuple[int, int, int]:
    """Sync one institution. Returns (added, modified, removed) counts."""
    cursor = item.get("cursor")
    institution = item.get("institution_name", "unknown")
    added_total: list[dict] = []
    modified_total: list = []
    removed_total: list = []
    has_more = True

    while has_more:
        kwargs = {"access_token": item["access_token"]}
        if cursor:
            kwargs["cursor"] = cursor
        resp = client.transactions_sync(TransactionsSyncRequest(**kwargs))
        added_total.extend(flatten(t.to_dict(), institution) for t in resp["added"])
        modified_total.extend(t.to_dict() for t in resp["modified"])
        removed_total.extend(t.to_dict() for t in resp["removed"])
        cursor = resp["next_cursor"]
        has_more = resp["has_more"]

    # Write CSV first; only persist cursor on success so a crash mid-write
    # leads to a replay rather than missed transactions.
    append_rows(added_total)
    log_changes(institution, modified_total, removed_total)
    item["cursor"] = cursor
    return len(added_total), len(modified_total), len(removed_total)


def main() -> int:
    setup_logging()
    if not TOKENS_PATH.exists():
        logging.error("tokens.json not found — run link_server.py first")
        return 1

    tokens = json.loads(TOKENS_PATH.read_text())
    if not tokens:
        logging.error("no items in tokens.json")
        return 1

    client = make_client()
    rc = 0
    for item in tokens:
        # Investments items don't support /transactions/sync — skip
        if item.get("link_type") == "investments":
            logging.info("%s: skipped (investments — use snapshot.py instead)", item.get("institution_name"))
            continue
        try:
            a, m, r = sync_item(client, item)
            logging.info(
                "%s: +%d added, ~%d modified, -%d removed",
                item.get("institution_name"),
                a,
                m,
                r,
            )
        except plaid.ApiException as e:
            logging.error(
                "%s: Plaid API error: %s",
                item.get("institution_name"),
                e.body,
            )
            rc = 2
        except Exception:
            logging.exception("%s: unhandled error", item.get("institution_name"))
            rc = 2

    # Persist updated cursors regardless of partial failures
    TOKENS_PATH.write_text(json.dumps(tokens, indent=2))
    os.chmod(TOKENS_PATH, 0o600)
    return rc


if __name__ == "__main__":
    sys.exit(main())
