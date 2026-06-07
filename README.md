# account_pull

Daily Plaid sync of credit card / bank transactions. Pulls real transaction history via Plaid's `/transactions/sync` API and appends it to monthly CSVs in `data/`. Designed for personal use — runs as a daily cron on a single laptop, no cloud, no third-party tracking.

---

## Where we left off (2026-05-03)

**Status: blocked on Plaid OAuth registration propagation.**

Pipeline is fully built and validated up to Plaid's side. The first link attempt with Chase returned:

```
INSTITUTION_REGISTRATION_REQUIRED
not yet registered to create items for this institution.
... if Production access was recently granted, registration may still
be in process and can take up to 24 hours to complete.
```

This is on Plaid's backend, not ours. Resume when the dashboard at https://dashboard.plaid.com/activity/status/oauth-institutions shows Chase + Amex as registered (typically within 24 hours of getting the Trial Plan).

### Quick resume checklist

```sh
# 1. Confirm Plaid registered the institutions:
open https://dashboard.plaid.com/activity/status/oauth-institutions

# 2. Start the link server:
cd /Users/justindiemmanuele/Documents/projects/account_pull
.venv/bin/python link_server.py

# 3. Open in browser, click through cert warning once:
open https://localhost:8765/

# 4. Click "Connect a new account" — flow opens on plaid.com
#    Run through Chase, then repeat for Amex (and any others).
#    tokens.json grows by one entry per success.

# 5. First sync (pulls ~24 months of history):
.venv/bin/python sync.py
ls data/

# 6. Daily cron:
crontab -e
# Add this line:
# 0 6 * * * /Users/justindiemmanuele/Documents/projects/account_pull/.venv/bin/python /Users/justindiemmanuele/Documents/projects/account_pull/sync.py
```

---

## How it works

### Components

```
┌──────────────────────┐       ┌─────────────────────┐
│  account_pull/       │       │  rotundasite/       │
│  (this project)      │       │  (separate repo)    │
│                      │       │                     │
│  link_server.py ─────┼──┐    │  site/public/       │
│  sync.py ────────────┼─ │    │   plaid-oauth.html  │
│  tokens.json         │  │    │   (HTTPS bouncer)   │
│  data/YYYY-MM.csv    │  │    └────────┬────────────┘
└──────────────────────┘  │             │
                          │             │ deploys via
                          │             ▼
                          │    ┌─────────────────────┐
                          └────│ withrotunda.com     │
                               │ /plaid-oauth        │
                               │ (Cloudflare Pages)  │
                               └─────────────────────┘
```

### The bouncer pattern (why it exists)

Plaid Production rejects `http://localhost` redirect URIs — they must be HTTPS on a real domain. So we host a tiny static HTML page at `https://withrotunda.com/plaid-oauth` (in the `rotundasite` repo, deploys via Cloudflare Pages) that simply forwards Plaid's OAuth callback to `https://localhost:8765/oauth`. The page is `noindex,nofollow`, has no analytics, and doesn't see any sensitive data — just short-lived Plaid session IDs.

The bouncer file: `/Users/justindiemmanuele/Documents/projects/rotundasite/site/public/plaid-oauth.html`

### Why Hosted Link instead of embedded Plaid Link

We started with embedded Plaid Link (the standard flow where Plaid Link runs as an iframe inside our page). Hit two issues in succession:

1. **Cross-protocol block (Safari)**: Plaid's HTTPS iframe couldn't talk to our HTTP localhost parent. Fixed by serving the local Flask app over HTTPS via an adhoc self-signed cert.
2. **Cross-origin block (still Safari, also flaky in Chrome)**: Even with both HTTPS, Safari's stricter same-origin policy blocked Plaid Link's iframe from communicating with the localhost parent.

Refactored to **Plaid Hosted Link** — Plaid hosts the entire link UI on `secure.plaid.com`. No iframe in our page, so no cross-origin problems in any browser. Flow:

1. User visits `https://localhost:8765/`, clicks Connect → server creates a Hosted Link token, redirects browser to `secure.plaid.com/hl/...`
2. User picks bank, completes OAuth, all on Plaid's domain
3. Plaid redirects browser to our registered URI: `https://withrotunda.com/plaid-oauth`
4. Bouncer page JS-redirects to `https://localhost:8765/oauth`
5. Local server fetches the link session via `/link/token/get`, exchanges `public_token` for `access_token`, appends to `tokens.json`

### Why port 8765 (not 8080)

Port 8080 on this Mac is occupied by an nginx process (probably Homebrew/launchd) that resurrects when killed. 8765 is free.

### Why HTTPS on localhost

Browsers warn (and sometimes refuse) when navigating from HTTPS (the bouncer) to HTTP. The local Flask server uses Werkzeug's `ssl_context="adhoc"` to generate a self-signed cert on each start. The cert is regenerated each launch, so the browser shows a "not private" warning the first time you visit `https://localhost:8765/` after starting the server. Click through once per server restart.

