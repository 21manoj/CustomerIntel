# Platform console

The operator's view across every tenant: what is running, what needs attention,
and the few things an operator may do about it. It replaces the "Super Admin
console" of the earlier product (CustomerSuccessAI-DataCenter) — the need is the
same, the design is not.

*Updated 2026-11-30: this page said the console cannot create a tenant. It can: tenant
onboarding (create, files, check, load, retention settings) was added after the first
version, and is described below.*

## What the earlier console did, and what was kept

| Earlier console | Here | Why |
|---|---|---|
| Dashboard: tenant, user and account totals | **Overview**: the same totals, plus system status and an attention list | Totals alone do not tell an operator what to do next |
| Tenant list and tenant detail | **Tenants**, **Tenant detail** | Kept |
| Deactivate / reactivate a tenant | **Suspend / reactivate**, with a required reason | Kept; made reversible and audited |
| User list, deactivate, edit | Deactivate / activate, issue a password reset | Kept. Editing a tenant's users stays with the tenant's own admin (Settings) |
| API keys: list, revoke | List (id and prefix only), revoke | Kept. Issuing or rotating a key stays on the box; the one raw key that crosses a browser is the first key of a tenant an operator has just created, shown once (see Onboarding a tenant) |
| Activity log, export | **Audit log** across tenants, filterable | Kept, on the existing tool audit log |
| Purge, bulk purge, orphan cleanup | Not in the console | Irreversible. A destructive action belongs in a reviewed script on the box, not behind a button |
| Licence tiers, seat limits, feature toggles | Not built | This product has no licence tiers; inventing them here would be a guess |
| Vertical / KPI template authoring | Not built | Catalogs here are reviewed JSON files under version control |
| Load-test runner, backup/restore buttons | Not built | Deploys, backups and restores are box operations with their own runbook |
| Create a tenant | **Onboarding** (built, see Onboarding a tenant): create the tenant, stage its files, read the pre-flight check, run the load | The same steps `scripts/onboard_tenant.py` drives over MCP, for an operator in a browser. `create_customer` over MCP still needs the server key |

## Who is an operator

The earlier product made the operator a role value (`super_admin`) and, in
places, a special tenant. Both are avoided here.

* **`users.platform_role`** — `operator` (may act) or `viewer` (read-only), null
  for everyone else. It is a separate column from the tenant `role`, because a
  tenant's own `admin` is not a platform operator. On 2026-09-08 this product
  leaked across tenants precisely because one code path treated tenant
  `role = 'admin'` as "unrestricted"; that mistake is not repeated.
* **No "super tenant" row.** A tenant row is something the product scores,
  processes and reports on. An operator who is not a customer should not appear
  as one. A console-only operator has `customer_id` null and no tenant scope.
* **Granted only on the box**: `scripts/manage_platform_operators.py`
  (`list | create | grant | revoke | reset`). No HTTP route writes the column,
  so nobody can promote themselves — or be promoted by a tenant admin — from a
  browser.
* **The console is the only cross-tenant door.** `platform_role` opens
  `/app/api/platform/*` and nothing else. On the ordinary tenant routes an
  operator is scoped exactly like any other user, which for a console-only
  operator means refused everywhere.

## Routes

All under `/app/api/platform/`, session cookie, guarded by
`platform_admin.access.require_platform`.

