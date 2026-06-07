"""One-time Plaid Hosted Link server.

Run locally to connect each institution (Chase, Amex, etc.) once.
Open https://localhost:8765/ in a browser and click "Connect". The flow
runs entirely on Plaid's hosted UI (plaid.com) — no iframe, no
cross-origin issues. After completion, Plaid redirects back to a public
HTTPS bouncer (set via PLAID_REDIRECT_URI) which forwards to
https://localhost:8765/oauth, where the access token is fetched and
appended to tokens.json.
"""

import json
import os
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, redirect, request

import plaid
from plaid.api import plaid_api
from plaid.model.country_code import CountryCode
from plaid.model.item_public_token_exchange_request import (
    ItemPublicTokenExchangeRequest,
)
from plaid.model.link_token_create_hosted_link import LinkTokenCreateHostedLink
from plaid.model.link_token_create_request import LinkTokenCreateRequest
from plaid.model.link_token_create_request_user import LinkTokenCreateRequestUser
from plaid.model.link_token_get_request import LinkTokenGetRequest
from plaid.model.link_token_transactions import LinkTokenTransactions
from plaid.model.products import Products

load_dotenv()

ROOT = Path(__file__).parent
TOKENS_PATH = ROOT / "tokens.json"
PENDING_PATH = ROOT / ".pending_link.json"

PLAID_ENV_HOSTS = {
    "sandbox": plaid.Environment.Sandbox,
    "production": plaid.Environment.Production,
}

CLIENT_ID = os.environ["PLAID_CLIENT_ID"]
SECRET = os.environ["PLAID_SECRET"]
ENV = os.environ.get("PLAID_ENV", "production")
REDIRECT_URI = os.environ.get(
    "PLAID_REDIRECT_URI", "https://withrotunda.com/plaid-oauth"
)

config = plaid.Configuration(
    host=PLAID_ENV_HOSTS[ENV],
    api_key={"clientId": CLIENT_ID, "secret": SECRET},
)
client = plaid_api.PlaidApi(plaid.ApiClient(config))

app = Flask(__name__)


def load_tokens() -> list[dict]:
    if TOKENS_PATH.exists():
        return json.loads(TOKENS_PATH.read_text())
    return []


def save_tokens(tokens: list[dict]) -> None:
    TOKENS_PATH.write_text(json.dumps(tokens, indent=2))
    os.chmod(TOKENS_PATH, 0o600)


def write_pending(link_token: str, link_type: str = "banking") -> None:
    PENDING_PATH.write_text(json.dumps({"link_token": link_token, "link_type": link_type}))
    os.chmod(PENDING_PATH, 0o600)


def read_pending() -> tuple[str | None, str]:
    if not PENDING_PATH.exists():
        return None, "banking"
    p = json.loads(PENDING_PATH.read_text())
    return p.get("link_token"), p.get("link_type", "banking")


@app.route("/")
def index():
    tokens = load_tokens()
    if tokens:
        rows = "".join(
            f"<li>{t.get('institution_name', '?')} "
            f"<code style='color:#888'>{t.get('item_id','')[:12]}…</code> "
            f"<small style='color:#aaa'>({t.get('link_type','banking')})</small></li>"
            for t in tokens
        )
        existing = f"<ul>{rows}</ul>"
    else:
        existing = "<p style='color:#777'>No connections yet.</p>"
    btn = "display:inline-block;padding:.8em 1.6em;color:white;text-decoration:none;border-radius:4px;font-size:1em;margin-right:.5em"
    return f"""<!doctype html>
<html><head><title>account_pull</title></head>
<body style="font-family:system-ui;padding:2em;max-width:600px">
<h1>account_pull</h1>
<h2>Connected institutions</h2>
{existing}
<p>
  <a href="/start/banking" style="{btn};background:#0066cc">Connect bank / credit card →</a>
  <a href="/start/investments" style="{btn};background:#7e3aaf">Connect brokerage / retirement →</a>
</p>
<p style="color:#888;font-size:.9em;margin-top:1.5em">Pick the type that matches the institution. Banking covers checking, savings, and credit cards (Chase, AmEx). Investments covers brokerages and retirement accounts (Fidelity, Vanguard, Schwab, etc.).</p>
</body></html>
"""