---

## Plaid configuration

### Plan

**Trial Plan** (`https://dashboard.plaid.com/trial-plan`). Gives you up to 10 production Items free for personal use, no business paperwork, no security questionnaire (which would otherwise be required for Chase). The Production environment endpoints are still what we hit — Trial just gates billing.

### Dashboard settings to verify

- **Developers → Keys**: client_id and Production secret (these go in `.env`)
- **Developers → API → Allowed redirect URIs**: must contain `https://withrotunda.com/plaid-oauth` exactly (no trailing slash, no `.html`)
- **Activity → OAuth Institutions Status** (https://dashboard.plaid.com/activity/status/oauth-institutions): per-institution registration status. Must show "Registered" for Chase / Amex / etc. before you can link them.

### Environment

`.env` (gitignored, chmod 600):

```
PLAID_CLIENT_ID=<from Developers → Keys>
PLAID_SECRET=<Production secret from Developers → Keys>
PLAID_ENV=production
PLAID_REDIRECT_URI=https://withrotunda.com/plaid-oauth
PLAID_LINK_PORT=8765
```

`PLAID_ENV=production` even though we're on Trial — Trial uses production endpoints with billing scoped to free.

---

## Linking accounts

### One-time per institution

```sh
.venv/bin/python link_server.py
# In browser:  https://localhost:8765/
# Accept cert warning (once per server restart).
# Click "Connect a new account →"
# Browser → secure.plaid.com → bank login → OAuth → back to localhost
# Page shows "✓ Connected: <bank>"
# Repeat for each institution.
# Ctrl+C the server when done.
```

Each successful link appends an entry to `tokens.json`:

```json
[
  {
    "item_id": "...",
    "access_token": "access-production-...",
    "institution_id": "ins_...",
    "institution_name": "Chase",
    "cursor": null
  }
]
```

The `cursor` is `null` until the first sync.

### Re-linking when a token expires

Chase (and most OAuth banks) require periodic re-auth. When `sync.py` hits an expired token it logs `ITEM_LOGIN_REQUIRED`. Fix:

1. Identify the dead `item_id` in the log
2. Edit `tokens.json` to remove that entry (or rename it to mark it dead)
3. Run `link_server.py`, reconnect that institution → new entry appended

(There's no automated re-link flow yet; not worth building until it actually happens.)

---

## Syncing transactions

### Manual

```sh
.venv/bin/python sync.py
```

Behavior:

- For each item in `tokens.json`, calls Plaid `/transactions/sync` with the saved cursor
- First call (cursor null) returns up to `days_requested` of history (we ask for 730 days at link time — see `link_server.py`'s `LinkTokenTransactions(days_requested=730)`). Plaid's default if you don't set this is only 90 days.
- Subsequent calls return only added/modified/removed since the last cursor
- Added transactions append to `data/YYYY-MM.csv` (filed by transaction date)
- Modified / removed transactions append to `data/_changes.log` for manual review
- Cursors persist back to `tokens.json` only after CSV writes succeed (so a crash mid-write replays rather than skipping)

### Daily via cron

```sh
crontab -e
```

Add:

```
0 6 * * * /Users/justindiemmanuele/Documents/projects/account_pull/.venv/bin/python /Users/justindiemmanuele/Documents/projects/account_pull/sync.py
```

Runs at 6am local. Logs append to `sync.log`. Errors also go to stderr → cron mail.

---

## CSV schema

Columns in `data/YYYY-MM.csv`:

| field | meaning |
|---|---|
| `transaction_id` | Plaid's stable ID for this txn |
| `account_id` | Plaid's account ID (links back to `tokens.json` indirectly via item) |
| `institution_name` | e.g. "Chase", "American Express" |
| `date` | posted date (`YYYY-MM-DD`) |
| `authorized_date` | when the charge was made (often = date for cards) |
| `name` | raw merchant name from the bank |
| `merchant_name` | Plaid's normalized merchant name (often blank) |
| `amount` | positive = money out (charge/debit), negative = money in (refund/credit). Plaid convention. |
| `iso_currency_code` | usually `USD` |
| `pending` | `True` if not yet posted |
| `pfc_primary` | Plaid's Personal Finance Category (e.g. `FOOD_AND_DRINK`) — for later categorization analysis |
| `pfc_detailed` | sub-category (e.g. `FOOD_AND_DRINK_RESTAURANTS`) |
| `payment_channel` | `online`, `in store`, `other` |
| `transaction_type` | `digital`, `place`, `special`, `unresolved` |

### Pending → posted

Pending transactions appear immediately with one `transaction_id`; when they post, they get a *different* `transaction_id` and the pending one is removed. Plaid's sync API handles this — the modified/removed entries land in `data/_changes.log`. To dedupe in analysis, prefer `pending=False` rows.

---

## Files

```
account_pull/
├── .env                  # Plaid credentials (gitignored, chmod 600)
├── .env.example          # template
├── .gitignore
├── .venv/                # Python venv (gitignored)
├── README.md             # this file
├── requirements.txt      # plaid-python, flask, dotenv, pyopenssl
├── link_server.py        # one-time linker (Hosted Link flow)
├── sync.py               # daily cron script
├── tokens.json           # per-institution access tokens + cursors (gitignored, chmod 600)
├── .pending_link.json    # transient: tracks active link in flight (gitignored)
├── data/
│   ├── YYYY-MM.csv       # transactions filed by date
│   ├── _changes.log      # modified/removed transactions
└── sync.log              # run history (gitignored)
```

---

## Troubleshooting

### "redirect_uri must use HTTPS" (during link)
Plaid rejects http localhost. Confirm `.env` has `PLAID_REDIRECT_URI=https://withrotunda.com/plaid-oauth` and the same URI is registered in Developers → API → Allowed redirect URIs.

### Browser blocks Plaid Link iframe
You're running an old version of `link_server.py` that uses embedded Link. Pull / re-check — current code uses Hosted Link and shouldn't render an iframe.

### "INSTITUTION_REGISTRATION_REQUIRED" at the bank-pick step
Trial plan was just granted; per-institution OAuth registration is still propagating on Plaid's side (up to 24h). Check status at https://dashboard.plaid.com/activity/status/oauth-institutions. Wait, then retry.

### "ITEM_LOGIN_REQUIRED" in sync.log
Token expired — see [Re-linking when a token expires](#re-linking-when-a-token-expires).

### Cert warning every time you start link_server
Adhoc cert is regenerated per server start, so each launch produces a new "not private" warning in the browser. Acceptable cost for one-time linking. If it gets annoying, swap to mkcert (locally trusted CA) — see https://github.com/FiloSottile/mkcert.

### Port 8765 already in use
Either you have a previous link_server still running (`pkill -f link_server.py`), or another process grabbed it. `lsof -i :8765` to investigate.

### Port 8080 also in use (don't use it)
nginx is running on 8080 on this machine. Don't put Flask there.

---

## Future work

- **Drop the rotundasite bouncer dependency**: switch the link flow from `completion_redirect_uri` (which requires the public HTTPS bouncer) to a polling model. After the Hosted Link refactor, the bouncer is no longer strictly required — it just smooths the post-link redirect. Polling alternative:
  - `/start` opens Plaid Hosted Link in a new tab and the localhost tab polls a new `/status` endpoint every 2s
  - `/status` calls `/link/token/get`; when it sees a finished session, it exchanges + saves the token and returns "done"
  - Localhost page shows "✓ Connected: …" once status flips
  - Self-contained: no cross-repo dependency, no Cloudflare deploy, no registered redirect URI needed in the Plaid dashboard
  - Cost: ~30 LOC (new endpoint + polling JS), and two tabs open during the flow instead of one
- **Categorization**: `pfc_primary` / `pfc_detailed` are already in the CSV. Building a categorization/dashboarding skill on top is a separate project (was discussed; deliberately deferred).
- **Account balances**: Plaid `/accounts/balance/get` — could write to a separate `data/balances/YYYY-MM-DD.csv`. Deferred.
- **Re-link automation**: When `ITEM_LOGIN_REQUIRED` is hit, programmatically trigger a re-link rather than requiring manual `tokens.json` editing.
- **Better cert UX**: Generate a stable mkcert cert once, reference it from Flask, drop the cert-warning step.

---

## Decisions log

| Decision | Rationale |
|---|---|
| Outside the vault (`projects/account_pull/`, not `vault2/...`) | Vault is git-tracked; tokens.json + data/ are sensitive |
| Trial Plan instead of full Production | Free, no security questionnaire, fits personal use |
| `PLAID_ENV=production` | Trial uses production endpoints |
| Hosted Link instead of embedded Plaid Link | Eliminates iframe / cross-origin / browser-specific failures |
| HTTPS bouncer on withrotunda.com | Plaid requires HTTPS redirect_uri; localhost http is rejected |
| Port 8765 | 8080 has nginx |
| Adhoc TLS for local server | Avoid mixed-content warnings on the bouncer → localhost redirect |
| CSV output (not JSON / DB) | Simple, durable, easy to load into pandas / Excel / DuckDB later |
| Monthly file rotation | Easier to browse, smaller diffs if ever versioned |
| Cursor persisted in tokens.json | Single source of truth per institution; survives restarts |
| Trail of `_changes.log` for modified/removed | Don't silently overwrite history; let user decide |
