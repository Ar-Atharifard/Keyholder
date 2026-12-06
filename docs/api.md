# API reference

Expose only `/s/` publicly; keep `/admin/` and `/health` private. Admin requests
require `Authorization: Bearer <KEYHOLDER_ADMIN_KEY>` (one operator key, no roles).
Unauthorized requests return 401 with `WWW-Authenticate: Bearer`.

Responses use `Cache-Control: no-store`, `nosniff` and `Referrer-Policy: no-referrer`.
Errors are `{"detail":"message"}`; validation returns `{"detail":"Invalid request"}`
without echoing inputs. Never log bearer paths, credentials or response bodies.

## Schemas

| Type | Fields and rules |
|---|---|
| `MappingInput` | `backend_id` defaults to `marzban-default` (1–64 ASCII letters/digits/`_-`); required `upstream_username` (3–32 letters/digits/`_`) |
| `CustomerView` | `id`, private `name`, nullable `telegram`/`phone`, `status`, `policy`, UTC `created_at`/`updated_at`/`revoked_at`, `mapping`; no token/hash |
| `TokenResult` | `customer` (CustomerView), `token`, `subscription_url` |
| `Policy` | `profiles` list, at most eleven names; defaults retain original five families; empty list allowed |

IDs are opaque UUID strings. Unknown fields/profile names are rejected. Names are
private display metadata, not upstream usernames. Telegram/phone are nullable and
unique when present; handles normalize to lowercase `@name`, phones to international
`+digits`. Contacts never enter subscription output or Marzban.

Supported families: `tcp_reality`, `xhttp_reality`, `grpc_cdn`, `tcp_reality_ipv6`,
`shadowsocks_ipv6`, `ws_tls_cdn`, `xhttp_tls_cdn`, `trojan_grpc_cdn`,
`vmess_httpupgrade_cdn`, `trojan_reality_ipv6`, `trojan_xhttp_cdn`.
Legacy stored policies retain supported choices and omit obsolete fields. With
`PROFILE_SOURCE=upstream`, supported provider selections control output instead;
the global enabled-family/CDN restrictions always apply.

## Routes

All `/admin` routes require the bearer key.

| Method and path | Input → success |
|---|---|
| GET `/health` | No auth → 200 `{"status":"ok"}`; DB connectivity only |
| GET `/s/{token}` | `format=uri` (default), `xray`, or `info`; details below |
| GET `/admin/backends` | → 200 list of `id`, `provider`, `config_ref`, `registered` |
| POST `/admin/backends/register` | No body → 200 same list; idempotently registers configured metadata |
| GET `/admin/backends/{id}/inbound-defaults` | → 200 `backend_id`, `inbound_tags`, `source` (`database` or `environment`) |
| PUT `/admin/backends/{id}/inbound-defaults` | `{"inbound_tags":["TAG",...]}` → 200 same view; Marzban backends only |
| POST `/admin/customers` | MappingInput + required `name` (1–200), optional contacts/policy → 201 TokenResult |
| GET `/admin/customers` | `offset` ≥0 (default 0), `limit` 1–100 (default 50) → 200 CustomerView array |
| GET `/admin/customers/{id}` | → 200 CustomerView |
| GET `/admin/customers/{id}/subscription` | → 200 TokenResult with existing URL; no mutation |
| PATCH `/admin/customers/{id}` | Optional `name`, `telegram`, `phone`, `status`, `policy` → 200 CustomerView |
| PUT `/admin/customers/{id}/mapping` | MappingInput replaces both mapping fields → 200 CustomerView |
| POST `/admin/customers/{id}/rotate-token` | No body → 200 TokenResult; old URL invalid immediately |

Registration attaches local identity to an existing upstream account; the API does
not provision panel users. It atomically returns the same canonical identity/token
for repeated backend/account registration (201 retained for compatibility); it does
not update metadata on repeated calls. Listing is ordered by creation/ID, contains
no total count and never exposes URLs. Provisioning/inventory uses the separate
administrative operation endpoint below, exposed by the admin CLI/bot.

Inbound defaults apply only to future CLI/bot provisioning. Tags must be unique,
nonempty, at most 200 characters each (1–128 tags). The CLI validates them against
the live catalog; raw API callers must choose available tags. Saved defaults override
environment defaults and are backed up in the existing application-data table.
Unknown/non-Marzban backend returns 404; a concurrent first write can return 409.