| Route | Access |
|---|---|
| `GET overview` — totals, system status, attention list | operator, viewer |
| `GET tenants` | operator, viewer |
| `GET tenants/{id}` — accounts, users, keys, runs, uploads, recent audit | operator, viewer |
| `GET audit?customer_id=&outcome=&tool=&before_id=&limit=` | operator, viewer |
| `POST tenants/{id}/suspend {reason}` / `POST tenants/{id}/reactivate` | operator |
| `POST tenants/{id}/delete {confirm_name}` — suspended tenants only, archived first | operator |
| `POST keys/{id}/revoke` | operator |
| `POST users/{id}/active {active}` | operator |
| `POST users/{id}/reset-password` — one-time token, shown once | operator |
| `GET alerts` — recipients, alarm state, recent alerts | operator, viewer |
| `POST alerts/recipients {protocol, endpoint}` / `POST alerts/recipients/remove {id}` | operator |
| `GET onboarding/options` — verticals and their tiers, data origins, the files the flow offers, limits | operator, viewer |
| `POST onboarding/tenants {name, domain, vertical, admin_name, admin_email, data_origin?, tier?}` — creates the tenant, its admin and a key | operator |
| `GET onboarding/tenants/{id}` — where the tenant is in the flow | operator, viewer |
| `POST onboarding/tenants/{id}/files {file_type, csv_content, dry_run}` — validate or stage one file | operator |
| `GET onboarding/tenants/{id}/preflight` — what the staged files would do | operator, viewer |
| `POST onboarding/tenants/{id}/process {mode?}` — run the load on what is staged | operator |
| `GET onboarding/tenants/{id}/settings` / `POST onboarding/tenants/{id}/settings/save {values, recompute?}` — the realized retention figure's settings | operator, viewer (read) / operator (save) |

## Onboarding a tenant

An operator can take a tenant from nothing to a loaded portfolio without leaving the browser:
`/platform/onboarding` (a new tenant) and `/platform/onboarding/{id}` (an existing one). The
steps are the ones `scripts/onboard_tenant.py` drives over MCP, and they call the same
functions the MCP tools call (`platform_admin/onboarding.py`), so the console and the script
cannot drift apart.

| Step | What happens | Route |
|---|---|---|
| Tenant | Creates the tenant, its admin and its first API key. The admin's one-time setup token (valid for `app_api.json` → `password_setup.expiry_minutes`) and the key are returned once, in this response, and shown once on the page. Only their hashes are kept, and neither reaches the audit log | `POST onboarding/tenants` |
| Files | Validates a file (`dry_run`) or stages it. Which files are offered, in order, and which of them the flow expects before it moves on, is `platform.onboarding.files` in `config/app_api.json`; columns come from the same registry the MCP `upload_csv` uses | `POST …/files` |
| Check | The pre-flight report: what the staged files would do, before anything is loaded. Reads only | `GET …/preflight` |
| Load | Runs the pipeline on what is staged. One run at a time per tenant; refused for a suspended tenant | `POST …/process` |
| Retention | The settings behind the realized retention figure, with defaults and the latest result; saving can recompute hindsight | `GET`/`POST …/settings` |

Limits live in `config/app_api.json` → `platform.onboarding`: `max_csv_bytes` bounds one file
sent through the console (a larger load goes through `scripts/onboard_tenant.py`), `modes` lists
the load modes offered (the first is the default), `max_problems` caps the problems a pre-flight
returns, and `default_data_origin` is what a new tenant is declared as when the form says
nothing. Verticals, tiers and data origins are read from the registries the MCP tools use, so a
new vertical needs no change to the console.

Viewers can follow where a tenant is (options, status, pre-flight, settings); only operators can
create, stage, load and save. Every step is audited as `platform.onboard_<step>`
(`create`, `validate`, `upload`, `status`, `preflight`, `process`, `settings_read`,
`settings_save`); the audit row never carries the setup token, the key or file content.

## Suspending a tenant

`customers.suspended_at` / `suspended_reason`. While set:

* the tenant's users cannot sign in, and sessions they already hold stop working
  on their next request (`app_api.auth.tenant_suspended`);
* the tenant's API keys are refused (`api_key_service.validate_api_key`);
* nothing is deleted, and reactivating restores all of it.

An operator is never locked out by a suspension, and cannot suspend the tenant
their own login belongs to.

## The attention list

Each item is a fact read from the database; thresholds live in
`config/app_api.json` → `platform.attention`.

