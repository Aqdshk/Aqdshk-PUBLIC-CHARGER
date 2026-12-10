# CLAUDE.md

Instructions for Claude Code working in this repository.

Put this file at the repository root, next to `ChargingPlatform/`. Claude
reads it automatically at the start of every session.

---

## What this is

A live EV charging platform (a CSMS, Charging Station Management System)
for C Zero Sdn Bhd / PlagSini, in Malaysia. Charge points around the
country connect to it over the internet. It controls them, bills drivers,
and answers roaming partners who send their own customers to our chargers.

**It is in production and it takes real money.** A driver may be plugged
into a charger right now, and a Touch 'n Go customer may be starting a
charge through Voltality's app. Everything below follows from that.

Live at <https://charger.czeros.tech>.

---

## The rules that matter most

### 1. Production is live. Check state before you change it

Before any deploy or any change to running state:

```powershell
ssh plagsini 'sudo docker ps --format "{{.Names}}\t{{.Status}}"'
```

and check <https://charger.czeros.tech/sessions> for an active row. A
deploy restarts the API container, and a charge in flight can be marked
interrupted. **Never deploy while a partner is testing or a car is
charging.** Ask the user first if you are not sure.

### 2. A green deploy proves nothing

The deploy workflow has gone green while changing nothing at all. After
every deploy, prove three things separately:

```powershell
# a) the container actually restarted
ssh plagsini 'sudo docker ps --filter name=plagsini-api --format "{{.Status}}"'

# b) your code is inside it
ssh plagsini 'sudo docker exec plagsini-api grep -c "<a distinctive string from your change>" /app/api.py'

# c) it answers
curl -s https://charger.czeros.tech/health
```

If (b) returns 0, the deploy did not deploy your code. This has happened
more than once.

### 3. Test before and after, not just after

Run the test suite before you start, so that a failure you see later is
yours:

```powershell
cd ChargingPlatform
python -m pytest tests/ -q
```

**442 passed** plus 157 subtests, about 25 seconds, as of 8 December 2026.

A fresh clone reported "439 passed, 3 skipped" until `pymupdf` was added
to `requirements.txt`. If you see skips, something a test needs is not
installed: a skipped test is a test nobody is running.

### 4. Never put a secret in a commit, a PR body, or a test

No tokens, passwords, API keys or customer data. The repository is shared.
`git` history does not reliably forget. If you need a value, read it from
the server's `.env` at the moment you need it and do not echo it.

### 5. Ask before writing to the production database

Reads are fine. A write is not, unless the user asked for that specific
write. There is no undo and no staging copy.

---

## Deploying

Deploys run through GitHub Actions. Nothing is deployed by `git pull` on
the server: production runs a **built image** from
`docker-compose.prod.yml`, so the files on disk in `/opt/plagsini-ev` are
not what is executing.

```powershell
gh workflow run deploy.yml -f ref=<branch-name>
```

Three traps, all of which have cost a day each:

- **`-f ref=<branch>`, never `--ref`.** `--ref` silently deploys `main`
  instead of your branch.
- **A branch name, never a commit SHA.** The input is checked out as a
  branch.
- **The workflow definition itself is read from `main`.** So a change to
  `deploy.yml` on a branch does not take effect when you deploy that
  branch. A hardened `deploy.yml` that only exists on a branch never runs,
  which is why a migration deploy can go green without restarting
  anything.

Two inputs default to **false** and are easy to forget:

- **`-f run_migrations=true`** whenever the commit adds an Alembic
  migration. Without it the migration is skipped while the new code ships
  anyway, so the app runs against a schema it does not have and every
  query touching the new column raises `Unknown column`. This happened on
  1 December 2026. Afterwards, check with
  `ssh plagsini 'sudo docker exec -w /app plagsini-api alembic current'`,
  not with the green tick.
- **`-f rebuild_appev=true`** if the change touches `AppEV/`, or the
  Flutter app is not rebuilt and your change is not live.

Deploy from a branch, prove it in production, then merge to `main`.

`main` was brought level with production on 2 December 2026, after sitting
106 commits behind since September. It goes stale again the moment a
branch is deployed and not merged, which is the normal state of things
here for a day or two at a time. So **`main` is not automatically the
truth**. The truth is:

```powershell
ssh plagsini 'cd /opt/plagsini-ev && sudo git log --oneline -1'
```

Compare that against your local `git log` before you build on anything.
Merging after each proven deploy is what keeps the gap at a day rather
than a quarter.

---

## The codebase