PATCH omission leaves fields unchanged; explicit null clears contacts, not name.
A supplied policy replaces the entire policy (`{}` restores compatibility defaults).
Statuses: `active`, `disabled`, `revoked`. Revocation is terminal; later PATCH,
remapping and rotation return 409. Local disable/revoke stops subscription delivery,
not proxy credentials already downloaded; enforce access in the upstream panel.

Mappings do not verify upstream existence; delivery detects unavailable accounts.
Unknown backend is 422, another registered owner of the target mapping is 409.
Tokens/URLs survive remapping. Configured provider identity cannot be overwritten
under an existing backend ID: register a new ID and remap explicitly.

Retrieval/rotation work for disabled identities, but delivery remains disabled.
Revoked/legacy-unrecoverable tokens return 409. Missing/broken vault key returns
503; restore it rather than creating another identity. Tokens have 256 random bits,
a SHA-256 lookup hash and authenticated encrypted ciphertext. They have no scheduled
expiry; status/quota/expiry and infrastructure still affect delivery.

Example registration:

```json
{"name":"Example customer","upstream_username":"alice","telegram":"@example_customer","phone":null}
```

## Subscription output

- **URI:** `text/plain`, standard base64 of newline-separated URIs, final newline
  inside encoding. Optional usage information adds one leading informational record
  at `127.0.0.1:1`; it is deliberately unusable, shows remaining/total traffic/time
  and must not be selected. Its failed delay result is expected.
- **Xray:** `application/json`, array of individual client configs with remarks,
  loopback SOCKS inbound and proxy outbound. Active accounts have no informational record. Explicit
  `format=xray` or `Keyholder-Xray` User-Agent opts in; other apps are not guessed.
- **Info:** `?format=info` is script-free HTML showing current usage, remaining time,
  allowance, status and UTC expiry. Limited/expired upstream accounts may view it;
  locally disabled/revoked tokens cannot. Missing statistics returns 503. No proxy
  credentials or external assets; restrictive CSP and no caching/referrers.

Expired or quota-limited upstream accounts can still refresh the same subscription:
URI and Xray formats return HTTP 200 with usage metadata and one unusable information
record, containing no upstream credentials or server addresses. It shows `EXPIRED`
or `QUOTA EXHAUSTED`. Renewal restores normal profiles on the next refresh. Missing
statistics returns 503; upstream-disabled or other inactive states remain unavailable.
Local disable/revoke always blocks delivery. Marzban continues to enforce quota and
expiry for previously downloaded configurations.

Only active local/upstream accounts receive connection profiles. Invalid/malformed
or unsupported profiles are omitted; no compatible output returns 503. XHTTP `extra`
is stripped from URI/JSON transport output, not unrelated fields. Certificate
verification remains enabled; upstream ECH is ignored and trusted native ECH is
controlled by [configuration](configuration.md). Delivery never edits inbounds.

When available, `subscription-userinfo` contains byte counters and Unix expiry:
`upload=0; download=1024; total=4096; expire=1893456000`. Zero total/expiry means
unlimited/no expiry. Marzban combined usage is represented as download, upload zero.
It refreshes on fetch; clients may ignore it. `keyholder customer link USER --info`
retrieves the same URL with `format=info` privately.

## Errors and limits

| Status | Meaning |
|---|---|
| 401 | Missing/incorrect admin key |
| 404 | Missing customer or unknown/disabled/revoked subscription; other inactive upstream states |
| 409 | Revoked identity, mapping/contact conflict, backend mismatch or legacy token |
| 422 | Invalid input/format or unknown backend |
| 429 | Rate limit; `Retry-After: 60` |
| 502 | Upstream fetch/auth/schema/permission failure or total deadline |
| 503 | Missing adapter, no compatible output or unavailable vault/statistics |
| 500 | Sanitized unexpected application/DB failure |

Marzban read HTTP 403/404 currently becomes 502, not local customer-not-found.
Subscription rate limits use token hashes; admin limits use immediate peer IP,
which can be shared behind a gateway. Forwarded headers do not change identity.
Limits are per process: one worker only. No stale subscriptions are served.