| Item | Severity |
|---|---|
| Signal worker stopped reporting | critical |
| A journey failed to rebuild (the previous build is still served) | critical |
| A tenant's last processing run failed | critical |
| Worker failing passes; last run finished with errors or is stuck | warning |
| Journeys behind the generator version | warning |
| No new data for N days | warning (info for synthetic demo tenants) |
| Tenant past its end date; API key about to expire | warning |
| Many refused calls in the window | warning |
| Active users with no tenant scope | warning |
| Tenant suspended; tenant ending soon; accounts but no data | info |

## Alerts

The overview's Alerts section answers two questions: who is told when the service breaks, and what
has broken lately. It is read from `GET /app/api/platform/alerts`, loaded separately so the overview
never waits on AWS.

- **Recipients** are the subscribers of the SNS topic in `ALERT_SNS_TOPIC_ARN`. An operator can add an
  email address or a phone number and remove a confirmed one. An email recipient receives nothing
  until they click the confirmation link AWS sends; until then they show as "awaiting confirmation".
  The last confirmed recipient cannot be removed. Adds and removals are audited.
- **Checks** are the CloudWatch alarms whose names start with `platform.alerts.alarm_name_prefix`
  (the off-box health check) and the host check that cron runs every five minutes.
- **Recent alerts** merges CloudWatch alarm state changes with the host check's log, which the app
  container mounts read-only. It is a record of what fired, not of each message delivered.

With no topic configured, or when AWS cannot be reached, the section says so and the rest of the
console is unaffected. The instance role needs `cloudwatch:DescribeAlarms`,
`cloudwatch:DescribeAlarmHistory`, `sns:ListSubscriptionsByTopic`, `sns:Subscribe` and
`sns:Unsubscribe`.

## Deleting a tenant

`POST /app/api/platform/tenants/{id}/delete` with `{confirm_name}`. Operators only, and only when all
of these hold: the tenant is already suspended, `confirm_name` is exactly the tenant's name, it is not
the operator's own tenant, and no platform operator's account lives in it.

Before anything is deleted, every row is written as one gzip JSON file to
`BACKUP_S3_URI/deleted-tenants/`. If that write fails, nothing is deleted. The deletion then runs in
one transaction, children first. The list of tables is derived from the database schema, not written
by hand, so a table added later is covered; a table that cannot be classified stops the deletion.
`tool_audit_log` is kept, and the deletion itself is recorded there with the row counts and the
archive's location.

There is no restore button. Restoring means loading the archive by hand.

## Interrupted processing runs

A data-processing run still marked "running" after `platform.attention.process_run_stuck_minutes` is
closed by the worker as failed with an "Interrupted:" error. The attention list reports it as a
warning ("was interrupted; run it again"), not as a critical failure.

## What an operator never sees

Key hashes, raw keys, password hashes, setup-token hashes, the server key, and
signal text. Keys appear by id and prefix only. The two exceptions are values the
operator has just caused to exist and sees once: a one-time setup token (a password
reset, or a tenant's first admin) and, when creating a tenant, its first API key.
The console shows counts and status for a tenant's data, not the customer
conversations themselves — for that, an operator would need a tenant login
granted by the tenant.

## Audit

Every write, every tenant-detail view, and every refused attempt is written to
the tool audit log as `platform.<action>`, with the operator's user id. Role
changes made by the CLI are logged the same way.

## Tests

`backend/tests/test_platform_admin.py`: every platform route refuses no-session
and every tenant role (including tenant admins); viewers cannot write; no secret
appears in any response except the setup token and first key shown once; `platform_role`
opens nothing on tenant routes; suspension blocks logins, live sessions and keys and
reactivation restores them; operators cannot manage each other from the browser; an
operator onboards a tenant end to end and a viewer can follow an onboarding but not
drive it; every route in `platform_admin.http.ROUTES` is exercised.