```
ChargingPlatform/      the whole platform. Python, FastAPI, SQLAlchemy
  api.py               11,500 lines. REST API, dashboard routes, admin
  ocpp_server.py       2,700 lines. OCPP 1.6J WebSocket server
  ocpp_server_v201.py  1,300 lines. OCPP 2.0.1
  database.py          1,400 lines. 34 SQLAlchemy models = the schema
  ocpi/router.py       2,200 lines. OCPI 2.2.1 for roaming partners
  ocpi/push.py         outbound push to partners (gated, see below)
  ocpi/aion.py         one vendor's quirks, kept out of the main path
  payment_gateway.py   payment provider integration
  vendor_portal.py     /vendor, scoped logins for charger manufacturers
  invoice_export.py    CSV, XLSX and PDF invoice exports
  idle_billing.py      idle fees after a charge has stopped
  connectivity.py      SIM vs WiFi, the connection event log
  templates/           the dashboard. Plain HTML + vanilla JS, no build step
  static/styles.css    one stylesheet for all of it
  tests/               13 test files, 442 tests. SQLite, no network needed
  migrations/versions/ Alembic migrations
AppEV/                 the Flutter customer app, served at /app/
CustomerService/       the support chatbot, container customer-service
monitoring/            Grafana, Loki, Promtail config
nginx/                 the container nginx config (host nginx is separate)
scripts/               operational scripts
```

### Where the truth lives, over this document

| Question | Ask this |
|---|---|
| What is the schema? | `ChargingPlatform/database.py`. The models are the schema |
| What does this endpoint return? | <https://charger.czeros.tech/docs>, FastAPI's own live reference |
| What is deployed? | the `git log` on the server, above |
| Why is this code like this? | `git log -p <file>`. Commit messages here explain reasoning, not just changes |

If this file and the code disagree, the code is right and this file is a
bug. Fix it.

---

## Conventions and traps specific to this codebase

These are not style preferences. Each one has already caused a production
defect.

### FastAPI `response_model` silently drops fields

Adding a key to a handler's return dict does **nothing** unless the
Pydantic response model declares it. The field vanishes with no error, no
warning and no log line. This has happened four times, with
`roaming_published`, `stop_initiator`, `city`/`postal_code`, and `name`.

**When you add a field to an API response, add it to the model.** Then
prove it reaches the client, do not assume.

### Time zones are not uniform, on purpose

| Data | Zone |
|---|---|
| Sessions, meter values | **MYT**, Malaysia wall time (UTC+8) |
| Heartbeats, faults, `chargers.last_updated` | **UTC** |

Chargers themselves disagree about what `Z` means, so do not trust a
charger's own timestamp. Follow whichever convention the column you are
touching already uses, and never mix zones in one column: a column holding
one zone for migrated rows and another for new rows is a defect this
codebase has produced twice.

In JavaScript, **`toISOString()` converts to UTC**, which breaks a
calendar-date picker in UTC+8 by a day. Format dates by hand.

### Python 3.11 specifically

CI runs 3.11. `datetime.fromisoformat("2026-07-15")` **succeeds** on
3.11, so an `except ValueError:` branch written to catch a bare date is
unreachable and the end-of-day fallback inside it never runs. Check the
shape of the string instead of relying on the exception.

### Invariants belong in `before_insert`, not at call sites

Sessions are created at six different places and chargers at five. A rule
enforced at one call site is a rule that a sixth caller will break. See
`_new_charger_starts_hidden` and `_stamp_session_prices` in
`database.py` for the pattern.

### A session freezes its price and its tenant

Since 12 November 2026 a session snapshots `tariff_per_kwh_at_start`, and
since 26 November also `tenant_at_start`. So:

- changing a charger's tariff does **not** reprice past sessions
- moving a charger to another tenant does **not** move its history, and
  cannot rewrite a past invoice

Sessions older than those dates still reprice from the charger. Invoice
code must read the frozen values, via `_session_money()` and
`_session_tenant_sql()` in `api.py`, never the charger's current tariff.

### MySQL REPEATABLE READ

A verification query inside the same transaction reads a stale snapshot,
so a delete can look as if it did not happen. Verify from a fresh
connection.

### The dashboard has no build step

`templates/*.html` carry their JavaScript inline. There is no compiler and
nothing catches a syntax error, so a typo takes a whole page down in
production. Syntax-check the script block before deploying a template
change:

```powershell
cd ChargingPlatform
python -c @'
import io, re
s = io.open("templates/invoice.html", encoding="utf-8").read()
io.open("page.js", "w", encoding="utf-8").write(re.findall(r"<script>(.*?)</script>", s, re.S)[-1])
'@
node --check page.js
```

### OCPP gun numbering differs by version

On 1.6 the gun is `connector_id`. On 2.0.1 it is `evse_id`, and
`connector_id` is `1` on both guns. Reading `connector_id` on 2.0.1 makes
every charge look like gun 1.

### OCPI outbound tokens are base64