Marzban uses form login `/api/admin/token` and bearer GET `/api/user/{username}`;
status/links/usage are validated, at most 128 links/1 MiB, redirects refused and
HTTPS verified. Password login gets one refresh/retry; static tokens do not refresh.
The configured deadline covers the full login/fetch sequence. HTTP-export providers
are read-only and must enforce availability; see [provider boundary](development.md).

`/docs`, `/redoc`, `/openapi.json` and retired `/admin/settings/ech` are unavailable.
Generate offline OpenAPI with `scripts/export_openapi.py` (no production secrets,
DB creation or lifespan startup). No delete-customer, automatic payment-to-plan
activation, node-management, plan-catalog or general application-settings API is
implemented. Account provisioning is available through `/admin/operations`, below.

## Private ledger and storage

See [payments and referrals](billing.md) for business rules and administrator examples.
New routes require the existing admin bearer key. Monetary request/response amounts
are decimal strings; mutation requests require `Idempotency-Key` (16–128 ASCII
letters/digits/`._:-`). Reuse it with identical input after uncertain responses.

| Resource | Routes |
|---|---|
| Purchases | POST/GET `/admin/purchases`; GET `/{id}`; POST `/{id}/cancel` |
| Payments | POST/GET `/admin/payments`; GET `/{id}`; POST `/{id}/confirm`, `/void`, `/refunds`, `/allocations`; GET `/{id}/refunds`, `/allocations` |
| Allocations | POST `/admin/allocations/{id}/reverse` |
| Balances | GET `/admin/customers/{id}/balances` |
| Referrals | POST/GET `/admin/referrals`; filters `referrer_id`, `state`, `since`, `until` |
| Gifts | POST/GET `/admin/gifts`; POST `/{id}/reverse` |
| Audit | GET `/admin/billing/actions` |
| Receipts | POST/GET `/admin/payments/{id}/receipts`; GET `/admin/receipts/{id}/content`; POST `/{id}/protection`, `/{id}/restore` |
| Capacity | GET `/admin/storage`, `/admin/storage/reservations`; POST `/admin/storage/reconcile`, `/receipts/cleanup`; PUT `/admin/storage/usage/recovery` |
| Coordination | POST `/admin/storage/reservations/{id}`, `/{id}/release`, `/admin/storage/capture/start`; GET `/admin/storage/receipt-manifest` |

Lists use `limit` 1–100 and `offset` ≥0. Confirm/cancel/reverse/refund/protection
requests include a nonempty `reason`. Receipt uploads/restores use raw `image/png`
or `image/jpeg` bodies, bounded at 5 MiB; downloads return authenticated attachment
bytes. Upload retries are bound to payment, key and checksum. Images cannot verify
funds or change panel service. Usage/reservation endpoints are trusted host
coordination interfaces: never expose them or use customer-supplied measurements.

Conflicts return 409; invalid money/images 422; oversized upload 413; expired content
410; stale usage/unconfigured storage 503; exhausted budgets 507. Existing public
subscription/customer schemas remain unchanged. Offline OpenAPI includes the new
request schemas; no live documentation endpoint is enabled.

## Administrative operation protocol v1

`POST /admin/operations` requires the same administrator Bearer key as other admin
endpoints. Request: `{"operation":"list","args":{"limit":20,"offset":0}}`.
Success: `{"ok":true,"result":...}`. Errors use the documented HTTP error envelope.
No arbitrary code, shell commands, host maintenance or deployment operations are
accepted. The operation names and argument shapes match CLI dispatcher protocol v1.
Explicit confirmation flags are required server-side for revoke, token rotation,
traffic reset, reconciliation and inbound replacement. The API owns panel credentials.
Clients must inspect state after an uncertain mutation response before retrying.

This additive endpoint preserves the existing `/admin/customers` and subscription
contracts. It is available from core 0.3.0. Record the source commit and exact image/package
identity when deploying.

The sale operations are `sale-new`, `sale-record`, `sale-list`, `sale-show` and
`sale-resume`. The first two require `confirmed: true` and a UUID `key` which
becomes the sale ID. Reusing that key with different terms is a conflict.
`sale-show` and `sale-resume` take the sale ID as `args.id`. Pending activation
still returns a successful financial result with status `activation_pending`
and the sale ID. Treat the response from new/resume as private because successful
delivery can include the subscription URL. See the [sale guide](billing.md#sell-a-new-subscription).
