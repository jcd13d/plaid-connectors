"""On-demand investment & balance snapshot.

For each investments-type item in tokens.json, pulls:
  - Account balances (current + available where applicable)
  - Holdings (security-level positions, quantities, market values)

Writes a timestamped JSON to data/snapshots/YYYY-MM-DD.json plus a
human-readable Markdown summary to data/snapshots/YYYY-MM-DD.md.

Run on demand or via cron (monthly is plenty — retirement balances
move slowly).
"""

import json
import os
import sys
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

import plaid
from plaid.api import plaid_api
from plaid.model.accounts_balance_get_request import AccountsBalanceGetRequest
from plaid.model.investments_holdings_get_request import InvestmentsHoldingsGetRequest

load_dotenv()

ROOT = Path(__file__).parent
TOKENS_PATH = ROOT / "tokens.json"
SNAPSHOT_DIR = ROOT / "data" / "snapshots"

PLAID_ENV_HOSTS = {
    "sandbox": plaid.Environment.Sandbox,
    "production": plaid.Environment.Production,
}


def make_client() -> plaid_api.PlaidApi:
    config = plaid.Configuration(
        host=PLAID_ENV_HOSTS[os.environ.get("PLAID_ENV", "production")],
        api_key={
            "clientId": os.environ["PLAID_CLIENT_ID"],
            "secret": os.environ["PLAID_SECRET"],
        },
    )
    return plaid_api.PlaidApi(plaid.ApiClient(config))


def snapshot_investments(client, item: dict) -> dict:
    """Pull balances + holdings for a single investments-type item."""
    inst = item.get("institution_name", "unknown")

    # Balances
    bal_resp = client.accounts_balance_get(
        AccountsBalanceGetRequest(access_token=item["access_token"])
    )
    accounts = [a.to_dict() for a in bal_resp["accounts"]]

    # Holdings
    h_resp = client.investments_holdings_get(
        InvestmentsHoldingsGetRequest(access_token=item["access_token"])
    )
    holdings = [h.to_dict() for h in h_resp["holdings"]]
    securities = {s["security_id"]: s.to_dict() for s in h_resp["securities"]}

    # Decorate holdings with security info for human-readable output
    enriched_holdings = []
    for h in holdings:
        sec = securities.get(h["security_id"], {})
        enriched_holdings.append({
            "account_id": h["account_id"],
            "ticker": sec.get("ticker_symbol") or "",
            "name": sec.get("name") or "",
            "type": sec.get("type") or "",
            "quantity": h["quantity"],
            "price": h["institution_price"],
            "value": h["institution_value"],
            "cost_basis": h.get("cost_basis"),
        })

    return {
        "institution_name": inst,
        "item_id": item["item_id"],
        "accounts": [
            {
                "account_id": a["account_id"],
                "name": a.get("name") or a.get("official_name"),
                "type": str(a.get("type") or ""),
                "subtype": str(a.get("subtype") or ""),
                "current_balance": (a.get("balances") or {}).get("current"),
                "available_balance": (a.get("balances") or {}).get("available"),
            }
            for a in accounts
        ],
        "holdings": enriched_holdings,
    }


def snapshot_banking(client, item: dict) -> dict:
    """Just balance snapshot for banking-type items."""
    inst = item.get("institution_name", "unknown")
    resp = client.accounts_balance_get(
        AccountsBalanceGetRequest(access_token=item["access_token"])
    )
    accounts = [a.to_dict() for a in resp["accounts"]]
    return {
        "institution_name": inst,
        "item_id": item["item_id"],
        "accounts": [
            {
                "account_id": a["account_id"],
                "name": a.get("name") or a.get("official_name"),
                "type": str(a.get("type") or ""),
                "subtype": str(a.get("subtype") or ""),
                "current_balance": (a.get("balances") or {}).get("current"),
                "available_balance": (a.get("balances") or {}).get("available"),
                "limit": (a.get("balances") or {}).get("limit"),
            }
            for a in accounts
        ],
    }


def write_markdown(out_path: Path, snapshot: dict) -> None:
    """Generate a human-readable summary alongside the JSON."""
    lines = [f"# Account Snapshot — {snapshot['date']}", ""]
    grand_total = 0.0
    for item in snapshot["items"]:
        lines.append(f"## {item['institution_name']}")
        lines.append("")
        # Accounts table
        lines.append("| Account | Type | Current | Available | Limit |")
        lines.append("|---|---|---|---|---|")
        for a in item["accounts"]:
            cur = f"${a['current_balance']:,.2f}" if a.get("current_balance") is not None else "—"
            avail = f"${a['available_balance']:,.2f}" if a.get("available_balance") is not None else "—"
            lim = f"${a.get('limit'):,.2f}" if a.get("limit") is not None else "—"
            lines.append(f"| {a['name'] or '?'} | {a['subtype']} | {cur} | {avail} | {lim} |")
            if a["type"] == "depository" or a["type"] == "investment":
                grand_total += a.get("current_balance") or 0
        lines.append("")
        # Holdings (if investments)
        if item.get("holdings"):
            lines.append("### Holdings")
            lines.append("| Ticker | Name | Type | Qty | Price | Value |")
            lines.append("|---|---|---|---|---|---|")
            for h in sorted(item["holdings"], key=lambda x: -(x.get("value") or 0)):
                lines.append(
                    f"| {h['ticker'] or '—'} | {h['name'][:40]} | {h['type']} | "
                    f"{h['quantity']:,.2f} | ${h['price']:,.2f} | ${h['value']:,.2f} |"
                )
            lines.append("")
    lines.append(f"## Grand total (depository + investment)")
    lines.append("")
    lines.append(f"**${grand_total:,.2f}** across all accounts.")
    out_path.write_text("\n".join(lines))


def main() -> int:
    if not TOKENS_PATH.exists():
        print("tokens.json not found", file=sys.stderr)
        return 1
    tokens = json.loads(TOKENS_PATH.read_text())
    if not tokens:
        print("no items in tokens.json", file=sys.stderr)
        return 1

    client = make_client()
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)

    snapshot = {"date": date.today().isoformat(), "items": []}
    for item in tokens:
        kind = item.get("link_type", "banking")
        try:
            if kind == "investments":
                data = snapshot_investments(client, item)
            else:
                data = snapshot_banking(client, item)
            data["link_type"] = kind
            snapshot["items"].append(data)
            print(f"✓ {item['institution_name']} ({kind})")
        except plaid.ApiException as e:
            print(f"✗ {item['institution_name']} ({kind}): {e.body}", file=sys.stderr)
        except Exception as e:
            print(f"✗ {item['institution_name']} ({kind}): {e}", file=sys.stderr)

    json_path = SNAPSHOT_DIR / f"{snapshot['date']}.json"
    json_path.write_text(json.dumps(snapshot, indent=2, default=str))
    os.chmod(json_path, 0o600)

    md_path = SNAPSHOT_DIR / f"{snapshot['date']}.md"
    write_markdown(md_path, snapshot)
    print(f"\nWrote {json_path}")
    print(f"Wrote {md_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