A partner token must be base64-encoded in the `Authorization` header or
the partner answers 401. Outbound push is gated by `OCPI_PUSH_ENABLED`,
currently off, so our changes only reach a partner on their next poll.

---

## Working style the user expects

- **Reply in casual Malaysian Malay**, keeping technical terms in English.
  Keep it short. He reads fast and asks when he wants more.
- **Drafts he will send to someone else** (emails to Venu, Jia Hui, Shi
  Shang, Jesse) go in plain business English, **no em-dashes**.
- **Verify, do not claim.** "Deployed and health 200, container restarted
  3 minutes ago, code confirmed inside the image" is useful. "Done" is
  not. If something failed, say so with the output.
- **Finish the whole task.** If one part is blocked, do the rest and say
  plainly what you left and why.
- He will push back when he disagrees, often with "tak faham". That means
  the explanation was too complicated, not that he needs more detail.
  Simplify, do not expand.

---

## Things not to do

- Do not run `alembic upgrade head` against production from a laptop. The
  deploy workflow does it, against the new image, before the container
  swaps.
- Do not point a local `.env` at the production database. Nothing stops
  you.
- Do not commit `.env`, a `.pem`, a token, or `AppEV/build`.
- Do not use `git stash` bare in a worktree. The stash stack is shared
  with other sessions. Use a WIP commit, or `git stash push -u -m "<tag>"`
  and `apply` by SHA.
- Do not skip hooks (`--no-verify`) or bypass commit signing.
- Do not build a Next.js project while its dev server is running. Routes
  start returning 404. This bites the PWA side projects, not the CSMS.
- Do not edit the live nginx config without a backup **outside**
  `sites-enabled`, and note the file is not UTF-8.
- Do not rotate an OCPI partner token without telling the partner first.
  It is a credentials handshake with another company, and Touch 'n Go
  customers stop being able to charge.

---

## The partners and the other products

**Voltality** is the roaming partner, reaching us over OCPI 2.2.1, and
behind them is Touch 'n Go eWallet. Two partner records exist and both are
called "Voltality": `SG/VLT` is production and `SG/VOL` is test. Invoice
Touch 'n Go from `SG/VLT`.

Four other products run on the same VPS, each its own compose project:
HICOM staff charging, PlagSini Mini (guest charging), Proton Home Charge,
and the C-Zero car reservation system. They are forks of each other and
share no code with the CSMS. Only the CSMS has off-site backups.

Full detail is in the handover document, sections 9 to 11.

---

## Scaling, which is the real work ahead

The platform was built for a handful of chargers and currently has
several hundred rows, most of them historical. Growing the fleet will
break these, in roughly this order of urgency:

1. ~~**A new charger defaults into the `czero-tng` tenant.**~~ **Fixed and
   deployed 10 December 2026.** A new charger now arrives in
   `UNASSIGNED_TENANT` ("unassigned") and refuses to charge: Authorize is
   answered Blocked on both OCPP versions, and `start_charging` and
   `quick_pay` refuse before taking money. Read `tenant_is_assigned` in
   `database.py` rather than comparing to the string. No existing row was
   touched; all 493 chargers carry a real tenant.

   One gap left on purpose: the sidebar tenant picker lists the `tenants`
   table, so an unassigned charger is only visible in the "all" view. If
   someone is filtered to a fleet, a charger they just installed will
   appear to be missing.
2. **OCPP authentication is off** (`OCPP_REQUIRE_AUTH=0`). Any device
   that knows a charge point id can connect. The code already logs what
   each charger would present; commission new chargers with their own
   token so enforcement becomes switchable without a flag day.
3. **Port 8000 is open to the internet** and the UFW rule denying it does
   not work, because Docker publishes ports past UFW. The whole API,
   unauthenticated endpoints included, is reachable over plain HTTP with
   no rate limiting. Fixing it means repointing charger firmware URLs to
   port 80 first, then binding the container to `127.0.0.1`.
4. **`/api/chargers` answers unauthenticated.** It redacts some fields
   for anonymous callers but still exposes every charger id, tenant,
   tariff and coordinate.
5. **`api.py` is 11,500 lines.** It is navigable today and will not be at
   twice the size. Split by domain (chargers, sessions, invoicing, admin)
   when you next have reason to touch a whole area, not as a big-bang
   refactor.
6. **Commissioning is a human remembering a checklist.** It should be a
   per-charger state in the dashboard that refuses to publish a charger
   until tariff, tenant, coordinates and a real test charge are done.
7. **Backups.** Only the CSMS backs up off-site. The other four products
   back up to Docker volumes on the same machine, which is not a backup.
8. **No tests for AppEV**, and the dashboard templates have no test
   coverage either. Both are verified by looking at them.

When you make a change, prefer the version that still works with fifty
chargers and three partners. That is the direction this is going.
