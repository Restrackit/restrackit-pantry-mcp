# restrackit-pantry-mcp

A remote [MCP](https://modelcontextprotocol.io) server that turns a snapshot
of a grocery receipt into an up-to-date household pantry. Talk to Claude,
snap a photo of your receipt or just say what you bought or used, and it
tracks quantities on your behalf — no barcode scanning, no manual data
entry, no rigid expiry-date bookkeeping.

Built on top of [restrackit-core](https://github.com/restrackit/restrackit-core),
restrackit's own inventory-traceability backend, reused here purely through
its public REST API — this project ships no changes to that codebase.

## How it works

Claude is multimodal, so it reads the receipt photo itself: no OCR pipeline
to build or maintain. For every line item it estimates a plausible expiry
date and storage location — `dispensa` (pantry), `frigo` (fridge), or
`congelatore` (freezer); other values are accepted but get a generic
fallback shelf life instead of a tuned one — from general knowledge, then
calls this server to persist it.
`restrackit-pantry-mcp` is a thin translation layer for the pantry — it
keeps no pantry database of its own and defers every fact about inventory
to restrackit-core. It also ships an optional nutrition module: when
enabled, it keeps personal nutrition data (saved foods, meals, weight,
goals) in a DynamoDB table keyed by the user's `sub`, and never touches
restrackit-core or the token exchange for it.

```text
Claude (Desktop/mobile)
   │  reads the receipt photo / listens to a spoken update
   │  estimates category + plausible expiry date per item
   ▼
restrackit-pantry-mcp (AWS Lambda + API Gateway, MCP Streamable HTTP)
   │  translates tool calls into authenticated REST requests
   ▼
restrackit-core REST API
```

## Tools exposed

| Tool | Purpose |
|---|---|
| `list_products` | List the product masters already registered (name + category) — call it before `add_purchase` |
| `delete_product` | Soft-delete a product master by name (refused while it has open batches) — ask the user to confirm first |
| `delete_category` | Soft-delete a category by name (refused while products still use it) — ask the user to confirm first |
| `add_purchase` | Record a purchase — reuses an existing product by name (keeping its category), creates it if missing, one batch per unit |
| `get_pantry_status` | Return how much of each product is currently on hand |
| `record_consumption` | Close out units of a product you've used up (oldest first) |
| `move_item` | Move units of a product to a new storage method (e.g. from fridge to freezer, oldest first) |
| `get_expiring_items` | Open batches sorted by expiry date, soonest first |

There's no dedicated "shopping list" tool — ask Claude what you're low on
and it reasons over `get_pantry_status` in the conversation.

### Nutrition tools

These are always registered, but only work when the nutrition module is
configured (`NUTRITION_TABLE_NAME`, set by the CDK stack).

| Tool | Purpose |
|---|---|
| `set_product_nutrition` | Save or overwrite a food's per-100 g nutrition facts — only after the user confirms the values (e.g. ones found via `search_open_food_facts`) |
| `get_product_nutrition` | Return the saved per-100 g facts of a food by name |
| `search_open_food_facts` | Look up a food by text query or barcode on Open Food Facts; results may be incomplete or wrong, so confirm with the user before saving |
| `log_meal` | Log a meal, either from a saved product (`product_name` + `grams`) or as free text with totals; pass a stable `request_id` so retries do not log it twice |
| `delete_meal` | Permanently delete a logged meal by `meal_id` — ask the user to confirm first |
| `get_daily_summary` | Meals and macro totals for one day (default today, Europe/Rome) |
| `get_week_summary` | Seven-day totals, averages over logged days, difference from goals and weight change |
| `get_remaining_today` | Today's goals minus what was eaten (may be negative) |
| `log_weight` | Record the body weight in kg for a day |
| `get_weight_history` | Recorded weights of the last N days (default 30) |
| `set_goals` | Set the daily kcal and/or protein goal; an omitted goal keeps its previous value |
| `get_goals` | Return the current daily goals |
| `create_import_token` | Create the personal token for the Shortcuts import below; shown once, only its hash is stored, a new token replaces the old one |
| `revoke_import_token` | Revoke the import token |
| `get_daily_steps` | Daily steps imported from Apple Health between two dates (inclusive) |

## Nutrition module

The nutrition module is optional and personal, not tenant inventory: it
never calls restrackit-core and never uses the token exchange. It stores,
per user, the foods saved with their per-100 g values, the logged meals,
one weight per day and the daily goals, in a single DynamoDB table.

Isolation comes from the user's `sub` claim in the already-validated token:
all items live under `pk = USER#<sub>` and every DynamoDB access goes
through `NutritionStore(table, owner_sub)`, which builds the keys in one
place. No nutrition tool accepts a user, `sub` or store as an argument, so
two users of the same deployment never see each other's data; a token
without a `sub` makes nutrition tools fail closed. Dates are always
interpreted in `Europe/Rome` (`YYYY-MM-DD`, default today, no future dates,
at most 365 days back). `log_meal` is idempotent with `request_id`: the meal
id is derived from it, so retrying the same call returns the already stored
meal instead of creating a second one.

Open Food Facts lookups send only the search text or barcode, plus a fixed
`User-Agent: restrackit-pantry-mcp/<version>`; no user identity, store,
token or health value is sent. On the logging side, health values (weights,
meals, nutrition facts) are never written to logs, and validation errors
name the field and the limit but never echo the received value.

### Health import from iPhone Shortcuts

`POST /health-import` lets a Shortcut push weight, steps and body fat read
from Apple Health straight into the diary, without going through the AI.
It is not an MCP tool and not a JWT endpoint: it has its own personal token.

1. Ask Claude to call `create_import_token`. The token (`pmi_...`, 256 bits)
   is shown **once**; only its SHA-256 hash is stored, tied to your `sub`
   (one token per user: creating a new one revokes the previous one).
   Note that the token passes through the chat once, when it is created.
2. In the Shortcut, "Get contents of URL": `POST`, header
   `Authorization: Bearer <token>`, JSON body.
3. To stop it: `revoke_import_token`.

```bash
curl -X POST https://auth.restrackit.it/pantry-mcp/health-import \
  -H "Authorization: Bearer pmi_..." \
  -H "Content-Type: application/json" \
  -d '{"date": "2026-12-05", "weight_kg": 79.4, "steps": 8432, "body_fat_pct": 21.5}'
# {"saved": {"date": "2026-12-05", "weight_kg": 79.4, "steps": 8432, "body_fat_pct": 21.5}}
```

Body: JSON object, max 4 KB, unknown fields rejected, at least one of the
three values. `date` (`YYYY-MM-DD`, Europe/Rome, default today, same limits
as the other tools), `weight_kg` 20-300, `steps` whole number 0-100000,
`body_fat_pct` 1-80. Identity comes only from the token, never from the body.

| Status | Meaning |
|---|---|
| 200 | `{"saved": {...}}` with what was stored |
| 401 | missing, wrong or revoked token (a JWT is not accepted here) |
| 413 | body larger than 4 KB |
| 422 | invalid body; `detail` names the field and the limit, never the value |
| 429 | more than 60 requests per hour for that token (`Retry-After` in seconds) |

Upserts are per day, so the Shortcut can run many times: steps of the day
are overwritten (a later run with a higher total simply replaces it).
Weight uses the same logic as `log_weight`: one value per day, the last one
received wins, so send the most recent sample, not all of them. A weight
sent here and one logged with `log_weight` for the same day overwrite each
other. Body fat is stored per day too, but there is no tool to read it yet;
steps are read with `get_daily_steps`. Nothing computes calorie burn from
steps. The rate limit is a fixed one-hour window counted per token (UTC
hour), DynamoDB-backed with a TTL; requests with an unknown token cannot be
counted per token and are only covered by the API Gateway throttle.

Storage and IAM: the Lambda role is unchanged except for `dynamodb:UpdateItem`,
allowed only on partition keys `RATE#*` (`dynamodb:LeadingKeys`). Items:
`IMPORT#<hash>` (token → sub), `USER#<sub>` / `IMPORT_TOKEN` (hash pointer,
for revocation), `STEPS#<date>`, `BODYFAT#<date>`, `WEIGHT#<date>`,
`RATE#<hash>` (counters with TTL on `expires_at`). Data of one user is only
reachable with their own token because the owner is read from the token
record and the store builds every key from it. Neither the token nor any
health value is ever logged, even on errors.

### Deleting a user's nutrition data

Deleting a user's data means deleting every item in their partition. The
table has no secondary indexes, so one `Query` on `pk` collects exactly
that user's keys. With the AWS CLI (requires `jq`):

```bash
SUB='<the user's sub claim>'
TABLE=$(aws lambda get-function-configuration \
  --function-name <pantry-mcp-function> \
  --query 'Environment.Variables.NUTRITION_TABLE_NAME' --output text)

# 1. All keys of this user only: pk = USER#<sub>
aws dynamodb query \
  --table-name "$TABLE" \
  --key-condition-expression 'pk = :pk' \
  --expression-attribute-values "{\":pk\":{\"S\":\"USER#$SUB\"}}" \
  --projection-expression 'pk, sk' \
  --output json > items.json

# 2. BatchWriteItem accepts at most 25 deletes per call
jq -c '.Items[] | {DeleteRequest: {Key: {pk: .pk, sk: .sk}}}' items.json \
  | split -l 25 - key_batch_

# 3. Send each batch
for f in key_batch_*; do
  jq -s --arg table "$TABLE" \
    '{RequestItems: {($table): .}}' "$f" > "request_$f.json"
done
for f in request_key_batch_*.json; do
  aws dynamodb batch-write-item --request-items "file://$f"
done
```

Also remove the user's import token, if any: read `token_hash` from the
item `pk = USER#<sub>, sk = IMPORT_TOKEN`, then delete `pk = IMPORT#<token_hash>,
sk = TOKEN` (the `USER#<sub>` query above already covers the pointer).

Because point-in-time recovery is enabled, the deleted items remain
recoverable from the table's continuous backups for up to 35 days after
deletion; the procedure removes them from the live table immediately, not
from those backups.

## Multi-tenancy

A single deployment of this server can serve any number of independent
restrackit-core stores, each isolated from the others: one Lambda, one API
Gateway endpoint, no per-store infrastructure to provision, and no tenant
registry of any kind. Each tenant authenticates with **their own** Keycloak
account (created by restrackit-core's onboarding flow) via the OAuth login
flow described below — pantry-mcp holds no shared credential that can
address every store, so a routing bug here can misdirect a request to the
wrong store, but it can never authenticate as a different tenant's account.

Isolation is enforced per request, from the user's own access token:
- pantry-mcp validates the token Claude sends (issued by Keycloak to
  `pantry-mcp-connector` for that specific user) and reads the `store_id`
  claim from it (`pantry_mcp/auth/jwks.py`, `_extract_store_id` in
  `pantry_mcp/server.py`);
- it then exchanges that token server-side, via RFC 8693 Standard Token
  Exchange, for one scoped to `restrackit-backend` (`pantry_mcp/auth/exchange.py`,
  `TokenExchanger`) and forwards it with `X-Target-Store: <store_id>` on every
  restrackit-core call.

There is no DynamoDB table for pantry data, no per-tenant Secrets Manager
credential, and no `add_tenant.py`-style provisioning script — the only
shared secret is the token-exchange client's own credential (see
"Deployment" below). The optional nutrition module's single DynamoDB table
is not per-tenant infrastructure either: its rows are partitioned by the
user's `sub` claim and are invisible to every other user (see "Nutrition
module").

## One-time setup (per tenant)

Tenants onboard via OAuth token exchange: a tenant logs in for the first
time through the "Sign in now" button in the custom connector registered in
Claude (Desktop/mobile). No manual provisioning steps required.

1. Ensure restrackit-core has a store created for this tenant (requires an
   `ADMIN_ALL` account). Once the store exists, the tenant is ready to
   authenticate via the connector.

2. Tenant registers the custom connector in Claude:
   - Copy the `ApiUrl` from the CDK deployment output (its `/mcp` path is the
     MCP endpoint).
   - In Claude (Desktop/mobile), add the connector as a Custom Connector,
     pointing at `<ApiUrl>/mcp`.
   - On first use, click "Sign in now". Claude discovers Keycloak
     automatically via `GET /.well-known/oauth-protected-resource`, so no
     redirect URI entry is needed on the tenant's side. In the connector's
     Advanced settings, set **OAuth Client ID** to `pantry-mcp-connector`
     (no client secret) — without it Claude falls back to Dynamic Client
     Registration, which either fails or creates a client missing the
     `store_id`/audience mappers this flow requires.
   - The token is exchanged server-side; no manual token provisioning is
     required.

## Deployment

Infrastructure is defined as AWS CDK (Python) under `infra/`:

```bash
cd infra
uv venv .venv && source .venv/bin/activate
uv pip install --python .venv -r requirements.txt
cdk deploy \
  --parameters KeycloakUrl=... \
  --parameters KeycloakRealm=... \
  --parameters KeycloakConnectorClientId=... \
  --parameters KeycloakExchangeClientId=... \
  --parameters RestrackitBackendClientId=... \
  --parameters RestrackitBaseUrl=... \
  --parameters McpPublicBaseUrl=...  # the ApiUrl output, no trailing slash
```

Take the `ApiUrl` output for tenants' connector URLs, and pass it back in as
`McpPublicBaseUrl` (it is only known after the first deploy — redeploy once
with it set).

The stack also creates the nutrition table (`pk`/`sk`, on-demand capacity,
no indexes) and passes its name to the Lambda as `NUTRITION_TABLE_NAME`, so
there is no extra deployment step. The table uses `RemovalPolicy.RETAIN` — a
`cdk destroy` leaves it in place — and point-in-time recovery with the AWS
default 35-day window: deleting a meal (or a user's whole partition) removes
it from the live table immediately, but its previous versions stay
recoverable from point-in-time backups until they age out, up to 35 days
later.

Before the first deploy, create the token-exchange client secret manually,
once:

```bash
aws secretsmanager create-secret \
  --name pantry-mcp/token-exchange-client \
  --secret-string '<the secret configured on Keycloak's pantry-mcp-token-exchange client>'
```

This value must be **identical** to the secret configured for the
`pantry-mcp-token-exchange` client on the Keycloak side (provisioned from
restrackit-core's `scripts/provision_keycloak_realm.sh`). Nothing keeps the
two in sync automatically — rotating one without the other breaks every
token exchange with `invalid_client`.

## Development

```bash
uv sync --extra dev
uv run pytest
```
