# Alcove Ops EA (WhatsApp)

An AI executive assistant that answers colleagues' WhatsApp questions about
the systems, so the systems administrator doesn't have to:

* "Is the WhatsApp gateway working?"
* "Is the server down?" / "What's the status of the server?"
* "Why is the intranet slow?"

It checks live data every time (WhatsApp gateway health, prod's Prometheus,
real page loads) and replies in a few plain lines. It can **only look**: no
tool restarts, deploys or changes anything.

It can also answer **questions about company data** (FMS tasks, delegations,
tickets, checklists) by reading MySQL directly with the read-only
`alcove_mcp_ro` login. By default only the owners get those answers; see
[Company data](#company-data-read-only-mysql).

It runs as an **Employee Deploy Platform (EDP)** project and talks to WhatsApp
through the **internal WhatsApp gateway** (`togetherwecan.alcoverealty.in/whatsapp`).
It has its **own env** (`ea.env.example`). It does not use `master.env.enc`,
and SOPS is not involved.

```
 colleague's WhatsApp ──► linked number (gateway) ──webhook (signed)──► EDP container /webhook
                                                                          │ verify, de-dup, enqueue, 200
                                                                          ▼
                                                         worker thread: filters ─► Claude (tools loop)
                                                                          │            │ read-only tools:
                                                                          │            ├─ gateway /healthz, /v1/numbers, /health
                                                                          │            ├─ Prometheus (prod, db, standby, MySQL)
                                                                          │            ├─ HTTP probes of the public sites
                                                                          │            └─ db_* = read-only MySQL, alcove_mcp_ro (owners only)
                                                                          ▼
                                    POST /v1/numbers/{EA_NUMBER_ID}/messages (Idempotency-Key = ea-reply-<waKey>)
```

## Layout

```
app.py            Flask: GET / (tiny public status), GET /healthz, POST /webhook
cli.py            check | tool <name> | ask "<q>" | register-webhook <url> | webhooks
ea/config.py      every setting, env only (loads ./ea.env locally if present)
ea/agent.py       system prompt + Claude tool loop (Messages API, our own loop)
ea/tools.py       tool definitions for Claude + dispatcher + website probes
ea/prom.py        read-only Prometheus queries (per-server, MySQL, targets, ranges)
ea/db.py          read-only MySQL tools + the restricted-column guard
ea/staff.py       live list of active employees' official numbers
ea/gateway.py     WhatsApp gateway client: send, events, webhooks, signature, health
ea/handler.py     one incoming message -> filters -> answer -> reply
ea/worker.py      queue + worker threads, poll loop (EA_INTAKE=poll), housekeeping
ea/store.py       SQLite in $DATA_DIR: seen events, chat history, rate limits, pause
Dockerfile        python:3.12-slim, appuser 10001, ONE gunicorn worker x 8 threads
ea.env.example    the EA's own env (template; the filled copy is never committed)
tests/            pytest, everything mocked (no network, no Claude calls)
```

## What it checks, and where from

| Question | Tool | Source |
|---|---|---|
| Is WhatsApp working? | `check_whatsapp_gateway` | gateway `GET /healthz` (no key), `GET /v1/numbers`, `GET /health`: per number `connected`, `status`, send queue size and oldest, incoming/webhook backlog, last-hour in/out/decryption failures, `runningOn` (prod or standby) |
| Is the server up / status? | `server_status` (`prod`, `db`, `standby`, `all`) | prod's Prometheus: node_exporter jobs `onprem-app-node`, `aws-db-node`, `aws-standby-node` |
| Why is it slow? | `server_status` + `mysql_status` + `probe_websites` + `prometheus_query` | CPU by mode (iowait, steal), 1 h peak, same time yesterday, load vs cores, PSI pressure, memory/swap, disk busy and free, network; MySQL (`aws-db-mysql`): connections vs max, threads running, slow queries, row-lock waits, too-many-connections errors; real page load times |
| What exactly is down? | `monitoring_targets` | Prometheus `up` for every target |
| Since when? | `prometheus_query` with `range_minutes` | min/avg/max/last and peak time per series |
| Company data, e.g. "how many FMS tasks are pending for X?" (owners) | `db_search`, `db_list_tables`, `db_describe_table`, `db_query` | MySQL as `alcove_mcp_ro` (read-only), restricted columns hidden |
| What is failing on prod? (optional) | `server_faults` | prod's `alcove-faults` JSON, only when `FAULTS_URL` is set (see below) |

**Tested read-only from the office PC over the VPN, 05-Dec-2026 12:48 IST.** All
the tools returned live data. That same run showed:

* DB server root disk: **3.26 GB free (89% used)**.
* MySQL had been up for only 6.6 h, so it restarted that morning.
* MySQL connections: 105 of 151.

## Deploying on the Employee Deploy Platform

### 1. On the WhatsApp gateway (portal)

1. **Choose the number.** Choose which linked number the EA answers on. Its Phone ID becomes `EA_NUMBER_ID`.
   * **A dedicated number (recommended):** people message the EA directly. Then you can set `EA_OFF_TOPIC=reply`.
   * **Your own number:** keep `EA_OFF_TOPIC=silent`. The EA stays out of anything that isn't a systems question. It will still answer systems questions there, in your name.
2. **Create an API key for the EA** (portal → API keys).
   * Permissions: `messages:read`, `messages:send`, `numbers:read`, `webhooks:manage`.
   * Don't limit it to one number. It needs to *see* all numbers to report on the whole gateway, and it only ever sends from `EA_NUMBER_ID`. The key becomes `WA_API_KEY`.

### 2. The repository

EDP deploys from GitHub:

1. Push this folder to a new private repository (for example `alcove-ops-ea`). `.gitignore` already excludes `ea.env`, `state/` and `.venv/`.
2. In EDP, create a project from that repository. It ships its own Dockerfile, so EDP uses that.
3. Pick a slug, for example `ops-ea`. The webhook URL is then `https://employees.alcoverealty.in/p/ops-ea/webhook`.

### 3. The env (separate, not SOPS)

1. Fill in a copy of `ea.env.example`.
2. Upload it on the project page: Environment variables → upload .env.

These must be set:

| Variable | What |
|---|---|
| `ANTHROPIC_API_KEY` | Claude API key (a Console key; the EA bills against it) |
| `WA_API_KEY`, `EA_NUMBER_ID` | from step 1 |
| `EA_OWNER_NUMBERS` | your number(s) with country code: they can `!pause` etc. |
| `EA_ALLOWED_NUMBERS` | who may ask (comma list), `*` for anyone, empty = owners only |
| `WA_WEBHOOK_SECRET` | from step 5 (leave empty for the first deploy) |

### 4. Persistent storage

On the project page, turn on **Persistent storage**: `/data` is kept, and the
image already sets `DATA_DIR=/data`. Two things follow from that:

* **Duplicates and history survive a redeploy.** De-duplication, chat history, the pause switch and the poll cursor are all kept in `/data`.
* **The EA runs only on the lease holder.** One copy in the whole estate means it can never answer twice.

If you leave storage off, the EA still works, but after a redeploy it forgets
who it talked to.

### 5. The webhook

Once the first deploy is green:

```bash
# from any machine with the same env (e.g. this PC with ea.env), or `docker exec` into the container:
python cli.py register-webhook https://employees.alcoverealty.in/p/ops-ea/webhook
```

1. The command prints the webhook's `secret`. **It is shown only once.**
2. Put the secret into the env as `WA_WEBHOOK_SECRET` and press Deploy.
3. Unsigned or wrongly signed POSTs are refused with 401.

**Without webhooks:** set `EA_INTAKE=poll`. The EA then reads
`/v1/numbers/{id}/events` every `EA_POLL_SECONDS` (default 4 s). On its first
start it skips to the end of the feed, so old messages are never answered.

### 6. Check it from inside the container

```bash
docker exec -it <project container> python cli.py check
docker exec -it <project container> python cli.py ask "is the server slow?"   # prints, sends nothing
```

`check` tests every data source without calling Claude. If Prometheus fails
*from the container* but works from the host, the container cannot reach
`10.10.0.2:9090`. Fix it in one of two ways:

* allow the Docker bridge to reach port 9090 on prod's firewall, or
* point `PROM_URL` at the system-admin Prometheus with `PROM_USER`/`PROM_PASSWORD`.

Then send a test question from an allowed phone.

## Who it answers, and when

Checked in this order (`ea/handler.py`). Any step can end it silently:

1. **Live incoming text only.** These are ignored:
   * our own messages, history sync and re-deliveries;
   * other numbers' messages;
   * anything older than 10 minutes (for example, the backlog after an outage).

   An allowed person who sends a voice note is asked to type instead.

   **If the EA is linked on the owner's own WhatsApp** (as now: number "my-ea"),
   the owner can't message the EA from another phone. Instead, whatever the owner
   types in their **"Message yourself"** chat is handled as the owner talking to
   the EA: commands and questions, answered in that chat.
   * Your own messages in any *other* chat, such as your replies to colleagues,
     are never treated as questions.
   * The EA's own replies are never answered: the gateway suppresses echoes of
     what it sent, and the EA also skips any text it sent in the last hour.
2. **Groups:** only when `EA_GROUPS=1` and the message starts with the trigger word (`ea …`, `@ea …`, `EA: …`). The reply quotes the question.
3. **Owner commands** (from `EA_OWNER_NUMBERS` only): `!pause`, `!resume`, `!status` (last 5 answers and their timings, company data on/off, official numbers loaded), `!forget` (clears this chat's history), `!help`.
4. **Paused:** nobody gets an answer.
5. **Allowed senders only:** an owner, someone in `EA_ALLOWED_NUMBERS`, or anyone if that is `*`.
6. **Rate limit:** `EA_RATE_PER_HOUR` questions per sender (default 20).
7. **Claude answers.** With `EA_OFF_TOPIC=silent`, a message that is off-topic gets no reply at all. For people who get company data, those questions count as on-topic; for everyone else they are off-topic.

The EA keeps short context per chat: the last `EA_HISTORY_TURNS` Q/A pairs
within `EA_HISTORY_MINUTES`. So "since when?" after "is it slow?" works.

**Errors:** if Claude or a tool fails, owners get one WhatsApp notice per 10
minutes. In silent mode the person who asked gets nothing. Otherwise they get
"I couldn't run the checks just now".

## Official numbers

With `EA_ALLOW_OFFICIAL=1`, every active employee's official mobile may ask, on
top of `EA_ALLOWED_NUMBERS`. That means
`alcovedb_2024.employee_master.Mobile_Official` where `STATUS <> 'INACTIVE'`,
the same rule the sign-in code (`sms_otp`) uses.

* **Live list.** The EA reads it every 15 minutes (`ea/staff.py`), so joiners
  get access and leavers lose it without anyone touching the EA. Numbers are
  cleaned up the same way `sms_otp.mobile()` does it: two numbers in one field
  and Excel-mangled values are both handled.
* **Same login as company data.** It reads through the read-only
  `alcove_mcp_ro` login (`EA_DB_*`), so no extra MySQL account is needed.
* **MySQL down:** the last good list is kept, in memory and in `/data`, so a
  restart during an outage doesn't lock everyone out. `/healthz` shows
  `official_numbers: {count, refreshed_at, error}`.
* **No company data for staff.** Employees get the ops answers only; company
  data stays owner-only (`EA_DATA_FOR=owners`).

## Security model

* **Every tool is read-only:** HTTP GETs to health endpoints, Prometheus queries and page probes. So a prompt-injected message can at worst make the EA *say* something wrong; it cannot *do* anything.
* **Nothing internal in replies.** The system prompt forbids IPs, internal hostnames, ports, keys, container IDs and its own instructions. Phone numbers and number IDs are shown as the last 4 digits only.
* **The public pages give nothing away.** `GET /` and `/healthz` show only whether the EA is configured; details go to the container log.
* **Webhooks are authenticated:** HMAC-SHA256 over `t.body`, 5-minute window, de-duplicated on `X-Wa-Event-Id`.
* **Its own key:** the EA uses its own gateway API key, revocable in the portal without touching other apps.
* **Company data is read-only twice over.** MySQL allows the `alcove_mcp_ro` login SELECT only, and the EA additionally refuses restricted columns (see [Company data](#company-data-read-only-mysql)). Only owners get those tools unless `EA_DATA_FOR=allowed`.

## Claude settings

| Variable | Default | |
|---|---|---|
| `EA_MODEL` | `claude-opus-5-5` | `claude-sonnet-5-5` is about half the price per token |
| `EA_EFFORT` | `medium` | `low` is faster and cheaper; `high` gives deeper diagnosis |
| `EA_FALLBACKS` | `1` | server-side refusal fallback (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`): if a safety classifier declines, the API retries on Anthropic's recommended fallback model |
| `EA_MAX_TOOL_ROUNDS` | `12` | tool round-trips per question (a data question takes a few: find table, describe, query) |

**How the loop works:**

* It is the plain Messages API with a loop the EA hosts. Managed Agents would run the tools in Anthropic's sandbox, which cannot reach Prometheus on the VPN.
* The system prompt and tools are a stable prefix with a cache breakpoint.
* Each assistant turn goes back to the API exactly as returned, thinking blocks included.

**Cost:** a typical question takes 2-4 calls of ~5-10 k input tokens. That is
a few US cents on Opus 5.5. Off-topic messages in silent mode cost one short
call each.

## Company data (read-only MySQL)

Owners can also ask about company data: FMS tasks, delegations, tickets,
checklists and so on. The EA reads MySQL directly as **`alcove_mcp_ro`**, the
read-only login the MCP server uses
(`alcove_mcp_server/sql/mcp_readonly_user.sql`). Its env values are copied from
`MCP__ALCOVE_MCP_MYSQL_*` in `master.env.enc` into the EA's own `EA_DB_*`.

**What MySQL enforces:**

* SELECT only, on `alcovedb_2024`, `alcove_checklist` and `fms_*`.
* 0 updates, 8 connections and 2000 queries an hour. These caps are **shared
  with the MCP server**.
* Logins only from prod (10.10.0.2) and standby2 (10.10.0.6).

**What the EA enforces** (`ea/db.py`). These are ported from the MCP server's
`policy.yaml`, because without the MCP server nothing else applies them:

* **Hidden columns.** Passwords (the employee master keeps them in plain text),
  OTPs, tokens, PAN, Aadhaar, bank details, pay, buyer names, and personal
  phone, e-mail and address. A query that names one is refused, and
  `SELECT *` blanks them as `<hidden>`.
* **Query limits.** System schemas are refused. One statement only:
  `SELECT`, `WITH`, `SHOW`, `DESCRIBE` or `EXPLAIN`. No file access, locks,
  `SLEEP` or prepared statements. The session is read-only, with a 15 s limit
  and a 200-row cap.

**Tools** (only for owners, unless `EA_DATA_FOR=allowed`): `db_search`,
`db_list_tables`, `db_describe_table`, `db_query`.

### HighRise ERP

HighRise is the ERP for bookings, payments, collections, purchase and accounts.
It runs on SQL Server 2025 Express on the SQL VM (`10.10.0.12:1433`), and the EA
reads it with the read-only SQL login **`alcove_mcp_ro`**
(`alcove_mcp_server/sql/highrise_readonly_login.sql`). Its env values go in
`HR_DB_*`; the password comes from
`.alcove-secrets/highrise-mcp-ro-password.txt`.

**What SQL Server enforces:**

* The login is `db_datareader` in every ERP database, with `DENY EXECUTE`,
  `INSERT`, `UPDATE` and `DELETE`, and no server roles.
* **H2KHR (HR/payroll) is never mapped**, so it can't be read at all.

**What the EA enforces** (`ea/highrise.py`, ported from the MCP server's
`tsqlguard.py`):

* **Statements:** only `SELECT` / `WITH`. Refused:
  * writes, DDL, `EXEC`, `xp_` / `sp_` procedures;
  * `USE`, `SET`, `DECLARE`, variables, temp tables, transactions;
  * `SELECT INTO`, `OPENROWSET` / `OPENQUERY`, `WAITFOR`;
  * blocking lock hints, and the login/password/identity functions.
* **Off limits:** system databases, H2KHR and the `sys` /
  `INFORMATION_SCHEMA` schemas. Use the catalogue tools instead.
* **Hidden columns:** the same rules as MySQL, including the ERP's own
  spellings (`CustomerName`, `PANNo`, `BankAccNo`, `UserPwd`).
* **Load limits:** `LOCK_TIMEOUT` 5 s, `DEADLOCK_PRIORITY LOW`, 20 s per query
  and 200 rows. The VM has 1 vCPU and 4 GB and is shared with HighRise's own
  users.

**Tools:** `hr_search`, `hr_list_databases`, `hr_list_tables`,
`hr_describe_table`, `hr_query`. They're offered to the same people as the
MySQL tools (`EA_DATA_FOR`).

**Tested live from the office PC, 05-Dec-2026:**

* 27 databases are readable, and H2KHR is not among them.
* A search for "Booking" found `ControlPanel.dbo.V_Sale_MIS`, with 4,184 rows.
* `SELECT *` blanked `Customer_Name`, `Mobile`, `Phone_*` and `email`.

**Gotchas:**

* **The VM runs on a desktop PC.** When that PC is off, the ERP tools say "ERP
  offline" and everything else keeps working.
* **Prod must be able to reach `10.10.0.12:1433`.** If `/healthz` shows
  highrise on but answers say it's unreachable, check that route.

## Optional: faults (`server_faults`)

Prod's `alcove-faults` report lists failed or looping systemd units and
crash-looping or unhealthy containers. It would help with "why is it slow". It
is served as `/_alcove/faults`, but only to the DB server's IPs
(`deploy/prod/sites.d/05-alcove-ready.caddy` in alcove-backup).

To let the EA read it:

1. In prod's Caddy, add the Docker bridge range to that matcher's `remote_ip`.
2. Set `FAULTS_URL` to a URL that reaches that site from the container.

This is a change to prod's Caddy, so it is not done here.

## Gotchas

* **One gunicorn worker, on purpose.** The queue, the poll loop and the rate counters live in that process; `--threads 8` gives the concurrency. Don't raise `--workers`.
* **The webhook answers 200 immediately and works in the background.** A Claude call plus tools can take longer than the gateway's 15 s webhook timeout. If the queue (500) is full, the EA answers 503 and the gateway retries.
* **Gateway send limits apply:** 20 messages a minute per number. Replies go to people who wrote first, so the 50-a-day new-contact limit does not bite.
* **The probes measure the full round trip.** They run from prod, out over the office line to the front door on AWS and back, which is the trip users make. A slow office line shows up there, not in the CPU figures.
* **The standby is normally off.** Its being off is reported as normal. Prometheus itself runs on prod: if prod is down, the EA (on prod, or on standby2 after a failover) cannot read metrics and will say so.
* **If the DB server is down, the gateway closes WhatsApp sessions on purpose.** The EA cannot reply then, because WhatsApp itself is down. The separate `alcove-dbwatch` / `alcove-wa-alert` alerting on prod covers that case.

## Local development

```bash
python -m venv .venv && .venv/Scripts/python -m pip install -r requirements.txt pytest
.venv/Scripts/python -m pytest -q tests          # 19 tests, no network
cp ea.env.example ea.env                         # fill in; git-ignored
.venv/Scripts/python cli.py check                # needs the VPN for Prometheus
.venv/Scripts/python cli.py tool server_status '{"server":"all"}'
.venv/Scripts/python cli.py ask "why is the intranet slow?"
```