def _create_link(link_type: str) -> str:
    """Create a Hosted Link token for the given type. Returns hosted_link_url."""
    if link_type == "investments":
        products = [Products("investments")]
        kwargs = {}
    else:  # banking
        products = [Products("transactions")]
        kwargs = {"transactions": LinkTokenTransactions(days_requested=730)}
    req = LinkTokenCreateRequest(
        products=products,
        client_name="account_pull",
        country_codes=[CountryCode("US")],
        language="en",
        user=LinkTokenCreateRequestUser(client_user_id="local-user"),
        redirect_uri=REDIRECT_URI,
        hosted_link=LinkTokenCreateHostedLink(completion_redirect_uri=REDIRECT_URI),
        **kwargs,
    )
    resp = client.link_token_create(req)
    write_pending(resp["link_token"], link_type)
    return resp["hosted_link_url"]


@app.route("/start/<link_type>")
def start(link_type: str):
    if link_type not in ("banking", "investments"):
        return "Unknown link type", 400
    return redirect(_create_link(link_type), code=302)


# Back-compat: old /start path defaults to banking
@app.route("/start")
def start_default():
    return redirect(_create_link("banking"), code=302)


def _extract_result(session: dict) -> tuple[str, dict] | None:
    """Pull (public_token, institution) from a finished session, or None."""
    on_success = session.get("on_success")
    if on_success and on_success.get("public_token"):
        meta = on_success.get("metadata") or {}
        return on_success["public_token"], meta.get("institution") or {}
    results = session.get("results") or {}
    items = results.get("item_add_results") or []
    if items and items[0].get("public_token"):
        return items[0]["public_token"], items[0].get("institution") or {}
    return None


@app.route("/oauth")
def oauth_callback():
    """Plaid redirected here after Hosted Link completion. Exchange and save."""
    link_token, link_type = read_pending()
    if not link_token:
        return _page("No pending link found. <a href='/'>Start over</a>."), 400

    get_resp = client.link_token_get(LinkTokenGetRequest(link_token=link_token))
    sessions = [s.to_dict() for s in get_resp["link_sessions"]]
    if not sessions:
        return _page(
            f"Link not yet completed. Plaid query string: <code>{request.query_string.decode()}</code><br><a href='/'>Back</a>"
        ), 400

    # Take most recent finished session
    finished = [s for s in sessions if s.get("finished_at")]
    if not finished:
        return _page("No finished sessions found. <a href='/'>Try again</a>."), 400
    session = finished[-1]

    extracted = _extract_result(session)
    if not extracted:
        exit_info = session.get("exit") or session.get("on_exit") or "(no detail)"
        return _page(
            f"Link session finished without a public_token. Exit: <pre>{exit_info}</pre> <a href='/'>Try again</a>"
        ), 400

    public_token, institution = extracted
    exch = client.item_public_token_exchange(
        ItemPublicTokenExchangeRequest(public_token=public_token)
    )
    tokens = load_tokens()
    tokens.append(
        {
            "item_id": exch["item_id"],
            "access_token": exch["access_token"],
            "institution_id": institution.get("institution_id"),
            "institution_name": institution.get("name", "unknown"),
            "link_type": link_type,
            "cursor": None,
        }
    )
    save_tokens(tokens)
    PENDING_PATH.unlink(missing_ok=True)
    return _page(
        f"<h2>✓ Connected: {institution.get('name','unknown')}</h2>"
        "<p>Access token saved.</p>"
        "<p><a href='/'>Connect another account</a></p>"
    )


def _page(body_html: str) -> str:
    return (
        '<!doctype html><html><body style="font-family:system-ui;padding:2em;max-width:600px">'
        + body_html
        + "</body></html>"
    )


if __name__ == "__main__":
    port = int(os.environ.get("PLAID_LINK_PORT", "8765"))
    # Self-signed adhoc cert: bouncer at withrotunda.com redirects to
    # https://localhost so the local server has to be HTTPS too.
    app.run(host="127.0.0.1", port=port, debug=False, ssl_context="adhoc")
